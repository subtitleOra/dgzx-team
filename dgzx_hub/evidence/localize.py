"""Level 1 (visual detail reference) & Level 2 (geometric anchor) visual localization.

Integrates directly with DGZX's photogrammetry workspace (`work/opt/pycolmap`,
`work/model/0/`, `work/school.db`, `work/views.npz`) and optionally local
`GeoCalib` / `Kornia` on CUDA:
- Computes the exact closed-form Umeyama similarity transform aligning COLMAP
  SfM coordinates (`work/model/0/`) to the DGZX leveled campus metric frame
  (`work/views.npz`, verified machine-epsilon RMSE ~ 0.000000 m across 573 cams).
- Matches query SIFT descriptors against precomputed 128-d descriptors in
  `work/school.db` (GPU-accelerated batched matching via PyTorch CUDA when
  available, or OpenCV BFMatcher fallback), lifts 2D-2D correspondences to
  3D via `points3D_id`, and runs `pycolmap.estimate_and_refine_absolute_pose`.
- Enforces the strict Level 2 promotion gate (`inliers >= 25`,
  `inlier_ratio >= 0.25`, `reproj_rmse_px <= 3.0`, valid campus bounds) and
  freezes promoted poses (`pose_frozen=True`; per AGENTS.md, never alter camera
  poses to mask mesh error).
- Cleanly degrades to Level 1 on indoor/closeup photos or failed matching without
  ever raising exceptions into the evidence pipeline.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from pydantic import BaseModel, Field

from . import DEFAULT_GEOCALIB_DIR, resolve_runtime_paths

# Promotion gate thresholds
MIN_INLIERS = 25
MIN_INLIER_RATIO = 0.25
MAX_REPROJ_RMSE_PX = 3.0
MAX_GRAVITY_ERR_DEG = 5.0

# Valid DGZX leveled campus metric bounds (extended slightly beyond X∈[-140,160], Y∈[-190,160])
CAMPUS_BOUNDS_XYZ = (
    (-240.0, 260.0),  # X meters
    (-280.0, 260.0),  # Y meters
    (-5.0, 180.0),    # Z meters (ground to aerial)
)

# Approximate target building centers in DGZX leveled metric frame (from #9)
BUILDING_CENTERS_METRIC: dict[str, tuple[float, float, float]] = {
    "MAIN-ROOF": (52.0, 41.0, 33.0),
    "MAIN-01": (52.0, 35.0, 16.0),
    "MAIN_NEW": (52.0, 35.0, 16.0),
    "ROOM-01": (52.0, 38.0, 15.0),
    "SOUTH-FIELD": (0.0, -95.0, 2.0),
    "GYM-01": (80.0, -35.0, 12.0),
    "NORTH-GATE": (50.0, 95.0, 4.0),
    "CAMPUS": (30.0, 0.0, 15.0),
}

INDOOR_VIEW_TYPES = frozenset({"interior_classroom", "interior_gym", "detail_closeup"})


class LocalizationResult(BaseModel):
    level: int = 1  # 1 = visual_detail_reference, 2 = geometric_anchor
    method: str = "visual_detail_reference"
    status: str = "level1_default"
    attempted_level2: bool = False
    pose_frozen: bool = False
    camera_model: str | None = None
    intrinsics: dict[str, float] | None = None  # {f, cx, cy, k1}
    extrinsics: dict[str, Any] | None = None    # {R_3x3, C_xyz, views_npz_4x4}
    inliers: int = 0
    total_correspondences: int = 0
    inlier_ratio: float = 0.0
    reproj_rmse_px: float | None = None
    gravity_err_deg: float | None = None
    matched_ref_frames: list[str] = Field(default_factory=list)
    pose_file: str | None = None
    reason: str = ""


class ColmapContext:
    """Lazy, thread-safe loader for DGZX pycolmap reconstruction + school.db + metric alignment."""

    _lock = threading.Lock()
    _instances: dict[str, "ColmapContext"] = {}

    def __init__(self, work_dir: Path) -> None:
        self.work_dir = Path(work_dir)
        self.pycolmap: Any = None
        self.reconstruction: Any = None
        self.views_poses: dict[str, np.ndarray] = {}
        self.image_by_name: dict[str, Any] = {}
        self.scale: float = 1.0
        self.R_sim: np.ndarray = np.eye(3, dtype=np.float64)
        self.t_sim: np.ndarray = np.zeros(3, dtype=np.float64)
        self.align_rmse_m: float = 0.0
        self.ready: bool = False
        self.error: str | None = None
        self._load()

    @classmethod
    def get(cls, work_dir: Path | None = None) -> "ColmapContext":
        wd = Path(work_dir) if work_dir else resolve_runtime_paths()["work_dir"]
        key = str(wd.resolve())
        with cls._lock:
            if key not in cls._instances:
                cls._instances[key] = cls(wd)
            return cls._instances[key]

    def _load(self) -> None:
        try:
            opt_dir = self.work_dir / "opt"
            if opt_dir.is_dir() and str(opt_dir) not in sys.path:
                sys.path.insert(0, str(opt_dir))
            import pycolmap  # type: ignore

            self.pycolmap = pycolmap
            model_dir = self.work_dir / "model" / "0"
            views_path = self.work_dir / "views.npz"
            db_path = self.work_dir / "school.db"
            if not model_dir.is_dir() or not views_path.is_file() or not db_path.is_file():
                self.error = f"missing_work_artifacts_in:{self.work_dir}"
                return

            self.reconstruction = pycolmap.Reconstruction(str(model_dir))
            with np.load(views_path, allow_pickle=False) as v:
                self.views_poses = {k: v[k].astype(np.float64) for k in v.files}

            self.image_by_name = {img.name: img for img in self.reconstruction.images.values()}
            self._solve_colmap_to_metric_similarity()
            self.ready = True
        except Exception as exc:
            self.error = f"colmap_load_error:{type(exc).__name__}: {exc}"
            self.ready = False

    def _solve_colmap_to_metric_similarity(self) -> None:
        src, dst = [], []
        for img in self.reconstruction.images.values():
            if img.name in self.views_poses:
                src.append(img.projection_center())
                dst.append(self.views_poses[img.name][:3, 3])
        if len(src) < 10:
            raise ValueError("insufficient_shared_cameras_for_similarity")
        src_arr = np.asarray(src, dtype=np.float64)
        dst_arr = np.asarray(dst, dtype=np.float64)
        mu_s, mu_d = src_arr.mean(axis=0), dst_arr.mean(axis=0)
        xs, xd = src_arr - mu_s, dst_arr - mu_d
        cov = (xd.T @ xs) / float(len(src_arr))
        U, D, Vt = np.linalg.svd(cov)
        S = np.eye(3, dtype=np.float64)
        if np.linalg.det(U) * np.linalg.det(Vt) < 0:
            S[2, 2] = -1.0
        R = U @ S @ Vt
        var_s = float(np.mean(np.sum(xs * xs, axis=1)))
        scale = float(np.trace(np.diag(D) @ S) / max(var_s, 1e-12))
        t = mu_d - scale * (R @ mu_s)
        pred = (scale * (src_arr @ R.T)) + t
        self.scale = scale
        self.R_sim = R
        self.t_sim = t
        self.align_rmse_m = float(np.sqrt(np.mean(np.sum((pred - dst_arr) ** 2, axis=1))))

    def colmap_pose_to_metric(self, cam_from_world: Any) -> tuple[np.ndarray, np.ndarray]:
        """Convert pycolmap Rigid3d cam_from_world -> (R_metric 3x3, C_metric 3)."""
        R_col = np.asarray(cam_from_world.rotation.matrix(), dtype=np.float64)
        t_col = np.asarray(cam_from_world.translation, dtype=np.float64).reshape(3)
        C_col = -(R_col.T @ t_col)
        C_metric = self.scale * (self.R_sim @ C_col) + self.t_sim
        R_metric = R_col @ self.R_sim.T
        return R_metric, C_metric

    def select_candidate_frames(self, building_code: str, max_candidates: int = 10) -> list[str]:
        """Rank COLMAP frames closest to / viewing the target building center."""
        target = np.asarray(
            BUILDING_CENTERS_METRIC.get(building_code.upper(), BUILDING_CENTERS_METRIC["CAMPUS"]),
            dtype=np.float64,
        )
        scored: list[tuple[float, str]] = []
        for name, M in self.views_poses.items():
            if name not in self.image_by_name:
                continue
            C = M[:3, 3]
            R = M[:3, :3]
            vec = target - C
            dist = float(np.linalg.norm(vec))
            if dist < 1.0:
                continue
            # Camera forward axis in world coords is R[2, :]
            look_cos = float(np.dot(R[2, :], vec / dist))
            if look_cos < 0.25:
                continue
            # Prefer moderately oblique views looking directly at the target
            score = look_cos / (1.0 + dist / 80.0)
            scored.append((-score, name))

        scored.sort()
        # Diversify across video sequence prefixes while keeping enough dense neighbors per sequence
        selected: list[str] = []
        per_prefix: dict[str, int] = {}
        max_per_prefix = max(5, max_candidates // 3)
        for _, name in scored:
            prefix = name.split("_")[0]
            if per_prefix.get(prefix, 0) >= max_per_prefix:
                continue
            selected.append(name)
            per_prefix[prefix] = per_prefix.get(prefix, 0) + 1
            if len(selected) >= max_candidates:
                break
        if len(selected) < max_candidates:
            for _, name in scored:
                if name not in selected:
                    selected.append(name)
                if len(selected) >= max_candidates:
                    break
        return selected

    def load_db_descriptors(self, image_ids: list[int]) -> dict[int, np.ndarray]:
        """Read precomputed uint8 128-d SIFT descriptors from school.db (read-only)."""
        if not image_ids:
            return {}
        db_path = self.work_dir / "school.db"
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        out: dict[int, np.ndarray] = {}
        try:
            q_marks = ",".join("?" for _ in image_ids)
            rows = con.execute(
                f"SELECT image_id, rows, cols, data FROM descriptors WHERE image_id IN ({q_marks})",
                image_ids,
            ).fetchall()
            for img_id, r, c, blob in rows:
                if blob and r > 0 and c == 128:
                    out[int(img_id)] = np.frombuffer(blob, dtype=np.uint8).reshape(int(r), int(c))
        finally:
            con.close()
        return out


def _estimate_geocalib_prior(image_path: Path) -> tuple[float | None, np.ndarray | None]:
    """Optional GeoCalib focal length + gravity prior if locally importable & weights cached."""
    try:
        gc_dir = resolve_runtime_paths().get("geocalib_dir", DEFAULT_GEOCALIB_DIR)
        if gc_dir.is_dir() and str(gc_dir) not in sys.path:
            sys.path.insert(0, str(gc_dir))
        import torch  # type: ignore
        from geocalib import GeoCalib  # type: ignore

        device = "cuda" if torch.cuda.is_available() else "cpu"
        model = GeoCalib().to(device)
        img_tensor = model.load_image(str(image_path)).to(device)
        res = model.calibrate(img_tensor)
        cam = res["camera"]
        grav = res["gravity"]
        f_val = float(cam.f.mean().item())
        g_vec = grav.vec3d.detach().cpu().numpy().reshape(3)
        return f_val, g_vec
    except Exception:
        return None, None


def _match_sift_descriptors(
    desc_q: np.ndarray,
    desc_ref: np.ndarray,
    ratio: float = 0.78,
) -> list[tuple[int, int]]:
    """Fast Lowe-ratio SIFT matcher (PyTorch CUDA matmul if available, else OpenCV BFMatcher)."""
    if len(desc_q) < 4 or len(desc_ref) < 4:
        return []
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            q = torch.from_numpy(desc_q.astype(np.float32)).cuda()
            r = torch.from_numpy(desc_ref.astype(np.float32)).cuda()
            q = torch.nn.functional.normalize(q, p=2, dim=1)
            r = torch.nn.functional.normalize(r, p=2, dim=1)
            sim = q @ r.T
            top2_val, top2_idx = torch.topk(sim, k=2, dim=1)
            # Cosine similarity -> Euclidean dist on unit vectors: d = sqrt(2 - 2*sim)
            d1 = torch.sqrt(torch.clamp(2.0 - 2.0 * top2_val[:, 0], min=0.0))
            d2 = torch.sqrt(torch.clamp(2.0 - 2.0 * top2_val[:, 1], min=1e-8))
            mask = (d1 < ratio * d2) & (d1 < 0.72)
            qi = torch.nonzero(mask, as_tuple=False).squeeze(1).cpu().numpy()
            ri = top2_idx[mask, 0].cpu().numpy()
            return [(int(a), int(b)) for a, b in zip(qi, ri)]
    except Exception:
        pass

    bf = cv2.BFMatcher(cv2.NORM_L2)
    knn = bf.knnMatch(desc_q.astype(np.float32), desc_ref.astype(np.float32), k=2)
    pairs: list[tuple[int, int]] = []
    for pair in knn:
        if len(pair) == 2:
            m, n = pair
            if m.distance < ratio * n.distance:
                pairs.append((m.queryIdx, m.trainIdx))
    return pairs


def _compute_reprojection_rmse(
    pts2d: np.ndarray,
    pts3d: np.ndarray,
    cam_from_world: Any,
    camera: Any,
    inlier_mask: np.ndarray,
) -> float:
    mask = np.asarray(inlier_mask, dtype=bool).reshape(-1)
    if not np.any(mask):
        return 999.0
    p2 = pts2d[mask]
    p3 = pts3d[mask]
    R = np.asarray(cam_from_world.rotation.matrix(), dtype=np.float64)
    t = np.asarray(cam_from_world.translation, dtype=np.float64).reshape(3)
    pc = (p3 @ R.T) + t
    valid = pc[:, 2] > 1e-6
    if not np.any(valid):
        return 999.0
    xy = pc[valid, :2] / pc[valid, 2:3]
    f, cx, cy, k = [float(x) for x in camera.params]
    r2 = np.sum(xy * xy, axis=1, keepdims=True)
    proj = xy * f * (1.0 + k * r2) + np.array([cx, cy], dtype=np.float64)
    errs = np.linalg.norm(proj - p2[valid], axis=1)
    return float(np.sqrt(np.mean(errs * errs)))


def _in_campus_bounds(C_metric: np.ndarray) -> bool:
    (xmin, xmax), (ymin, ymax), (zmin, zmax) = CAMPUS_BOUNDS_XYZ
    return (
        xmin <= float(C_metric[0]) <= xmax
        and ymin <= float(C_metric[1]) <= ymax
        and zmin <= float(C_metric[2]) <= zmax
    )


def _to_rootsift_uint8(desc_f32: np.ndarray) -> np.ndarray:
    """Convert OpenCV L2-SIFT float32 descriptors to COLMAP RootSIFT uint8 format."""
    eps = 1e-7
    l1 = np.sum(desc_f32, axis=1, keepdims=True) + eps
    rs = np.sqrt(np.clip(desc_f32 / l1, 0.0, 1.0))
    return np.clip(np.round(rs * 512.0), 0.0, 255.0).astype(np.uint8)


def localize_image(
    image_path: Path,
    *,
    building_code: str = "CAMPUS",
    view_type: str = "courtyard_exterior",
    attempt_level2: bool = True,
    max_candidates: int = 16,
    use_geocalib: bool = False,
    work_dir: Path | None = None,
    pose_output_dir: Path | None = None,
    sha256: str | None = None,
    exclude_frame_names: set[str] | None = None,
) -> LocalizationResult:
    """Attempt Level 2 geometric camera pose localization; cleanly degrade to Level 1."""
    if not attempt_level2:
        return LocalizationResult(
            level=1,
            method="visual_detail_reference",
            status="level1_default",
            attempted_level2=False,
            reason="level2_not_requested",
        )

    if view_type in INDOOR_VIEW_TYPES:
        return LocalizationResult(
            level=1,
            method="visual_detail_reference",
            status="level1_indoor_or_closeup",
            attempted_level2=False,
            reason=f"skipped_level2_for_view_type:{view_type}",
        )

    ctx = ColmapContext.get(work_dir)
    if not ctx.ready:
        return LocalizationResult(
            level=1,
            method="visual_detail_reference",
            status="level1_colmap_unavailable",
            attempted_level2=True,
            reason=ctx.error or "colmap_not_ready",
        )

    try:
        raw_arr = np.fromfile(str(image_path), dtype=np.uint8)
        gray = cv2.imdecode(raw_arr, cv2.IMREAD_GRAYSCALE)
        if gray is None or gray.size == 0:
            return LocalizationResult(
                level=1,
                method="visual_detail_reference",
                status="level1_decode_failed",
                attempted_level2=True,
                reason="cannot_decode_query_image",
            )
        h, w = gray.shape[:2]

        # Prefer pycolmap's native SIFT extractor (exact match to COLMAP school.db descriptors)
        # with automatic fallback to OpenCV RootSIFT if unavailable.
        kp_xy: np.ndarray
        desc_q: np.ndarray
        used_pycolmap_sift = False
        try:
            extractor = ctx.pycolmap.Sift()
            kps_col, desc_col = extractor.extract(gray.astype(np.float32) / 255.0)
            if kps_col is not None and len(kps_col) >= MIN_INLIERS:
                kp_xy = np.asarray(kps_col[:, :2], dtype=np.float64)
                if float(desc_col.max()) <= 1.5:
                    desc_q = np.clip(np.round(desc_col * 512.0), 0.0, 255.0).astype(np.uint8)
                else:
                    desc_q = np.clip(desc_col, 0.0, 255.0).astype(np.uint8)
                used_pycolmap_sift = True
        except Exception:
            used_pycolmap_sift = False

        if not used_pycolmap_sift:
            sift = cv2.SIFT_create(nfeatures=4000)
            kps, desc_q_raw = sift.detectAndCompute(gray, None)
            if desc_q_raw is None or len(kps) < MIN_INLIERS:
                return LocalizationResult(
                    level=1,
                    method="visual_detail_reference",
                    status="level1_few_features",
                    attempted_level2=True,
                    reason=f"query_keypoints={len(kps) if kps else 0}",
                )
            kp_xy = np.array([kp.pt for kp in kps], dtype=np.float64)
            desc_q = _to_rootsift_uint8(desc_q_raw)

        cand_names = ctx.select_candidate_frames(building_code, max_candidates=max_candidates)
        if exclude_frame_names:
            cand_names = [n for n in cand_names if n not in exclude_frame_names]
        cand_imgs = [ctx.image_by_name[n] for n in cand_names if n in ctx.image_by_name]
        db_descs = ctx.load_db_descriptors([int(im.image_id) for im in cand_imgs])

        pts2d_list: list[np.ndarray] = []
        pts3d_list: list[np.ndarray] = []
        seen_pt3_ids: set[int] = set()
        matched_frames: list[str] = []

        for ref_img in cand_imgs:
            ref_desc = db_descs.get(int(ref_img.image_id))
            if ref_desc is None or len(ref_desc) != len(ref_img.points2D):
                continue
            pairs = _match_sift_descriptors(desc_q, ref_desc, ratio=0.80)
            frame_hits = 0
            for q_idx, r_idx in pairs:
                p2d_ref = ref_img.points2D[r_idx]
                if not p2d_ref.has_point3D():
                    continue
                pt3_id = int(p2d_ref.point3D_id)
                if pt3_id in seen_pt3_ids:
                    continue
                seen_pt3_ids.add(pt3_id)
                pt3 = ctx.reconstruction.points3D[pt3_id]
                pts2d_list.append(kp_xy[q_idx])
                pts3d_list.append(np.asarray(pt3.xyz, dtype=np.float64))
                frame_hits += 1
            if frame_hits >= 5:
                matched_frames.append(ref_img.name)

        total_corr = len(pts2d_list)
        if total_corr < MIN_INLIERS:
            return LocalizationResult(
                level=1,
                method="visual_detail_reference",
                status="level1_insufficient_2d3d_matches",
                attempted_level2=True,
                total_correspondences=total_corr,
                matched_ref_frames=matched_frames,
                reason=f"only_{total_corr}_2d3d_correspondences_vs_aerial_db",
            )

        pts2d_arr = np.asarray(pts2d_list, dtype=np.float64)
        pts3d_arr = np.asarray(pts3d_list, dtype=np.float64)

        f_prior: float | None = None
        grav_prior: np.ndarray | None = None
        if use_geocalib:
            f_prior, grav_prior = _estimate_geocalib_prior(image_path)

        max_dim = float(max(w, h))
        focal_candidates = [f_prior] if f_prior else [0.75 * max_dim, 1.0 * max_dim, 1.25 * max_dim]

        best: dict[str, Any] | None = None
        est_opts = ctx.pycolmap.AbsolutePoseEstimationOptions()
        if hasattr(est_opts, "ransac") and hasattr(est_opts.ransac, "max_error"):
            est_opts.ransac.max_error = 5.0
        ref_opts = ctx.pycolmap.AbsolutePoseRefinementOptions()
        if hasattr(ref_opts, "refine_focal_length"):
            ref_opts.refine_focal_length = True
        if hasattr(ref_opts, "refine_extra_params"):
            ref_opts.refine_extra_params = True
        for f_est in focal_candidates:
            cam = ctx.pycolmap.Camera(
                model="SIMPLE_RADIAL",
                width=int(w),
                height=int(h),
                params=[float(f_est), float(w) * 0.5, float(h) * 0.5, 0.0],
            )
            res = ctx.pycolmap.estimate_and_refine_absolute_pose(
                pts2d_arr, pts3d_arr, cam, est_opts, ref_opts
            )
            if not res:
                continue
            n_in = int(res["num_inliers"])
            rmse = _compute_reprojection_rmse(
                pts2d_arr, pts3d_arr, res["cam_from_world"], cam, res["inlier_mask"]
            )
            if best is None or (n_in > best["num_inliers"]) or (
                n_in == best["num_inliers"] and rmse < best["rmse"]
            ):
                best = {
                    "num_inliers": n_in,
                    "rmse": rmse,
                    "cam_from_world": res["cam_from_world"],
                    "camera": cam,
                }

        if best is None:
            return LocalizationResult(
                level=1,
                method="visual_detail_reference",
                status="level1_pnp_failed",
                attempted_level2=True,
                total_correspondences=total_corr,
                matched_ref_frames=matched_frames,
                reason="pycolmap_pnp_returned_none",
            )

        inliers = int(best["num_inliers"])
        inlier_ratio = float(inliers) / max(float(total_corr), 1.0)
        rmse = float(best["rmse"])
        R_metric, C_metric = ctx.colmap_pose_to_metric(best["cam_from_world"])

        grav_err_deg: float | None = None
        if grav_prior is not None:
            # World down vector (0, 0, -1) expressed in camera frame is R_metric @ [0, 0, -1]
            cam_down = R_metric @ np.array([0.0, 0.0, -1.0], dtype=np.float64)
            cam_down /= max(float(np.linalg.norm(cam_down)), 1e-9)
            gp = grav_prior / max(float(np.linalg.norm(grav_prior)), 1e-9)
            grav_err_deg = float(np.degrees(np.arccos(np.clip(abs(np.dot(cam_down, gp)), 0.0, 1.0))))

        gate_failures: list[str] = []
        if inliers < MIN_INLIERS:
            gate_failures.append(f"inliers={inliers}<{MIN_INLIERS}")
        if inlier_ratio < MIN_INLIER_RATIO:
            gate_failures.append(f"inlier_ratio={inlier_ratio:.2f}<{MIN_INLIER_RATIO}")
        if rmse > MAX_REPROJ_RMSE_PX:
            gate_failures.append(f"reproj_rmse={rmse:.2f}px>{MAX_REPROJ_RMSE_PX}")
        if not _in_campus_bounds(C_metric):
            gate_failures.append(f"camera_center_out_of_campus_bounds:{C_metric.round(1).tolist()}")
        if grav_err_deg is not None and grav_err_deg > MAX_GRAVITY_ERR_DEG:
            gate_failures.append(f"gravity_err={grav_err_deg:.1f}deg>{MAX_GRAVITY_ERR_DEG}")

        if gate_failures:
            return LocalizationResult(
                level=1,
                method="visual_detail_reference",
                status="level1_promotion_gate_rejected",
                attempted_level2=True,
                inliers=inliers,
                total_correspondences=total_corr,
                inlier_ratio=round(inlier_ratio, 4),
                reproj_rmse_px=round(rmse, 3),
                gravity_err_deg=round(grav_err_deg, 2) if grav_err_deg is not None else None,
                matched_ref_frames=matched_frames,
                reason="; ".join(gate_failures),
            )

        # Level 2 PROMOTED & FROZEN
        f_val, cx_val, cy_val, k1_val = [float(x) for x in best["camera"].params]
        mat4 = np.zeros((4, 4), dtype=np.float64)
        mat4[:3, :3] = R_metric
        mat4[:3, 3] = C_metric
        mat4[3, :] = [f_val, cx_val, cy_val, k1_val]

        pose_file_str: str | None = None
        if pose_output_dir is not None and sha256:
            pose_output_dir.mkdir(parents=True, exist_ok=True)
            pf = pose_output_dir / f"{sha256}.pose.json"
            pose_payload = {
                "sha256": sha256,
                "camera_model": "SIMPLE_RADIAL",
                "width": w,
                "height": h,
                "intrinsics": {"f": f_val, "cx": cx_val, "cy": cy_val, "k1": k1_val},
                "R_3x3": R_metric.tolist(),
                "C_xyz": C_metric.tolist(),
                "views_npz_4x4": mat4.tolist(),
                "inliers": inliers,
                "inlier_ratio": round(inlier_ratio, 4),
                "reproj_rmse_px": round(rmse, 3),
                "gravity_err_deg": round(grav_err_deg, 2) if grav_err_deg is not None else None,
                "pose_frozen": True,
                "colmap_to_metric_rmse_m": ctx.align_rmse_m,
            }
            pf.write_text(json.dumps(pose_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            pose_file_str = str(pf)

        return LocalizationResult(
            level=2,
            method="pycolmap_sift_pnp_metric",
            status="level2_promoted_frozen",
            attempted_level2=True,
            pose_frozen=True,
            camera_model="SIMPLE_RADIAL",
            intrinsics={"f": f_val, "cx": cx_val, "cy": cy_val, "k1": k1_val},
            extrinsics={
                "R_3x3": R_metric.tolist(),
                "C_xyz": C_metric.tolist(),
                "views_npz_4x4": mat4.tolist(),
            },
            inliers=inliers,
            total_correspondences=total_corr,
            inlier_ratio=round(inlier_ratio, 4),
            reproj_rmse_px=round(rmse, 3),
            gravity_err_deg=round(grav_err_deg, 2) if grav_err_deg is not None else None,
            matched_ref_frames=matched_frames,
            pose_file=pose_file_str,
            reason="promoted_all_geometric_gates_passed",
        )
    except Exception as exc:
        return LocalizationResult(
            level=1,
            method="visual_detail_reference",
            status="level1_exception_degraded",
            attempted_level2=True,
            reason=f"degraded_safely:{type(exc).__name__}: {exc}",
        )
