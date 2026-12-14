"""Binary auto-resolver and hardened `codex exec -m gpt-6.3-astra` driver.

Features:
- Auto-discovers `codex.exe` (WindowsApps OpenAI.Codex_*, PATH, .codex, env vars),
  `blender.exe` (Steam, Program Files, PATH, env vars), photogrammetry `work/` dir,
  and baseline `pilot.blend`.
- Invokes `codex exec -m gpt-6.3-astra` with multimodal image attachments (`-i`),
  `--output-schema`, `-o`, `--json`, `-s workspace-write` (Builder) or `-s read-only` (Blind Critic),
  `--ephemeral`, `--ignore-user-config`, `--skip-git-repo-check`.
- Strips sensitive environment tokens (`DGZX_TOKEN`, webhook/GitHub tokens) from child processes.
- Validates structured JSON outputs against the provided JSON Schema (stdlib-only validator).
- Supports `dry_run=True` for deterministic CI/unit testing without consuming Codex quota.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = "gpt-6.3-astra"
SENSITIVE_ENV_KEYS = (
    "DGZX_TOKEN",
    "DGZX_GITHUB_WEBHOOK_SECRET",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
)


class CodexInvocationError(RuntimeError):
    """Raised when `codex exec` fails, times out, or returns schema-invalid output."""


@dataclass
class CodexResult:
    """Structured result of a `codex exec` invocation."""

    ok: bool
    model: str
    sandbox: str
    command: List[str]
    raw_text: str
    parsed: Optional[Dict[str, Any]] = None
    json_events: List[Dict[str, Any]] = field(default_factory=list)
    stderr: str = ""
    returncode: int = 0
    duration_s: float = 0.0
    dry_run: bool = False
    attached_images: List[str] = field(default_factory=list)


def _first_existing(candidates: Iterable[Optional[Path]]) -> Optional[Path]:
    for cand in candidates:
        if cand is None:
            continue
        try:
            p = Path(cand)
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _find_windowsapps_codex_paths() -> List[Path]:
    """Locate WindowsApps `OpenAI.Codex_*\\app\\resources\\codex.exe` via AppModel registry & glob."""
    found: List[Path] = []
    try:
        import winreg

        key_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as root:
            idx = 0
            pkg_names: List[str] = []
            while True:
                try:
                    name = winreg.EnumKey(root, idx)
                    idx += 1
                    if name.startswith("OpenAI.Codex_"):
                        pkg_names.append(name)
                except OSError:
                    break
            for name in sorted(pkg_names, reverse=True):
                try:
                    with winreg.OpenKey(root, name) as sub:
                        pkg_root, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
                        exe = Path(pkg_root) / "app" / "resources" / "codex.exe"
                        if exe.is_file():
                            found.append(exe)
                except OSError:
                    continue
    except Exception:
        pass

    winapps_pattern = r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe"
    for h in sorted(glob.glob(winapps_pattern), reverse=True):
        p = Path(h)
        if p not in found:
            found.append(p)
    return found


def find_codex_exe(explicit: Optional[str | Path] = None) -> Optional[Path]:
    """Auto-resolve `codex.exe` (preferring newest WindowsApps release over older sandbox copies)."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p

    for env_key in ("DGZX_CODEX_EXE", "CODEX_EXE"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return Path(val)

    for name in ("codex", "codex.exe"):
        found = shutil.which(name)
        if found and Path(found).is_file():
            return Path(found)

    candidates: List[Path] = []
    # 1. WindowsApps Microsoft Store / Desktop Codex bundle (newest version first, via winreg + glob)
    candidates.extend(_find_windowsapps_codex_paths())

    # 2. User-local .codex copies & npm shims
    home = Path.home()
    candidates.extend(
        [
            home / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe",
            home / ".codex" / ".sandbox-bin" / "codex.exe",
            home / "AppData" / "Roaming" / "npm" / "codex.cmd",
            home / ".local" / "bin" / "codex",
            Path("/usr/local/bin/codex"),
            Path("/usr/bin/codex"),
        ]
    )
    return _first_existing(candidates)


def find_blender_exe(explicit: Optional[str | Path] = None) -> Optional[Path]:
    """Auto-resolve Blender 5.x executable (Steam, Program Files, PATH, env vars)."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p

    for env_key in ("DGZX_BLENDER_EXE", "BLENDER_EXE"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return Path(val)

    for name in ("blender", "blender.exe"):
        found = shutil.which(name)
        if found and Path(found).is_file():
            return Path(found)

    candidates: List[Path] = [
        Path(r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe"),
        Path(r"D:\SteamLibrary\steamapps\common\Blender\blender.exe"),
        Path(r"E:\SteamLibrary\steamapps\common\Blender\blender.exe"),
    ]
    bf_hits = sorted(glob.glob(r"C:\Program Files\Blender Foundation\Blender*\blender.exe"), reverse=True)
    candidates.extend(Path(h) for h in bf_hits)
    candidates.extend([Path("/usr/local/bin/blender"), Path("/usr/bin/blender")])
    return _first_existing(candidates)


def find_work_dir(explicit: Optional[str | Path] = None) -> Optional[Path]:
    """Auto-resolve read-only photogrammetry `work/` directory (`level.npz`, `views.npz`, `frames/`)."""
    trials: List[Optional[Path]] = []
    if explicit:
        trials.append(Path(explicit))
    env_val = os.environ.get("DGZX_WORK_DIR")
    if env_val:
        trials.append(Path(env_val))

    # Standard local layout relative to dgzx-team repo
    if len(REPO_ROOT.parents) >= 3:
        trials.append(REPO_ROOT.parents[2] / "2026-12-13" / "e-dongguan-high-school-memo" / "work")
    trials.extend(
        [
            Path.home() / "Documents" / "Codex" / "2026-12-13" / "e-dongguan-high-school-memo" / "work",
            REPO_ROOT.parent / "work",
            REPO_ROOT / "runtime" / "work",
        ]
    )
    for d in trials:
        if d is None:
            continue
        try:
            if (d / "level.npz").is_file() and (d / "views.npz").is_file():
                return d
        except OSError:
            continue
    return None


def find_pilot_blend(explicit: Optional[str | Path] = None) -> Optional[Path]:
    """Auto-resolve read-only baseline `pilot.blend`."""
    trials: List[Optional[Path]] = []
    if explicit:
        trials.append(Path(explicit))
    env_val = os.environ.get("DGZX_PILOT_BLEND")
    if env_val:
        trials.append(Path(env_val))
    trials.extend(
        [
            REPO_ROOT.parent / "private" / "pilot.blend",
            Path.home() / "Documents" / "Codex" / "2026-12-14" / "github-codex-6-3astra" / "private" / "pilot.blend",
            REPO_ROOT / "runtime" / "pilot.blend",
        ]
    )
    return _first_existing(trials)


def sanitized_env(extra_strip: Sequence[str] = ()) -> Dict[str, str]:
    """Return subprocess environment stripped of hub/auth secrets."""
    env = os.environ.copy()
    for key in (*SENSITIVE_ENV_KEYS, *extra_strip):
        env.pop(key, None)
    return env


def validate_against_schema(data: Any, schema: Dict[str, Any], path: str = "$") -> List[str]:
    """Lightweight stdlib JSON Schema validator covering types, enums, required, items, and properties."""
    errors: List[str] = []
    expected_type = schema.get("type")

    if expected_type is not None:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        type_ok = False
        for t in types:
            if t == "null" and data is None:
                type_ok = True
            elif t == "boolean" and isinstance(data, bool):
                type_ok = True
            elif t == "integer" and isinstance(data, int) and not isinstance(data, bool):
                type_ok = True
            elif t == "number" and isinstance(data, (int, float)) and not isinstance(data, bool):
                type_ok = True
            elif t == "string" and isinstance(data, str):
                type_ok = True
            elif t == "array" and isinstance(data, list):
                type_ok = True
            elif t == "object" and isinstance(data, dict):
                type_ok = True
        if not type_ok:
            errors.append(f"{path}: expected type {expected_type}, got {type(data).__name__}")
            return errors

    if "enum" in schema and data not in schema["enum"]:
        errors.append(f"{path}: value {data!r} not in enum {schema['enum']!r}")

    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errors.append(f"{path}: {data} < minimum {schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errors.append(f"{path}: {data} > maximum {schema['maximum']}")

    if isinstance(data, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in data:
                errors.append(f"{path}: missing required key {req!r}")
        if schema.get("additionalProperties") is False:
            extra_keys = [k for k in data if k not in props]
            if extra_keys:
                errors.append(f"{path}: unexpected additional properties {extra_keys!r}")
        for k, val in data.items():
            if k in props:
                errors.extend(validate_against_schema(val, props[k], f"{path}.{k}"))

    if isinstance(data, list) and "items" in schema:
        item_schema = schema["items"]
        for idx, elem in enumerate(data):
            errors.extend(validate_against_schema(elem, item_schema, f"{path}[{idx}]"))

    return errors


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty response text")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: strip markdown code fences if present
    if "```" in text:
        for block in text.split("```"):
            cleaned = block.strip()
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()
            if cleaned.startswith("{") and cleaned.endswith("}"):
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    return parsed

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Could not parse JSON object from Codex output")


def run_codex_exec(
    prompt: str,
    *,
    images: Sequence[str | Path] = (),
    output_schema: Optional[Dict[str, Any]] = None,
    sandbox: str = "read-only",
    model: str = DEFAULT_MODEL,
    cwd: Optional[Path] = None,
    timeout_s: int = 180,
    json_events: bool = True,
    ephemeral: bool = True,
    ignore_user_config: bool = True,
    codex_exe: Optional[str | Path] = None,
    dry_run: bool = False,
    dry_run_response: Optional[Dict[str, Any]] = None,
    extra_args: Sequence[str] = (),
) -> CodexResult:
    """Invoke `codex exec` with strict sandboxing, image attachments, and JSON Schema enforcement."""
    if sandbox not in ("read-only", "workspace-write"):
        raise ValueError(f"Unsupported sandbox mode {sandbox!r}; allowed: 'read-only', 'workspace-write'")

    resolved_images: List[str] = []
    for img in images:
        p = Path(img).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Attached image does not exist: {p}")
        resolved_images.append(str(p))

    exe_path = find_codex_exe(codex_exe)
    exe_str = str(exe_path) if exe_path is not None else "codex"
    if not dry_run and exe_path is None:
        raise CodexInvocationError(
            "codex.exe not found in DGZX_CODEX_EXE, PATH, WindowsApps, or ~/.codex"
        )

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="dgzx_codex_") as tmp_str:
        tmp_dir = Path(tmp_str)
        out_path = tmp_dir / "last_message.json"
        schema_path = tmp_dir / "output_schema.json"
        if output_schema is not None:
            schema_path.write_text(json.dumps(output_schema, ensure_ascii=False, indent=2), encoding="utf-8")

        cmd: List[str] = [exe_str, "exec"]
        if ignore_user_config:
            cmd.append("--ignore-user-config")
        cmd.extend(["-c", 'approval_policy="never"'])
        if ephemeral:
            cmd.append("--ephemeral")
        cmd.append("--skip-git-repo-check")
        cmd.extend(["-s", sandbox, "-m", model])
        if json_events:
            cmd.append("--json")
        # Pass each image via -i before non-variadic options so clap never consumes '-' as an image
        for img_str in resolved_images:
            cmd.extend(["-i", img_str])
        if extra_args:
            cmd.extend(str(a) for a in extra_args)
        if output_schema is not None:
            cmd.extend(["--output-schema", str(schema_path)])
        cmd.extend(["-o", str(out_path), "-"])

        if dry_run:
            parsed = dry_run_response if dry_run_response is not None else {}
            if output_schema is not None:
                errs = validate_against_schema(parsed, output_schema)
                if errs:
                    raise CodexInvocationError(f"dry_run_response violates output_schema: {errs}")
            return CodexResult(
                ok=True,
                model=model,
                sandbox=sandbox,
                command=cmd,
                raw_text=json.dumps(parsed, ensure_ascii=False),
                parsed=parsed,
                json_events=[{"type": "dry_run", "model": model, "images": len(resolved_images)}],
                stderr="",
                returncode=0,
                duration_s=round(time.monotonic() - t0, 4),
                dry_run=True,
                attached_images=resolved_images,
            )

        work_cwd = str(Path(cwd).resolve()) if cwd is not None else tmp_str
        proc = subprocess.run(
            cmd,
            cwd=work_cwd,
            env=sanitized_env(),
            input=prompt.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
            check=False,
        )
        duration = round(time.monotonic() - t0, 4)
        stdout_text = proc.stdout.decode("utf-8", errors="replace")
        stderr_text = proc.stderr.decode("utf-8", errors="replace")

        events: List[Dict[str, Any]] = []
        if json_events and stdout_text.strip():
            for line in stdout_text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    if isinstance(ev, dict):
                        events.append(ev)
                except json.JSONDecodeError:
                    pass

        if proc.returncode != 0:
            event_errors: List[str] = []
            for ev in events:
                ev_type = str(ev.get("type", ""))
                if ev_type in ("error", "turn.failed"):
                    msg = ev.get("message")
                    if not msg and isinstance(ev.get("error"), dict):
                        msg = ev["error"].get("message")
                    if msg:
                        event_errors.append(f"{ev_type}: {msg}")
            detail_parts: List[str] = []
            if event_errors:
                detail_parts.append("events=" + " | ".join(event_errors))
            if stderr_text.strip():
                detail_parts.append("stderr=" + stderr_text.strip()[:600])
            if not event_errors and stdout_text.strip():
                detail_parts.append("stdout=" + stdout_text.strip()[-600:])
            detail = " ; ".join(detail_parts) or "no error output"
            raise CodexInvocationError(
                f"codex exec failed (rc={proc.returncode}, model={model}, sandbox={sandbox}): {detail}"
            )

        raw_msg = out_path.read_text(encoding="utf-8") if out_path.is_file() else stdout_text
        parsed: Optional[Dict[str, Any]] = None
        if output_schema is not None:
            try:
                parsed = _extract_json_object(raw_msg)
            except Exception as exc:
                raise CodexInvocationError(f"Failed to parse JSON output from Codex: {exc}\nRaw: {raw_msg[:500]}") from exc
            errs = validate_against_schema(parsed, output_schema)
            if errs:
                raise CodexInvocationError(f"Codex output failed JSON schema validation: {errs}")

        return CodexResult(
            ok=True,
            model=model,
            sandbox=sandbox,
            command=cmd,
            raw_text=raw_msg,
            parsed=parsed,
            json_events=events,
            stderr=stderr_text,
            returncode=proc.returncode,
            duration_s=duration,
            dry_run=False,
            attached_images=resolved_images,
        )
