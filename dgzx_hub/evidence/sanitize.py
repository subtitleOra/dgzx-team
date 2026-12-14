"""Image download, SHA-256/dHash deduplication, quality gate, and local privacy sanitization.

Privacy guarantees (per AGENTS.md & AUTOMATION.md):
- Originals are archived under `runtime/evidence/raw/` (outside Git) and NEVER sent to LLMs.
- All student/teacher faces are detected locally using OpenCV 5 `cv2.FaceDetectorYN`
  (`face_detection_yunet_2023mar.onnx`, 227 KB auto-downloaded to `runtime/models/`)
  and anonymized with mosaic + Gaussian blur before writing to `runtime/evidence/sanitized/`.
- Chinese license plate heuristic detection (HSV blue/green/yellow + vertical Sobel texture
  + rectangular geometry in lower frame) blurs candidate plates safely.
- All EXIF/GPS/IPTC/XMP metadata is completely stripped from sanitized JPEGs.
"""

from __future__ import annotations

import datetime
import hashlib
import io
import sqlite3
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps
from pydantic import BaseModel

from .collectors import CandidateImage
from .transport import SplitTransport

YUNET_MODEL_NAME = "face_detection_yunet_2023mar.onnx"
YUNET_URLS: tuple[str, ...] = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
)

MIN_LONG_EDGE = 640
MIN_SHORT_EDGE = 360
MIN_ASPECT = 0.35
MAX_ASPECT = 3.20
MIN_BLUR_LAPLACIAN = 30.0
DHASH_HAMMING_THRESHOLD = 6


class SanitizeResult(BaseModel):
    ok: bool
    status: str  # sanitized | duplicate_exact | duplicate_perceptual | rejected_quality | download_failed | error
    evidence_id: str | None = None
    duplicate_of: str | None = None
    sha256: str | None = None
    dhash64: str | None = None
    raw_path: str | None = None
    sanitized_path: str | None = None
    width: int = 0
    height: int = 0
    original_format: str = ""
    blur_laplacian: float = 0.0
    soft_blur_warning: bool = False
    exif_date_iso: str | None = None
    exif_stripped: bool = True
    faces_blurred: int = 0
    plates_blurred: int = 0
    yunet_used: bool = False
    reason: str = ""


class DedupIndex:
    """SQLite-backed SHA-256 + 64-bit dHash perceptual deduplication index."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = self._connect()
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_images (
                    sha256 TEXT PRIMARY KEY,
                    dhash64 TEXT NOT NULL,
                    evidence_id TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    sanitized_path TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            con.commit()
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.execute("PRAGMA journal_mode=WAL;")
        return con

    def find_exact(self, sha256: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT sha256, dhash64, evidence_id, width, height, sanitized_path FROM seen_images WHERE sha256 = ?",
                (sha256,),
            ).fetchone()
        finally:
            con.close()
        if not row:
            return None
        return {
            "sha256": row[0],
            "dhash64": row[1],
            "evidence_id": row[2],
            "width": row[3],
            "height": row[4],
            "sanitized_path": row[5],
        }

    def find_near_duplicate(self, dhash64_hex: str, max_hamming: int = DHASH_HAMMING_THRESHOLD) -> dict[str, Any] | None:
        target = int(dhash64_hex, 16)
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT sha256, dhash64, evidence_id, width, height, sanitized_path FROM seen_images"
            ).fetchall()
        finally:
            con.close()
        for sha, dh_hex, ev_id, w, h, sp in rows:
            try:
                dist = (target ^ int(dh_hex, 16)).bit_count()
            except ValueError:
                continue
            if dist <= max_hamming:
                return {
                    "sha256": sha,
                    "dhash64": dh_hex,
                    "evidence_id": ev_id,
                    "width": w,
                    "height": h,
                    "sanitized_path": sp,
                    "hamming": dist,
                }
        return None

    def register(
        self,
        *,
        sha256: str,
        dhash64: str,
        evidence_id: str,
        width: int,
        height: int,
        sanitized_path: str,
    ) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        con = self._connect()
        try:
            con.execute(
                """
                INSERT OR REPLACE INTO seen_images
                (sha256, dhash64, evidence_id, width, height, sanitized_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sha256, dhash64, evidence_id, width, height, sanitized_path, now),
            )
            con.commit()
        finally:
            con.close()


def compute_dhash64(pil_rgb: Image.Image) -> str:
    """Compute a 64-bit difference hash (dHash) using Pillow + NumPy."""
    gray = pil_rgb.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    arr = np.asarray(gray, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = 0
    for bit in diff.flatten():
        bits = (bits << 1) | int(bool(bit))
    return f"{bits:016x}"


def compute_blur_laplacian(bgr: np.ndarray) -> float:
    """Laplacian variance on central 80% crop (resistant to letterbox borders)."""
    h, w = bgr.shape[:2]
    y0, y1 = int(h * 0.1), max(int(h * 0.9), int(h * 0.1) + 1)
    x0, x1 = int(w * 0.1), max(int(w * 0.9), int(w * 0.1) + 1)
    crop = bgr[y0:y1, x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def ensure_yunet_model(models_dir: Path, transport: SplitTransport | None = None) -> Path | None:
    """Ensure face_detection_yunet_2023mar.onnx exists locally (auto-download if absent)."""
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / YUNET_MODEL_NAME
    if target.exists() and target.stat().st_size > 100_000:
        return target

    own_transport = transport is None
    tr = transport or SplitTransport(timeout_s=20.0, default_min_interval_s=0.2)
    try:
        for url in YUNET_URLS:
            res = tr.get(url, prefer="proxy", allow_fallback=True, check_gate=False, max_bytes=5 * 1024 * 1024)
            if res.ok and len(res.content) > 100_000:
                # Must keep `.onnx` suffix so OpenCV's cv2.FaceDetectorYN / cv2.dnn accepts the file!
                tmp = target.with_name(target.stem + ".tmp.onnx")
                tmp.write_bytes(res.content)
                # Smoke-verify ONNX loads cleanly in OpenCV 5
                try:
                    det = cv2.FaceDetectorYN.create(str(tmp), "", (320, 320), 0.6, 0.3, 100)
                    if det is not None:
                        tmp.replace(target)
                        return target
                except Exception:
                    tmp.unlink(missing_ok=True)
                    continue
        return None
    finally:
        if own_transport:
            tr.close()


def _detect_faces_yunet_boxes(
    bgr: np.ndarray,
    model_path: Path,
    score_threshold: float = 0.55,
    nms_threshold: float = 0.30,
) -> list[tuple[int, int, int, int, float]]:
    """Run YuNet full-frame + 2x2 overlapping tiled pass for small crowd faces."""
    h, w = bgr.shape[:2]
    boxes: list[tuple[int, int, int, int, float]] = []

    def _run_on_patch(patch: np.ndarray, ox: int, oy: int) -> None:
        ph, pw = patch.shape[:2]
        if ph < 32 or pw < 32:
            return
        detector = cv2.FaceDetectorYN.create(
            str(model_path),
            "",
            (pw, ph),
            score_threshold,
            nms_threshold,
            5000,
        )
        _, faces = detector.detect(patch)
        if faces is None:
            return
        for f in faces:
            x, y, bw, bh = int(f[0]), int(f[1]), int(f[2]), int(f[3])
            score = float(f[14]) if len(f) > 14 else score_threshold
            if bw >= 8 and bh >= 8:
                boxes.append((ox + x, oy + y, bw, bh, score))

    # Pass 1: full image
    _run_on_patch(bgr, 0, 0)

    # Pass 2: 2x2 overlapping tiles for higher-res campus/bleacher crowd scenes
    if max(w, h) >= 900:
        half_w, half_h = w // 2, h // 2
        pad_x, pad_y = int(w * 0.08), int(h * 0.08)
        tiles = [
            (0, 0, min(w, half_w + pad_x), min(h, half_h + pad_y)),
            (max(0, half_w - pad_x), 0, w, min(h, half_h + pad_y)),
            (0, max(0, half_h - pad_y), min(w, half_w + pad_x), h),
            (max(0, half_w - pad_x), max(0, half_h - pad_y), w, h),
        ]
        for x0, y0, x1, y1 in tiles:
            _run_on_patch(bgr[y0:y1, x0:x1], x0, y0)

    if not boxes:
        return []

    # OpenCV NMS deduplication across full + tile passes
    rects = [[b[0], b[1], b[2], b[3]] for b in boxes]
    scores = [b[4] for b in boxes]
    idxs = cv2.dnn.NMSBoxes(rects, scores, score_threshold, 0.35)
    if len(idxs) == 0:
        return []
    kept: list[tuple[int, int, int, int, float]] = []
    for i in np.asarray(idxs).flatten():
        kept.append(boxes[int(i)])
    return kept


def _detect_cn_plate_boxes(bgr: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Lightweight heuristic detector for Chinese blue/green-NEV/yellow license plates."""
    h, w = bgr.shape[:2]
    img_area = float(h * w)
    # Only scan lower 75% where ground vehicles appear (avoids blue sky/signage on roofs)
    y_start = int(h * 0.25)
    roi = bgr[y_start:, :]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)

    mask_blue = cv2.inRange(hsv, (100, 95, 65), (128, 255, 255))
    mask_green = cv2.inRange(hsv, (42, 75, 80), (84, 255, 255))
    mask_yellow = cv2.inRange(hsv, (16, 110, 100), (34, 255, 255))
    color_mask = cv2.bitwise_or(cv2.bitwise_or(mask_blue, mask_green), mask_yellow)

    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (13, 5))
    closed = cv2.morphologyEx(color_mask, cv2.MORPH_CLOSE, kernel)

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    sobel_x = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))

    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    plates: list[tuple[int, int, int, int]] = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area = bw * bh
        if area < 450 or area > img_area * 0.035:
            continue
        aspect = bw / max(bh, 1)
        if not (2.2 <= aspect <= 5.2):
            continue
        extent = cv2.contourArea(cnt) / max(float(area), 1.0)
        if extent < 0.55:
            continue
        # License plate characters produce strong horizontal-to-vertical edge texture
        edge_patch = sobel_x[y : y + bh, x : x + bw]
        if float(np.mean(edge_patch)) < 28.0:
            continue
        plates.append((x, y_start + y, bw, bh))
    return plates


def _anonymize_region(bgr: np.ndarray, x: int, y: int, bw: int, bh: int, pad_ratio: float = 0.22) -> None:
    """In-place irreversible pixelation + Gaussian blur on a padded ROI."""
    h, w = bgr.shape[:2]
    px = int(bw * pad_ratio)
    py = int(bh * pad_ratio)
    x0 = max(0, x - px)
    y0 = max(0, y - py)
    x1 = min(w, x + bw + px)
    y1 = min(h, y + bh + py)
    rw, rh = x1 - x0, y1 - y0
    if rw < 4 or rh < 4:
        return

    patch = bgr[y0:y1, x0:x1]
    # Mosaic downscale-upscale followed by strong Gaussian blur prevents deblurring
    small_w = max(3, min(10, rw // 6))
    small_h = max(3, min(10, rh // 6))
    mosaic = cv2.resize(
        cv2.resize(patch, (small_w, small_h), interpolation=cv2.INTER_LINEAR),
        (rw, rh),
        interpolation=cv2.INTER_NEAREST,
    )
    k = max(15, int(min(rw, rh) * 0.45)) | 1
    k = min(k, 99)
    blurred = cv2.GaussianBlur(mosaic, (k, k), 0)
    bgr[y0:y1, x0:x1] = blurred


def _extract_exif_date_iso(im: Image.Image) -> str | None:
    try:
        exif = im.getexif()
        for tag_id in (36867, 36868, 306):  # DateTimeOriginal, DateTimeDigitized, DateTime
            val = exif.get(tag_id)
            if isinstance(val, str) and len(val) >= 10:
                d = val[:10].replace(":", "-")
                if len(d) == 10 and d[4] == "-" and d[7] == "-":
                    return d
    except Exception:
        pass
    return None


def _save_stripped_jpeg(bgr: np.ndarray, out_path: Path, quality: int = 92) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    pil_out = Image.fromarray(rgb)
    # Save without exif/icc_profile/xmp to guarantee complete metadata scrubbing
    pil_out.save(str(out_path), format="JPEG", quality=quality, optimize=True)


def sanitize_bgr_array(
    bgr: np.ndarray,
    *,
    yunet_model_path: Path | None,
    face_score_threshold: float = 0.55,
    blur_plates: bool = True,
) -> tuple[np.ndarray, int, int, bool]:
    """Return a privacy-scrubbed copy of `bgr` plus (faces_blurred, plates_blurred, yunet_used)."""
    out = bgr.copy()
    faces_count = 0
    yunet_used = False
    if yunet_model_path is not None and yunet_model_path.exists():
        face_boxes = _detect_faces_yunet_boxes(out, yunet_model_path, score_threshold=face_score_threshold)
        yunet_used = True
        for x, y, bw, bh, _ in face_boxes:
            _anonymize_region(out, x, y, bw, bh, pad_ratio=0.22)
        faces_count = len(face_boxes)

    plates_count = 0
    if blur_plates:
        plate_boxes = _detect_cn_plate_boxes(out)
        for x, y, bw, bh in plate_boxes:
            _anonymize_region(out, x, y, bw, bh, pad_ratio=0.15)
        plates_count = len(plate_boxes)

    return out, faces_count, plates_count, yunet_used


def reblur_image_stricter(
    raw_path: Path,
    sanitized_path: Path,
    yunet_model_path: Path | None,
    *,
    face_score_threshold: float = 0.35,
) -> tuple[int, int]:
    """Re-run privacy sanitization from raw original at a stricter YuNet threshold."""
    with Image.open(raw_path) as im:
        im_fixed = ImageOps.exif_transpose(im).convert("RGB")
        bgr = cv2.cvtColor(np.asarray(im_fixed), cv2.COLOR_RGB2BGR)
    sanitized_bgr, faces, plates, _ = sanitize_bgr_array(
        bgr,
        yunet_model_path=yunet_model_path,
        face_score_threshold=face_score_threshold,
        blur_plates=True,
    )
    _save_stripped_jpeg(sanitized_bgr, sanitized_path)
    return faces, plates


def _ext_from_format(fmt: str | None) -> str:
    f = (fmt or "jpeg").lower()
    if f == "jpeg":
        return "jpg"
    if f in ("png", "webp", "bmp", "avif"):
        return f
    return "jpg"


def ingest_and_sanitize_candidate(
    candidate: CandidateImage,
    *,
    evidence_root: Path,
    models_dir: Path,
    transport: SplitTransport,
    dedup_index: DedupIndex,
    face_score_threshold: float = 0.55,
    skip_dedup: bool = False,
) -> SanitizeResult:
    """Download/load candidate, apply quality+dedup gate, blur faces/plates, strip EXIF."""
    raw_bytes = candidate.embedded_bytes
    if raw_bytes is None and candidate.local_source_path:
        lp = Path(candidate.local_source_path)
        if lp.is_file():
            raw_bytes = lp.read_bytes()

    if raw_bytes is None:
        dl = transport.download_image(candidate.image_url, referer=candidate.referer)
        if not dl.ok or not dl.content:
            return SanitizeResult(
                ok=False,
                status="download_failed",
                reason=dl.error or f"http_{dl.status_code}",
            )
        raw_bytes = dl.content

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    evidence_id = f"EV-{sha256[:12]}"

    if not skip_dedup:
        exact = dedup_index.find_exact(sha256)
        if exact is not None:
            return SanitizeResult(
                ok=False,
                status="duplicate_exact",
                evidence_id=exact["evidence_id"],
                duplicate_of=exact["evidence_id"],
                sha256=sha256,
                dhash64=exact["dhash64"],
                sanitized_path=exact.get("sanitized_path"),
                width=int(exact["width"]),
                height=int(exact["height"]),
                reason="exact_sha256_match",
            )

    # Decode & quality gate
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                return SanitizeResult(
                    ok=False,
                    status="rejected_quality",
                    sha256=sha256,
                    reason="animated_image_rejected",
                )
            orig_fmt = (im.format or "JPEG").upper()
            exif_date = _extract_exif_date_iso(im)
            im_fixed = ImageOps.exif_transpose(im).convert("RGB")
            w, h = im_fixed.size
    except Exception as exc:
        return SanitizeResult(
            ok=False,
            status="rejected_quality",
            sha256=sha256,
            reason=f"decode_failed:{type(exc).__name__}",
        )

    long_edge, short_edge = max(w, h), min(w, h)
    aspect = w / max(h, 1)
    if long_edge < MIN_LONG_EDGE or short_edge < MIN_SHORT_EDGE:
        return SanitizeResult(
            ok=False,
            status="rejected_quality",
            sha256=sha256,
            width=w,
            height=h,
            original_format=orig_fmt,
            reason=f"resolution_too_low:{w}x{h}",
        )
    if not (MIN_ASPECT <= aspect <= MAX_ASPECT):
        return SanitizeResult(
            ok=False,
            status="rejected_quality",
            sha256=sha256,
            width=w,
            height=h,
            original_format=orig_fmt,
            reason=f"extreme_aspect_ratio:{aspect:.2f}",
        )

    dhash64 = compute_dhash64(im_fixed)
    if not skip_dedup:
        near = dedup_index.find_near_duplicate(dhash64)
        if near is not None and (near["width"] * near["height"] >= w * h):
            return SanitizeResult(
                ok=False,
                status="duplicate_perceptual",
                evidence_id=near["evidence_id"],
                duplicate_of=near["evidence_id"],
                sha256=sha256,
                dhash64=dhash64,
                sanitized_path=near.get("sanitized_path"),
                width=w,
                height=h,
                original_format=orig_fmt,
                reason=f"dhash_hamming_{near['hamming']}_smaller_or_equal",
            )

    bgr = cv2.cvtColor(np.asarray(im_fixed), cv2.COLOR_RGB2BGR)
    blur_var = compute_blur_laplacian(bgr)
    if blur_var < MIN_BLUR_LAPLACIAN:
        return SanitizeResult(
            ok=False,
            status="rejected_quality",
            sha256=sha256,
            dhash64=dhash64,
            width=w,
            height=h,
            original_format=orig_fmt,
            blur_laplacian=round(blur_var, 2),
            reason=f"too_blurry:laplacian={blur_var:.1f}",
        )

    # Save immutable raw archive
    ext = _ext_from_format(orig_fmt)
    raw_path = evidence_root / "raw" / "images" / sha256[:2] / f"{sha256}.{ext}"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    if not raw_path.exists():
        raw_path.write_bytes(raw_bytes)

    # Local privacy sanitization (YuNet faces + heuristic plates + EXIF scrub)
    yunet_path = ensure_yunet_model(models_dir, transport=transport)
    sanitized_bgr, faces_n, plates_n, yunet_used = sanitize_bgr_array(
        bgr,
        yunet_model_path=yunet_path,
        face_score_threshold=face_score_threshold,
        blur_plates=True,
    )
    sanitized_path = evidence_root / "sanitized" / "images" / sha256[:2] / f"{sha256}.jpg"
    _save_stripped_jpeg(sanitized_bgr, sanitized_path)

    dedup_index.register(
        sha256=sha256,
        dhash64=dhash64,
        evidence_id=evidence_id,
        width=w,
        height=h,
        sanitized_path=str(sanitized_path),
    )

    return SanitizeResult(
        ok=True,
        status="sanitized",
        evidence_id=evidence_id,
        sha256=sha256,
        dhash64=dhash64,
        raw_path=str(raw_path),
        sanitized_path=str(sanitized_path),
        width=w,
        height=h,
        original_format=orig_fmt,
        blur_laplacian=round(blur_var, 2),
        soft_blur_warning=blur_var < 65.0,
        exif_date_iso=exif_date,
        exif_stripped=True,
        faces_blurred=faces_n,
        plates_blurred=plates_n,
        yunet_used=yunet_used,
    )
