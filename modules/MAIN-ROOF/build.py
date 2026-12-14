"""AGENTS.md-compliant module alias (`modules/MAIN-ROOF/build.py`) forwarding to `buildings/main_roof/build.py`."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Dict, List, Optional

_IMPL_PATH = Path(__file__).resolve().parents[2] / "buildings" / "main_roof" / "build.py"


def _load_impl():
    spec = importlib.util.spec_from_file_location("dgzx_buildings_main_roof_build", _IMPL_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load main_roof builder from {_IMPL_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(scene, collection, params: Optional[Dict[str, Any]] = None) -> List[Any]:
    """AGENTS.md entrypoint delegating to `buildings/main_roof/build.py`."""
    return _load_impl().build(scene, collection, params=params)


def export_wireframe_geometry(params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return _load_impl().export_wireframe_geometry(params=params)
