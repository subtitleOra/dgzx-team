"""6.3 Astra full-auto modeling harness, datum lock, 2x2 diagnostics, and Codex driver."""

from .codex_driver import (
    CodexInvocationError,
    CodexResult,
    find_blender_exe,
    find_codex_exe,
    find_pilot_blend,
    find_work_dir,
    run_codex_exec,
)
from .datum import (
    DatumSpec,
    PhotogrammetryDataset,
    blender_camera_from_matrix,
    check_bbox_collision,
    evaluate_surface_fit,
    load_datum,
    project_edges,
    project_points,
    sha256_file,
)

__all__ = [
    "CodexInvocationError",
    "CodexResult",
    "DatumSpec",
    "PhotogrammetryDataset",
    "blender_camera_from_matrix",
    "check_bbox_collision",
    "evaluate_surface_fit",
    "find_blender_exe",
    "find_codex_exe",
    "find_pilot_blend",
    "find_work_dir",
    "load_datum",
    "project_edges",
    "project_points",
    "run_codex_exec",
    "sha256_file",
]
