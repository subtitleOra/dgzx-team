"""Alumni Resident Worker Daemon for DGZX 东莞中学莞城本部 (2025 baseline).

Usage:
    python -m dgzx_hub.worker_cli --hub http://127.0.0.1:18780 --token <DGZX_TOKEN> --worker-name alum-01

Capabilities:
  - Registers GPU/VRAM/toolchain capabilities (`nvidia-smi` / `torch.cuda`, Blender 5.3, Codex CLI).
  - Sends periodic worker heartbeats and active-task lease heartbeats (`POST /api/tasks/{id}/heartbeat`).
  - Claims matching tasks atomically from `POST /api/tasks/claim` with cryptographic `lease_token`.
  - Pulls ONLY needed SHA-256 content-addressed assets from `GET /api/assets/{sha256}` into local cache.
  - Dispatches stages:
      * `geometry_fit`    — local point-cloud holdout fit & systematic datum-shift check
      * `diagnose_render` — headless Blender 5.3 + SIMPLE_RADIAL 2x2 diagnostic quad generation
      * `astra_model`     — Builder <-> 2x2 Diagnostic <-> Fresh-Context Blind Critic loop
      * `blind_critic`    — standalone read-only Fresh-Context Blind Critic verification
      * `evidence_scout`  — compliant Web/WeChat evidence ingestion (when `dgzx_hub.evidence` installed)
  - Uploads generated renders/artifacts to `POST /api/assets` and completes via
    `POST /api/tasks/{id}/complete` with `lease_token`, gracefully handling `409 Conflict`
    on expired or superseded leases.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from .astra.codex_driver import (
    DEFAULT_MODEL,
    find_blender_exe,
    find_codex_exe,
    find_pilot_blend,
    find_work_dir,
)
from .astra.datum import PhotogrammetryDataset, evaluate_surface_fit, load_datum, sha256_file
from .astra.diagnose_render import run_diagnostic_render
from .astra.loop import run_astra_loop

REPO_ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger("dgzx_hub.worker")


def detect_gpu_info() -> Tuple[str, float]:
    """Detect local GPU model and VRAM in GB via `nvidia-smi` or `torch.cuda`."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            line = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                return parts[0], round(float(parts[1]) / 1024.0, 2)
    except Exception:
        pass

    try:
        import torch

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            return str(props.name), round(float(props.total_memory) / (1024.0 ** 3), 2)
    except Exception:
        pass

    return f"CPU ({platform.processor() or platform.machine()})", 0.0


def _evidence_module_available() -> bool:
    try:
        from .evidence import pipeline as _  # noqa: F401

        return True
    except Exception:
        return False


def detect_capabilities(
    *,
    explicit: Optional[Sequence[str]] = None,
    enable_codex: bool = False,
    dry_run: bool = False,
    use_blender: bool = True,
) -> List[str]:
    """Build capability list advertised to Hub `/api/workers/register` & `/api/tasks/claim`."""
    if explicit:
        return [c.strip() for c in explicit if c.strip()]

    caps = ["geometry_fit", "diagnose_render"]
    if find_blender_exe() is not None and use_blender:
        caps.append("blender")
    if enable_codex or dry_run or find_codex_exe() is not None:
        caps.extend(["astra_model", "blind_critic"])
    if _evidence_module_available():
        caps.append("evidence_scout")
    return sorted(set(caps))


class AlumniWorker:
    """Resident worker connecting an alumnus machine to the DGZX Collaboration Hub."""

    def __init__(
        self,
        *,
        hub_url: str,
        token: str,
        worker_name: str,
        capabilities: List[str],
        work_dir: Optional[Path] = None,
        pilot_blend: Optional[Path] = None,
        cache_dir: Optional[Path] = None,
        poll_interval: float = 3.0,
        heartbeat_interval: float = 15.0,
        model: str = DEFAULT_MODEL,
        use_blender: bool = True,
        use_codex: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.token = token
        self.worker_id = worker_name
        self.worker_name = worker_name
        self.capabilities = capabilities
        self.work_dir = find_work_dir(work_dir)
        self.pilot_blend = find_pilot_blend(pilot_blend)
        self.cache_dir = Path(cache_dir) if cache_dir else (REPO_ROOT / "runtime" / "worker_cache" / worker_name)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.cache_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.assets_cache_dir = self.cache_dir / "assets"
        self.assets_cache_dir.mkdir(parents=True, exist_ok=True)

        self.poll_interval = max(0.5, float(poll_interval))
        self.heartbeat_interval = max(3.0, float(heartbeat_interval))
        self.model = model
        self.use_blender = use_blender
        self.use_codex = use_codex
        self.dry_run = dry_run

        self.gpu_name, self.vram_gb = detect_gpu_info()
        self.hostname = socket.gethostname()
        self.codex_exe = find_codex_exe()
        self.blender_exe = find_blender_exe()
        self.stop_event = threading.Event()
        self._last_worker_hb = 0.0

        self.client = httpx.Client(
            base_url=self.hub_url,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            timeout=30.0,
            trust_env=False,
        )

    def close(self) -> None:
        self.client.close()

    def _revision(self) -> List[str]:
        if self.work_dir is None:
            return []
        lvl = self.work_dir / "level.npz"
        vws = self.work_dir / "views.npz"
        if lvl.is_file() and vws.is_file():
            return [sha256_file(lvl), sha256_file(vws)]
        return []

    def register(self) -> Dict[str, Any]:
        payload = {
            "worker_id": self.worker_id,
            "name": self.worker_name,
            "hostname": self.hostname,
            "gpu_name": self.gpu_name,
            "vram_gb": self.vram_gb,
            "model_name": self.model,
            "capabilities": self.capabilities,
            "metadata": {
                "os": platform.platform(),
                "python": platform.python_version(),
                "blender_available": self.blender_exe is not None,
                "codex_available": self.codex_exe is not None,
                "data_ready": self.work_dir is not None,
                "dry_run": self.dry_run,
            },
        }
        resp = self.client.post("/api/workers/register", json=payload)
        resp.raise_for_status()
        self._last_worker_hb = time.monotonic()
        data = resp.json()
        logger.info(
            "Registered worker %s (GPU=%s %.1fGB, caps=%s)",
            self.worker_id,
            self.gpu_name,
            self.vram_gb,
            ",".join(self.capabilities),
        )
        return data

    def send_worker_heartbeat(self, status: str = "online", current_task_id: Optional[str] = None) -> None:
        payload = {
            "status": status,
            "gpu_name": self.gpu_name,
            "vram_gb": self.vram_gb,
            "model_name": self.model,
            "capabilities": self.capabilities,
            "current_task_id": current_task_id,
        }
        try:
            resp = self.client.post(f"/api/workers/{self.worker_id}/heartbeat", json=payload)
            if resp.status_code == 404:
                self.register()
            self._last_worker_hb = time.monotonic()
        except Exception as exc:
            logger.warning("Worker heartbeat failed: %s", exc)

    def pull_asset_manifest(self, manifest: Sequence[Dict[str, Any]]) -> Dict[str, Path]:
        """Pull ONLY missing SHA-256 content-addressed assets listed in `asset_manifest`."""
        pulled: Dict[str, Path] = {}
        for item in manifest:
            sha = str(item.get("sha256", "")).strip().lower()
            if len(sha) != 64:
                continue
            fname = Path(str(item.get("filename") or sha)).name
            local_dir = self.assets_cache_dir / sha[:2]
            local_dir.mkdir(parents=True, exist_ok=True)
            local_path = local_dir / f"{sha}_{fname}"
            if local_path.is_file() and sha256_file(local_path) == sha:
                pulled[sha] = local_path
                continue
            resp = self.client.get(f"/api/assets/{sha}")
            if resp.status_code != 200:
                logger.warning("Asset %s download returned HTTP %s", sha[:12], resp.status_code)
                continue
            actual = hashlib.sha256(resp.content).hexdigest()
            if actual != sha:
                logger.warning("Asset %s SHA-256 mismatch (got %s); skipping", sha[:12], actual[:12])
                continue
            local_path.write_bytes(resp.content)
            pulled[sha] = local_path
        return pulled

    def upload_asset(self, file_path: Path, kind: str = "artifact") -> Optional[Dict[str, Any]]:
        """Upload an output render/artifact to Hub `POST /api/assets`."""
        fp = Path(file_path)
        if not fp.is_file():
            return None
        ext = fp.suffix.lower()
        ctype = (
            "image/png"
            if ext == ".png"
            else "image/jpeg"
            if ext in (".jpg", ".jpeg")
            else "application/json"
            if ext == ".json"
            else "text/x-python"
            if ext == ".py"
            else "application/octet-stream"
        )
        with fp.open("rb") as fh:
            resp = self.client.post(
                "/api/assets",
                files={"file": (fp.name, fh, ctype)},
                data={"kind": kind},
            )
        if resp.status_code in (200, 201):
            rec = resp.json()
            rec.setdefault("kind", kind)
            return rec
        logger.warning("Asset upload failed for %s: HTTP %s", fp.name, resp.status_code)
        return None

    def _run_geometry_fit(self, task: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if self.work_dir is None:
            raise FileNotFoundError("Photogrammetry work/ directory not available on this worker")
        datum = load_datum()
        bldg = datum.get_building(task["building_code"])
        ds = PhotogrammetryDataset(self.work_dir, datum=datum)
        z_band_raw = bldg.get("z_search_band")
        z_band = (float(z_band_raw[0]), float(z_band_raw[1])) if z_band_raw else None
        ref_z = float(bldg.get("reference_z", 32.14))

        zones = bldg.get("zones")
        zone_results: Dict[str, Any] = {}
        if zones:
            for zname, zinfo in zones.items():
                zone_results[zname] = evaluate_surface_fit(
                    ds.points,
                    reference_z=float(zinfo.get("pilot_z", ref_z)),
                    z_band=z_band,
                    datum=datum,
                    xy_bounds=zinfo["xy_bounds"],
                )
            valid = [z for z in zone_results.values() if z.get("delta_z") is not None]
            mean_z = round(sum(z["z_fit"] for z in valid) / len(valid), 4) if valid else None
            max_dz = max((z["delta_z"] for z in valid), key=abs) if valid else None
            p90 = max((z["holdout_p90_m"] for z in valid), default=None)
            med_after = round(sum(z["holdout_median_after_m"] for z in valid) / len(valid), 4) if valid else None
            warn_flag = any(z.get("datum_shift_warning") for z in valid)
        else:
            local_pts, _ = ds.slice_point_cloud(bldg["bbox"], z_band=z_band)
            fit = evaluate_surface_fit(local_pts, reference_z=ref_z, z_band=z_band, datum=datum)
            zone_results["full"] = fit
            mean_z = fit.get("z_fit")
            max_dz = fit.get("delta_z")
            p90 = fit.get("holdout_p90_m")
            med_after = fit.get("holdout_median_after_m")
            warn_flag = bool(fit.get("datum_shift_warning"))

        warning_text = f"{max_dz:+.2f}m ΔZ 系统基准偏移告警" if (warn_flag and max_dz is not None) else None
        building_metrics = {
            "base_z": ref_z,
            "fitted_z": mean_z,
            "datum_shift_m": max_dz,
            "datum_warning": warning_text,
            "holdout_median_m": med_after,
            "holdout_p90_m": p90,
        }
        result = {
            "building_code": bldg["code"],
            "revision_match": ds.revision_matches_datum,
            "zones": zone_results,
            "datum_shift_warning": warn_flag,
        }
        return result, [], [], building_metrics

    def _run_diagnose_render(self, task: Dict[str, Any], run_dir: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        payload = task.get("payload") or {}
        diag = run_diagnostic_render(
            building_code=task["building_code"],
            out_dir=run_dir,
            work_dir=self.work_dir,
            pilot_blend=self.pilot_blend,
            max_views=int(payload.get("max_views", 2)),
            use_blender=self.use_blender and (not bool(payload.get("no_blender", False))),
            blender_exe=self.blender_exe,
        )
        artifacts: List[Dict[str, Any]] = []
        for q in diag.get("quads", []):
            up = self.upload_asset(Path(q["quad_png"]), kind="diagnostic_quad")
            if up:
                artifacts.append(up)
        diag_up = self.upload_asset(Path(diag["diagnostics_json"]), kind="diagnostics_json")
        if diag_up:
            artifacts.append(diag_up)

        gates = diag["geometry_gates"]
        dz = gates.get("systematic_delta_z_m")
        warn_txt = f"{dz:+.2f}m ΔZ ({gates.get('datum_shift_flag')})" if gates.get("datum_shift_warning") and dz is not None else None
        building_metrics = {
            "base_z": diag["module"]["reference_z_m"],
            "fitted_z": gates["fit_summary"].get("z_fit"),
            "datum_shift_m": dz,
            "datum_warning": warn_txt,
            "holdout_median_m": gates.get("holdout_median_after_fit_m"),
            "holdout_p90_m": gates.get("holdout_p90_m"),
        }
        return (
            {
                "building_code": diag["building_code"],
                "overall_status": gates["overall_status"],
                "systematic_delta_z_m": dz,
                "datum_shift_flag": gates.get("datum_shift_flag"),
                "blender_engine": diag["blender"]["engine"],
                "quad_count": len(diag["quads"]),
            },
            artifacts,
            [],
            building_metrics,
        )

    def _run_astra_or_critic(
        self, task: Dict[str, Any], run_dir: Path, *, live_smoke: bool = False
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        payload = task.get("payload") or {}
        effective_dry_run = self.dry_run or (not self.use_codex) or bool(payload.get("dry_run", False))
        report = run_astra_loop(
            building_code=task["building_code"],
            run_dir=run_dir,
            work_dir=self.work_dir,
            pilot_blend=self.pilot_blend,
            max_iters=int(payload.get("max_iters", 2)),
            max_views=int(payload.get("max_views", 2)),
            use_blender=self.use_blender and (not bool(payload.get("no_blender", False))),
            model=self.model,
            hub_url=self.hub_url,
            hub_token=self.token,
            dry_run=effective_dry_run,
            dry_run_critic_verdict=str(payload.get("dry_run_verdict", "PASS")),
            live_smoke=live_smoke,
            task_id=task["id"],
            worker_id=self.worker_id,
            post_evidence_requests_to_hub=False,  # Reported once via /api/tasks/{id}/complete to prevent duplicates
        )
        artifacts: List[Dict[str, Any]] = []
        final_diag = report.get("final_diagnostics") or report.get("diagnostics") or {}
        for q in final_diag.get("quads", []):
            up = self.upload_asset(Path(q["quad_png"]), kind="diagnostic_quad")
            if up:
                artifacts.append(up)
        if report.get("loop_report_json"):
            up_rep = self.upload_asset(Path(report["loop_report_json"]), kind="loop_report")
            if up_rep:
                artifacts.append(up_rep)

        gates = final_diag.get("geometry_gates") or {}
        dz = gates.get("systematic_delta_z_m")
        warn_txt = f"{dz:+.2f}m ΔZ ({gates.get('datum_shift_flag')})" if gates.get("datum_shift_warning") and dz is not None else None
        building_metrics = {
            "datum_shift_m": dz,
            "datum_warning": warn_txt,
            "holdout_median_m": gates.get("holdout_median_after_fit_m"),
            "holdout_p90_m": gates.get("holdout_p90_m"),
        }
        critic = report.get("final_critic") or report.get("critic_report") or {}
        return (
            {
                "building_code": report.get("building_code"),
                "status": report.get("status", report.get("mode")),
                "dry_run": report.get("dry_run"),
                "critic_verdict": critic.get("verdict"),
                "critic_score": critic.get("score"),
                "submission_posted": bool(report.get("hub_submission")),
            },
            artifacts,
            list(report.get("evidence_requests") or []),
            building_metrics,
        )

    def _run_evidence_scout(self, task: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        from .evidence.pipeline import EvidenceScoutPipeline

        payload = task.get("payload") or {}
        pipe = EvidenceScoutPipeline(
            work_dir=self.work_dir,
            hub_url=self.hub_url,
            hub_token=self.token,
            sync_local_hub=False,
        )
        mode = str(payload.get("mode", ""))
        use_vlm = bool(payload.get("use_vlm", False)) and self.use_codex and (not self.dry_run)
        limit = int(payload.get("limit", 4))

        if mode == "seed_urls" and payload.get("urls"):
            summary = pipe.run_urls(
                list(payload["urls"]),
                building_code=task["building_code"],
                limit_per_url=limit,
                use_vlm=use_vlm,
            )
        elif payload.get("query"):
            summary = pipe.run_active_request(
                building_code=task["building_code"],
                query=str(payload["query"]),
                era=str(payload.get("target_era", payload.get("era", "2025"))),
                limit=limit,
                use_vlm=use_vlm,
            )
        else:
            summary = pipe.run_seed_file(
                building_filter=task["building_code"] if task["building_code"] != "CAMPUS" else None,
                limit_per_url=limit,
                use_vlm=use_vlm,
            )
        return summary.model_dump(), [], [], None

    def _run_github_check(
        self, task: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Run `tools/check.py` repository patch/schema verification for GitHub webhook tasks."""
        check_script = REPO_ROOT / "tools" / "check.py"
        proc = subprocess.run(
            [sys.executable, str(check_script)],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
        stdout_txt = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
        result = {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "command": "python tools/check.py",
            "stdout": stdout_txt[:2000],
            "stderr": stderr_txt[:2000],
            "building_code": task["building_code"],
        }
        return result, [], [], None

    def execute_claimed_task(self, claim_resp: Dict[str, Any]) -> bool:
        """Execute a single claimed task with background lease renewal and 409 Conflict fencing."""
        task = claim_resp["task"]
        task_id = task["id"]
        stage = task["stage"]
        lease_token = claim_resp["lease_token"]
        manifest = claim_resp.get("asset_manifest") or []

        logger.info("Claimed task %s (building=%s, stage=%s)", task_id, task["building_code"], stage)

        lease_lost = threading.Event()
        task_done = threading.Event()
        progress_state = {"pct": 5.0, "msg": f"Starting {stage}"}

        def _hb_loop() -> None:
            while not task_done.wait(timeout=self.heartbeat_interval):
                try:
                    self.send_worker_heartbeat(status="working", current_task_id=task_id)
                    r = self.client.post(
                        f"/api/tasks/{task_id}/heartbeat",
                        json={
                            "worker_id": self.worker_id,
                            "lease_token": lease_token,
                            "progress_pct": progress_state["pct"],
                            "message": progress_state["msg"],
                        },
                    )
                    if r.status_code == 409:
                        logger.warning("Task %s lease rejected with 409 Conflict during heartbeat!", task_id)
                        lease_lost.set()
                        return
                except Exception as exc:
                    logger.warning("Task %s heartbeat error: %s", task_id, exc)

        hb_thread = threading.Thread(target=_hb_loop, daemon=True)
        hb_thread.start()

        status_out = "done"
        result_out: Dict[str, Any] = {}
        artifacts_out: List[Dict[str, Any]] = []
        ev_reqs_out: List[Dict[str, Any]] = []
        bldg_metrics: Optional[Dict[str, Any]] = None

        run_dir = self.runs_dir / f"{task_id}_{int(time.time())}"
        run_dir.mkdir(parents=True, exist_ok=True)

        try:
            if manifest:
                progress_state.update(pct=12.0, msg=f"Pulling {len(manifest)} SHA-256 assets")
                self.pull_asset_manifest(manifest)

            progress_state.update(pct=25.0, msg=f"Running stage {stage}")
            if stage == "geometry_fit":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_geometry_fit(task)
            elif stage == "diagnose_render":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_diagnose_render(task, run_dir)
            elif stage == "astra_model":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_astra_or_critic(task, run_dir, live_smoke=False)
                if result_out.get("status") == "need_evidence":
                    status_out = "blocked"
            elif stage == "blind_critic":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_astra_or_critic(task, run_dir, live_smoke=True)
            elif stage == "evidence_scout":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_evidence_scout(task)
            elif stage == "github_check":
                result_out, artifacts_out, ev_reqs_out, bldg_metrics = self._run_github_check(task)
                if not result_out.get("ok"):
                    status_out = "failed"
            else:
                raise ValueError(f"Unsupported task stage: {stage!r}")
            progress_state.update(pct=95.0, msg="Reporting task completion")
        except Exception as exc:
            logger.exception("Task %s (%s) execution failed: %s", task_id, stage, exc)
            status_out = "failed"
            result_out = {"error": f"{type(exc).__name__}: {exc}", "stage": stage}
        finally:
            task_done.set()
            hb_thread.join(timeout=2.0)

        if lease_lost.is_set():
            logger.warning("Skipping completion for task %s because lease was already revoked (409).", task_id)
            self.send_worker_heartbeat(status="online", current_task_id=None)
            return False

        complete_payload: Dict[str, Any] = {
            "worker_id": self.worker_id,
            "lease_token": lease_token,
            "status": status_out,
            "result": result_out,
            "artifacts": artifacts_out,
            "evidence_requests": ev_reqs_out,
        }
        if bldg_metrics:
            complete_payload["building_metrics"] = bldg_metrics

        resp = self.client.post(f"/api/tasks/{task_id}/complete", json=complete_payload)
        if resp.status_code == 409:
            logger.warning("Task %s complete returned 409 Conflict (stale/expired lease); handled gracefully.", task_id)
            self.send_worker_heartbeat(status="online", current_task_id=None)
            return False
        resp.raise_for_status()
        self.send_worker_heartbeat(status="online", current_task_id=None)
        logger.info("Completed task %s -> status=%s artifacts=%d", task_id, status_out, len(artifacts_out))
        return True

    def poll_once(self) -> Optional[bool]:
        """Claim and execute at most one pending task. Returns None if queue is empty."""
        if time.monotonic() - self._last_worker_hb >= self.heartbeat_interval:
            self.send_worker_heartbeat(status="online", current_task_id=None)

        resp = self.client.post(
            "/api/tasks/claim",
            json={
                "worker_id": self.worker_id,
                "capabilities": self.capabilities,
                "revision": self._revision() or None,
            },
        )
        resp.raise_for_status()
        claim = resp.json()
        if not claim.get("task"):
            return None
        return self.execute_claimed_task(claim)

    def run_forever(self, *, once: bool = False) -> int:
        self.register()
        try:
            while not self.stop_event.is_set():
                try:
                    worked = self.poll_once()
                    if once:
                        return 0
                    if worked is None:
                        self.stop_event.wait(timeout=self.poll_interval)
                except httpx.HTTPError as exc:
                    logger.warning("Hub HTTP error: %s (retrying in %.1fs)", exc, self.poll_interval)
                    if once:
                        return 1
                    self.stop_event.wait(timeout=self.poll_interval)
        finally:
            self.send_worker_heartbeat(status="offline", current_task_id=None)
            self.close()
        return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="DGZX Alumni Resident Worker Daemon")
    parser.add_argument("--hub", default=os.environ.get("DGZX_HUB_URL", "http://127.0.0.1:18780"), help="Hub base URL")
    parser.add_argument("--token", default=os.environ.get("DGZX_TOKEN", ""), help="Hub Bearer token (DGZX_TOKEN)")
    parser.add_argument(
        "--worker-name",
        default=os.environ.get("DGZX_WORKER_NAME", f"alum-{socket.gethostname().lower()[:10]}-{secrets.token_hex(2)}"),
        help="Unique worker identifier/display name",
    )
    parser.add_argument("--capabilities", default="", help="Comma-separated capabilities (auto-detected if empty)")
    parser.add_argument("--work", type=Path, default=None, help="Read-only photogrammetry work/ directory")
    parser.add_argument("--blend", type=Path, default=None, help="Read-only pilot.blend path")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Local SHA-256 asset & run cache dir")
    parser.add_argument("--poll-interval", type=float, default=3.0, help="Idle poll interval in seconds")
    parser.add_argument("--heartbeat-interval", type=float, default=15.0, help="Worker & lease heartbeat interval (s)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Codex model (default: gpt-6.3-astra)")
    parser.add_argument("--use-codex", action="store_true", help="Opt-in to live Codex API calls on astra_model/blind_critic tasks")
    parser.add_argument("--dry-run", action="store_true", help="Run Astra modeling/critic tasks in dry-run mode (no Codex quota)")
    parser.add_argument("--no-blender", action="store_true", help="Disable Blender rendering (use software fallback)")
    parser.add_argument("--once", action="store_true", help="Claim and process at most one task, then exit")
    args = parser.parse_args(argv)

    if not args.token:
        # Attempt fallback to local dev token file written by Hub when running on same host
        dev_tok = REPO_ROOT / "runtime" / ".dev_token"
        if dev_tok.is_file():
            args.token = dev_tok.read_text(encoding="utf-8").strip()
    if not args.token:
        parser.error("Missing --token or DGZX_TOKEN environment variable")

    explicit_caps = [c for c in args.capabilities.split(",") if c.strip()] if args.capabilities else None
    caps = detect_capabilities(
        explicit=explicit_caps,
        enable_codex=args.use_codex,
        dry_run=args.dry_run,
        use_blender=not args.no_blender,
    )

    worker = AlumniWorker(
        hub_url=args.hub,
        token=args.token,
        worker_name=args.worker_name,
        capabilities=caps,
        work_dir=args.work,
        pilot_blend=args.blend,
        cache_dir=args.cache_dir,
        poll_interval=args.poll_interval,
        heartbeat_interval=args.heartbeat_interval,
        model=args.model,
        use_blender=not args.no_blender,
        use_codex=args.use_codex,
        dry_run=args.dry_run,
    )

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s; shutting down worker cleanly...", signum)
        worker.stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    return worker.run_forever(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
