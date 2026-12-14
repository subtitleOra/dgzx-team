"""DGZX 东莞中学莞城本部 (2025 baseline) Central Collaboration Hub — FastAPI + WebSocket server."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from dgzx_hub.assets import AssetStore, validate_sha256
from dgzx_hub.config import Settings, get_settings
from dgzx_hub.db import HubDB, LeaseConflictError, NotFoundError, iso_utc
from dgzx_hub.models import (
    AssetRecord,
    AuditEventRecord,
    BuildingRecord,
    BuildingUpsertRequest,
    EvidenceCreateRequest,
    EvidenceItem,
    EvidenceRequestCreate,
    EvidenceRequestRecord,
    EvidenceRequestResponse,
    HealthResponse,
    OverviewResponse,
    SeedUrlsRequest,
    SeedUrlsResponse,
    SubmissionCreateRequest,
    SubmissionRecord,
    SubmissionReviewRequest,
    TaskClaimRequest,
    TaskClaimResponse,
    TaskCompleteRequest,
    TaskCompleteResponse,
    TaskCreateRequest,
    TaskHeartbeatRequest,
    TaskHeartbeatResponse,
    TaskRecord,
    WorkerHeartbeatRequest,
    WorkerRecord,
    WorkerRegisterRequest,
)
from dgzx_hub.seed_campus import seed_campus

logger = logging.getLogger("dgzx_hub.server")


class ConnectionManager:
    """Thread/async-safe WebSocket broadcaster for `/ws/live`."""

    def __init__(self) -> None:
        self._connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._connections.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(ws)

    async def broadcast(
        self,
        event_type: str,
        entity_type: str = "system",
        entity_id: str = "",
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        message = {
            "type": event_type,
            "event_type": event_type,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "payload": payload or {},
            "ts": iso_utc(),
        }
        async with self._lock:
            targets = list(self._connections)
        if not targets:
            return
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._connections.discard(ws)

    async def broadcast_audit_events(self, events: list[AuditEventRecord]) -> None:
        for ev in events:
            await self.broadcast(
                ev.event_type,
                entity_type=ev.entity_type,
                entity_id=ev.entity_id,
                payload={"summary": ev.summary, "actor": ev.actor, **ev.payload},
            )


def _extract_bearer(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth:
        return None
    parts = auth.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _is_local_request(request: Request) -> bool:
    fwd = request.headers.get("x-forwarded-for", "").strip()
    if fwd:
        first = fwd.split(",")[0].strip()
        if first not in ("127.0.0.1", "::1", "localhost"):
            return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _append_seed_urls(seed_file: Path, urls: list[str], building_code: str, note: str) -> tuple[int, int, list[str]]:
    """Validate and append deduplicated http(s) URLs to `wechat_seed_urls.txt`."""
    cleaned: list[str] = []
    for raw in urls:
        u = (raw or "").strip()
        if not u or u.startswith("#"):
            continue
        parsed = urlparse(u)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid URL scheme or host: {u}",
            )
        if u not in cleaned:
            cleaned.append(u)

    if not cleaned:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No valid http/https URLs supplied")

    seed_file.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if seed_file.is_file():
        existing_lines = seed_file.read_text(encoding="utf-8").splitlines()
    existing_urls = {
        line.strip().split()[0]
        for line in existing_lines
        if line.strip() and not line.strip().startswith("#")
    }

    added = 0
    comment_parts = [building_code]
    if note:
        comment_parts.append(note.replace("\n", " ").strip()[:120])
    comment_suffix = " | ".join(comment_parts)

    with seed_file.open("a", encoding="utf-8") as fh:
        if existing_lines and existing_lines[-1].strip() != "":
            pass
        for u in cleaned:
            if u not in existing_urls:
                fh.write(f"{u}  # {comment_suffix}\n")
                existing_urls.add(u)
                added += 1

    return added, len(existing_urls), cleaned


def create_app(settings: Optional[Settings] = None, auto_seed: bool = True) -> FastAPI:
    """Create and configure the DGZX Collaboration Hub FastAPI application."""
    cfg = settings or get_settings()
    cfg.ensure_runtime_dirs()
    db = HubDB(
        cfg.db_path,
        worker_offline_seconds=cfg.worker_offline_seconds,
        default_lease_seconds=cfg.default_lease_seconds,
    )
    assets = AssetStore(cfg.assets_dir, db)
    ws_manager = ConnectionManager()

    if auto_seed:
        seed_campus(db, assets, cfg)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        stop_event = asyncio.Event()

        async def _reaper_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=10.0)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    events = db.reap_stale()
                    if events:
                        await ws_manager.broadcast_audit_events(events)
                except Exception as exc:
                    logger.warning("Background lease/worker reaper error: %s", exc)

        reaper_task = asyncio.create_task(_reaper_loop())
        try:
            yield
        finally:
            stop_event.set()
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="DGZX 东莞中学莞城本部 · 多智能体三维重建协作中枢",
        version=cfg.version,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.db = db
    app.state.assets = assets
    app.state.ws_manager = ws_manager

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Dependencies
    def require_worker_auth(request: Request) -> str:
        provided = _extract_bearer(request)
        if not provided or not hmac.compare_digest(provided, cfg.token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Valid Authorization: Bearer <DGZX_TOKEN> required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return "bearer"

    def require_mutation_auth(request: Request) -> str:
        provided = _extract_bearer(request)
        if provided is not None:
            if not provided or not hmac.compare_digest(provided, cfg.token):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid Authorization Bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return "bearer"
        if cfg.allow_local_dashboard and _is_local_request(request):
            return "local-dashboard"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization: Bearer <DGZX_TOKEN> required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # ------------------------------------------------------------------
    # Static Dashboard Serving (`/` and `/static/*`)
    # ------------------------------------------------------------------

    app.mount(
        "/static",
        StaticFiles(directory=str(cfg.dashboard_dir), check_dir=False),
        name="dashboard_static",
    )

    @app.get("/", include_in_schema=False)
    async def serve_dashboard_index() -> Response:
        index_file = cfg.dashboard_dir / "index.html"
        if index_file.is_file():
            return FileResponse(index_file, media_type="text/html; charset=utf-8")
        return HTMLResponse(
            content=(
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<title>DGZX Collaboration Hub</title></head>"
                "<body style='font-family:system-ui;background:#0f172a;color:#e2e8f0;padding:2rem'>"
                "<h1>DGZX 东莞中学莞城本部 · 2025 数字重建协作中枢</h1>"
                "<p>Hub API 已运行。仪表盘静态文件 (<code>dashboard/index.html</code>) 就绪后刷新即可加载。</p>"
                "<ul><li><a style='color:#38bdf8' href='/api/health'>/api/health</a></li>"
                "<li><a style='color:#38bdf8' href='/api/overview'>/api/overview</a></li>"
                "<li><a style='color:#38bdf8' href='/docs'>/docs</a></li></ul></body></html>"
            )
        )

    # ------------------------------------------------------------------
    # Health & Overview
    # ------------------------------------------------------------------

    @app.get("/api/health", response_model=HealthResponse, tags=["system"])
    async def api_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=cfg.version,
            repo_root=str(cfg.repo_root),
            codex_exe=str(cfg.codex_exe) if cfg.codex_exe else None,
            blender_exe=str(cfg.blender_exe) if cfg.blender_exe else None,
            pycolmap_available=cfg.pycolmap_available,
            data_ready=cfg.data_ready,
            revision=cfg.revision(),
            work_dir=str(cfg.work_dir) if cfg.work_dir else None,
            pilot_blend=str(cfg.pilot_blend) if cfg.pilot_blend else None,
            allow_local_dashboard=cfg.allow_local_dashboard,
            is_dev_token=cfg.is_dev_token,
        )

    @app.get("/api/overview", response_model=OverviewResponse, tags=["overview"])
    async def api_overview() -> OverviewResponse:
        reaped = db.reap_stale()
        if reaped:
            await ws_manager.broadcast_audit_events(reaped)
        stats = db.get_overview_stats()
        buildings = db.list_buildings()
        recent_events = db.list_audit_events(limit=25)
        main_roof = next((b for b in buildings if b.code == "MAIN-ROOF"), None)
        baseline = cfg.baseline or {}
        datum_summary = {
            "unit": baseline.get("unit", "METRIC"),
            "scale_length": baseline.get("scale_length", 1.0),
            "baseline_id": baseline.get("id", "pilot-03-5a679b9a"),
            "baseline_sha256": baseline.get("sha256", ""),
            "blender_version": baseline.get("blender", "5.3.0"),
            "objects_count": baseline.get("objects", 2816),
            "scenes_count": baseline.get("scenes", 6),
            "cameras_registered": 573,
            "points3d_count": 99138,
            "reprojection_rmse_px": 0.75,
            "roof_base_z_m": main_roof.base_z if main_roof else 32.14,
            "roof_fitted_z_m": main_roof.fitted_z if main_roof else 33.2175,
            "datum_shift_m": main_roof.datum_shift_m if main_roof else 1.1114,
            "datum_warning": main_roof.datum_warning if main_roof else "+1.11m ΔZ 系统基准偏移告警",
            "revision": cfg.revision(),
        }
        return OverviewResponse(
            campus_name="东莞中学 · 莞城本部",
            baseline_year=2025,
            baseline_id=baseline.get("id", "pilot-03-5a679b9a"),
            datum_summary=datum_summary,
            map_bounds={
                "svg_viewbox": [0, 0, 100, 100],
                "world_xy_m": {"x_min": -140, "x_max": 160, "y_min": -190, "y_max": 160},
                "road_name": "东正路",
                "road_y_pct": 46.5,
            },
            stats=stats,
            buildings=buildings,
            recent_events=recent_events,
        )

    # ------------------------------------------------------------------
    # Buildings
    # ------------------------------------------------------------------

    @app.get("/api/buildings", response_model=list[BuildingRecord], tags=["buildings"])
    async def api_list_buildings() -> list[BuildingRecord]:
        return db.list_buildings()

    @app.post("/api/buildings", response_model=BuildingRecord, tags=["buildings"])
    async def api_upsert_building(
        req: BuildingUpsertRequest,
        auth_source: str = Depends(require_mutation_auth),
    ) -> BuildingRecord:
        record = db.upsert_building(req, actor=auth_source, emit_audit=True)
        await ws_manager.broadcast(
            "building_updated",
            entity_type="building",
            entity_id=record.code,
            payload=record.model_dump(),
        )
        return record

    # ------------------------------------------------------------------
    # Tasks & Lease Fencing
    # ------------------------------------------------------------------

    @app.get("/api/tasks", response_model=list[TaskRecord], tags=["tasks"])
    async def api_list_tasks(
        building_code: Optional[str] = Query(default=None),
        status_filter: Optional[str] = Query(default=None, alias="status"),
        stage: Optional[str] = Query(default=None),
    ) -> list[TaskRecord]:
        return db.list_tasks(building_code=building_code, status=status_filter, stage=stage)

    @app.post("/api/tasks", response_model=TaskRecord, tags=["tasks"])
    async def api_create_task(
        req: TaskCreateRequest,
        auth_source: str = Depends(require_mutation_auth),
    ) -> TaskRecord:
        record = db.create_task(req, emit_audit=True)
        await ws_manager.broadcast(
            "task_created",
            entity_type="task",
            entity_id=record.id,
            payload=record.model_dump(),
        )
        return record

    @app.post("/api/tasks/claim", response_model=TaskClaimResponse, tags=["tasks"])
    async def api_claim_task(
        req: TaskClaimRequest,
        _: str = Depends(require_worker_auth),
    ) -> TaskClaimResponse:
        task, lease_token, lease_exp, manifest, events = db.claim_task(req)
        if events:
            await ws_manager.broadcast_audit_events(events)
        return TaskClaimResponse(
            task=task,
            lease_token=lease_token,
            lease_expires_at=lease_exp,
            asset_manifest=manifest,
            revision=cfg.revision(),
        )

    @app.post("/api/tasks/{task_id}/heartbeat", response_model=TaskHeartbeatResponse, tags=["tasks"])
    async def api_heartbeat_task(
        task_id: str,
        req: TaskHeartbeatRequest,
        _: str = Depends(require_worker_auth),
    ) -> TaskHeartbeatResponse:
        try:
            task, events = db.heartbeat_task(task_id, req)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except LeaseConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if events:
            await ws_manager.broadcast_audit_events(events)
        await ws_manager.broadcast(
            "task_heartbeat",
            entity_type="task",
            entity_id=task.id,
            payload={
                "task_id": task.id,
                "worker_id": req.worker_id,
                "progress_pct": task.progress_pct,
                "progress_message": task.progress_message,
                "lease_expires_at": task.lease_expires_at,
            },
        )
        return TaskHeartbeatResponse(
            ok=True,
            task_id=task.id,
            lease_expires_at=task.lease_expires_at or "",
            progress_pct=task.progress_pct,
            progress_message=task.progress_message,
        )

    @app.post("/api/tasks/{task_id}/complete", response_model=TaskCompleteResponse, tags=["tasks"])
    async def api_complete_task(
        task_id: str,
        req: TaskCompleteRequest,
        _: str = Depends(require_worker_auth),
    ) -> TaskCompleteResponse:
        try:
            task, ev_req_ids, followup_ids, events = db.complete_task(task_id, req)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except LeaseConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if events:
            await ws_manager.broadcast_audit_events(events)
        return TaskCompleteResponse(
            ok=True,
            task=task,
            created_evidence_requests=ev_req_ids,
            created_follow_up_tasks=followup_ids,
        )

    # ------------------------------------------------------------------
    # Workers
    # ------------------------------------------------------------------

    @app.get("/api/workers", response_model=list[WorkerRecord], tags=["workers"])
    async def api_list_workers() -> list[WorkerRecord]:
        return db.list_workers()

    @app.post("/api/workers/register", response_model=WorkerRecord, tags=["workers"])
    async def api_register_worker(
        req: WorkerRegisterRequest,
        _: str = Depends(require_worker_auth),
    ) -> WorkerRecord:
        record = db.register_worker(req)
        await ws_manager.broadcast(
            "worker_registered",
            entity_type="worker",
            entity_id=record.worker_id,
            payload=record.model_dump(),
        )
        return record

    @app.post("/api/workers/{worker_id}/heartbeat", response_model=WorkerRecord, tags=["workers"])
    async def api_heartbeat_worker(
        worker_id: str,
        req: WorkerHeartbeatRequest,
        _: str = Depends(require_worker_auth),
    ) -> WorkerRecord:
        try:
            record = db.heartbeat_worker(worker_id, req)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        await ws_manager.broadcast(
            "worker_heartbeat",
            entity_type="worker",
            entity_id=record.worker_id,
            payload={
                "worker_id": record.worker_id,
                "status": record.status,
                "current_task_id": record.current_task_id,
                "last_seen_at": record.last_seen_at,
            },
        )
        return record

    # ------------------------------------------------------------------
    # Evidence Pool, Active Requests & WeChat Seed URLs
    # ------------------------------------------------------------------

    @app.get("/api/evidence", response_model=list[EvidenceItem], tags=["evidence"])
    async def api_list_evidence(
        building_code: Optional[str] = Query(default=None),
        era: Optional[str] = Query(default=None),
        campus_verified: Optional[bool] = Query(default=None),
        level: Optional[int] = Query(default=None, ge=1, le=2),
        source_type: Optional[str] = Query(default=None),
    ) -> list[EvidenceItem]:
        return db.list_evidence(
            building_code=building_code,
            era=era,
            campus_verified=campus_verified,
            level=level,
            source_type=source_type,
        )

    @app.post("/api/evidence", response_model=EvidenceItem, tags=["evidence"])
    async def api_upsert_evidence(
        req: EvidenceCreateRequest,
        auth_source: str = Depends(require_mutation_auth),
    ) -> EvidenceItem:
        # Optional on-demand local file registration into SHA-256 asset store
        if not req.asset_sha256 and req.local_path:
            local_p = Path(req.local_path)
            if not local_p.is_absolute():
                local_p = (cfg.runtime_dir / local_p).resolve()
            if local_p.is_file():
                try:
                    asset_rec = assets.register_local_file(
                        local_p,
                        kind="evidence_image",
                        metadata={"building_code": req.building_code, "source_type": req.source_type},
                    )
                    req.asset_sha256 = asset_rec.sha256
                except Exception as exc:
                    logger.warning("Could not auto-register evidence local_path %s: %s", local_p, exc)

        record = db.upsert_evidence(req, actor=auth_source, emit_audit=True)
        await ws_manager.broadcast(
            "evidence_ingested",
            entity_type="evidence",
            entity_id=record.id,
            payload=record.model_dump(),
        )
        return record

    @app.post("/api/evidence/request", response_model=EvidenceRequestResponse, tags=["evidence"])
    async def api_request_evidence(
        req: EvidenceRequestCreate,
        _: str = Depends(require_mutation_auth),
    ) -> EvidenceRequestResponse:
        ev_req, scout_task = db.create_evidence_request(req)
        await ws_manager.broadcast(
            "evidence_requested",
            entity_type="evidence_request",
            entity_id=ev_req.id,
            payload={"request": ev_req.model_dump(), "task": scout_task.model_dump()},
        )
        return EvidenceRequestResponse(request=ev_req, task=scout_task)

    @app.get("/api/evidence/requests", response_model=list[EvidenceRequestRecord], tags=["evidence"])
    async def api_list_evidence_requests(
        building_code: Optional[str] = Query(default=None),
    ) -> list[EvidenceRequestRecord]:
        return db.list_evidence_requests(building_code=building_code)

    @app.post("/api/evidence/seed-urls", response_model=SeedUrlsResponse, tags=["evidence"])
    async def api_seed_urls(
        req: SeedUrlsRequest,
        _: str = Depends(require_mutation_auth),
    ) -> SeedUrlsResponse:
        added_count, total_urls, cleaned = _append_seed_urls(
            cfg.wechat_seed_file, req.urls, req.building_code, req.note
        )
        scout_task = db.create_task(
            TaskCreateRequest(
                building_code=req.building_code,
                stage="evidence_scout",
                title=f"公众号/网页种子入库 · {req.building_code} ({len(cleaned)} 条链接)",
                description=req.note or f"处理新投喂的 {len(cleaned)} 条推文/网页证据链接并执行脱敏与莞城本部核验。",
                priority=85,
                required_capabilities=["evidence_scout"],
                payload={
                    "mode": "seed_urls",
                    "urls": cleaned,
                    "added_count": added_count,
                    "building_code": req.building_code,
                    "seed_file": str(cfg.wechat_seed_file),
                },
                created_by=req.submitted_by,
            ),
            emit_audit=True,
        )
        await ws_manager.broadcast(
            "seed_urls_added",
            entity_type="evidence",
            entity_id=scout_task.id,
            payload={
                "building_code": req.building_code,
                "added_count": added_count,
                "total_urls": total_urls,
                "urls": cleaned,
                "task_id": scout_task.id,
            },
        )
        return SeedUrlsResponse(
            added_count=added_count,
            total_urls=total_urls,
            urls=cleaned,
            seed_file=str(cfg.wechat_seed_file),
            task=scout_task,
        )

    # ------------------------------------------------------------------
    # Content-Addressed SHA-256 Asset Store
    # ------------------------------------------------------------------

    @app.post("/api/assets", response_model=AssetRecord, tags=["assets"])
    async def api_upload_asset(
        request: Request,
        _: str = Depends(require_mutation_auth),
    ) -> AssetRecord:
        try:
            record = await assets.save_request_upload(request, default_kind="generic")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        await ws_manager.broadcast(
            "asset_uploaded",
            entity_type="asset",
            entity_id=record.sha256,
            payload={
                "sha256": record.sha256,
                "filename": record.filename,
                "size_bytes": record.size_bytes,
                "content_type": record.content_type,
                "url": record.url,
            },
        )
        return record

    @app.head("/api/assets/{sha256}", tags=["assets"])
    async def api_head_asset(sha256: str) -> Response:
        try:
            clean = validate_sha256(sha256)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        found = assets.get_asset(clean)
        if not found:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
        meta, path = found
        return Response(
            status_code=status.HTTP_200_OK,
            headers={
                "Content-Length": str(path.stat().st_size),
                "Content-Type": meta.content_type,
                "ETag": f'"{meta.sha256}"',
                "Cache-Control": "public, max-age=31536000, immutable",
            },
        )

    @app.get("/api/assets/{sha256}", tags=["assets"])
    async def api_get_asset(sha256: str) -> FileResponse:
        try:
            clean = validate_sha256(sha256)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        found = assets.get_asset(clean)
        if not found:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
        meta, path = found
        return FileResponse(
            path=path,
            media_type=meta.content_type,
            headers={
                "ETag": f'"{meta.sha256}"',
                "Cache-Control": "public, max-age=31536000, immutable",
                "Content-Disposition": f'inline; filename="{meta.filename}"',
            },
        )

    # ------------------------------------------------------------------
    # Submissions & Review Gate
    # ------------------------------------------------------------------

    @app.get("/api/submissions", response_model=list[SubmissionRecord], tags=["submissions"])
    async def api_list_submissions(
        building_code: Optional[str] = Query(default=None),
        status_filter: Optional[str] = Query(default=None, alias="status"),
    ) -> list[SubmissionRecord]:
        return db.list_submissions(building_code=building_code, status=status_filter)

    @app.post("/api/submissions", response_model=SubmissionRecord, tags=["submissions"])
    async def api_create_submission(
        req: SubmissionCreateRequest,
        _: str = Depends(require_mutation_auth),
    ) -> SubmissionRecord:
        baseline_id = (cfg.baseline or {}).get("id", "pilot-03-5a679b9a")
        record = db.create_submission(req, default_baseline_id=baseline_id, emit_audit=True)
        await ws_manager.broadcast(
            "submission_created",
            entity_type="submission",
            entity_id=record.id,
            payload=record.model_dump(),
        )
        return record

    @app.post("/api/submissions/{submission_id}/review", response_model=SubmissionRecord, tags=["submissions"])
    async def api_review_submission(
        submission_id: str,
        req: SubmissionReviewRequest,
        _: str = Depends(require_mutation_auth),
    ) -> SubmissionRecord:
        try:
            record = db.review_submission(submission_id, req)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        await ws_manager.broadcast(
            "submission_reviewed",
            entity_type="submission",
            entity_id=record.id,
            payload=record.model_dump(),
        )
        return record

    # ------------------------------------------------------------------
    # GitHub Webhook
    # ------------------------------------------------------------------

    @app.post("/api/webhooks/github", tags=["webhooks"])
    async def api_github_webhook(request: Request) -> JSONResponse:
        raw_body = await request.body()
        sig_header = request.headers.get("X-Hub-Signature-256", "").strip()
        if cfg.github_webhook_secret:
            expected = "sha256=" + hmac.new(
                cfg.github_webhook_secret.encode("utf-8"), raw_body, hashlib.sha256
            ).hexdigest()
            if not sig_header or not hmac.compare_digest(sig_header, expected):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid X-Hub-Signature-256",
                )

        event_name = request.headers.get("X-GitHub-Event", "unknown").strip()
        delivery_id = request.headers.get("X-GitHub-Delivery", "").strip() or hashlib.sha256(raw_body).hexdigest()[:16]

        if db.has_github_delivery(delivery_id):
            return JSONResponse({"ok": True, "duplicate": True, "delivery_id": delivery_id})

        try:
            body_json = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload") from exc

        repo_name = (body_json.get("repository") or {}).get("full_name", "dgzx-team")
        action = body_json.get("action", "")
        enqueued_task_id: Optional[str] = None

        db.record_audit(
            "github_webhook",
            "github",
            delivery_id,
            actor="github",
            summary=f"GitHub {event_name} ({action or 'event'}) on {repo_name}",
            payload={"event": event_name, "action": action, "repository": repo_name, "delivery_id": delivery_id},
        )

        should_enqueue = (
            (event_name == "pull_request" and action in ("opened", "synchronize", "reopened"))
            or event_name == "push"
        )
        if should_enqueue:
            pr = body_json.get("pull_request") or {}
            ref = body_json.get("ref", "")
            pr_num = pr.get("number")
            title = (
                f"GitHub PR #{pr_num} 几何与合规检查: {pr.get('title', '')[:60]}"
                if event_name == "pull_request"
                else f"GitHub Push 检查 ({ref})"
            )
            task = db.create_task(
                TaskCreateRequest(
                    building_code="MAIN-ROOF",
                    stage="github_check",
                    title=title,
                    description=f"Webhook {delivery_id} 触发自动 tools/check.py 与候选基线校验。",
                    priority=80,
                    required_capabilities=["geometry_fit"],
                    payload={
                        "github_event": event_name,
                        "delivery_id": delivery_id,
                        "action": action,
                        "pr_number": pr_num,
                        "ref": ref,
                        "repository": repo_name,
                    },
                    created_by="github-webhook",
                ),
                emit_audit=True,
            )
            enqueued_task_id = task.id

        await ws_manager.broadcast(
            "github_webhook",
            entity_type="github",
            entity_id=delivery_id,
            payload={
                "event": event_name,
                "action": action,
                "repository": repo_name,
                "enqueued_task_id": enqueued_task_id,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "duplicate": False,
                "delivery_id": delivery_id,
                "event": event_name,
                "enqueued_task_id": enqueued_task_id,
            }
        )

    # ------------------------------------------------------------------
    # Live WebSocket Feed
    # ------------------------------------------------------------------

    @app.websocket("/ws/live")
    async def ws_live(ws: WebSocket) -> None:
        await ws_manager.connect(ws)
        try:
            await ws.send_json(
                {
                    "type": "connected",
                    "version": cfg.version,
                    "campus_name": "东莞中学 · 莞城本部",
                    "ts": iso_utc(),
                }
            )
            while True:
                msg = await ws.receive_text()
                if msg.strip().lower() in ("ping", '{"type":"ping"}'):
                    await ws.send_json({"type": "pong", "ts": iso_utc()})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await ws_manager.disconnect(ws)

    # ------------------------------------------------------------------
    # Optional dynamic Evidence Scout router mount
    # ------------------------------------------------------------------

    try:
        from dgzx_hub.evidence.router import router as evidence_router  # type: ignore

        app.include_router(evidence_router)
        logger.info("Mounted optional dgzx_hub.evidence.router")
    except ImportError:
        logger.info("Optional dgzx_hub.evidence.router not installed; using core Hub evidence routes")
    except Exception as exc:
        logger.warning("Optional dgzx_hub.evidence.router failed to mount cleanly: %s", exc)

    return app


app = create_app()
