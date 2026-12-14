"""FastAPI router for DGZX Evidence Scout, Snapshot Import & Pending Captures.

Mountable directly in `dgzx_hub/server.py` (zero dependency on `python-multipart`!):
    from dgzx_hub.evidence.router import router as evidence_router
    app.include_router(evidence_router)

Endpoints:
- `POST /api/evidence/run-scout`        : Run seed URLs, explicit URLs, or active image search
- `POST /api/evidence/import-snapshot`  : Import human-saved WeChat `.mhtml`/`.html` or local photo
                                          (supports `multipart/form-data`, `application/json`, or raw binary body)
- `GET  /api/evidence/pending-captures` : List verify-gated `mp.weixin.qq.com` URLs awaiting snapshot
"""

from __future__ import annotations

import datetime
import hmac
import re
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from .pipeline import EvidenceScoutPipeline

router = APIRouter(prefix="/api/evidence", tags=["evidence"])

ALLOWED_SNAPSHOT_EXTS = frozenset({".mhtml", ".mht", ".html", ".htm", ".jpg", ".jpeg", ".png", ".webp"})


class RunScoutRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    urls: list[str] = Field(default_factory=list)
    use_seed_file: bool = False
    seed_file: Optional[str] = None
    building_code: str = "CAMPUS"
    query: Optional[str] = None
    era: str = "2025"
    limit_per_source: int = Field(default=5, ge=1, le=30)
    use_vlm: bool = False
    attempt_level2: bool = False
    use_geocalib: bool = False


class ImportSnapshotJsonRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    file_path: str
    building_code: str = "CAMPUS"
    hint_era: str = "2025"
    license_scope: str = "public_ref"
    limit: int = Field(default=20, ge=1, le=50)
    use_vlm: bool = False
    attempt_level2: bool = False


def _is_local_request(request: Request) -> bool:
    """Match dgzx_hub/server.py local-request verification including X-Forwarded-For."""
    fwd = request.headers.get("x-forwarded-for", "").strip()
    if fwd:
        first = fwd.split(",")[0].strip()
        if first not in ("127.0.0.1", "::1", "localhost"):
            return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _check_mutation_auth(request: Request) -> None:
    """Match Hub server.py auth policy (Bearer token or localhost dashboard)."""
    state = getattr(request.app, "state", None)
    cfg = getattr(state, "settings", None) if state is not None else None
    if cfg is None:
        return

    raw_auth = request.headers.get("authorization")
    if raw_auth is None:
        raw_auth = request.headers.get("Authorization")
    if raw_auth is not None:
        parts = raw_auth.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            if hmac.compare_digest(parts[1].strip(), cfg.token):
                return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if getattr(cfg, "allow_local_dashboard", True) and _is_local_request(request):
        return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authorization: Bearer <DGZX_TOKEN> required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _pipeline_from_request(request: Request) -> EvidenceScoutPipeline:
    state = getattr(request.app, "state", None)
    cfg = getattr(state, "settings", None) if state is not None else None
    db = getattr(state, "db", None) if state is not None else None
    assets = getattr(state, "assets", None) or getattr(state, "asset_store", None) if state is not None else None

    kwargs: dict[str, Any] = {"db": db, "asset_store": assets, "sync_local_hub": True}
    if cfg is not None:
        if getattr(cfg, "evidence_dir", None):
            kwargs["evidence_root"] = Path(cfg.evidence_dir)
        if getattr(cfg, "runtime_dir", None):
            kwargs["models_dir"] = Path(cfg.runtime_dir) / "models"
        if getattr(cfg, "work_dir", None):
            kwargs["work_dir"] = Path(cfg.work_dir)
        if getattr(cfg, "repo_root", None):
            kwargs["repo_root"] = Path(cfg.repo_root)
    return EvidenceScoutPipeline(**kwargs)


async def _broadcast_event(request: Request, event_type: str, entity_id: str, payload: dict[str, Any]) -> None:
    state = getattr(request.app, "state", None)
    ws = getattr(state, "ws_manager", None) if state is not None else None
    if ws is not None and hasattr(ws, "broadcast"):
        try:
            await ws.broadcast(event_type, entity_type="evidence", entity_id=entity_id, payload=payload)
        except Exception:
            pass


def _safe_filename(name: str) -> str:
    base = Path(name or "snapshot.mhtml").name
    clean = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", base).strip("._")
    return clean or "snapshot.mhtml"


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_multipart_stdlib(content_type: str, body: bytes) -> tuple[dict[str, str], Optional[tuple[str, bytes]]]:
    """Byte-exact RFC-7578 multipart/form-data parser (safe for nested message/rfc822 .mhtml!)."""
    m_b = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.I)
    if not m_b:
        return {}, None
    boundary = (m_b.group(1) or m_b.group(2)).encode("latin-1")
    delim = b"--" + boundary
    fields: dict[str, str] = {}
    uploaded_file: Optional[tuple[str, bytes]] = None

    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        elif chunk.endswith(b"\n"):
            chunk = chunk[:-1]

        sep_idx = chunk.find(b"\r\n\r\n")
        sep_len = 4
        if sep_idx < 0:
            sep_idx = chunk.find(b"\n\n")
            sep_len = 2
        if sep_idx < 0:
            continue

        header_block = chunk[:sep_idx].decode("utf-8", errors="replace")
        payload = chunk[sep_idx + sep_len :]
        name_m = re.search(r'name="([^"]+)"', header_block)
        fname_m = re.search(r'filename="([^"]*)"', header_block)
        if fname_m and fname_m.group(1):
            uploaded_file = (fname_m.group(1), payload)
        elif name_m:
            fields[name_m.group(1)] = payload.decode("utf-8", errors="replace").strip()
    return fields, uploaded_file


@router.post("/run-scout")
async def run_scout(req: RunScoutRequest, request: Request) -> dict[str, Any]:
    """Run Evidence Scout across explicit URLs, wechat_seed_urls.txt, or active image search."""
    _check_mutation_auth(request)
    pipe = _pipeline_from_request(request)

    if req.urls:
        summary = pipe.run_urls(
            req.urls,
            building_code=req.building_code,
            hint_era=req.era,
            limit_per_url=req.limit_per_source,
            use_vlm=req.use_vlm,
            attempt_level2=req.attempt_level2,
            use_geocalib=req.use_geocalib,
        )
    elif req.query:
        summary = pipe.run_active_request(
            building_code=req.building_code,
            query=req.query,
            era=req.era,
            limit=req.limit_per_source,
            use_vlm=req.use_vlm,
            attempt_level2=req.attempt_level2,
            use_geocalib=req.use_geocalib,
        )
    elif req.use_seed_file or req.seed_file:
        summary = pipe.run_seed_file(
            Path(req.seed_file) if req.seed_file else None,
            building_filter=None if req.building_code == "CAMPUS" else req.building_code,
            limit_per_url=req.limit_per_source,
            use_vlm=req.use_vlm,
            attempt_level2=req.attempt_level2,
            use_geocalib=req.use_geocalib,
        )
    else:
        summary = pipe.run_active_request(
            building_code=req.building_code,
            query=None,
            era=req.era,
            limit=req.limit_per_source,
            use_vlm=req.use_vlm,
            attempt_level2=req.attempt_level2,
            use_geocalib=req.use_geocalib,
        )

    out = summary.model_dump()
    await _broadcast_event(
        request,
        "evidence_scout_completed",
        summary.run_id,
        {
            "run_id": summary.run_id,
            "mode": summary.mode,
            "building_code": req.building_code,
            "ingested": summary.ingested,
            "pending_human_captures": summary.pending_human_captures,
        },
    )
    return out


@router.post("/import-snapshot")
async def import_snapshot(request: Request) -> dict[str, Any]:
    """Import a human-saved WeChat .mhtml/.html snapshot or photo (multipart, JSON, or raw body)."""
    _check_mutation_auth(request)
    pipe = _pipeline_from_request(request)
    content_type = request.headers.get("content-type") or ""
    ct_low = content_type.lower()

    if "application/json" in ct_low:
        body = await request.json()
        req = ImportSnapshotJsonRequest(**body)
        snap_path = Path(req.file_path)
        if not snap_path.is_file():
            raise HTTPException(status_code=404, detail=f"Snapshot file not found: {snap_path}")
        if snap_path.suffix.lower() not in ALLOWED_SNAPSHOT_EXTS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported snapshot extension '{snap_path.suffix}'",
            )
        summary = pipe.import_snapshot(
            snap_path,
            building_code=req.building_code,
            hint_era=req.hint_era,
            license_scope=req.license_scope,
            limit=req.limit,
            use_vlm=req.use_vlm,
            attempt_level2=req.attempt_level2,
        )
        out = summary.model_dump()
        out["snapshot_saved"] = str(snap_path)
        await _broadcast_event(
            request,
            "evidence_snapshot_imported",
            summary.run_id,
            {"ingested": summary.ingested, "building_code": req.building_code, "file": snap_path.name},
        )
        return out

    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Empty request body")

    qp = request.query_params
    building_code = qp.get("building_code", "CAMPUS")
    hint_era = qp.get("hint_era", "2025")
    license_scope = qp.get("license_scope", "public_ref")
    limit = int(qp.get("limit", "20") or 20)
    use_vlm = _parse_bool(qp.get("use_vlm"), False)
    attempt_level2 = _parse_bool(qp.get("attempt_level2"), False)

    filename = qp.get("filename", "wechat_snapshot.mhtml")
    file_bytes = raw_body

    if "multipart/form-data" in ct_low:
        fields, uploaded = _parse_multipart_stdlib(content_type, raw_body)
        if uploaded is None:
            raise HTTPException(status_code=400, detail="Multipart payload missing file field")
        filename, file_bytes = uploaded
        building_code = fields.get("building_code", building_code)
        hint_era = fields.get("hint_era", hint_era)
        license_scope = fields.get("license_scope", license_scope)
        limit = int(fields.get("limit", str(limit)) or limit)
        use_vlm = _parse_bool(fields.get("use_vlm"), use_vlm)
        attempt_level2 = _parse_bool(fields.get("attempt_level2"), attempt_level2)

    safe_name = _safe_filename(filename)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_SNAPSHOT_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported snapshot file extension '{ext}'. Allowed: {sorted(ALLOWED_SNAPSHOT_EXTS)}",
        )
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded snapshot file is empty")

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = pipe.evidence_root / "inbox_snapshots" / f"{ts}_{safe_name}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(file_bytes)

    summary = pipe.import_snapshot(
        dest,
        building_code=building_code,
        hint_era=hint_era,
        license_scope=license_scope,
        limit=max(1, min(limit, 50)),
        use_vlm=use_vlm,
        attempt_level2=attempt_level2,
    )
    out = summary.model_dump()
    out["snapshot_saved"] = str(dest)
    await _broadcast_event(
        request,
        "evidence_snapshot_imported",
        summary.run_id,
        {"ingested": summary.ingested, "building_code": building_code, "file": dest.name},
    )
    return out


@router.get("/pending-captures")
def get_pending_captures(request: Request) -> dict[str, Any]:
    """List verify-gated mp.weixin.qq.com URLs waiting for human browser snapshot."""
    pipe = _pipeline_from_request(request)
    items = pipe.list_pending_captures()
    return {
        "count": len(items),
        "inbox_dir": str(pipe.evidence_root / "inbox_snapshots"),
        "pending_file": str(pipe.pending_jsonl),
        "items": items,
    }
