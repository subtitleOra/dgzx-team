"""DGZX Evidence Scout, Sanitization, Verification Gate & Localization package.

Provides compliant dual-track web & WeChat Official Account reference ingestion,
local YuNet face/plate privacy sanitization, 6.3 Astra multimodal campus/era
verification, and Level 1 -> Level 2 pycolmap/GeoCalib visual localization.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Known verified official WeChat Official Account __biz identifiers for DGZX
OFFICIAL_WECHAT_BIZ: dict[str, str] = {
    "MzAwNjI2NDE2OQ==": "东莞中学",
    "MjM5MTUxMTg2MQ==": "东莞中学校友会",
}

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_work_dir(repo_root: Path = DEFAULT_REPO_ROOT) -> Path:
    env_work = os.environ.get("DGZX_WORK_DIR", "").strip()
    if env_work:
        return Path(env_work).expanduser()
    for cand in (
        repo_root.parent.parent / "2026-12-13" / "e-dongguan-high-school-memo" / "work",
        repo_root.parent / "e-dongguan-high-school-memo" / "work",
        repo_root.parent / "work",
    ):
        try:
            if (cand / "level.npz").is_file() and (cand / "views.npz").is_file():
                return cand.resolve()
        except OSError:
            continue
    return repo_root.parent / "work"


def _default_geocalib_dir(repo_root: Path = DEFAULT_REPO_ROOT) -> Path:
    env_gc = os.environ.get("DGZX_GEOCALIB_DIR", "").strip()
    if env_gc:
        return Path(env_gc).expanduser()
    for cand in (
        repo_root.parent / "geocalib",
        Path.home() / "Desktop" / "creativity tools" / "blenderautocameramatch" / "backend" / "geocalib",
    ):
        try:
            if cand.is_dir():
                return cand.resolve()
        except OSError:
            continue
    return repo_root.parent / "geocalib"


DEFAULT_WORK_DIR = _default_work_dir()
DEFAULT_GEOCALIB_DIR = _default_geocalib_dir()
DEFAULT_CODEX_EXE = Path(
    r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1209.5187.0_x64__2p2nqsd0c76g0\app\resources\codex.exe"
)


def resolve_runtime_paths() -> dict[str, Path]:
    """Resolve repository, runtime, work, and tool paths via dgzx_hub.config if present."""
    repo_root = DEFAULT_REPO_ROOT
    runtime_dir = repo_root / "runtime"
    work_dir = _default_work_dir(repo_root)
    codex_exe = DEFAULT_CODEX_EXE
    geocalib_dir = _default_geocalib_dir(repo_root)

    try:
        from dgzx_hub import config as hub_config  # type: ignore

        settings: Any = (
            hub_config.get_settings()
            if hasattr(hub_config, "get_settings")
            else getattr(hub_config, "settings", None)
        )
        if settings is not None:
            for attr, target in (
                ("repo_root", "repo_root"),
                ("runtime_dir", "runtime_dir"),
                ("work_dir", "work_dir"),
                ("photogrammetry_dir", "work_dir"),
                ("codex_exe", "codex_exe"),
            ):
                val = getattr(settings, attr, None)
                if val:
                    p = Path(val)
                    if target == "repo_root":
                        repo_root = p
                    elif target == "runtime_dir":
                        runtime_dir = p
                    elif target == "work_dir":
                        work_dir = p
                    elif target == "codex_exe":
                        codex_exe = p
    except Exception:
        pass

    evidence_root = runtime_dir / "evidence"
    models_dir = runtime_dir / "models"
    return {
        "repo_root": repo_root,
        "runtime_dir": runtime_dir,
        "evidence_root": evidence_root,
        "models_dir": models_dir,
        "work_dir": work_dir,
        "codex_exe": codex_exe,
        "geocalib_dir": geocalib_dir,
    }


__all__ = [
    "OFFICIAL_WECHAT_BIZ",
    "DEFAULT_REPO_ROOT",
    "DEFAULT_WORK_DIR",
    "DEFAULT_GEOCALIB_DIR",
    "DEFAULT_CODEX_EXE",
    "resolve_runtime_paths",
]
