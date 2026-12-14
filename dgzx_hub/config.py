"""Central configuration & local toolchain/data auto-discovery for DGZX Hub.

Shared by `dgzx_hub.server`, `dgzx_hub.seed_campus`, `dgzx_hub.astra`, and
`dgzx_hub.evidence` via `get_settings()`.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from dgzx_hub import __version__

logger = logging.getLogger("dgzx_hub.config")

_SETTINGS_CACHE: Optional["Settings"] = None
_REVISION_CACHE: dict[str, list[str]] = {}


def compute_file_sha256(path: Path) -> str:
    """Return hex SHA-256 digest of a file using chunked streaming reads."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def find_repo_root() -> Path:
    """Locate the `dgzx-team` repository root."""
    env_root = os.environ.get("DGZX_REPO_ROOT", "").strip()
    if env_root:
        p = Path(env_root).expanduser().resolve()
        if p.exists():
            return p

    here = Path(__file__).resolve().parent
    for candidate in [here.parent, here, Path.cwd().resolve()]:
        if (candidate / "baseline.json").is_file() or (candidate / "TASKS.md").is_file():
            return candidate
    return here.parent


def find_codex_exe() -> Optional[Path]:
    """Auto-discover Codex CLI (`codex.exe`), preferring newest WindowsApps build."""
    for env_key in ("DGZX_CODEX_EXE", "CODEX_EXE"):
        val = os.environ.get(env_key, "").strip()
        if val:
            p = Path(val).expanduser()
            if p.is_file():
                return p

    which = shutil.which("codex") or shutil.which("codex.exe")
    if which:
        return Path(which)

    candidates: list[Path] = []
    # Query Windows AppModel registry first (works even when C:\Program Files\WindowsApps cannot be listed)
    if sys.platform == "win32":
        try:
            import winreg

            reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                appx_hits: list[tuple[str, Path]] = []
                idx = 0
                while True:
                    try:
                        pkg_name = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if pkg_name.startswith("OpenAI.Codex_"):
                        try:
                            with winreg.OpenKey(key, pkg_name) as sub:
                                root_folder, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
                            exe = Path(root_folder) / "app" / "resources" / "codex.exe"
                            if exe.is_file():
                                appx_hits.append((pkg_name, exe))
                        except OSError:
                            continue
                for _, exe in sorted(appx_hits, key=lambda x: x[0], reverse=True):
                    candidates.append(exe)
        except Exception:
            pass

    win_apps = Path(r"C:\Program Files\WindowsApps")
    if win_apps.is_dir():
        try:
            for pkg in sorted(win_apps.glob("OpenAI.Codex_*"), reverse=True):
                exe = pkg / "app" / "resources" / "codex.exe"
                if exe.is_file() and exe not in candidates:
                    candidates.append(exe)
        except OSError:
            pass

    home = Path.home()
    for rel in (
        Path(".codex") / "plugins" / ".plugin-appserver" / "codex.exe",
        Path(".codex") / ".sandbox-bin" / "codex.exe",
    ):
        p = home / rel
        if p.is_file():
            candidates.append(p)

    return candidates[0] if candidates else None


def find_blender_exe() -> Optional[Path]:
    """Auto-discover Blender 5.x executable (env -> PATH -> Steam -> Program Files)."""
    for env_key in ("DGZX_BLENDER_EXE", "BLENDER_EXE"):
        val = os.environ.get(env_key, "").strip()
        if val:
            p = Path(val).expanduser()
            if p.is_file():
                return p

    which = shutil.which("blender") or shutil.which("blender.exe")
    if which:
        return Path(which)

    steam = Path(r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe")
    if steam.is_file():
        return steam

    bf_root = Path(r"C:\Program Files\Blender Foundation")
    if bf_root.is_dir():
        for exe in sorted(bf_root.glob("Blender */blender.exe"), reverse=True):
            if exe.is_file():
                return exe

    return None


def find_work_dir(repo_root: Path) -> Optional[Path]:
    """Locate the read-only photogrammetry `work/` directory (`level.npz`, `views.npz`)."""
    env_work = os.environ.get("DGZX_WORK_DIR", "").strip()
    candidates: list[Path] = []
    if env_work:
        candidates.append(Path(env_work).expanduser())

    # Standard sibling layouts relative to repo_root / user Documents
    candidates.extend(
        [
            repo_root.parent / "work",
            repo_root.parent / "e-dongguan-high-school-memo" / "work",
            repo_root.parent.parent / "e-dongguan-high-school-memo" / "work",
            repo_root.parent.parent.parent / "2026-12-13" / "e-dongguan-high-school-memo" / "work",
            Path.home() / "Documents" / "Codex" / "2026-12-13" / "e-dongguan-high-school-memo" / "work",
        ]
    )

    for cand in candidates:
        try:
            if (cand / "level.npz").is_file() and (cand / "views.npz").is_file():
                return cand.resolve()
        except OSError:
            continue
    return None


def find_pilot_blend(repo_root: Path) -> Optional[Path]:
    """Locate read-only baseline `pilot.blend`."""
    env_blend = os.environ.get("DGZX_PILOT_BLEND", "").strip()
    candidates: list[Path] = []
    if env_blend:
        candidates.append(Path(env_blend).expanduser())
    candidates.append(repo_root.parent / "private" / "pilot.blend")
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def find_pilot_report(repo_root: Path) -> Optional[Path]:
    """Locate read-only existing team02 pilot `report.json`."""
    env_report = os.environ.get("DGZX_PILOT_REPORT", "").strip()
    candidates: list[Path] = []
    if env_report:
        candidates.append(Path(env_report).expanduser())
    candidates.append(repo_root.parent / "private" / "team02" / "report.json")
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def ensure_pycolmap_on_path(work_dir: Optional[Path] = None) -> bool:
    """Add `work/opt` to `sys.path` if local `pycolmap` exists and report availability."""
    if work_dir is not None:
        opt_dir = work_dir / "opt"
        if (opt_dir / "pycolmap").exists():
            opt_str = str(opt_dir)
            if opt_str not in sys.path:
                sys.path.insert(0, opt_str)
    try:
        return importlib.util.find_spec("pycolmap") is not None
    except Exception:
        return False


def compute_revision(work_dir: Optional[Path]) -> list[str]:
    """Compute `[sha256(level.npz), sha256(views.npz)]` matching `tools/roof_jobs.py`."""
    if work_dir is None:
        return []
    key = str(work_dir.resolve())
    if key in _REVISION_CACHE:
        return list(_REVISION_CACHE[key])
    level_path = work_dir / "level.npz"
    views_path = work_dir / "views.npz"
    if not (level_path.is_file() and views_path.is_file()):
        return []
    rev = [compute_file_sha256(level_path), compute_file_sha256(views_path)]
    _REVISION_CACHE[key] = rev
    return list(rev)


def load_baseline_info(repo_root: Path) -> dict[str, Any]:
    """Load `baseline.json` metadata if available."""
    baseline_path = repo_root / "baseline.json"
    if not baseline_path.is_file():
        return {
            "id": "pilot-03-5a679b9a",
            "sha256": "5a679b9a472d50ffc276bda20bab5cb6f2913a738e34251c27257cc68427096b",
            "blender": "5.3.0",
            "objects": 2816,
            "scenes": 6,
            "unit": "METRIC",
            "scale_length": 1.0,
        }
    try:
        return json.loads(baseline_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse baseline.json at %s: %s", baseline_path, exc)
        return {}


def _resolve_token(runtime_dir: Path) -> tuple[str, bool]:
    """Return `(token, is_dev_token)` from `DGZX_TOKEN` or persistent local dev token."""
    env_token = os.environ.get("DGZX_TOKEN", "").strip()
    if env_token:
        return env_token, False

    runtime_dir.mkdir(parents=True, exist_ok=True)
    token_file = runtime_dir / ".dev_token"
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 24 and existing.isascii():
            logger.warning(
                "DGZX_TOKEN env var is not set; using local dev token from %s "
                "(set DGZX_TOKEN explicitly for shared/remote deployments).",
                token_file,
            )
            return existing, True

    generated = f"dgzx_dev_{secrets.token_urlsafe(24)}"
    try:
        token_file.write_text(generated + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not persist local dev token to %s: %s", token_file, exc)
    logger.warning(
        "DGZX_TOKEN env var is not set; generated local dev token at %s "
        "(set DGZX_TOKEN explicitly for shared/remote deployments).",
        token_file,
    )
    return generated, True


@dataclass
class Settings:
    version: str
    repo_root: Path
    runtime_dir: Path
    db_path: Path
    assets_dir: Path
    evidence_dir: Path
    dashboard_dir: Path
    wechat_seed_file: Path
    codex_exe: Optional[Path]
    blender_exe: Optional[Path]
    work_dir: Optional[Path]
    pilot_blend: Optional[Path]
    pilot_report_path: Optional[Path]
    pycolmap_dir: Optional[Path]
    pycolmap_available: bool
    token: str
    is_dev_token: bool
    allow_local_dashboard: bool
    github_webhook_secret: str
    host: str
    port: int
    worker_offline_seconds: int
    default_lease_seconds: int
    baseline: dict[str, Any] = field(default_factory=dict)

    @property
    def data_ready(self) -> bool:
        return (
            self.work_dir is not None
            and (self.work_dir / "level.npz").is_file()
            and (self.work_dir / "views.npz").is_file()
            and (self.work_dir / "frames").is_dir()
        )

    @property
    def frames_dir(self) -> Optional[Path]:
        if self.work_dir is not None and (self.work_dir / "frames").is_dir():
            return self.work_dir / "frames"
        return None

    def revision(self) -> list[str]:
        return compute_revision(self.work_dir)

    def ensure_runtime_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.wechat_seed_file.parent.mkdir(parents=True, exist_ok=True)


def get_settings(refresh: bool = False) -> Settings:
    """Return cached `Settings`, auto-discovering local paths and toolchain."""
    global _SETTINGS_CACHE
    if _SETTINGS_CACHE is not None and not refresh:
        return _SETTINGS_CACHE

    repo_root = find_repo_root()
    env_runtime = os.environ.get("DGZX_RUNTIME_DIR", "").strip()
    runtime_dir = (
        Path(env_runtime).expanduser().resolve()
        if env_runtime
        else (repo_root / "runtime")
    )
    env_db = os.environ.get("DGZX_DB_PATH", "").strip()
    db_path = Path(env_db).expanduser().resolve() if env_db else (runtime_dir / "dgzx_hub.db")
    assets_dir = runtime_dir / "assets"
    evidence_dir = runtime_dir / "evidence"
    dashboard_dir = repo_root / "dashboard"

    env_seed = os.environ.get("DGZX_WECHAT_SEED_FILE", "").strip()
    wechat_seed_file = (
        Path(env_seed).expanduser().resolve()
        if env_seed
        else (repo_root / "wechat_seed_urls.txt")
    )

    work_dir = find_work_dir(repo_root)
    pycolmap_dir = (
        (work_dir / "opt")
        if work_dir is not None and (work_dir / "opt" / "pycolmap").exists()
        else None
    )
    pycolmap_available = ensure_pycolmap_on_path(work_dir)

    token, is_dev_token = _resolve_token(runtime_dir)
    allow_local = os.environ.get("DGZX_ALLOW_LOCAL_DASHBOARD", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )

    settings = Settings(
        version=__version__,
        repo_root=repo_root,
        runtime_dir=runtime_dir,
        db_path=db_path,
        assets_dir=assets_dir,
        evidence_dir=evidence_dir,
        dashboard_dir=dashboard_dir,
        wechat_seed_file=wechat_seed_file,
        codex_exe=find_codex_exe(),
        blender_exe=find_blender_exe(),
        work_dir=work_dir,
        pilot_blend=find_pilot_blend(repo_root),
        pilot_report_path=find_pilot_report(repo_root),
        pycolmap_dir=pycolmap_dir,
        pycolmap_available=pycolmap_available,
        token=token,
        is_dev_token=is_dev_token,
        allow_local_dashboard=allow_local,
        github_webhook_secret=os.environ.get("DGZX_GITHUB_WEBHOOK_SECRET", "").strip(),
        host=os.environ.get("DGZX_HUB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(os.environ.get("DGZX_HUB_PORT", "18780")),
        worker_offline_seconds=int(os.environ.get("DGZX_WORKER_OFFLINE_SECONDS", "60")),
        default_lease_seconds=int(os.environ.get("DGZX_LEASE_SECONDS", "120")),
        baseline=load_baseline_info(repo_root),
    )
    settings.ensure_runtime_dirs()
    _SETTINGS_CACHE = settings
    return settings
