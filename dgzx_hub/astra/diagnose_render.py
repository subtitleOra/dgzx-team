"""2x2 Multimodal Diagnostic Quad Renderer & Geometry Gate Evaluator for 6.3 Astra.

Generates a high-resolution 2x2 Diagnostic Quad PNG for both Builder 6.3 Astra self-correction
and Fresh-Context Blind Critic 6.3 Astra verification:
  - Top-Left:     Real calibrated aerial / Level 2 registered photo.
  - Top-Right:    Wireframe + Silhouette Overlay projected onto the real photo via exact
                  `SIMPLE_RADIAL` intrinsics/extrinsics (radial distortion `k` included)
                  plus local SfM point-cloud residual markers.
  - Bottom-Left:  Headless Blender 5.3 shaded render from the exact matched camera
                  (with radial distortion warp matching the real photo, or clean fallback
                  3D preview if `--no-blender` is passed in unit tests).
  - Bottom-Right: Point-cloud residual & Z/surface deviation heatmap annotating holdout
                  median residual, p90, bbox collision check, AND systematic datum shift
                  warnings (e.g., `ΔZ = +1.08m CRITICAL DATUM SHIFT`).

Also emits a structured `diagnostics.json` containing numeric geometry gates.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .codex_driver import find_blender_exe, find_pilot_blend, find_work_dir
from .datum import (
    DatumSpec,
    PhotogrammetryDataset,
    blender_camera_from_matrix,
    check_bbox_collision,
    evaluate_surface_fit,
    load_datum,
    project_edges,
    project_points,
    split_holdout_tiles,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_building_module(building_code: str, explicit_path: Optional[Path] = None) -> Optional[Path]:
    """Locate `buildings/<module_key>/build.py` or `modules/<CODE>/build.py` for a building code."""
    if explicit_path is not None:
        p = Path(explicit_path)
        if p.is_file():
            return p.resolve()
        raise FileNotFoundError(f"Specified module_path does not exist: {p}")

    datum = load_datum()
    candidates: List[Path] = []
    try:
        spec = datum.get_building(building_code)
        mod_key = spec.get("module_key", "")
        canon = spec.get("code", building_code)
        if mod_key:
            candidates.append(REPO_ROOT / "buildings" / mod_key / "build.py")
        candidates.append(REPO_ROOT / "modules" / canon / "build.py")
    except KeyError:
        pass

    norm_lower = building_code.lower().replace("-", "_")
    norm_upper = building_code.upper().replace("_", "-")
    candidates.extend(
        [
            REPO_ROOT / "buildings" / norm_lower / "build.py",
            REPO_ROOT / "modules" / norm_upper / "build.py",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _load_python_module(module_path: Path):
    spec = importlib.util.spec_from_file_location("dgzx_building_module_dynamic", str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to import building module at {module_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _blender_render_script_source() -> str:
    """Self-contained Blender 5.3 headless script that mounts a building module, extracts mesh, and renders."""
    return textwrap.dedent(
        r'''
        import importlib.util
        import json
        import math
        import os
        import sys
        from pathlib import Path

        import bpy
        from mathutils import Matrix, Vector

        job_path = Path(sys.argv[sys.argv.index("--") + 1])
        job = json.loads(job_path.read_text(encoding="utf-8"))

        pilot_blend = job.get("pilot_blend")
        if pilot_blend and Path(pilot_blend).is_file():
            bpy.ops.wm.open_mainfile(filepath=str(pilot_blend), load_ui=False, use_scripts=False)
            scene = bpy.data.scenes.get("01 · 莞中全景") or bpy.data.scenes[0]
            bpy.context.window.scene = scene
        else:
            bpy.ops.wm.read_factory_settings(use_empty=True)
            scene = bpy.context.scene
            scene.unit_settings.system = "METRIC"
            scene.unit_settings.scale_length = 1.0

        building_code = job["building_code"]
        col_name = f"DGZX_ASTRA_CANDIDATE_{building_code}"
        cand_col = bpy.data.collections.new(col_name)
        scene.collection.children.link(cand_col)

        module_path = job.get("module_path")
        module_params = job.get("module_params")
        created_objects = []
        module_error = None
        if module_path and Path(module_path).is_file():
            try:
                spec = importlib.util.spec_from_file_location("dgzx_astra_mod", module_path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                res = mod.build(scene, cand_col, params=module_params)
                if isinstance(res, list):
                    created_objects = [o for o in res if o is not None]
                else:
                    created_objects = list(cand_col.objects)
            except Exception as exc:
                module_error = f"{type(exc).__name__}: {exc}"
                raise

        # Gather meshes to export wireframe/silhouette: candidate module objects if built,
        # otherwise target objects from pilot.blend.
        export_objs = [o for o in cand_col.objects if o.type == "MESH"]
        if not export_objs:
            for name in job.get("target_objects", []):
                o = bpy.data.objects.get(name)
                if o is not None and o.type == "MESH":
                    export_objs.append(o)

        depsgraph = bpy.context.evaluated_depsgraph_get()
        all_verts = []
        all_edges = []
        all_faces = []
        xs, ys, zs = [], [], []
        mesh_valid = True
        total_verts = 0

        for obj in export_objs:
            eval_obj = obj.evaluated_get(depsgraph)
            mesh = eval_obj.to_mesh()
            if mesh is None:
                continue
            try:
                if mesh.validate(verbose=False, clean_customdata=False):
                    mesh_valid = False
                mw = eval_obj.matrix_world
                base = len(all_verts)
                n_v = len(mesh.vertices)
                total_verts += n_v
                for v in mesh.vertices:
                    w = mw @ v.co
                    all_verts.append([round(float(w.x), 5), round(float(w.y), 5), round(float(w.z), 5)])
                    xs.append(float(w.x))
                    ys.append(float(w.y))
                    zs.append(float(w.z))
                # Cap edge/face export density for ultra-dense meshes while preserving full fidelity on CAD modules
                stride = 1 if n_v <= 4000 else max(1, n_v // 4000)
                for idx, e in enumerate(mesh.edges):
                    if stride > 1 and (idx % stride != 0):
                        continue
                    all_edges.append([base + int(e.vertices[0]), base + int(e.vertices[1])])
                if n_v <= 4000:
                    for poly in mesh.polygons:
                        if len(poly.vertices) >= 3:
                            all_faces.append([base + int(vi) for vi in poly.vertices])
            finally:
                eval_obj.to_mesh_clear()

        bbox = [min(xs), max(xs), min(ys), max(ys), min(zs), max(zs)] if xs else None

        # Configure camera & fast architectural render
        render_w = int(job.get("render_width", 800))
        render_h = int(job.get("render_height", 450))
        scene.render.resolution_x = render_w
        scene.render.resolution_y = render_h
        scene.render.resolution_percentage = 100
        scene.render.image_settings.file_format = "PNG"
        scene.render.image_settings.color_mode = "RGB"

        # Clean studio world background if scene lacks one
        if scene.world is None:
            world = bpy.data.worlds.new("DGZX_DiagWorld")
            scene.world = world
            world.color = (0.11, 0.14, 0.19)

        cam_data = bpy.data.cameras.new("DGZX_DIAG_CAM")
        cam_obj = bpy.data.objects.new("DGZX_DIAG_CAM", cam_data)
        scene.collection.objects.link(cam_obj)
        scene.camera = cam_obj

        # Ensure a sun lamp exists for Cycles fallback
        has_sun = any(o.type == "LIGHT" and o.data.type == "SUN" for o in scene.objects)
        if not has_sun:
            light_data = bpy.data.lights.new("DGZX_DiagSun", type="SUN")
            light_data.energy = 3.0
            light_obj = bpy.data.objects.new("DGZX_DiagSun", light_data)
            light_obj.rotation_euler = (math.radians(35.0), math.radians(15.0), math.radians(-30.0))
            scene.collection.objects.link(light_obj)

        engine_used = None
        rendered_files = {}

        preferred_engines = job.get("engines", ["BLENDER_WORKBENCH", "CYCLES"])
        for eng in preferred_engines:
            try:
                scene.render.engine = eng
                if eng == "BLENDER_WORKBENCH":
                    shading = scene.display.shading
                    shading.light = "STUDIO"
                    shading.color_type = "MATERIAL"
                    shading.show_cavity = True
                    shading.show_object_outline = True
                    shading.show_shadows = True
                    scene.display.render_aa = "FXAA"
                elif eng == "CYCLES":
                    scene.cycles.device = "CPU"
                    scene.cycles.samples = 12
                    scene.cycles.use_denoising = False
                elif eng == "BLENDER_EEVEE":
                    if hasattr(scene.eevee, "taa_render_samples"):
                        scene.eevee.taa_render_samples = 16

                for cam_item in job.get("cameras", []):
                    cam_data.lens = float(cam_item["lens_mm"])
                    cam_data.sensor_width = float(cam_item["sensor_width_mm"])
                    cam_data.sensor_fit = cam_item.get("sensor_fit", "HORIZONTAL")
                    cam_data.shift_x = float(cam_item["shift_x"])
                    cam_data.shift_y = float(cam_item["shift_y"])
                    cam_data.clip_start = 0.2
                    cam_data.clip_end = 2500.0
                    cam_obj.matrix_world = Matrix(cam_item["matrix_world"])
                    out_png = Path(cam_item["output_png"])
                    out_png.parent.mkdir(parents=True, exist_ok=True)
                    scene.render.filepath = str(out_png)
                    bpy.ops.render.render(write_still=True)
                    rendered_files[cam_item["frame"]] = str(out_png)
                engine_used = eng
                break
            except Exception as exc:
                print(f"[diagnose_render] engine {eng} failed: {exc}", file=sys.stderr)
                continue

        result = {
            "ok": True,
            "engine_used": engine_used,
            "module_error": module_error,
            "object_count": len(export_objs),
            "object_names": [o.name for o in export_objs],
            "vertex_count": total_verts,
            "mesh_valid": mesh_valid,
            "bbox": bbox,
            "vertices": all_verts,
            "edges": all_edges,
            "faces": all_faces,
            "rendered_files": rendered_files,
        }
        Path(job["extract_json"]).write_text(json.dumps(result), encoding="utf-8")
        '''
    )


def _apply_simple_radial_warp(
    pinhole_bgr: np.ndarray,
    cam_mat: np.ndarray,
    orig_width: int = 1600,
    orig_height: int = 900,
) -> np.ndarray:
    """Warp a pinhole Blender render to match the `SIMPLE_RADIAL` radial distortion `k` of the real photo."""
    h, w = pinhole_bgr.shape[:2]
    f, cx, cy, k = [float(v) for v in cam_mat[3]]
    if abs(k) < 1e-8:
        return pinhole_bgr

    sx = w / float(orig_width)
    sy = h / float(orig_height)
    fx = f * sx
    fy = f * sy
    cx_s = cx * sx
    cy_s = cy * sy

    # For each destination pixel (u_d, v_d) in distorted frame, solve radial inverse for pinhole (u_p, v_p)
    uu, vv = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    xd = (uu - cx_s) / fx
    yd = (vv - cy_s) / fy
    r2_d = xd * xd + yd * yd
    # Two Newton iterations for r_p * (1 + k * r_p^2) = r_d -> scale factor s = r_p / r_d
    # Let s start at 1 / (1 + k * r2_d)
    s = 1.0 / (1.0 + k * r2_d)
    for _ in range(2):
        r2_p = r2_d * s * s
        f_val = s * (1.0 + k * r2_p) - 1.0
        df_val = 1.0 + 3.0 * k * r2_p
        s = s - f_val / np.maximum(df_val, 1e-4)

    map_x = (xd * s * fx + cx_s).astype(np.float32)
    map_y = (yd * s * fy + cy_s).astype(np.float32)
    return cv2.remap(pinhole_bgr, map_x, map_y, interpolation=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)


def _draw_badge(
    img_bgr: np.ndarray,
    title: str,
    subtitle: str = "",
    accent_bgr: Tuple[int, int, int] = (230, 165, 50),
) -> np.ndarray:
    """Render a clean high-contrast architectural HUD title bar at the top of a quadrant."""
    out = img_bgr.copy()
    h, w = out.shape[:2]
    bar_h = 34 if not subtitle else 48
    overlay = out.copy()
    cv2.rectangle(overlay, (0, 0), (w, bar_h), (18, 22, 30), thickness=-1)
    cv2.addWeighted(overlay, 0.80, out, 0.20, 0.0, out)
    cv2.rectangle(out, (0, 0), (5, bar_h), accent_bgr, thickness=-1)
    cv2.putText(out, title, (14, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (240, 245, 250), 1, cv2.LINE_AA)
    if subtitle:
        cv2.putText(out, subtitle, (14, 41), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (175, 195, 215), 1, cv2.LINE_AA)
    return out


def _render_overlay_panel(
    real_bgr_full: np.ndarray,
    cam_mat: np.ndarray,
    vertices: np.ndarray,
    edges: Sequence[Tuple[int, int]],
    faces: Sequence[Sequence[int]],
    local_points: np.ndarray,
    reference_z: float,
    zones: Optional[Dict[str, Any]],
    zone_metrics: Dict[str, Any],
    panel_size: Tuple[int, int] = (800, 450),
) -> np.ndarray:
    """Panel 2 (Top-Right): Exact SIMPLE_RADIAL wireframe + silhouette + SfM point residual overlay."""
    h_full, w_full = real_bgr_full.shape[:2]
    canvas = real_bgr_full.copy()

    # 1. Semi-transparent candidate mesh silhouette fill
    if len(vertices) > 0 and faces:
        uv_all, depth_all, _ = project_points(vertices, cam_mat, width=w_full, height=h_full, use_distortion=True)
        sil_layer = canvas.copy()
        for poly in faces:
            idx = np.asarray(poly, dtype=np.int64)
            if depth_all[idx].min() <= 0.25:
                continue
            pts_2d = uv_all[idx]
            if not np.all(np.isfinite(pts_2d)):
                continue
            pts_int = np.round(pts_2d).astype(np.int32).reshape(-1, 1, 2)
            cv2.fillConvexPoly(sil_layer, pts_int, (30, 145, 255))  # bright amber/orange tint
        cv2.addWeighted(sil_layer, 0.22, canvas, 0.78, 0.0, canvas)

    # 2. Local SfM 3D points colored by |Z - reference_z| (green < 0.15m, yellow < 0.35m, red >= 0.35m)
    if len(local_points) > 0:
        # Subsample cleanly if dense
        pts = local_points
        if len(pts) > 2500:
            step = max(1, len(pts) // 2500)
            pts = pts[::step]
        uv_p, _, valid_p = project_points(pts, cam_mat, width=w_full, height=h_full, use_distortion=True)
        dz_abs = np.abs(pts[:, 2] - float(reference_z))
        for (u, v), err in zip(uv_p[valid_p], dz_abs[valid_p]):
            if err <= 0.15:
                color = (90, 225, 110)   # green
            elif err <= 0.35:
                color = (40, 220, 245)   # yellow
            else:
                color = (60, 75, 250)    # vivid red (datum drift / outlier)
            cv2.circle(canvas, (int(round(u)), int(round(v))), 3, color, -1, cv2.LINE_AA)

    # 3. SfM fitted zone outlines in bright cyan (showing where point-cloud plane sits vs candidate!)
    if zones:
        for zname, zinfo in zones.items():
            zm = zone_metrics.get(zname, {})
            z_fit = zm.get("z_fit")
            if z_fit is None:
                continue
            x0, x1, y0, y1 = [float(v) for v in zinfo["xy_bounds"][:4]]
            z_verts = np.array(
                [[x0, y0, z_fit], [x1, y0, z_fit], [x1, y1, z_fit], [x0, y1, z_fit]], dtype=np.float64
            )
            z_edges = [(0, 1), (1, 2), (2, 3), (3, 0)]
            for poly in project_edges(z_verts, z_edges, cam_mat, width=w_full, height=h_full, subdivisions=8):
                pts_int = np.round(poly).astype(np.int32).reshape(-1, 1, 2)
                cv2.polylines(canvas, [pts_int], False, (255, 235, 45), 3, cv2.LINE_AA)

    # 4. Crisp candidate wireframe edges (bright orange/gold over dark halo for instant readability)
    if len(vertices) > 0 and edges:
        polylines = project_edges(vertices, edges, cam_mat, width=w_full, height=h_full, subdivisions=5)
        for poly in polylines:
            pts_int = np.round(poly).astype(np.int32).reshape(-1, 1, 2)
            cv2.polylines(canvas, [pts_int], False, (12, 16, 22), 4, cv2.LINE_AA)
            cv2.polylines(canvas, [pts_int], False, (30, 195, 255), 2, cv2.LINE_AA)

    resized = cv2.resize(canvas, panel_size, interpolation=cv2.INTER_AREA)

    # Compact legend placed in the top-right or bottom-left corner away from projected wireframe
    lx, ly = 12, panel_size[1] - 62
    if len(vertices) > 0:
        uv_chk, d_chk, _ = project_points(vertices, cam_mat, width=w_full, height=h_full, use_distortion=True)
        valid_c = (d_chk > 0.25) & np.isfinite(uv_chk[:, 0]) & np.isfinite(uv_chk[:, 1])
        if valid_c.any():
            mean_v_norm = float(uv_chk[valid_c, 1].mean()) / float(h_full)
            if mean_v_norm > 0.62:
                # Target lies in lower half -> place legend cleanly in top-right below title bar
                lx, ly = panel_size[0] - 285, 68

    leg = resized.copy()
    cv2.rectangle(leg, (lx - 6, ly - 16), (lx + 275, ly + 52), (16, 20, 28), -1)
    cv2.addWeighted(leg, 0.80, resized, 0.20, 0.0, resized)
    cv2.putText(resized, "ORANGE: Candidate Mesh Wireframe", (lx, ly), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (30, 195, 255), 1, cv2.LINE_AA)
    cv2.putText(resized, "CYAN:   SfM Fitted Surface Plane", (lx, ly + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (255, 235, 45), 1, cv2.LINE_AA)
    cv2.putText(resized, "DOTS:   SfM Pts (G<0.15 Y<0.35 R>0.35m)", (lx, ly + 36), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (90, 225, 110), 1, cv2.LINE_AA)

    k_val = float(cam_mat[3, 3])
    return _draw_badge(
        resized,
        "2. WIREFRAME + SILHOUETTE OVERLAY",
        f"Exact SIMPLE_RADIAL projection (k={k_val:.5f}) + SfM residual pts",
        accent_bgr=(30, 195, 255),
    )


def _render_fallback_3d_preview(
    vertices: np.ndarray,
    edges: Sequence[Tuple[int, int]],
    cam_mat: np.ndarray,
    panel_size: Tuple[int, int] = (800, 450),
) -> np.ndarray:
    """Clean software fallback for Panel 3 when `--no-blender` is explicitly set in tests."""
    w, h = panel_size
    canvas = np.full((h, w, 3), (24, 30, 40), dtype=np.uint8)
    # Subtle CAD blueprint grid
    for gx in range(0, w, 40):
        cv2.line(canvas, (gx, 0), (gx, h), (34, 42, 54), 1)
    for gy in range(0, h, 40):
        cv2.line(canvas, (0, gy), (w, gy), (34, 42, 54), 1)

    if len(vertices) > 0 and edges:
        scale_mat = cam_mat.copy()
        sx = w / 1600.0
        sy = h / 900.0
        scale_mat[3, 0] *= sx
        scale_mat[3, 1] *= sx
        scale_mat[3, 2] *= sy
        polylines = project_edges(vertices, edges, scale_mat, width=w, height=h, subdivisions=3, use_distortion=False)
        for poly in polylines:
            pts_int = np.round(poly).astype(np.int32).reshape(-1, 1, 2)
            cv2.polylines(canvas, [pts_int], False, (220, 175, 80), 2, cv2.LINE_AA)

    return _draw_badge(
        canvas,
        "3. SOFTWARE WIREFRAME PREVIEW (BLENDER DISABLED)",
        "Matched pinhole camera view (use default Blender mode for shaded render)",
        accent_bgr=(160, 130, 230),
    )


def _render_residual_heatmap_panel(
    building_code: str,
    local_points: np.ndarray,
    reference_z: float,
    overall_fit: Dict[str, Any],
    zone_metrics: Dict[str, Any],
    zones: Optional[Dict[str, Any]],
    collision_report: Dict[str, Any],
    panel_size: Tuple[int, int] = (800, 450),
) -> np.ndarray:
    """Panel 4 (Bottom-Right): High-craft dark-slate point-cloud residual & datum-shift heatmap."""
    w, h = panel_size
    dpi = 100
    fig = plt.figure(figsize=(w / dpi, h / dpi), dpi=dpi, facecolor="#12161E")

    # Reserve top 48px for badge bar
    gs = fig.add_gridspec(2, 2, left=0.07, right=0.97, top=0.84, bottom=0.11, wspace=0.40, hspace=0.40, height_ratios=[1.12, 0.88])
    ax_map = fig.add_subplot(gs[:, 0])
    ax_hist = fig.add_subplot(gs[0, 1])
    ax_card = fig.add_subplot(gs[1, 1])

    for ax in (ax_map, ax_hist):
        ax.set_facecolor("#181E29")
        for sp in ax.spines.values():
            sp.set_color("#334155")
        ax.tick_params(colors="#CBD5E1", labelsize=7.5)
        ax.xaxis.label.set_color("#CBD5E1")
        ax.yaxis.label.set_color("#CBD5E1")
        ax.title.set_color("#F1F5F9")

    # Left: XY scatter of signed ΔZ = Z_sfm - Z_model
    if len(local_points) > 0:
        dz = local_points[:, 2] - float(reference_z)
        vmax = max(1.5, float(np.percentile(np.abs(dz), 95)))
        sc = ax_map.scatter(
            local_points[:, 0],
            local_points[:, 1],
            c=dz,
            cmap="coolwarm",
            vmin=-vmax,
            vmax=vmax,
            s=6,
            alpha=0.88,
            edgecolors="none",
        )
        cb = fig.colorbar(sc, ax=ax_map, fraction=0.046, pad=0.03)
        cb.set_label("ΔZ = Z_sfm - Z_model (m)", color="#CBD5E1", fontsize=7.5)
        cb.ax.tick_params(colors="#CBD5E1", labelsize=7)

        if zones:
            for zname, zinfo in zones.items():
                x0, x1, y0, y1 = [float(v) for v in zinfo["xy_bounds"][:4]]
                ax_map.plot([x0, x1, x1, x0, x0], [y0, y0, y1, y1, y0], color="#38BDF8", linewidth=1.3, linestyle="--")
                zm = zone_metrics.get(zname, {})
                z_dz = zm.get("delta_z")
                lbl = f"{zname}\n{z_dz:+.2f}m" if z_dz is not None else zname
                ax_map.text(
                    (x0 + x1) / 2.0,
                    (y0 + y1) / 2.0,
                    lbl,
                    color="#F8FAFC",
                    fontsize=7.5,
                    ha="center",
                    va="center",
                    bbox=dict(boxstyle="round,pad=0.2", facecolor="#0F172A", edgecolor="#38BDF8", alpha=0.82),
                )
        ax_map.set_aspect("equal", adjustable="datalim")
    else:
        ax_map.text(0.5, 0.5, "No SfM points in band", color="#94A3B8", ha="center", va="center", transform=ax_map.transAxes)
    ax_map.set_title(f"{building_code} XY Elevation Residual (ref Z={reference_z:.2f}m)", fontsize=8.5, pad=5)
    ax_map.set_xlabel("X East (m)", fontsize=7.5)
    ax_map.set_ylabel("Y North (m)", fontsize=7.5)

    # Top-Right: Holdout absolute residual histogram
    if len(local_points) > 0:
        is_hold = split_holdout_tiles(local_points, tile_size=3.0)
        hold_pts = local_points[is_hold] if is_hold.any() else local_points
        err_model = np.abs(hold_pts[:, 2] - float(reference_z))
        z_fit = overall_fit.get("z_fit")
        bins = np.linspace(0.0, max(1.6, float(np.percentile(err_model, 98)) + 0.1), 26)
        ax_hist.hist(err_model, bins=bins, color="#F97316", alpha=0.72, label="vs Model Z")
        if z_fit is not None:
            err_fit = np.abs(hold_pts[:, 2] - float(z_fit))
            ax_hist.hist(err_fit, bins=bins, color="#22C55E", alpha=0.65, label="vs Fit Z")
        ax_hist.axvline(0.30, color="#FACC15", linestyle="--", linewidth=1.1, label="Shift 0.30m")
        ax_hist.axvline(0.35, color="#EF4444", linestyle=":", linewidth=1.1, label="P90 0.35m")
        ax_hist.legend(fontsize=6.3, facecolor="#0F172A", edgecolor="#334155", labelcolor="#E2E8F0", loc="upper right")
    ax_hist.set_title("Holdout |ΔZ| Distribution", fontsize=8.5, pad=4)
    ax_hist.set_xlabel("Abs Error (m)", fontsize=7.5)
    ax_hist.set_ylabel("Pts", fontsize=7.5)

    # Bottom-Right: Numeric Gate Summary & Datum Shift Banner
    ax_card.set_facecolor("#0F172A")
    ax_card.set_xticks([])
    ax_card.set_yticks([])
    dz_sys = overall_fit.get("delta_z")
    shift_flag = overall_fit.get("datum_shift_flag", "UNKNOWN")
    is_warn = bool(overall_fit.get("datum_shift_warning"))
    border_col = "#EF4444" if shift_flag == "CRITICAL_DATUM_SHIFT" else ("#F59E0B" if is_warn else "#22C55E")
    for sp in ax_card.spines.values():
        sp.set_color(border_col)
        sp.set_linewidth(2.0)

    med_before = overall_fit.get("holdout_median_before_m")
    med_after = overall_fit.get("holdout_median_after_m")
    p90 = overall_fit.get("holdout_p90_m")
    coll_ok = collision_report.get("passed", True)

    dz_txt = f"{dz_sys:+.3f}m" if dz_sys is not None else "N/A"
    mb_txt = f"{med_before:.3f}m" if med_before is not None else "N/A"
    ma_txt = f"{med_after:.3f}m" if med_after is not None else "N/A"
    p90_txt = f"{p90:.3f}m" if p90 is not None else "N/A"

    short_flag = "CRITICAL" if shift_flag == "CRITICAL_DATUM_SHIFT" else ("WARNING" if is_warn else shift_flag)
    lines = [
        (f"DATUM SHIFT: ΔZ = {dz_txt} [{short_flag}]", border_col, "bold", 7.6),
        (f"Holdout Median: {mb_txt} -> {ma_txt} (after fit)", "#E2E8F0", "normal", 7.0),
        (f"Holdout P90: {p90_txt} (<=0.35m) | N={overall_fit.get('holdout_count', 0)}", "#CBD5E1", "normal", 7.0),
        (f"BBox Collision: {'PASS' if coll_ok else 'FAIL (' + str(len(collision_report.get('collisions', []))) + ' hits)'}", "#22C55E" if coll_ok else "#EF4444", "bold", 7.2),
    ]
    y_pos = 0.84
    for txt, col, weight, size in lines:
        ax_card.text(0.04, y_pos, txt, color=col, fontsize=size, fontweight=weight, transform=ax_card.transAxes, va="center")
        y_pos -= 0.23

    fig.canvas.draw()
    rgba = np.asarray(fig.canvas.buffer_rgba())
    plt.close(fig)
    bgr = cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR)
    if (bgr.shape[1], bgr.shape[0]) != panel_size:
        bgr = cv2.resize(bgr, panel_size, interpolation=cv2.INTER_AREA)

    accent = (55, 65, 240) if is_warn else (80, 210, 110)
    sub = (
        f"dZ={dz_txt} WARNING (>{overall_fit.get('thresholds', {}).get('datum_shift_warning_m', 0.30):.2f}m gate!)"
        if is_warn
        else f"dZ={dz_txt} within datum gate | Holdout P90={p90_txt}"
    )
    return _draw_badge(bgr, "4. POINT-CLOUD RESIDUAL & DATUM HEATMAP", sub, accent_bgr=accent)


def _compose_quad(
    tl: np.ndarray,
    tr: np.ndarray,
    bl: np.ndarray,
    br: np.ndarray,
    header_text: str,
    status_text: str,
    status_bgr: Tuple[int, int, int],
) -> np.ndarray:
    """Stitch four 800x450 panels into a labeled 1600x944 architectural diagnostic quad."""
    ph, pw = tl.shape[:2]
    divider = 2
    header_h = 44
    total_w = pw * 2 + divider
    total_h = header_h + ph * 2 + divider
    out = np.full((total_h, total_w, 3), (12, 16, 22), dtype=np.uint8)

    # Top banner
    cv2.rectangle(out, (0, 0), (total_w, header_h), (15, 23, 36), -1)
    cv2.line(out, (0, header_h - 1), (total_w, header_h - 1), (56, 75, 102), 1)
    cv2.putText(out, header_text, (16, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (240, 246, 252), 1, cv2.LINE_AA)

    # Right-aligned gate status pill
    (tw, th), _ = cv2.getTextSize(status_text, cv2.FONT_HERSHEY_SIMPLEX, 0.56, 2)
    pill_x0 = total_w - tw - 34
    cv2.rectangle(out, (pill_x0, 7), (total_w - 12, header_h - 7), status_bgr, -1)
    cv2.putText(out, status_text, (pill_x0 + 11, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (255, 255, 255), 2, cv2.LINE_AA)

    # Place 4 panels
    out[header_h : header_h + ph, 0:pw] = tl
    out[header_h : header_h + ph, pw + divider : total_w] = tr
    out[header_h + ph + divider : total_h, 0:pw] = bl
    out[header_h + ph + divider : total_h, pw + divider : total_w] = br

    # Crisp crosshairs divider
    cv2.line(out, (pw, header_h), (pw, total_h), (56, 75, 102), divider)
    cv2.line(out, (0, header_h + ph), (total_w, header_h + ph), (56, 75, 102), divider)
    return out


def run_diagnostic_render(
    building_code: str,
    out_dir: Path,
    *,
    work_dir: Optional[Path] = None,
    pilot_blend: Optional[Path] = None,
    module_path: Optional[Path] = None,
    module_params: Optional[Dict[str, Any]] = None,
    camera_names: Optional[Sequence[str]] = None,
    max_views: int = 2,
    use_blender: bool = True,
    blender_exe: Optional[Path] = None,
    datum_path: Optional[Path] = None,
    panel_size: Tuple[int, int] = (800, 450),
) -> Dict[str, Any]:
    """Generate 2x2 diagnostic quad PNG(s) and `diagnostics.json` for a DGZX building/module."""
    datum = load_datum(datum_path)
    bldg = datum.get_building(building_code)
    canon_code = bldg["code"]

    resolved_work = find_work_dir(work_dir)
    if resolved_work is None:
        raise FileNotFoundError("Could not locate photogrammetry work/ directory; pass --work or set DGZX_WORK_DIR")
    dataset = PhotogrammetryDataset(resolved_work, datum=datum)

    resolved_module = resolve_building_module(canon_code, explicit_path=module_path)
    resolved_blend = find_pilot_blend(pilot_blend)
    blend_check = datum.verify_baseline_blend(resolved_blend) if resolved_blend is not None else {"match": False, "path": None}

    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    # Select cameras (preferring 1 close-up zone view + 1 full-building overview when zones exist)
    b_center = np.array(
        [
            (bldg["bbox"][0] + bldg["bbox"][1]) / 2.0,
            (bldg["bbox"][2] + bldg["bbox"][3]) / 2.0,
            (bldg["bbox"][4] + bldg["bbox"][5]) / 2.0,
        ],
        dtype=np.float64,
    )

    def _enrich_cam_meta(cname: str, source: str) -> Dict[str, Any]:
        m = dataset.poses[cname]
        cc = m[:3, 3]
        ray = cc - b_center
        az_deg = float(math.degrees(math.atan2(ray[1], ray[0]))) % 360.0
        _, d_c, _ = project_points(b_center, m, width=dataset.width, height=dataset.height, use_distortion=True)
        return {
            "frame": cname,
            "path": str(dataset.frame_path(cname)),
            "source": source,
            "mean_depth_m": round(float(max(d_c[0], 0.0)), 1),
            "azimuth_deg": round(az_deg, 1),
            "camera_center": [round(float(v), 3) for v in cc],
        }

    if camera_names:
        selected_cams = []
        for cname in camera_names:
            if cname not in dataset.poses:
                raise KeyError(f"Requested camera {cname!r} not found in views.npz")
            selected_cams.append(_enrich_cam_meta(cname, "explicit"))
    else:
        view_mode = bldg.get("preferred_view_mode", "auto")
        if view_mode == "interior":
            view_mode = "oblique"
        k_req = max(1, int(max_views))
        selected_cams = []
        seen_frames = set()
        # If building has calibrated sub-zones, include best close-up zone camera first!
        if bldg.get("zones") and k_req >= 1:
            first_zone = next(iter(bldg["zones"].values()))
            zx0, zx1, zy0, zy1 = [float(v) for v in first_zone["xy_bounds"][:4]]
            z_box = [zx0, zx1, zy0, zy1, bldg["bbox"][4], bldg["bbox"][5]]
            for zc in dataset.select_top_k_cameras(z_box, k=1, view_mode=view_mode):
                if zc["frame"] not in seen_frames:
                    selected_cams.append(zc)
                    seen_frames.add(zc["frame"])
        for oc in dataset.select_top_k_cameras(bldg["bbox"], k=k_req + 2, view_mode=view_mode):
            if len(selected_cams) >= k_req:
                break
            if oc["frame"] not in seen_frames:
                selected_cams.append(oc)
                seen_frames.add(oc["frame"])
        if not selected_cams:
            selected_cams = dataset.select_top_k_cameras(bldg["bbox"], k=k_req, view_mode="auto")

    if not selected_cams:
        raise RuntimeError(f"No calibrated cameras found viewing building {canon_code} bbox={bldg['bbox']}")

    # Step A: Extract candidate geometry + render headless Blender views (or software fallback)
    blender_info: Dict[str, Any] = {
        "used": False,
        "engine": "software_fallback",
        "object_count": 0,
        "vertex_count": 0,
        "mesh_valid": True,
        "bbox": list(bldg["bbox"]),
        "rendered_files": {},
    }
    vertices = np.zeros((0, 3), dtype=np.float64)
    edges: List[Tuple[int, int]] = []
    faces: List[List[int]] = []
    model_reference_z = float(bldg.get("reference_z", 32.14))

    # Inspect pure-Python params if module exposes export_wireframe_geometry (gets exact deck_base_z / zone Z)
    pure_geom: Optional[Dict[str, Any]] = None
    if resolved_module is not None:
        try:
            py_mod = _load_python_module(resolved_module)
            if hasattr(py_mod, "export_wireframe_geometry"):
                pure_geom = py_mod.export_wireframe_geometry(params=module_params)
                if "deck_base_z" in pure_geom:
                    model_reference_z = float(pure_geom["deck_base_z"])
        except Exception:
            pure_geom = None

    resolved_blender = find_blender_exe(blender_exe) if use_blender else None
    if use_blender and resolved_blender is not None:
        cam_jobs = []
        for c in selected_cams:
            fname = c["frame"]
            cam_spec = blender_camera_from_matrix(dataset.poses[fname], width=dataset.width, height=dataset.height)
            cam_spec["frame"] = fname
            cam_spec["output_png"] = str(out_path / f"blender_render_{Path(fname).stem}.png")
            cam_jobs.append(cam_spec)

        with tempfile.TemporaryDirectory(prefix="dgzx_bl_diag_") as tmp_str:
            tmp_dir = Path(tmp_str)
            script_path = tmp_dir / "diag_render_worker.py"
            job_json = tmp_dir / "job.json"
            extract_json = tmp_dir / "extract.json"
            script_path.write_text(_blender_render_script_source(), encoding="utf-8")
            job_payload = {
                "building_code": canon_code,
                "pilot_blend": str(resolved_blend) if resolved_blend is not None else None,
                "module_path": str(resolved_module) if resolved_module is not None else None,
                "module_params": module_params,
                "target_objects": bldg.get("target_objects", []),
                "render_width": int(panel_size[0]),
                "render_height": int(panel_size[1]),
                "cameras": cam_jobs,
                "extract_json": str(extract_json),
                "engines": ["BLENDER_WORKBENCH", "CYCLES"],
            }
            job_json.write_text(json.dumps(job_payload, ensure_ascii=False), encoding="utf-8")
            cmd = [
                str(resolved_blender),
                "-b",
                "--factory-startup",
                "--disable-autoexec",
                "--python-exit-code",
                "1",
                "-P",
                str(script_path),
                "--",
                str(job_json),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False)
            if proc.returncode != 0 or not extract_json.is_file():
                err_tail = proc.stderr.decode("utf-8", errors="replace")[-1200:]
                out_tail = proc.stdout.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(
                    f"Blender headless diagnostic render failed (rc={proc.returncode}):\n{err_tail}\n{out_tail}"
                )
            extracted = json.loads(extract_json.read_text(encoding="utf-8"))
            vertices = np.asarray(extracted.get("vertices", []), dtype=np.float64)
            edges = [(int(a), int(b)) for a, b in extracted.get("edges", [])]
            faces = [[int(vi) for vi in poly] for poly in extracted.get("faces", [])]
            blender_info = {
                "used": True,
                "blender_exe": str(resolved_blender),
                "engine": extracted.get("engine_used") or "unknown",
                "object_count": int(extracted.get("object_count", 0)),
                "object_names": extracted.get("object_names", []),
                "vertex_count": int(extracted.get("vertex_count", 0)),
                "mesh_valid": bool(extracted.get("mesh_valid", True)),
                "bbox": extracted.get("bbox") or list(bldg["bbox"]),
                "rendered_files": extracted.get("rendered_files", {}),
            }
    elif pure_geom is not None:
        vertices = np.asarray(pure_geom["vertices"], dtype=np.float64)
        edges = [(int(a), int(b)) for a, b in pure_geom["edges"]]
        blender_info["object_count"] = int(pure_geom.get("primitive_count", 0))
        blender_info["vertex_count"] = len(vertices)
        blender_info["bbox"] = pure_geom["bbox"]

    # Step B: Point-cloud slicing & geometry / datum-shift gate evaluation
    z_band_raw = bldg.get("z_search_band")
    z_band = (float(z_band_raw[0]), float(z_band_raw[1])) if z_band_raw else None
    local_pts, _ = dataset.slice_point_cloud(bldg["bbox"], z_band=z_band)

    zones = bldg.get("zones")
    zone_metrics: Dict[str, Any] = {}
    if zones:
        zone_elevs = (pure_geom or {}).get("zone_elevations", {})
        for zname, zinfo in zones.items():
            ref_z = float(zone_elevs.get(zname, zinfo.get("pilot_z", model_reference_z)))
            zone_metrics[zname] = evaluate_surface_fit(
                dataset.points,
                reference_z=ref_z,
                z_band=z_band,
                datum=datum,
                xy_bounds=zinfo["xy_bounds"],
            )
        # Aggregate zone fits (ensuring any zone datum shift propagates cleanly!)
        valid_zones = [zm for zm in zone_metrics.values() if zm.get("delta_z") is not None]
        if valid_zones:
            mean_dz = round(float(np.mean([zm["delta_z"] for zm in valid_zones])), 4)
            max_abs_dz = max(abs(zm["delta_z"]) for zm in valid_zones)
            worst_flag = "OK"
            if any(zm["datum_shift_flag"] == "CRITICAL_DATUM_SHIFT" for zm in valid_zones):
                worst_flag = "CRITICAL_DATUM_SHIFT"
            elif any(zm["datum_shift_flag"] == "DATUM_SHIFT_WARNING" for zm in valid_zones):
                worst_flag = "DATUM_SHIFT_WARNING"
            overall_fit = {
                "status": "check_datum_and_surface" if worst_flag != "OK" else "pass",
                "train_count": sum(zm["train_count"] for zm in valid_zones),
                "holdout_count": sum(zm["holdout_count"] for zm in valid_zones),
                "reference_z": round(model_reference_z, 4),
                "z_fit": round(float(np.mean([zm["z_fit"] for zm in valid_zones])), 4),
                "delta_z": mean_dz,
                "max_abs_delta_z": round(float(max_abs_dz), 4),
                "holdout_median_before_m": round(float(np.median([zm["holdout_median_before_m"] for zm in valid_zones])), 4),
                "holdout_median_after_m": round(float(np.median([zm["holdout_median_after_m"] for zm in valid_zones])), 4),
                "holdout_p90_m": round(float(max(zm["holdout_p90_m"] for zm in valid_zones)), 4),
                "datum_shift_flag": worst_flag,
                "datum_shift_warning": worst_flag != "OK",
                "thresholds": datum.quality_gates,
            }
        else:
            overall_fit = evaluate_surface_fit(local_pts, reference_z=model_reference_z, z_band=z_band, datum=datum)
    else:
        overall_fit = evaluate_surface_fit(local_pts, reference_z=model_reference_z, z_band=z_band, datum=datum)

    collision_report = check_bbox_collision(canon_code, blender_info["bbox"], datum=datum)

    # Determine overall numeric geometry gate status
    if not collision_report["passed"] or not blender_info["mesh_valid"]:
        gate_status = "FAIL"
        gate_bgr = (45, 50, 215)
    elif overall_fit.get("datum_shift_warning"):
        gate_status = "WARN_DATUM_SHIFT"
        gate_bgr = (25, 115, 225) if overall_fit.get("datum_shift_flag") == "DATUM_SHIFT_WARNING" else (45, 55, 225)
    elif overall_fit.get("status") in ("reject", "need_evidence"):
        gate_status = "WARN_SURFACE"
        gate_bgr = (25, 145, 225)
    else:
        gate_status = "PASS"
        gate_bgr = (60, 170, 80)

    # Step C: Render Panel 4 heatmap once (shared across views for this building iteration)
    panel_br = _render_residual_heatmap_panel(
        building_code=canon_code,
        local_points=local_pts,
        reference_z=model_reference_z,
        overall_fit=overall_fit,
        zone_metrics=zone_metrics,
        zones=zones,
        collision_report=collision_report,
        panel_size=panel_size,
    )

    # Step D: Compose 2x2 Diagnostic Quad PNG for each selected camera
    quad_outputs: List[Dict[str, Any]] = []
    for cam in selected_cams:
        fname = cam["frame"]
        fpath = Path(cam["path"])
        cam_mat = dataset.poses[fname]

        real_full = cv2.imdecode(np.fromfile(str(fpath), dtype=np.uint8), cv2.IMREAD_COLOR)
        if real_full is None:
            raise RuntimeError(f"Failed to read calibrated aerial frame: {fpath}")

        # Panel 1: Real Calibrated Photo
        tl_resized = cv2.resize(real_full, panel_size, interpolation=cv2.INTER_AREA)
        panel_tl = _draw_badge(
            tl_resized,
            f"1. REAL CALIBRATED PHOTO ({fname})",
            f"SIMPLE_RADIAL 1600x900 | depth={cam.get('mean_depth_m', '?')}m | az={cam.get('azimuth_deg', '?')} deg",
            accent_bgr=(80, 200, 120),
        )

        # Panel 2: Wireframe + Silhouette Overlay
        panel_tr = _render_overlay_panel(
            real_bgr_full=real_full,
            cam_mat=cam_mat,
            vertices=vertices,
            edges=edges,
            faces=faces,
            local_points=local_pts,
            reference_z=model_reference_z,
            zones=zones,
            zone_metrics=zone_metrics,
            panel_size=panel_size,
        )

        # Panel 3: Headless Blender 5.3 Render (warped to match radial distortion k!)
        bl_png_str = blender_info["rendered_files"].get(fname)
        if bl_png_str and Path(bl_png_str).is_file():
            bl_bgr = cv2.imdecode(np.fromfile(bl_png_str, dtype=np.uint8), cv2.IMREAD_COLOR)
            if bl_bgr is None:
                panel_bl = _render_fallback_3d_preview(vertices, edges, cam_mat, panel_size=panel_size)
            else:
                bl_warped = _apply_simple_radial_warp(bl_bgr, cam_mat, orig_width=dataset.width, orig_height=dataset.height)
                if (bl_warped.shape[1], bl_warped.shape[0]) != panel_size:
                    bl_warped = cv2.resize(bl_warped, panel_size, interpolation=cv2.INTER_AREA)
                panel_bl = _draw_badge(
                    bl_warped,
                    f"3. BLENDER 5.3 MATCHED-CAMERA RENDER ({blender_info['engine']})",
                    f"pilot.blend + {resolved_module.name if resolved_module else 'baseline'} | radial-warped to match real photo",
                    accent_bgr=(240, 145, 55),
                )
        else:
            panel_bl = _render_fallback_3d_preview(vertices, edges, cam_mat, panel_size=panel_size)

        dz_val = overall_fit.get("delta_z")
        dz_hdr = f"dZ={dz_val:+.2f}m" if dz_val is not None else "dZ=N/A"
        header = (
            f"DGZX 2025 DIAGNOSTIC QUAD | {canon_code} | Cam {fname} | "
            f"Base {datum.baseline_blend['id']} | {dz_hdr}"
        )
        quad_bgr = _compose_quad(panel_tl, panel_tr, panel_bl, panel_br, header, f"GATE: {gate_status}", gate_bgr)

        quad_path = out_path / f"diagnostic_quad_{Path(fname).stem}.png"
        ok, buf = cv2.imencode(".png", quad_bgr)
        if not ok:
            raise RuntimeError(f"Failed to encode diagnostic quad PNG for {fname}")
        quad_path.write_bytes(buf.tobytes())
        quad_outputs.append(
            {
                "frame": fname,
                "quad_png": str(quad_path),
                "width": int(quad_bgr.shape[1]),
                "height": int(quad_bgr.shape[0]),
                "blender_render_png": bl_png_str,
                "camera_meta": cam,
            }
        )

    diagnostics: Dict[str, Any] = {
        "schema_version": "1.0",
        "building_code": canon_code,
        "building_name_zh": bldg.get("name_zh", canon_code),
        "baseline": {
            "id": datum.baseline_blend["id"],
            "sha256_expected": datum.baseline_blend["sha256"],
            "blend_verified": bool(blend_check.get("match")),
            "blend_path": blend_check.get("path"),
        },
        "photogrammetry": {
            "work_dir": str(resolved_work),
            "revision": dataset.revision,
            "revision_matches_datum": dataset.revision_matches_datum,
            "local_point_count": int(len(local_pts)),
        },
        "module": {
            "path": str(resolved_module) if resolved_module is not None else None,
            "reference_z_m": round(model_reference_z, 4),
            "params_override": module_params,
        },
        "blender": {
            "used": blender_info["used"],
            "engine": blender_info["engine"],
            "object_count": blender_info["object_count"],
            "vertex_count": blender_info["vertex_count"],
            "mesh_valid": blender_info["mesh_valid"],
            "candidate_bbox": blender_info["bbox"],
        },
        "geometry_gates": {
            "overall_status": gate_status,
            "holdout_median_before_m": overall_fit.get("holdout_median_before_m"),
            "holdout_median_after_fit_m": overall_fit.get("holdout_median_after_m"),
            "holdout_p90_m": overall_fit.get("holdout_p90_m"),
            "systematic_delta_z_m": overall_fit.get("delta_z"),
            "datum_shift_flag": overall_fit.get("datum_shift_flag"),
            "datum_shift_warning": bool(overall_fit.get("datum_shift_warning")),
            "fit_summary": overall_fit,
            "zones": zone_metrics,
            "bbox_collision": collision_report,
        },
        "quads": quad_outputs,
    }

    diag_json_path = out_path / "diagnostics.json"
    diag_json_path.write_text(json.dumps(diagnostics, ensure_ascii=False, indent=2), encoding="utf-8")
    diagnostics["diagnostics_json"] = str(diag_json_path)
    return diagnostics


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate DGZX 2x2 Diagnostic Quad PNG & diagnostics.json")
    parser.add_argument("--building", default="MAIN-ROOF", help="Building/task code (e.g. MAIN-ROOF, MAIN-01, GYM-01)")
    parser.add_argument("--out", type=Path, required=True, help="Output directory for quad PNGs and diagnostics.json")
    parser.add_argument("--work", type=Path, default=None, help="Photogrammetry work/ dir (auto-resolved if omitted)")
    parser.add_argument("--blend", type=Path, default=None, help="Baseline pilot.blend path (auto-resolved if omitted)")
    parser.add_argument("--module", type=Path, default=None, help="Building build.py module path (auto-resolved if omitted)")
    parser.add_argument("--camera", action="append", default=None, help="Specific frame name(s) from views.npz (repeatable)")
    parser.add_argument("--max-views", type=int, default=2, help="Number of diagnostic viewpoints to render")
    parser.add_argument("--no-blender", action="store_true", help="Disable Blender render and use fast software preview")
    parser.add_argument("--blender", type=Path, default=None, help="Explicit blender.exe path")
    args = parser.parse_args(argv)

    result = run_diagnostic_render(
        building_code=args.building,
        out_dir=args.out,
        work_dir=args.work,
        pilot_blend=args.blend,
        module_path=args.module,
        camera_names=args.camera,
        max_views=args.max_views,
        use_blender=not args.no_blender,
        blender_exe=args.blender,
    )
    print(
        json.dumps(
            {
                "building_code": result["building_code"],
                "gate_status": result["geometry_gates"]["overall_status"],
                "systematic_delta_z_m": result["geometry_gates"]["systematic_delta_z_m"],
                "datum_shift_flag": result["geometry_gates"]["datum_shift_flag"],
                "blender_engine": result["blender"]["engine"],
                "quads": [q["quad_png"] for q in result["quads"]],
                "diagnostics_json": result["diagnostics_json"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
