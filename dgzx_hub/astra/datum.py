"""Unified DGZX (东莞中学莞城本部, 2025 baseline) datum lock and photogrammetry helpers.

Read-only over external photogrammetry data (`work/level.npz`, `work/views.npz`, `work/frames/`).
Provides:
- Locked datum loading & revision/baseline SHA-256 verification.
- Building bounding box lookup and neighbor collision checking.
- Local point-cloud slicing and spatial tile holdout splitting.
- Generalized top-K camera selection (nadir & oblique) for arbitrary building bboxes.
- Exact `SIMPLE_RADIAL` 3D->2D point & wireframe edge projection (with near-plane clipping
  and radial distortion curve subdivision).
- Blender camera conversion (`matrix_world`, focal length, principal-point shift).
- Surface-fit & systematic datum-shift gate (always flagging drifts > 0.30m / critical >= 0.80m).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATUM_PATH = REPO_ROOT / "datum.json"
FRAME_NAME_RE = re.compile(r"^[0-9]{2}_[0-9]+\.jpg$")


def sha256_file(path: Path) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    p = Path(path)
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


@dataclass
class DatumSpec:
    """In-memory representation of `datum.json` with convenience accessors."""

    raw: Dict[str, Any]
    source_path: Path = field(default_factory=lambda: DEFAULT_DATUM_PATH)

    @property
    def campus(self) -> Dict[str, Any]:
        return self.raw["campus"]

    @property
    def baseline_blend(self) -> Dict[str, Any]:
        return self.raw["baseline_blend"]

    @property
    def photogrammetry(self) -> Dict[str, Any]:
        return self.raw["photogrammetry"]

    @property
    def quality_gates(self) -> Dict[str, Any]:
        return self.raw["quality_gates"]

    @property
    def structural_elevations(self) -> Dict[str, Any]:
        return self.raw["structural_reference_elevations"]

    @property
    def buildings(self) -> Dict[str, Dict[str, Any]]:
        return self.raw["buildings"]

    @property
    def expected_revision(self) -> List[str]:
        rev = self.photogrammetry["revision"]
        return [rev["level_npz_sha256"], rev["views_npz_sha256"]]

    BUILDING_CODE_ALIASES = {
        "GREEN-TILE": "HISTORIC-01",
        "GREENTILE": "HISTORIC-01",
        "CAMPHOR-PLAZA": "HISTORIC-01",
        "HISTORIC": "HISTORIC-01",
        "SENIOR3": "SENIOR-01",
        "SENIOR3-BLDG": "SENIOR-01",
        "SENIOR": "SENIOR-01",
        "NORTH-GATE": "GATE-01",
        "GATE": "GATE-01",
        "SOUTH-FIELD": "FIELD-01",
        "FIELD": "FIELD-01",
        "PLAYGROUND": "FIELD-01",
        "DORM": "DORM-01",
        "DORMITORY": "DORM-01",
        "SCIENCE-LAB": "SCI-01",
        "SCIENCE": "SCI-01",
        "MAIN-NEW": "MAIN-01",
        "MAIN-BUILDING": "MAIN-01",
        "GYM": "GYM-01",
        "LIBRARY": "LIB-01",
        "CLASSROOM": "ROOM-01",
    }

    def get_building(self, code_or_key: str) -> Dict[str, Any]:
        """Resolve a building spec by canonical code (e.g. 'MAIN-ROOF'), alias, or module_key."""
        needle = code_or_key.strip()
        upper = needle.upper().replace("_", "-")
        if needle in self.buildings:
            return self.buildings[needle]
        if upper in self.buildings:
            return self.buildings[upper]
        if upper in self.BUILDING_CODE_ALIASES:
            alias_target = self.BUILDING_CODE_ALIASES[upper]
            if alias_target in self.buildings:
                return self.buildings[alias_target]
        lower = needle.lower().replace("-", "_")
        for spec in self.buildings.values():
            if spec.get("module_key", "").lower() == lower:
                return spec
        raise KeyError(f"Unknown DGZX building/task code: {code_or_key!r}")

    def verify_baseline_blend(self, blend_path: Path) -> Dict[str, Any]:
        """Verify SHA-256 of a local `pilot.blend` snapshot without opening/mutating it."""
        p = Path(blend_path)
        actual = sha256_file(p)
        expected = self.baseline_blend["sha256"]
        return {
            "path": str(p),
            "expected_sha256": expected,
            "actual_sha256": actual,
            "match": actual == expected,
            "baseline_id": self.baseline_blend["id"],
        }


def load_datum(path: Optional[Path] = None) -> DatumSpec:
    """Load and lightly validate `datum.json`."""
    datum_path = Path(path) if path is not None else DEFAULT_DATUM_PATH
    data = json.loads(datum_path.read_text(encoding="utf-8-sig"))
    for req in ("campus", "baseline_blend", "photogrammetry", "quality_gates", "buildings"):
        if req not in data:
            raise ValueError(f"datum.json missing required top-level key: {req}")
    return DatumSpec(raw=data, source_path=datum_path)


def project_points(
    points_3d: np.ndarray,
    cam_mat: np.ndarray,
    width: int = 1600,
    height: int = 900,
    use_distortion: bool = True,
    near_clip: float = 0.2,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Project (N, 3) world coordinates through a `SIMPLE_RADIAL` 4x4 camera matrix.

    Camera convention (matching `views.npz` and `tools/roof_jobs.py`):
      - `R = cam_mat[:3, :3]` (world-to-camera; rows are +X right, +Y down, +Z forward)
      - `C = cam_mat[:3, 3]` (camera center in world coordinates)
      - `f, cx, cy, k = cam_mat[3]`
      - `q = (X - C) @ R.T`
      - `xy = q[:, :2] / q[:, 2:3]`
      - `uv = xy * f * (1 + k * r^2) + [cx, cy]`

    Returns:
      - `uv`: (N, 2) float64 pixel coordinates
      - `depth`: (N,) float64 camera-space Z depth
      - `in_frame`: (N,) bool mask where `depth > near_clip` and pixel lies within image bounds
    """
    pts = np.asarray(points_3d, dtype=np.float64)
    if pts.ndim == 1:
        pts = pts.reshape(1, 3)
    if pts.size == 0:
        return np.zeros((0, 2), dtype=np.float64), np.zeros((0,), dtype=np.float64), np.zeros((0,), dtype=bool)

    m = np.asarray(cam_mat, dtype=np.float64)
    r_mat = m[:3, :3]
    c_vec = m[:3, 3]
    f, cx, cy, k = float(m[3, 0]), float(m[3, 1]), float(m[3, 2]), float(m[3, 3])

    q = (pts - c_vec) @ r_mat.T
    depth = q[:, 2]
    safe_z = np.where(np.abs(depth) > 1e-9, depth, 1e-9)
    xy = q[:, :2] / safe_z[:, None]
    if use_distortion and k != 0.0:
        r2 = (xy ** 2).sum(axis=1, keepdims=True)
        scale = 1.0 + k * r2
    else:
        scale = 1.0
    uv = xy * (f * scale) + np.array([cx, cy], dtype=np.float64)
    in_frame = (
        (depth > near_clip)
        & np.isfinite(uv[:, 0])
        & np.isfinite(uv[:, 1])
        & (uv[:, 0] >= 0.0)
        & (uv[:, 0] < float(width))
        & (uv[:, 1] >= 0.0)
        & (uv[:, 1] < float(height))
    )
    return uv, depth, in_frame


def project_edges(
    vertices_3d: np.ndarray,
    edges: Sequence[Tuple[int, int]],
    cam_mat: np.ndarray,
    width: int = 1600,
    height: int = 900,
    subdivisions: int = 4,
    near_clip: float = 0.25,
    use_distortion: bool = True,
) -> List[np.ndarray]:
    """Project 3D wireframe edges into 2D polylines with near-plane clipping and radial curve subdivision.

    Returns a list of (M, 2) float64 pixel polylines that have at least one segment overlapping the image.
    """
    verts = np.asarray(vertices_3d, dtype=np.float64)
    if verts.size == 0 or not edges:
        return []

    m = np.asarray(cam_mat, dtype=np.float64)
    r_mat = m[:3, :3]
    c_vec = m[:3, 3]
    f, cx, cy, k = float(m[3, 0]), float(m[3, 1]), float(m[3, 2]), float(m[3, 3])

    q_all = (verts - c_vec) @ r_mat.T
    steps = max(1, int(subdivisions))
    ts = np.linspace(0.0, 1.0, steps + 1, dtype=np.float64)[:, None]
    polylines: List[np.ndarray] = []

    for i0, i1 in edges:
        q0 = q_all[i0]
        q1 = q_all[i1]
        z0, z1 = float(q0[2]), float(q1[2])
        if z0 <= near_clip and z1 <= near_clip:
            continue
        if z0 <= near_clip:
            alpha = (near_clip - z0) / (z1 - z0)
            q0 = q0 + alpha * (q1 - q0)
        elif z1 <= near_clip:
            alpha = (near_clip - z1) / (z0 - z1)
            q1 = q1 + alpha * (q0 - q1)

        seg_q = q0[None, :] * (1.0 - ts) + q1[None, :] * ts
        xy = seg_q[:, :2] / seg_q[:, 2:3]
        if use_distortion and k != 0.0:
            r2 = (xy ** 2).sum(axis=1, keepdims=True)
            uv = xy * f * (1.0 + k * r2) + np.array([cx, cy], dtype=np.float64)
        else:
            uv = xy * f + np.array([cx, cy], dtype=np.float64)

        if not np.all(np.isfinite(uv)):
            continue
        # Keep polyline if its 2D bounding box intersects the image canvas (with small margin).
        if (
            uv[:, 0].max() < -4.0
            or uv[:, 0].min() > width + 4.0
            or uv[:, 1].max() < -4.0
            or uv[:, 1].min() > height + 4.0
        ):
            continue
        polylines.append(uv)
    return polylines


def blender_camera_from_matrix(
    cam_mat: np.ndarray,
    width: int = 1600,
    height: int = 900,
    sensor_width: float = 36.0,
) -> Dict[str, Any]:
    """Convert a `views.npz` 4x4 SIMPLE_RADIAL matrix into exact Blender camera parameters.

    OpenCV/COLMAP camera frame: +X right, +Y down, +Z forward.
    Blender camera frame:       +X right, +Y up,   -Z forward.
    Therefore `R_cam_to_world_blender = R_w2c.T @ diag(1, -1, -1)` and `location = C_world`.
    """
    m = np.asarray(cam_mat, dtype=np.float64)
    r_w2c = m[:3, :3]
    c_world = m[:3, 3]
    f, cx, cy, k = float(m[3, 0]), float(m[3, 1]), float(m[3, 2]), float(m[3, 3])

    flip = np.diag([1.0, -1.0, -1.0])
    r_c2w_bl = r_w2c.T @ flip

    # Build 4x4 Blender matrix_world (row-major nested lists for JSON/bpy compatibility)
    mat4 = np.eye(4, dtype=np.float64)
    mat4[:3, :3] = r_c2w_bl
    mat4[:3, 3] = c_world

    # With sensor_fit='HORIZONTAL', Blender maps focal length over max(W, H) = W
    lens_mm = f * (sensor_width / float(width))
    # Blender shift_x/shift_y shift the view frustum in fraction of sensor_width (horizontal)
    shift_x = -(cx - width / 2.0) / float(width)
    shift_y = (cy - height / 2.0) / float(width)

    return {
        "location": [float(c_world[0]), float(c_world[1]), float(c_world[2])],
        "rotation_matrix": [[float(v) for v in row] for row in r_c2w_bl],
        "matrix_world": [[float(v) for v in row] for row in mat4],
        "lens_mm": float(lens_mm),
        "sensor_width_mm": float(sensor_width),
        "sensor_fit": "HORIZONTAL",
        "shift_x": float(shift_x),
        "shift_y": float(shift_y),
        "width": int(width),
        "height": int(height),
        "intrinsics": {"f": f, "cx": cx, "cy": cy, "k": k},
    }


def split_holdout_tiles(points_3d: np.ndarray, tile_size: float = 3.0) -> np.ndarray:
    """Deterministic spatial tile holdout mask matching `tools/roof_jobs.py`.

    Returns boolean array `is_holdout` where True indicates holdout points (~25% of tiles).
    """
    pts = np.asarray(points_3d, dtype=np.float64)
    if pts.size == 0:
        return np.zeros((0,), dtype=bool)
    x = pts[:, 0]
    y = pts[:, 1]
    return ((np.floor(x / tile_size) + 2.0 * np.floor(y / tile_size)) % 4) == 0


def evaluate_surface_fit(
    points_3d: np.ndarray,
    reference_z: float,
    z_band: Optional[Tuple[float, float]] = None,
    datum: Optional[DatumSpec] = None,
    xy_bounds: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """Fit horizontal reference elevation on train tiles and score holdout & systematic datum drift.

    Explicitly enforces `datum_shift_warning_m` (default 0.30m) and `datum_shift_critical_m`
    (default 0.80m) so a systematic ~1.1m shift is ALWAYS flagged.
    """
    gates = (
        datum.quality_gates
        if datum is not None
        else {
            "datum_shift_warning_m": 0.30,
            "datum_shift_critical_m": 0.80,
            "holdout_median_target_m": 0.15,
            "holdout_p90_max_m": 0.35,
            "holdout_tile_size_m": 3.0,
            "train_min_points": 30,
            "holdout_min_points": 15,
        }
    )

    pts = np.asarray(points_3d, dtype=np.float64)
    if pts.size == 0:
        return {
            "status": "need_evidence",
            "train_count": 0,
            "holdout_count": 0,
            "reference_z": float(reference_z),
            "z_fit": None,
            "delta_z": None,
            "holdout_median_before_m": None,
            "holdout_median_after_m": None,
            "holdout_p90_m": None,
            "datum_shift_flag": "INSUFFICIENT_POINTS",
            "datum_shift_warning": False,
        }

    mask = np.ones(len(pts), dtype=bool)
    if xy_bounds is not None:
        xmin, xmax, ymin, ymax = [float(v) for v in xy_bounds[:4]]
        mask &= (pts[:, 0] > xmin) & (pts[:, 0] < xmax) & (pts[:, 1] > ymin) & (pts[:, 1] < ymax)
    if z_band is not None:
        zmin, zmax = float(z_band[0]), float(z_band[1])
        mask &= (pts[:, 2] > zmin) & (pts[:, 2] < zmax)

    sub = pts[mask]
    is_hold = split_holdout_tiles(sub, tile_size=float(gates.get("holdout_tile_size_m", 3.0)))
    train_z = sub[~is_hold, 2]
    hold_z = sub[is_hold, 2]

    min_train = int(gates.get("train_min_points", 30))
    min_hold = int(gates.get("holdout_min_points", 15))
    z_fit = round(float(np.median(train_z)), 4) if len(train_z) >= min_train else None

    result: Dict[str, Any] = {
        "status": "need_evidence",
        "train_count": int(len(train_z)),
        "holdout_count": int(len(hold_z)),
        "reference_z": round(float(reference_z), 4),
        "z_fit": z_fit,
        "delta_z": None,
        "holdout_median_before_m": None,
        "holdout_median_after_m": None,
        "holdout_p90_m": None,
        "datum_shift_flag": "INSUFFICIENT_POINTS",
        "datum_shift_warning": False,
    }
    if z_fit is None or len(hold_z) < min_hold:
        return result

    delta_z = round(float(z_fit - reference_z), 4)
    before = round(float(np.median(np.abs(hold_z - reference_z))), 4)
    after = round(float(np.median(np.abs(hold_z - z_fit))), 4)
    p90 = round(float(np.percentile(np.abs(hold_z - z_fit), 90)), 4)

    warn_thresh = float(gates.get("datum_shift_warning_m", 0.30))
    crit_thresh = float(gates.get("datum_shift_critical_m", 0.80))
    p90_max = float(gates.get("holdout_p90_max_m", 0.35))

    abs_dz = abs(delta_z)
    if abs_dz >= crit_thresh:
        shift_flag = "CRITICAL_DATUM_SHIFT"
    elif abs_dz > warn_thresh:
        shift_flag = "DATUM_SHIFT_WARNING"
    else:
        shift_flag = "OK"

    if after >= before:
        status = "reject"
    elif abs_dz > warn_thresh or p90 > p90_max:
        status = "check_datum_and_surface"
    else:
        status = "pass"

    result.update(
        status=status,
        delta_z=delta_z,
        holdout_median_before_m=before,
        holdout_median_after_m=after,
        holdout_p90_m=p90,
        datum_shift_flag=shift_flag,
        datum_shift_warning=(shift_flag != "OK"),
        thresholds={
            "datum_shift_warning_m": warn_thresh,
            "datum_shift_critical_m": crit_thresh,
            "holdout_p90_max_m": p90_max,
        },
    )
    return result


def check_bbox_collision(
    target_code: str,
    candidate_bbox: Sequence[float],
    datum: DatumSpec,
    margin_m: Optional[float] = None,
) -> Dict[str, Any]:
    """Check 3D AABB collisions between a candidate module and other campus buildings in `datum.json`.

    Ignores campus-wide meta tasks (`REF-01`, `SCALE-01`, `QA-01`) and parent/child co-located
    tasks sharing the same Blender collection (e.g., `MAIN-ROOF` vs `MAIN-01` vs `ROOM-01`).
    """
    margin = float(
        margin_m if margin_m is not None else datum.quality_gates.get("bbox_collision_margin_m", 0.25)
    )
    cx0, cx1, cy0, cy1, cz0, cz1 = [float(v) for v in candidate_bbox[:6]]
    target_spec = datum.get_building(target_code)
    target_canon = target_spec["code"]
    target_col = target_spec.get("collection_name", "")

    skip_meta = {"REF-01", "SCALE-01", "QA-01"}
    colocated_groups = [{"MAIN-ROOF", "MAIN-01", "ROOM-01"}]

    collisions: List[Dict[str, Any]] = []
    for other_code, other in datum.buildings.items():
        if other_code == target_canon or other_code in skip_meta:
            continue
        if any(target_canon in grp and other_code in grp for grp in colocated_groups):
            continue
        if target_col and other.get("collection_name") == target_col and other_code.startswith(target_canon.split("-")[0]):
            continue
        ox0, ox1, oy0, oy1, oz0, oz1 = [float(v) for v in other["bbox"][:6]]
        # Shrink overlap check by margin_m to tolerate shared terrace boundaries
        ix = min(cx1, ox1) - max(cx0, ox0) - margin
        iy = min(cy1, oy1) - max(cy0, oy0) - margin
        iz = min(cz1, oz1) - max(cz0, oz0) - margin
        if ix > 0.0 and iy > 0.0 and iz > 0.0:
            collisions.append(
                {
                    "with_building": other_code,
                    "name_zh": other.get("name_zh", other_code),
                    "overlap_xyz_m": [round(ix, 3), round(iy, 3), round(iz, 3)],
                }
            )

    campus_xy = datum.campus["coordinate_system"]["campus_bounds_xy"]
    campus_z = datum.campus["coordinate_system"]["campus_bounds_z"]
    out_of_campus_bounds = (
        cx0 < campus_xy["x_min"]
        or cx1 > campus_xy["x_max"]
        or cy0 < campus_xy["y_min"]
        or cy1 > campus_xy["y_max"]
        or cz0 < campus_z["z_min"]
        or cz1 > campus_z["z_max"]
    )
    return {
        "passed": (len(collisions) == 0) and (not out_of_campus_bounds),
        "out_of_campus_bounds": out_of_campus_bounds,
        "collisions": collisions,
        "candidate_bbox": [round(v, 3) for v in [cx0, cx1, cy0, cy1, cz0, cz1]],
    }


class PhotogrammetryDataset:
    """Read-only loader and geometric query engine for `work/level.npz`, `work/views.npz`, and `work/frames/`."""

    def __init__(self, work_dir: Path, datum: Optional[DatumSpec] = None):
        self.root = Path(work_dir)
        self.datum = datum if datum is not None else load_datum()
        self.level_path = self.root / "level.npz"
        self.views_path = self.root / "views.npz"
        self.frames_dir = self.root / "frames"

        if not self.level_path.is_file() or not self.views_path.is_file():
            raise FileNotFoundError(
                f"Photogrammetry files not found under {self.root} (expected level.npz and views.npz)"
            )

        self.revision = [sha256_file(self.level_path), sha256_file(self.views_path)]
        with np.load(self.level_path, allow_pickle=False) as cloud:
            self.points: np.ndarray = np.asarray(cloud["points"], dtype=np.float64)
            self.colors: Optional[np.ndarray] = (
                np.asarray(cloud["colors"], dtype=np.uint8) if "colors" in cloud.files else None
            )
        with np.load(self.views_path, allow_pickle=False) as poses:
            self.poses: Dict[str, np.ndarray] = {k: np.asarray(poses[k], dtype=np.float64) for k in poses.files}

        self.width = int(self.datum.photogrammetry.get("image_width", 1600))
        self.height = int(self.datum.photogrammetry.get("image_height", 900))

    @property
    def revision_matches_datum(self) -> bool:
        return self.revision == self.datum.expected_revision

    def frame_path(self, frame_name: str) -> Path:
        return self.frames_dir / frame_name

    def slice_point_cloud(
        self,
        bbox: Sequence[float],
        z_band: Optional[Tuple[float, float]] = None,
    ) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """Slice local points (and optional RGB colors) inside `[xmin, xmax, ymin, ymax(, zmin, zmax)]`."""
        xmin, xmax, ymin, ymax = [float(v) for v in bbox[:4]]
        if z_band is not None:
            zmin, zmax = float(z_band[0]), float(z_band[1])
        elif len(bbox) >= 6:
            zmin, zmax = float(bbox[4]), float(bbox[5])
        else:
            zmin, zmax = -1e9, 1e9

        x, y, z = self.points[:, 0], self.points[:, 1], self.points[:, 2]
        mask = (x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax) & (z >= zmin) & (z <= zmax)
        pts = self.points[mask]
        cols = self.colors[mask] if self.colors is not None else None
        return pts, cols

    def select_top_k_cameras(
        self,
        bbox: Sequence[float],
        k: int = 4,
        view_mode: str = "auto",
        margin_px: int = 12,
        require_frame_file: bool = True,
        diversify_video: bool = True,
        extra_poses: Optional[Dict[str, Tuple[np.ndarray, Path]]] = None,
    ) -> List[Dict[str, Any]]:
        """Select top-K calibrated cameras viewing a target 3D bounding box.

        Args:
          bbox: `[xmin, xmax, ymin, ymax]` (uses `z=32.14`) or `[xmin, xmax, ymin, ymax, zmin, zmax]`.
          k: Maximum number of cameras to return.
          view_mode: `"nadir"` (downward roof inspection), `"oblique"` (facade/3D massing),
                     or `"auto"` (balanced visibility + angular diversity).
          extra_poses: Optional dict `{name: (cam_mat_4x4, image_path)}` for Level 2 registered photos.
        """
        xmin, xmax, ymin, ymax = [float(v) for v in bbox[:4]]
        if len(bbox) >= 6:
            zmin, zmax = float(bbox[4]), float(bbox[5])
        else:
            zmin = zmax = float(self.datum.structural_elevations.get("main_roof_pilot_slab_z", 32.14))

        # 8 corners of the 3D bbox + center + top face corners
        corners = np.array(
            [[x, y, z] for x in (xmin, xmax) for y in (ymin, ymax) for z in (zmin, zmax)],
            dtype=np.float64,
        )
        top_corners = np.array(
            [[x, y, zmax] for x in (xmin, xmax) for y in (ymin, ymax)],
            dtype=np.float64,
        )
        center = np.array([(xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0], dtype=np.float64)

        candidates: List[Tuple[str, np.ndarray, Path, str]] = []
        for name, m in self.poses.items():
            if not FRAME_NAME_RE.match(name):
                continue
            fpath = self.frame_path(name)
            if require_frame_file and not fpath.is_file():
                continue
            candidates.append((name, m, fpath, "aerial_sfm"))

        if extra_poses:
            for name, (m, fpath) in extra_poses.items():
                if require_frame_file and not Path(fpath).is_file():
                    continue
                candidates.append((name, np.asarray(m, dtype=np.float64), Path(fpath), "level2_registered"))

        ranked: List[Tuple[float, Dict[str, Any]]] = []
        for name, m, fpath, source_kind in candidates:
            # Downward viewing cosine: m[2, 2] is -1 when looking straight down in +Z world
            down_cos = float(-m[2, 2])
            if view_mode == "nadir" and down_cos < 0.32:
                continue
            if view_mode == "oblique" and down_cos > 0.95:
                continue

            eval_pts = top_corners if view_mode == "nadir" else corners
            uv, depth, _ = project_points(eval_pts, m, width=self.width, height=self.height, use_distortion=True)
            if depth.min() <= 1.0:
                continue

            inside = (
                (uv[:, 0] >= margin_px)
                & (uv[:, 0] <= self.width - margin_px)
                & (uv[:, 1] >= margin_px)
                & (uv[:, 1] <= self.height - margin_px)
            )
            vis_ratio = float(inside.mean())
            if view_mode == "nadir" and vis_ratio < 0.75:
                continue
            if view_mode != "nadir" and vis_ratio < 0.5:
                continue

            # Center projection sanity & screen coverage
            uv_c, d_c, _ = project_points(center, m, width=self.width, height=self.height, use_distortion=True)
            if float(d_c[0]) <= 1.0:
                continue
            cx_err = float(np.hypot((uv_c[0, 0] - self.width / 2.0) / self.width, (uv_c[0, 1] - self.height / 2.0) / self.height))

            span_x = float(np.clip(uv[:, 0], 0, self.width).max() - np.clip(uv[:, 0], 0, self.width).min())
            span_y = float(np.clip(uv[:, 1], 0, self.height).max() - np.clip(uv[:, 1], 0, self.height).min())
            area_frac = (span_x * span_y) / float(self.width * self.height)
            if area_frac < 0.004:
                continue

            f = float(m[3, 0])
            mean_depth = float(depth.mean())
            px_per_meter = f / max(mean_depth, 1.0)

            if view_mode == "nadir":
                score = px_per_meter * max(down_cos, 0.1) * (1.0 - 0.25 * cx_err)
            elif view_mode == "oblique":
                oblique_pref = 1.0 - abs(down_cos - 0.50)
                score = px_per_meter * vis_ratio * max(oblique_pref, 0.2) * (1.0 - 0.2 * cx_err)
            else:
                score = px_per_meter * vis_ratio * max(abs(down_cos), 0.25) * (1.0 - 0.2 * cx_err)

            cam_center = m[:3, 3]
            ray = cam_center - center
            az_deg = float(math.degrees(math.atan2(ray[1], ray[0]))) % 360.0
            elev_deg = float(math.degrees(math.atan2(ray[2], math.hypot(ray[0], ray[1]))))

            ranked.append(
                (
                    -float(score),
                    {
                        "frame": name,
                        "path": str(fpath),
                        "source": source_kind,
                        "score": round(float(score), 4),
                        "px_per_meter": round(float(px_per_meter), 3),
                        "mean_depth_m": round(mean_depth, 2),
                        "downward_cos": round(down_cos, 4),
                        "visibility_ratio": round(vis_ratio, 3),
                        "screen_coverage": round(area_frac, 4),
                        "azimuth_deg": round(az_deg, 1),
                        "elevation_deg": round(elev_deg, 1),
                        "camera_center": [round(float(v), 3) for v in cam_center],
                    },
                )
            )

        ranked.sort(key=lambda item: item[0])

        selected: List[Dict[str, Any]] = []
        seen_groups = set()
        for _, entry in ranked:
            name = entry["frame"]
            if diversify_video and "_" in name and name.endswith(".jpg"):
                src = name.split("_")[0]
                if src in seen_groups:
                    continue
                seen_groups.add(src)
            selected.append(entry)
            if len(selected) >= k:
                break

        # If strict video-sequence diversification yielded fewer than k, relax to 6-frame buckets
        if len(selected) < k:
            chosen_names = {e["frame"] for e in selected}
            seen_buckets = set()
            for _, entry in ranked:
                name = entry["frame"]
                if name in chosen_names:
                    continue
                if "_" in name and name.endswith(".jpg"):
                    src = name.split("_")[0]
                    try:
                        bucket = (src, int(name.split("_")[1].split(".")[0]) // 6)
                    except ValueError:
                        bucket = (src, name)
                    if bucket in seen_buckets:
                        continue
                    seen_buckets.add(bucket)
                selected.append(entry)
                chosen_names.add(name)
                if len(selected) >= k:
                    break

        return selected
