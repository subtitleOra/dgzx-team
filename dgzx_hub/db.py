"""Persistent SQLite storage (WAL mode) with atomic lease & fencing token control."""
from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from dgzx_hub.models import (
    AssetManifestItem,
    AssetRecord,
    AuditEventRecord,
    BuildingRecord,
    BuildingUpsertRequest,
    EvidenceCreateRequest,
    EvidenceItem,
    EvidenceRequestCreate,
    EvidenceRequestRecord,
    OverviewStats,
    SubmissionCreateRequest,
    SubmissionRecord,
    SubmissionReviewRequest,
    TaskClaimRequest,
    TaskCompleteRequest,
    TaskCreateRequest,
    TaskHeartbeatRequest,
    TaskRecord,
    WorkerHeartbeatRequest,
    WorkerRecord,
    WorkerRegisterRequest,
)


class NotFoundError(Exception):
    """Raised when a requested database entity does not exist."""


class LeaseConflictError(Exception):
    """Raised when a lease fencing token is expired, superseded, or mismatched."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: Optional[datetime] = None) -> str:
    value = dt or utc_now()
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _jload(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _expand_capabilities(caps: list[str]) -> set[str]:
    """Expand stage and tool capability aliases so heterogeneous workers match cleanly."""
    normalized = {c.strip().lower() for c in caps if c and c.strip()}
    expanded = set(normalized)
    if normalized & {"codex", "gpt-6.3-astra", "astra", "astra_builder"}:
        expanded.update({"astra_model", "blind_critic", "codex", "astra"})
    if "blender" in normalized:
        expanded.update({"diagnose_render", "geometry_fit", "blender"})
    if normalized & {"evidence", "wechat", "wechat_mp", "web_search"}:
        expanded.add("evidence_scout")
    if "astra_model" in normalized:
        expanded.update({"codex", "blender", "astra"})
    if "diagnose_render" in normalized:
        expanded.add("blender")
    if "geometry_fit" in normalized:
        expanded.add("python")
    if "blind_critic" in normalized:
        expanded.update({"codex", "astra"})
    return expanded


def _worker_matches_task(worker_caps: list[str], stage: str, req_caps: list[str]) -> bool:
    if not worker_caps:
        return True
    expanded = _expand_capabilities(worker_caps)
    if "*" in expanded or "all" in expanded:
        return True
    effective_req = {c.strip().lower() for c in req_caps if c and c.strip()}
    if not effective_req:
        effective_req = {stage.strip().lower()}
    return effective_req.issubset(expanded)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS buildings (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL DEFAULT '',
    zone TEXT NOT NULL DEFAULT '北区',
    status TEXT NOT NULL DEFAULT 'pending',
    coverage_pct REAL NOT NULL DEFAULT 0.0,
    target_era TEXT NOT NULL DEFAULT '2025',
    description TEXT NOT NULL DEFAULT '',
    polygon_json TEXT NOT NULL DEFAULT '[]',
    label_pos_json TEXT NOT NULL DEFAULT '[]',
    world_bbox_json TEXT,
    base_z REAL,
    fitted_z REAL,
    datum_shift_m REAL,
    datum_warning TEXT,
    holdout_median_m REAL,
    holdout_p90_m REAL,
    blender_objects_json TEXT NOT NULL DEFAULT '[]',
    camera_refs_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    gpu_name TEXT NOT NULL DEFAULT '',
    vram_gb REAL NOT NULL DEFAULT 0.0,
    model_name TEXT NOT NULL DEFAULT 'gpt-6.3-astra',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'online',
    current_task_id TEXT,
    tasks_completed INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    registered_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    code TEXT,
    building_code TEXT NOT NULL,
    stage TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'pending',
    required_capabilities_json TEXT NOT NULL DEFAULT '[]',
    payload_json TEXT NOT NULL DEFAULT '{}',
    assigned_worker_id TEXT,
    lease_token TEXT,
    lease_expires_at TEXT,
    progress_pct REAL NOT NULL DEFAULT 0.0,
    progress_message TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    result_json TEXT,
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON tasks(status, priority DESC, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_building ON tasks(building_code);
CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(status, lease_expires_at);

CREATE TABLE IF NOT EXISTS assets (
    sha256 TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'generic',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_items (
    id TEXT PRIMARY KEY,
    building_code TEXT NOT NULL,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    article_title TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    era TEXT NOT NULL DEFAULT '2025',
    era_label TEXT NOT NULL DEFAULT '2025 现状',
    campus_verified INTEGER NOT NULL DEFAULT 0,
    campus_confidence REAL NOT NULL DEFAULT 0.0,
    campus_notes TEXT NOT NULL DEFAULT '',
    official_biz TEXT,
    level INTEGER NOT NULL DEFAULT 1,
    privacy_sanitized INTEGER NOT NULL DEFAULT 1,
    faces_blurred INTEGER NOT NULL DEFAULT 0,
    plates_blurred INTEGER NOT NULL DEFAULT 0,
    asset_sha256 TEXT,
    camera_pose_json TEXT,
    caption TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evidence_building ON evidence_items(building_code);
CREATE INDEX IF NOT EXISTS idx_evidence_sha ON evidence_items(asset_sha256);

CREATE TABLE IF NOT EXISTS evidence_requests (
    id TEXT PRIMARY KEY,
    building_code TEXT NOT NULL,
    query TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    gap_type TEXT NOT NULL DEFAULT 'missing_viewpoint',
    target_views_json TEXT NOT NULL DEFAULT '[]',
    target_era TEXT NOT NULL DEFAULT '2025',
    need_level2_pose INTEGER NOT NULL DEFAULT 0,
    requested_by TEXT NOT NULL DEFAULT 'dashboard',
    source_task_id TEXT,
    scout_task_id TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    matched_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
    id TEXT PRIMARY KEY,
    building_code TEXT NOT NULL,
    task_id TEXT,
    worker_id TEXT,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    baseline_id TEXT NOT NULL DEFAULT 'pilot-03-5a679b9a',
    branch_or_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    critic_verdict TEXT NOT NULL DEFAULT 'PENDING',
    critic_score REAL,
    critic_defects_json TEXT NOT NULL DEFAULT '[]',
    critic_report_json TEXT NOT NULL DEFAULT '{}',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    diagnostic_asset_sha256 TEXT,
    artifact_assets_json TEXT NOT NULL DEFAULT '[]',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    reviewer TEXT,
    review_note TEXT,
    reviewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_submissions_building ON submissions(building_code);
CREATE INDEX IF NOT EXISTS idx_submissions_status ON submissions(status);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(id DESC);
"""


class HubDB:
    """Thread-safe SQLite database layer with WAL mode and atomic fencing."""

    def __init__(self, db_path: Path, worker_offline_seconds: int = 60, default_lease_seconds: int = 120):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.worker_offline_seconds = worker_offline_seconds
        self.default_lease_seconds = default_lease_seconds
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Audit helpers
    # ------------------------------------------------------------------

    def _insert_audit(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        entity_type: str,
        entity_id: str,
        actor: str = "system",
        summary: str = "",
        payload: Optional[dict[str, Any]] = None,
        now_iso: Optional[str] = None,
    ) -> AuditEventRecord:
        ts = now_iso or iso_utc()
        cur = conn.execute(
            """
            INSERT INTO audit_events (event_type, entity_type, entity_id, actor, summary, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (event_type, entity_type, entity_id, actor, summary, _jdump(payload or {}), ts),
        )
        return AuditEventRecord(
            id=int(cur.lastrowid),
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor,
            summary=summary,
            payload=payload or {},
            created_at=ts,
        )

    def record_audit(
        self,
        event_type: str,
        entity_type: str,
        entity_id: str,
        actor: str = "system",
        summary: str = "",
        payload: Optional[dict[str, Any]] = None,
    ) -> AuditEventRecord:
        with self._write_tx() as conn:
            return self._insert_audit(conn, event_type, entity_type, entity_id, actor, summary, payload)

    def list_audit_events(self, limit: int = 30) -> list[AuditEventRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            AuditEventRecord(
                id=r["id"],
                event_type=r["event_type"],
                entity_type=r["entity_type"],
                entity_id=r["entity_id"],
                actor=r["actor"],
                summary=r["summary"],
                payload=_jload(r["payload_json"], {}),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def has_github_delivery(self, delivery_id: str) -> bool:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM audit_events WHERE event_type = 'github_webhook' AND entity_id = ? LIMIT 1",
                (delivery_id,),
            ).fetchone()
            return row is not None

    # ------------------------------------------------------------------
    # Staleness Reaper (expired leases + offline workers)
    # ------------------------------------------------------------------

    def _reap_in_tx(self, conn: sqlite3.Connection, now: Optional[datetime] = None) -> list[AuditEventRecord]:
        now_dt = now or utc_now()
        now_iso = iso_utc(now_dt)
        cutoff_iso = iso_utc(now_dt - timedelta(seconds=self.worker_offline_seconds))
        events: list[AuditEventRecord] = []

        # 1. Reclaim expired task leases
        expired_tasks = conn.execute(
            """
            SELECT id, code, building_code, stage, assigned_worker_id, attempt, max_attempts
            FROM tasks
            WHERE status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
            """,
            (now_iso,),
        ).fetchall()

        for row in expired_tasks:
            task_id = row["id"]
            prev_worker = row["assigned_worker_id"]
            exhausted = row["attempt"] >= row["max_attempts"]
            new_status = "blocked" if exhausted else "pending"
            msg = (
                f"Lease expired after {row['attempt']}/{row['max_attempts']} attempts"
                if exhausted
                else f"Lease expired (prev worker {prev_worker}); returned to queue"
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, assigned_worker_id = NULL, lease_token = NULL,
                    lease_expires_at = NULL, progress_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, msg, now_iso, task_id),
            )
            if prev_worker:
                conn.execute(
                    """
                    UPDATE workers
                    SET current_task_id = NULL,
                        status = CASE WHEN status = 'working' THEN 'online' ELSE status END
                    WHERE worker_id = ? AND current_task_id = ?
                    """,
                    (prev_worker, task_id),
                )
            events.append(
                self._insert_audit(
                    conn,
                    "task_lease_exhausted" if exhausted else "task_lease_reclaimed",
                    "task",
                    task_id,
                    actor="reaper",
                    summary=f"{row['code'] or task_id}: {msg}",
                    payload={
                        "task_id": task_id,
                        "building_code": row["building_code"],
                        "stage": row["stage"],
                        "previous_worker_id": prev_worker,
                        "new_status": new_status,
                        "attempt": row["attempt"],
                    },
                    now_iso=now_iso,
                )
            )

        # 2. Mark stale workers offline (> worker_offline_seconds since last_seen_at)
        stale_workers = conn.execute(
            """
            SELECT worker_id, name, current_task_id
            FROM workers
            WHERE status != 'offline' AND last_seen_at <= ?
            """,
            (cutoff_iso,),
        ).fetchall()

        for w in stale_workers:
            wid = w["worker_id"]
            conn.execute(
                "UPDATE workers SET status = 'offline', current_task_id = NULL WHERE worker_id = ?",
                (wid,),
            )
            events.append(
                self._insert_audit(
                    conn,
                    "worker_offline",
                    "worker",
                    wid,
                    actor="reaper",
                    summary=f"Worker {w['name']} ({wid}) marked offline after >{self.worker_offline_seconds}s silence",
                    payload={"worker_id": wid, "name": w["name"]},
                    now_iso=now_iso,
                )
            )

        return events

    def reap_stale(self, now: Optional[datetime] = None) -> list[AuditEventRecord]:
        with self._write_tx() as conn:
            return self._reap_in_tx(conn, now=now)

    # ------------------------------------------------------------------
    # Buildings
    # ------------------------------------------------------------------

    def _row_to_building(self, conn: sqlite3.Connection, row: sqlite3.Row) -> BuildingRecord:
        code = row["code"]
        ev_stats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN campus_verified = 1 THEN 1 ELSE 0 END) AS verified
            FROM evidence_items WHERE building_code = ?
            """,
            (code,),
        ).fetchone()
        t_stats = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
                SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done
            FROM tasks WHERE building_code = ?
            """,
            (code,),
        ).fetchone()
        active_row = conn.execute(
            """
            SELECT t.assigned_worker_id, w.name AS worker_name
            FROM tasks t
            LEFT JOIN workers w ON w.worker_id = t.assigned_worker_id
            WHERE t.building_code = ? AND t.status = 'running'
            ORDER BY t.updated_at DESC LIMIT 1
            """,
            (code,),
        ).fetchone()

        poly = _jload(row["polygon_json"], [])
        label_pos = _jload(row["label_pos_json"], [])
        if not label_pos and poly:
            xs = [pt[0] for pt in poly]
            ys = [pt[1] for pt in poly]
            label_pos = [round(sum(xs) / len(xs), 2), round(sum(ys) / len(ys), 2)]

        return BuildingRecord(
            code=code,
            name=row["name"],
            short_name=row["short_name"] or row["name"],
            zone=row["zone"],
            status=row["status"],
            coverage_pct=float(row["coverage_pct"]),
            target_era=row["target_era"],
            description=row["description"],
            polygon=poly,
            label_pos=label_pos,
            world_bbox=_jload(row["world_bbox_json"], None),
            base_z=row["base_z"],
            fitted_z=row["fitted_z"],
            datum_shift_m=row["datum_shift_m"],
            datum_warning=row["datum_warning"],
            holdout_median_m=row["holdout_median_m"],
            holdout_p90_m=row["holdout_p90_m"],
            blender_objects=_jload(row["blender_objects_json"], []),
            camera_refs=_jload(row["camera_refs_json"], []),
            metrics=_jload(row["metrics_json"], {}),
            active_worker_id=active_row["assigned_worker_id"] if active_row else None,
            active_worker_name=active_row["worker_name"] if active_row else None,
            evidence_count=int(ev_stats["total"] or 0),
            evidence_verified_count=int(ev_stats["verified"] or 0),
            tasks_pending=int(t_stats["pending"] or 0),
            tasks_running=int(t_stats["running"] or 0),
            tasks_done=int(t_stats["done"] or 0),
            updated_at=row["updated_at"],
        )

    def list_buildings(self) -> list[BuildingRecord]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM buildings ORDER BY code ASC").fetchall()
            return [self._row_to_building(conn, r) for r in rows]

    def get_building(self, code: str) -> Optional[BuildingRecord]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM buildings WHERE code = ?", (code,)).fetchone()
            return self._row_to_building(conn, row) if row else None

    def upsert_building(
        self, req: BuildingUpsertRequest, actor: str = "system", emit_audit: bool = True
    ) -> BuildingRecord:
        now_iso = iso_utc()
        label_pos = req.label_pos
        if not label_pos and req.polygon:
            xs = [pt[0] for pt in req.polygon]
            ys = [pt[1] for pt in req.polygon]
            label_pos = [round(sum(xs) / len(xs), 2), round(sum(ys) / len(ys), 2)]

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO buildings (
                    code, name, short_name, zone, status, coverage_pct, target_era,
                    description, polygon_json, label_pos_json, world_bbox_json,
                    base_z, fitted_z, datum_shift_m, datum_warning,
                    holdout_median_m, holdout_p90_m, blender_objects_json,
                    camera_refs_json, metrics_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    short_name = excluded.short_name,
                    zone = excluded.zone,
                    status = excluded.status,
                    coverage_pct = excluded.coverage_pct,
                    target_era = excluded.target_era,
                    description = excluded.description,
                    polygon_json = excluded.polygon_json,
                    label_pos_json = excluded.label_pos_json,
                    world_bbox_json = excluded.world_bbox_json,
                    base_z = excluded.base_z,
                    fitted_z = excluded.fitted_z,
                    datum_shift_m = excluded.datum_shift_m,
                    datum_warning = excluded.datum_warning,
                    holdout_median_m = excluded.holdout_median_m,
                    holdout_p90_m = excluded.holdout_p90_m,
                    blender_objects_json = excluded.blender_objects_json,
                    camera_refs_json = excluded.camera_refs_json,
                    metrics_json = excluded.metrics_json,
                    updated_at = excluded.updated_at
                """,
                (
                    req.code,
                    req.name,
                    req.short_name or req.name,
                    req.zone,
                    req.status,
                    req.coverage_pct,
                    req.target_era,
                    req.description,
                    _jdump(req.polygon),
                    _jdump(label_pos or []),
                    _jdump(req.world_bbox) if req.world_bbox is not None else None,
                    req.base_z,
                    req.fitted_z,
                    req.datum_shift_m,
                    req.datum_warning,
                    req.holdout_median_m,
                    req.holdout_p90_m,
                    _jdump(req.blender_objects),
                    _jdump(req.camera_refs),
                    _jdump(req.metrics),
                    now_iso,
                ),
            )
            if emit_audit:
                self._insert_audit(
                    conn,
                    "building_upserted",
                    "building",
                    req.code,
                    actor=actor,
                    summary=f"Building {req.code} ({req.name}) updated [{req.status}, {req.coverage_pct:.0f}%]",
                    payload={"code": req.code, "status": req.status, "coverage_pct": req.coverage_pct},
                    now_iso=now_iso,
                )
            row = conn.execute("SELECT * FROM buildings WHERE code = ?", (req.code,)).fetchone()
            return self._row_to_building(conn, row)

    # ------------------------------------------------------------------
    # Workers
    # ------------------------------------------------------------------

    def _row_to_worker(self, conn: sqlite3.Connection, row: sqlite3.Row) -> WorkerRecord:
        task_title = None
        lease_exp = None
        if row["current_task_id"]:
            trow = conn.execute(
                "SELECT title, lease_expires_at FROM tasks WHERE id = ?",
                (row["current_task_id"],),
            ).fetchone()
            if trow:
                task_title = trow["title"]
                lease_exp = trow["lease_expires_at"]
        return WorkerRecord(
            worker_id=row["worker_id"],
            name=row["name"],
            hostname=row["hostname"],
            gpu_name=row["gpu_name"],
            vram_gb=float(row["vram_gb"]),
            model_name=row["model_name"],
            capabilities=_jload(row["capabilities_json"], []),
            status=row["status"],
            current_task_id=row["current_task_id"],
            current_task_title=task_title,
            current_lease_expires_at=lease_exp,
            tasks_completed=int(row["tasks_completed"]),
            metadata=_jload(row["metadata_json"], {}),
            registered_at=row["registered_at"],
            last_seen_at=row["last_seen_at"],
        )

    def register_worker(self, req: WorkerRegisterRequest) -> WorkerRecord:
        now_iso = iso_utc()
        wid = req.worker_id or req.name or f"worker-{secrets.token_hex(4)}"
        with self._write_tx() as conn:
            existing = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (wid,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE workers
                    SET name = ?, hostname = ?, gpu_name = ?, vram_gb = ?,
                        model_name = ?, capabilities_json = ?,
                        status = CASE WHEN current_task_id IS NOT NULL THEN 'working' ELSE 'online' END,
                        metadata_json = ?, last_seen_at = ?
                    WHERE worker_id = ?
                    """,
                    (
                        req.name or wid,
                        req.hostname,
                        req.gpu_name,
                        req.vram_gb,
                        req.model_name,
                        _jdump(req.capabilities),
                        _jdump(req.metadata),
                        now_iso,
                        wid,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO workers (
                        worker_id, name, hostname, gpu_name, vram_gb, model_name,
                        capabilities_json, status, current_task_id, tasks_completed,
                        metadata_json, registered_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'online', NULL, 0, ?, ?, ?)
                    """,
                    (
                        wid,
                        req.name or wid,
                        req.hostname,
                        req.gpu_name,
                        req.vram_gb,
                        req.model_name,
                        _jdump(req.capabilities),
                        _jdump(req.metadata),
                        now_iso,
                        now_iso,
                    ),
                )
            self._insert_audit(
                conn,
                "worker_registered",
                "worker",
                wid,
                actor=wid,
                summary=f"Worker {req.name or wid} online ({req.gpu_name or 'CPU'}, {req.model_name})",
                payload={
                    "worker_id": wid,
                    "gpu_name": req.gpu_name,
                    "vram_gb": req.vram_gb,
                    "model_name": req.model_name,
                    "capabilities": req.capabilities,
                },
                now_iso=now_iso,
            )
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (wid,)).fetchone()
            return self._row_to_worker(conn, row)

    def heartbeat_worker(self, worker_id: str, req: WorkerHeartbeatRequest) -> WorkerRecord:
        now_iso = iso_utc()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            if not row:
                raise NotFoundError(f"Worker {worker_id} not found")
            if "current_task_id" in req.model_fields_set:
                next_task_id = req.current_task_id
            elif req.status in ("online", "offline"):
                next_task_id = None
            else:
                next_task_id = row["current_task_id"]

            new_status = req.status
            if not new_status:
                new_status = "working" if next_task_id else "online"
            if new_status in ("online", "offline"):
                next_task_id = None

            caps_json = _jdump(req.capabilities) if req.capabilities is not None else row["capabilities_json"]
            meta_json = _jdump(req.metadata) if req.metadata is not None else row["metadata_json"]
            conn.execute(
                """
                UPDATE workers
                SET status = ?,
                    gpu_name = COALESCE(?, gpu_name),
                    vram_gb = COALESCE(?, vram_gb),
                    model_name = COALESCE(?, model_name),
                    capabilities_json = ?,
                    current_task_id = ?,
                    metadata_json = ?,
                    last_seen_at = ?
                WHERE worker_id = ?
                """,
                (
                    new_status,
                    req.gpu_name,
                    req.vram_gb,
                    req.model_name,
                    caps_json,
                    next_task_id,
                    meta_json,
                    now_iso,
                    worker_id,
                ),
            )
            updated = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            return self._row_to_worker(conn, updated)

    def list_workers(self) -> list[WorkerRecord]:
        self.reap_stale()
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workers
                ORDER BY CASE status WHEN 'working' THEN 0 WHEN 'online' THEN 1 ELSE 2 END,
                         last_seen_at DESC
                """
            ).fetchall()
            return [self._row_to_worker(conn, r) for r in rows]

    # ------------------------------------------------------------------
    # Tasks & Atomic Lease Fencing
    # ------------------------------------------------------------------

    def _row_to_task(self, row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            id=row["id"],
            code=row["code"],
            building_code=row["building_code"],
            stage=row["stage"],
            title=row["title"],
            description=row["description"],
            priority=int(row["priority"]),
            status=row["status"],
            required_capabilities=_jload(row["required_capabilities_json"], []),
            payload=_jload(row["payload_json"], {}),
            assigned_worker_id=row["assigned_worker_id"],
            lease_expires_at=row["lease_expires_at"],
            progress_pct=float(row["progress_pct"]),
            progress_message=row["progress_message"],
            attempt=int(row["attempt"]),
            max_attempts=int(row["max_attempts"]),
            result=_jload(row["result_json"], None),
            artifacts=_jload(row["artifacts_json"], []),
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    def _insert_task_in_tx(
        self,
        conn: sqlite3.Connection,
        req: TaskCreateRequest,
        now_iso: Optional[str] = None,
        emit_audit: bool = True,
    ) -> TaskRecord:
        ts = now_iso or iso_utc()
        task_id = req.id or f"task_{uuid.uuid4().hex[:12]}"
        req_caps = req.required_capabilities if req.required_capabilities else [req.stage]
        conn.execute(
            """
            INSERT INTO tasks (
                id, code, building_code, stage, title, description, priority, status,
                required_capabilities_json, payload_json, assigned_worker_id,
                lease_token, lease_expires_at, progress_pct, progress_message,
                attempt, max_attempts, result_json, artifacts_json, created_by,
                created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL, NULL, NULL, 0.0, '', 0, ?, NULL, '[]', ?, ?, ?, NULL)
            """,
            (
                task_id,
                req.code,
                req.building_code,
                req.stage,
                req.title or f"{req.building_code} · {req.stage}",
                req.description,
                req.priority,
                _jdump(req_caps),
                _jdump(req.payload),
                req.max_attempts,
                req.created_by,
                ts,
                ts,
            ),
        )
        if emit_audit:
            self._insert_audit(
                conn,
                "task_created",
                "task",
                task_id,
                actor=req.created_by,
                summary=f"Created [{req.stage}] {req.title} ({req.building_code})",
                payload={
                    "task_id": task_id,
                    "code": req.code,
                    "building_code": req.building_code,
                    "stage": req.stage,
                    "priority": req.priority,
                },
                now_iso=ts,
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def create_task(self, req: TaskCreateRequest, emit_audit: bool = True) -> TaskRecord:
        with self._write_tx() as conn:
            return self._insert_task_in_tx(conn, req, emit_audit=emit_audit)

    def ensure_seed_task(self, req: TaskCreateRequest) -> TaskRecord:
        """Idempotently insert a seeded task if its ID does not already exist."""
        assert req.id, "Seeded task must specify deterministic id"
        with self._write_tx() as conn:
            existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (req.id,)).fetchone()
            if existing:
                return self._row_to_task(existing)
            return self._insert_task_in_tx(conn, req, emit_audit=False)

    def list_tasks(
        self,
        building_code: Optional[str] = None,
        status: Optional[str] = None,
        stage: Optional[str] = None,
    ) -> list[TaskRecord]:
        self.reap_stale()
        clauses = []
        params: list[Any] = []
        if building_code:
            clauses.append("building_code = ?")
            params.append(building_code)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM tasks {where}
                ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'blocked' THEN 2 ELSE 3 END,
                         priority DESC, created_at ASC
                """,
                params,
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def _build_asset_manifest(
        self, conn: sqlite3.Connection, building_code: str, payload: dict[str, Any]
    ) -> list[AssetManifestItem]:
        shas: list[str] = []
        for key in ("asset_sha256", "diagnostic_asset_sha256"):
            v = payload.get(key)
            if isinstance(v, str) and len(v) == 64:
                shas.append(v)
        for list_key in ("asset_sha256s", "reference_assets"):
            items = payload.get(list_key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and len(item) == 64:
                        shas.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("sha256"), str):
                        shas.append(item["sha256"])

        ev_rows = conn.execute(
            """
            SELECT asset_sha256 FROM evidence_items
            WHERE building_code = ? AND asset_sha256 IS NOT NULL AND asset_sha256 != ''
            ORDER BY campus_verified DESC, level DESC, created_at DESC LIMIT 20
            """,
            (building_code,),
        ).fetchall()
        for r in ev_rows:
            shas.append(r["asset_sha256"])

        unique_shas = list(dict.fromkeys(shas))
        if not unique_shas:
            return []
        placeholders = ",".join("?" for _ in unique_shas)
        rows = conn.execute(
            f"SELECT * FROM assets WHERE sha256 IN ({placeholders})", unique_shas
        ).fetchall()
        by_sha = {r["sha256"]: r for r in rows}
        manifest: list[AssetManifestItem] = []
        for sha in unique_shas:
            r = by_sha.get(sha)
            if r:
                manifest.append(
                    AssetManifestItem(
                        sha256=r["sha256"],
                        filename=r["filename"],
                        content_type=r["content_type"],
                        size_bytes=int(r["size_bytes"]),
                        kind=r["kind"],
                        url=f"/api/assets/{r['sha256']}",
                    )
                )
        return manifest

    def claim_task(
        self, req: TaskClaimRequest, now: Optional[datetime] = None
    ) -> tuple[Optional[TaskRecord], Optional[str], Optional[str], list[AssetManifestItem], list[AuditEventRecord]]:
        now_dt = now or utc_now()
        now_iso = iso_utc(now_dt)
        lease_ttl = req.lease_seconds or self.default_lease_seconds
        lease_exp = iso_utc(now_dt + timedelta(seconds=lease_ttl))

        with self._write_tx() as conn:
            events = self._reap_in_tx(conn, now=now_dt)

            # Ensure worker exists & update heartbeat
            wrow = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (req.worker_id,)).fetchone()
            if wrow:
                conn.execute(
                    "UPDATE workers SET last_seen_at = ?, status = CASE WHEN status = 'offline' THEN 'online' ELSE status END WHERE worker_id = ?",
                    (now_iso, req.worker_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO workers (
                        worker_id, name, capabilities_json, status, registered_at, last_seen_at
                    ) VALUES (?, ?, ?, 'online', ?, ?)
                    """,
                    (req.worker_id, req.worker_id, _jdump(req.capabilities), now_iso, now_iso),
                )

            pending_rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'pending'
                ORDER BY priority DESC, created_at ASC
                """
            ).fetchall()

            chosen: Optional[sqlite3.Row] = None
            for row in pending_rows:
                req_caps = _jload(row["required_capabilities_json"], [])
                if _worker_matches_task(req.capabilities, row["stage"], req_caps):
                    chosen = row
                    break

            if chosen is None:
                return None, None, None, [], events

            task_id = chosen["id"]
            lease_token = secrets.token_urlsafe(32)
            new_attempt = int(chosen["attempt"]) + 1

            conn.execute(
                """
                UPDATE tasks
                SET status = 'running',
                    assigned_worker_id = ?,
                    lease_token = ?,
                    lease_expires_at = ?,
                    attempt = ?,
                    progress_pct = 0.0,
                    progress_message = 'Claimed by worker',
                    updated_at = ?
                WHERE id = ?
                """,
                (req.worker_id, lease_token, lease_exp, new_attempt, now_iso, task_id),
            )
            conn.execute(
                """
                UPDATE workers
                SET status = 'working', current_task_id = ?, last_seen_at = ?
                WHERE worker_id = ?
                """,
                (task_id, now_iso, req.worker_id),
            )
            events.append(
                self._insert_audit(
                    conn,
                    "task_claimed",
                    "task",
                    task_id,
                    actor=req.worker_id,
                    summary=f"{req.worker_id} claimed {chosen['code'] or task_id} [{chosen['stage']}] (attempt {new_attempt})",
                    payload={
                        "task_id": task_id,
                        "worker_id": req.worker_id,
                        "building_code": chosen["building_code"],
                        "stage": chosen["stage"],
                        "attempt": new_attempt,
                        "lease_expires_at": lease_exp,
                    },
                    now_iso=now_iso,
                )
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            payload = _jload(updated["payload_json"], {})
            manifest = self._build_asset_manifest(conn, updated["building_code"], payload)
            return self._row_to_task(updated), lease_token, lease_exp, manifest, events

    def heartbeat_task(
        self, task_id: str, req: TaskHeartbeatRequest, now: Optional[datetime] = None
    ) -> tuple[TaskRecord, list[AuditEventRecord]]:
        now_dt = now or utc_now()
        now_iso = iso_utc(now_dt)
        extend = req.extend_seconds or self.default_lease_seconds
        new_exp = iso_utc(now_dt + timedelta(seconds=extend))

        with self._write_tx() as conn:
            events = self._reap_in_tx(conn, now=now_dt)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise NotFoundError(f"Task {task_id} not found")
            if row["status"] != "running":
                raise LeaseConflictError(f"Task {task_id} is not running (status={row['status']})")
            if row["assigned_worker_id"] != req.worker_id:
                raise LeaseConflictError(f"Task {task_id} is owned by another worker")
            stored_token = row["lease_token"] or ""
            if not stored_token or not hmac.compare_digest(stored_token, req.lease_token):
                raise LeaseConflictError("Invalid or superseded lease_token")
            if row["lease_expires_at"] and row["lease_expires_at"] <= now_iso:
                raise LeaseConflictError("Lease has already expired")

            new_pct = req.progress_pct if req.progress_pct is not None else float(row["progress_pct"])
            new_msg = req.message if req.message is not None else row["progress_message"]
            conn.execute(
                """
                UPDATE tasks
                SET lease_expires_at = ?, progress_pct = ?, progress_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_exp, new_pct, new_msg, now_iso, task_id),
            )
            conn.execute(
                "UPDATE workers SET status = 'working', current_task_id = ?, last_seen_at = ? WHERE worker_id = ?",
                (task_id, now_iso, req.worker_id),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated), events

    def complete_task(
        self, task_id: str, req: TaskCompleteRequest, now: Optional[datetime] = None
    ) -> tuple[TaskRecord, list[str], list[str], list[AuditEventRecord]]:
        now_dt = now or utc_now()
        now_iso = iso_utc(now_dt)

        status_map = {
            "done": "done",
            "completed": "done",
            "success": "done",
            "failed": "failed",
            "error": "failed",
            "blocked": "blocked",
            "needs_evidence": "blocked",
            "need_evidence": "blocked",
        }
        final_status = status_map.get(req.status.strip().lower(), "done")

        with self._write_tx() as conn:
            events = self._reap_in_tx(conn, now=now_dt)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise NotFoundError(f"Task {task_id} not found")
            if row["status"] != "running":
                raise LeaseConflictError(
                    f"Task {task_id} cannot be completed in status '{row['status']}' (lease expired or already completed)"
                )
            if row["assigned_worker_id"] != req.worker_id:
                raise LeaseConflictError(f"Task {task_id} is leased to another worker")
            stored_token = row["lease_token"] or ""
            if not stored_token or not hmac.compare_digest(stored_token, req.lease_token):
                raise LeaseConflictError("Invalid or superseded lease_token")
            if row["lease_expires_at"] and row["lease_expires_at"] <= now_iso:
                raise LeaseConflictError("Lease expired before completion")

            pct = 100.0 if final_status == "done" else float(row["progress_pct"])
            msg = (
                req.result.get("summary")
                or req.result.get("message")
                or f"Completed with status {final_status}"
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    result_json = ?,
                    artifacts_json = ?,
                    progress_pct = ?,
                    progress_message = ?,
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?,
                    completed_at = ?
                WHERE id = ?
                """,
                (
                    final_status,
                    _jdump(req.result),
                    _jdump(req.artifacts),
                    pct,
                    str(msg)[:400],
                    now_iso,
                    now_iso,
                    task_id,
                ),
            )
            conn.execute(
                """
                UPDATE workers
                SET current_task_id = NULL,
                    status = 'online',
                    last_seen_at = ?,
                    tasks_completed = tasks_completed + ?
                WHERE worker_id = ?
                """,
                (now_iso, 1 if final_status == "done" else 0, req.worker_id),
            )

            events.append(
                self._insert_audit(
                    conn,
                    "task_completed",
                    "task",
                    task_id,
                    actor=req.worker_id,
                    summary=f"{req.worker_id} finished {row['code'] or task_id} [{row['stage']}] -> {final_status}",
                    payload={
                        "task_id": task_id,
                        "building_code": row["building_code"],
                        "stage": row["stage"],
                        "status": final_status,
                        "artifacts_count": len(req.artifacts),
                    },
                    now_iso=now_iso,
                )
            )

            # Auto-create evidence requests & queued evidence_scout tasks
            created_ev_req_ids: list[str] = []
            created_followup_ids: list[str] = []
            for raw_er in req.evidence_requests:
                if not isinstance(raw_er, dict):
                    continue
                er_payload = dict(raw_er)
                er_payload.setdefault("building_code", row["building_code"])
                er_payload.setdefault("requested_by", req.worker_id)
                er_payload.setdefault("task_id", task_id)
                er_model = EvidenceRequestCreate.model_validate(er_payload)
                er_rec, scout_task = self._create_evidence_request_in_tx(conn, er_model, now_iso=now_iso)
                created_ev_req_ids.append(er_rec.id)
                created_followup_ids.append(scout_task.id)

            # Optional explicit follow-up tasks
            for raw_ft in req.follow_up_tasks:
                if not isinstance(raw_ft, dict):
                    continue
                ft_payload = dict(raw_ft)
                ft_payload.setdefault("building_code", row["building_code"])
                ft_payload.setdefault("created_by", req.worker_id)
                ft_model = TaskCreateRequest.model_validate(ft_payload)
                ft_rec = self._insert_task_in_tx(conn, ft_model, now_iso=now_iso, emit_audit=True)
                created_followup_ids.append(ft_rec.id)

            # Optional building metric updates
            b_metrics = req.building_metrics
            if b_metrics is None and isinstance(req.result, dict) and isinstance(req.result.get("building_metrics"), dict):
                b_metrics = req.result["building_metrics"]
            if b_metrics:
                b_row = conn.execute("SELECT * FROM buildings WHERE code = ?", (row["building_code"],)).fetchone()
                if b_row:
                    merged_metrics = _jload(b_row["metrics_json"], {})
                    merged_metrics.update(b_metrics)
                    conn.execute(
                        """
                        UPDATE buildings
                        SET coverage_pct = COALESCE(?, coverage_pct),
                            status = COALESCE(?, status),
                            fitted_z = COALESCE(?, fitted_z),
                            datum_shift_m = COALESCE(?, datum_shift_m),
                            datum_warning = COALESCE(?, datum_warning),
                            holdout_median_m = COALESCE(?, holdout_median_m),
                            holdout_p90_m = COALESCE(?, holdout_p90_m),
                            metrics_json = ?,
                            updated_at = ?
                        WHERE code = ?
                        """,
                        (
                            b_metrics.get("coverage_pct"),
                            b_metrics.get("status"),
                            b_metrics.get("fitted_z"),
                            b_metrics.get("datum_shift_m"),
                            b_metrics.get("datum_warning"),
                            b_metrics.get("holdout_median_m"),
                            b_metrics.get("holdout_p90_m"),
                            _jdump(merged_metrics),
                            now_iso,
                            row["building_code"],
                        ),
                    )

            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated), created_ev_req_ids, created_followup_ids, events

    # ------------------------------------------------------------------
    # Assets metadata
    # ------------------------------------------------------------------

    def upsert_asset(
        self,
        sha256: str,
        size_bytes: int,
        content_type: str,
        filename: str,
        kind: str = "generic",
        metadata: Optional[dict[str, Any]] = None,
    ) -> tuple[AssetRecord, bool]:
        now_iso = iso_utc()
        with self._write_tx() as conn:
            existing = conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchone()
            dedup = existing is not None
            if not existing:
                conn.execute(
                    """
                    INSERT INTO assets (sha256, size_bytes, content_type, filename, kind, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sha256, size_bytes, content_type, filename, kind, _jdump(metadata or {}), now_iso),
                )
            row = conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchone()
            return (
                AssetRecord(
                    sha256=row["sha256"],
                    size_bytes=int(row["size_bytes"]),
                    content_type=row["content_type"],
                    filename=row["filename"],
                    url=f"/api/assets/{row['sha256']}",
                    kind=row["kind"],
                    deduplicated=dedup,
                    metadata=_jload(row["metadata_json"], {}),
                    created_at=row["created_at"],
                ),
                dedup,
            )

    def get_asset_meta(self, sha256: str) -> Optional[AssetRecord]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchone()
            if not row:
                return None
            return AssetRecord(
                sha256=row["sha256"],
                size_bytes=int(row["size_bytes"]),
                content_type=row["content_type"],
                filename=row["filename"],
                url=f"/api/assets/{row['sha256']}",
                kind=row["kind"],
                deduplicated=False,
                metadata=_jload(row["metadata_json"], {}),
                created_at=row["created_at"],
            )

    # ------------------------------------------------------------------
    # Evidence Items & Active Evidence Requests
    # ------------------------------------------------------------------

    def _row_to_evidence(self, row: sqlite3.Row) -> EvidenceItem:
        sha = row["asset_sha256"]
        return EvidenceItem(
            id=row["id"],
            building_code=row["building_code"],
            title=row["title"],
            source_type=row["source_type"],
            source_name=row["source_name"],
            source_url=row["source_url"],
            article_title=row["article_title"],
            published_at=row["published_at"],
            era=row["era"],
            era_label=row["era_label"],
            campus_verified=bool(row["campus_verified"]),
            campus_confidence=float(row["campus_confidence"]),
            campus_notes=row["campus_notes"],
            official_biz=row["official_biz"],
            level=int(row["level"]),
            privacy_sanitized=bool(row["privacy_sanitized"]),
            faces_blurred=int(row["faces_blurred"]),
            plates_blurred=int(row["plates_blurred"]),
            asset_sha256=sha,
            thumbnail_url=f"/api/assets/{sha}" if sha else None,
            camera_pose=_jload(row["camera_pose_json"], None),
            caption=row["caption"],
            tags=_jload(row["tags_json"], []),
            metadata=_jload(row["metadata_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def upsert_evidence(
        self, req: EvidenceCreateRequest, actor: str = "system", emit_audit: bool = True
    ) -> EvidenceItem:
        now_iso = iso_utc()
        era_label = req.era_label
        if not era_label:
            if "2025" in req.era:
                era_label = "2025 现状"
            elif "2026" in req.era:
                era_label = "2026 近期实拍"
            elif req.era in ("historical", "pre-2021") or (req.era.isdigit() and int(req.era) < 2021):
                era_label = "历史旧照"
            else:
                era_label = f"{req.era} 参考"

        with self._write_tx() as conn:
            ev_id = req.id
            if not ev_id and req.asset_sha256:
                dup = conn.execute(
                    "SELECT id FROM evidence_items WHERE asset_sha256 = ? AND building_code = ? LIMIT 1",
                    (req.asset_sha256, req.building_code),
                ).fetchone()
                if dup:
                    ev_id = dup["id"]
            if not ev_id and req.source_url:
                dup = conn.execute(
                    "SELECT id FROM evidence_items WHERE source_url = ? AND title = ? LIMIT 1",
                    (req.source_url, req.title),
                ).fetchone()
                if dup:
                    ev_id = dup["id"]
            if not ev_id:
                ev_id = f"ev_{uuid.uuid4().hex[:12]}"

            conn.execute(
                """
                INSERT INTO evidence_items (
                    id, building_code, title, source_type, source_name, source_url,
                    article_title, published_at, era, era_label, campus_verified,
                    campus_confidence, campus_notes, official_biz, level,
                    privacy_sanitized, faces_blurred, plates_blurred, asset_sha256,
                    camera_pose_json, caption, tags_json, metadata_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    building_code = excluded.building_code,
                    title = excluded.title,
                    source_type = excluded.source_type,
                    source_name = excluded.source_name,
                    source_url = excluded.source_url,
                    article_title = excluded.article_title,
                    published_at = excluded.published_at,
                    era = excluded.era,
                    era_label = excluded.era_label,
                    campus_verified = excluded.campus_verified,
                    campus_confidence = excluded.campus_confidence,
                    campus_notes = excluded.campus_notes,
                    official_biz = excluded.official_biz,
                    level = excluded.level,
                    privacy_sanitized = excluded.privacy_sanitized,
                    faces_blurred = excluded.faces_blurred,
                    plates_blurred = excluded.plates_blurred,
                    asset_sha256 = COALESCE(excluded.asset_sha256, evidence_items.asset_sha256),
                    camera_pose_json = COALESCE(excluded.camera_pose_json, evidence_items.camera_pose_json),
                    caption = excluded.caption,
                    tags_json = excluded.tags_json,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    ev_id,
                    req.building_code,
                    req.title or "Evidence Item",
                    req.source_type,
                    req.source_name,
                    req.source_url,
                    req.article_title,
                    req.published_at,
                    req.era,
                    era_label,
                    1 if req.campus_verified else 0,
                    req.campus_confidence,
                    req.campus_notes,
                    req.official_biz,
                    req.level,
                    1 if req.privacy_sanitized else 0,
                    req.faces_blurred,
                    req.plates_blurred,
                    req.asset_sha256,
                    _jdump(req.camera_pose) if req.camera_pose is not None else None,
                    req.caption,
                    _jdump(req.tags),
                    _jdump(req.metadata),
                    now_iso,
                    now_iso,
                ),
            )
            if emit_audit:
                self._insert_audit(
                    conn,
                    "evidence_ingested",
                    "evidence",
                    ev_id,
                    actor=actor,
                    summary=f"Evidence [{req.source_type}] {req.title} ({req.building_code}, L{req.level})",
                    payload={
                        "id": ev_id,
                        "building_code": req.building_code,
                        "source_type": req.source_type,
                        "campus_verified": req.campus_verified,
                        "level": req.level,
                        "asset_sha256": req.asset_sha256,
                    },
                    now_iso=now_iso,
                )
            row = conn.execute("SELECT * FROM evidence_items WHERE id = ?", (ev_id,)).fetchone()
            return self._row_to_evidence(row)

    def list_evidence(
        self,
        building_code: Optional[str] = None,
        era: Optional[str] = None,
        campus_verified: Optional[bool] = None,
        level: Optional[int] = None,
        source_type: Optional[str] = None,
    ) -> list[EvidenceItem]:
        clauses = []
        params: list[Any] = []
        if building_code:
            clauses.append("building_code = ?")
            params.append(building_code)
        if era:
            clauses.append("era = ?")
            params.append(era)
        if campus_verified is not None:
            clauses.append("campus_verified = ?")
            params.append(1 if campus_verified else 0)
        if level is not None:
            clauses.append("level = ?")
            params.append(level)
        if source_type:
            clauses.append("source_type = ?")
            params.append(source_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM evidence_items {where}
                ORDER BY campus_verified DESC, level DESC, updated_at DESC
                """,
                params,
            ).fetchall()
            return [self._row_to_evidence(r) for r in rows]

    def _row_to_evidence_request(self, row: sqlite3.Row) -> EvidenceRequestRecord:
        return EvidenceRequestRecord(
            id=row["id"],
            building_code=row["building_code"],
            query=row["query"],
            reason=row["reason"],
            gap_type=row["gap_type"],
            target_views=_jload(row["target_views_json"], []),
            target_era=row["target_era"],
            need_level2_pose=bool(row["need_level2_pose"]),
            requested_by=row["requested_by"],
            source_task_id=row["source_task_id"],
            scout_task_id=row["scout_task_id"],
            status=row["status"],
            matched_evidence_ids=_jload(row["matched_evidence_ids_json"], []),
            metadata=_jload(row["metadata_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _create_evidence_request_in_tx(
        self, conn: sqlite3.Connection, req: EvidenceRequestCreate, now_iso: Optional[str] = None
    ) -> tuple[EvidenceRequestRecord, TaskRecord]:
        ts = now_iso or iso_utc()
        er_id = f"evreq_{uuid.uuid4().hex[:10]}"
        query = req.query or f"东莞中学 莞城本部 {req.building_code} 2025 实拍"
        scout_task = self._insert_task_in_tx(
            conn,
            TaskCreateRequest(
                building_code=req.building_code,
                stage="evidence_scout",
                title=f"按需补证 · {req.building_code}: {query[:48]}",
                description=req.reason or f"主动触发全网/公众号补证检索（目标年代 {req.target_era}）",
                priority=req.priority,
                required_capabilities=["evidence_scout"],
                payload={
                    "mode": "active_request",
                    "evidence_request_id": er_id,
                    "building_code": req.building_code,
                    "query": query,
                    "suggested_queries_zh": req.suggested_queries_zh or [query],
                    "reason": req.reason,
                    "gap_type": req.gap_type,
                    "target_views": req.target_views,
                    "target_era": req.target_era,
                    "need_level2_pose": req.need_level2_pose,
                },
                created_by=req.requested_by,
            ),
            now_iso=ts,
            emit_audit=True,
        )
        conn.execute(
            """
            INSERT INTO evidence_requests (
                id, building_code, query, reason, gap_type, target_views_json,
                target_era, need_level2_pose, requested_by, source_task_id,
                scout_task_id, status, matched_evidence_ids_json, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', '[]', '{}', ?, ?)
            """,
            (
                er_id,
                req.building_code,
                query,
                req.reason,
                req.gap_type,
                _jdump(req.target_views),
                req.target_era,
                1 if req.need_level2_pose else 0,
                req.requested_by,
                req.task_id,
                scout_task.id,
                ts,
                ts,
            ),
        )
        self._insert_audit(
            conn,
            "evidence_requested",
            "evidence_request",
            er_id,
            actor=req.requested_by,
            summary=f"Evidence request queued for {req.building_code}: {query[:60]}",
            payload={
                "request_id": er_id,
                "scout_task_id": scout_task.id,
                "building_code": req.building_code,
                "query": query,
            },
            now_iso=ts,
        )
        row = conn.execute("SELECT * FROM evidence_requests WHERE id = ?", (er_id,)).fetchone()
        return self._row_to_evidence_request(row), scout_task

    def create_evidence_request(self, req: EvidenceRequestCreate) -> tuple[EvidenceRequestRecord, TaskRecord]:
        with self._write_tx() as conn:
            return self._create_evidence_request_in_tx(conn, req)

    def list_evidence_requests(self, building_code: Optional[str] = None) -> list[EvidenceRequestRecord]:
        with self._read_conn() as conn:
            if building_code:
                rows = conn.execute(
                    "SELECT * FROM evidence_requests WHERE building_code = ? ORDER BY created_at DESC",
                    (building_code,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM evidence_requests ORDER BY created_at DESC").fetchall()
            return [self._row_to_evidence_request(r) for r in rows]

    # ------------------------------------------------------------------
    # Submissions & Review Gate
    # ------------------------------------------------------------------

    def _row_to_submission(self, row: sqlite3.Row) -> SubmissionRecord:
        diag_sha = row["diagnostic_asset_sha256"]
        return SubmissionRecord(
            id=row["id"],
            building_code=row["building_code"],
            task_id=row["task_id"],
            worker_id=row["worker_id"],
            title=row["title"],
            summary=row["summary"],
            baseline_id=row["baseline_id"],
            branch_or_path=row["branch_or_path"],
            status=row["status"],
            critic_verdict=row["critic_verdict"],
            critic_score=row["critic_score"],
            critic_defects=_jload(row["critic_defects_json"], []),
            critic_report=_jload(row["critic_report_json"], {}),
            metrics=_jload(row["metrics_json"], {}),
            diagnostic_asset_sha256=diag_sha,
            diagnostic_image_url=f"/api/assets/{diag_sha}" if diag_sha else None,
            artifact_assets=_jload(row["artifact_assets_json"], []),
            evidence_ids=_jload(row["evidence_ids_json"], []),
            reviewer=row["reviewer"],
            review_note=row["review_note"],
            reviewed_at=row["reviewed_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_submission(
        self,
        req: SubmissionCreateRequest,
        default_baseline_id: str = "pilot-03-5a679b9a",
        emit_audit: bool = True,
    ) -> SubmissionRecord:
        now_iso = iso_utc()
        sub_id = req.id or f"sub_{uuid.uuid4().hex[:10]}"
        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO submissions (
                    id, building_code, task_id, worker_id, title, summary, baseline_id,
                    branch_or_path, status, critic_verdict, critic_score,
                    critic_defects_json, critic_report_json, metrics_json,
                    diagnostic_asset_sha256, artifact_assets_json, evidence_ids_json,
                    reviewer, review_note, reviewed_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    summary = excluded.summary,
                    critic_verdict = excluded.critic_verdict,
                    critic_score = excluded.critic_score,
                    critic_defects_json = excluded.critic_defects_json,
                    critic_report_json = excluded.critic_report_json,
                    metrics_json = excluded.metrics_json,
                    diagnostic_asset_sha256 = COALESCE(excluded.diagnostic_asset_sha256, submissions.diagnostic_asset_sha256),
                    artifact_assets_json = excluded.artifact_assets_json,
                    evidence_ids_json = excluded.evidence_ids_json,
                    updated_at = excluded.updated_at
                """,
                (
                    sub_id,
                    req.building_code,
                    req.task_id,
                    req.worker_id,
                    req.title,
                    req.summary,
                    req.baseline_id or default_baseline_id,
                    req.branch_or_path,
                    req.critic_verdict,
                    req.critic_score,
                    _jdump(req.critic_defects),
                    _jdump(req.critic_report),
                    _jdump(req.metrics),
                    req.diagnostic_asset_sha256,
                    _jdump(req.artifact_assets),
                    _jdump(req.evidence_ids),
                    now_iso,
                    now_iso,
                ),
            )
            if emit_audit:
                self._insert_audit(
                    conn,
                    "submission_created",
                    "submission",
                    sub_id,
                    actor=req.worker_id or "system",
                    summary=f"Candidate {sub_id} for {req.building_code}: {req.title} [Critic: {req.critic_verdict}]",
                    payload={
                        "submission_id": sub_id,
                        "building_code": req.building_code,
                        "critic_verdict": req.critic_verdict,
                    },
                    now_iso=now_iso,
                )
            row = conn.execute("SELECT * FROM submissions WHERE id = ?", (sub_id,)).fetchone()
            return self._row_to_submission(row)

    def ensure_seed_submission(
        self, req: SubmissionCreateRequest, default_baseline_id: str = "pilot-03-5a679b9a"
    ) -> SubmissionRecord:
        assert req.id, "Seeded submission requires deterministic id"
        with self._read_conn() as conn:
            existing = conn.execute("SELECT * FROM submissions WHERE id = ?", (req.id,)).fetchone()
            if existing:
                return self._row_to_submission(existing)
        return self.create_submission(req, default_baseline_id=default_baseline_id, emit_audit=False)

    def list_submissions(
        self, building_code: Optional[str] = None, status: Optional[str] = None
    ) -> list[SubmissionRecord]:
        clauses = []
        params: list[Any] = []
        if building_code:
            clauses.append("building_code = ?")
            params.append(building_code)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM submissions {where}
                ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC
                """,
                params,
            ).fetchall()
            return [self._row_to_submission(r) for r in rows]

    def review_submission(self, submission_id: str, req: SubmissionReviewRequest) -> SubmissionRecord:
        now_iso = iso_utc()
        new_status = "approved" if req.decision == "approve" else "rejected"
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
            if not row:
                raise NotFoundError(f"Submission {submission_id} not found")
            conn.execute(
                """
                UPDATE submissions
                SET status = ?, reviewer = ?, review_note = ?, reviewed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, req.reviewer, req.note, now_iso, now_iso, submission_id),
            )
            if new_status == "approved":
                conn.execute(
                    "UPDATE buildings SET status = 'verified', updated_at = ? WHERE code = ?",
                    (now_iso, row["building_code"]),
                )
            self._insert_audit(
                conn,
                "submission_reviewed",
                "submission",
                submission_id,
                actor=req.reviewer,
                summary=f"{req.reviewer} {new_status} submission {submission_id} ({row['building_code']})",
                payload={
                    "submission_id": submission_id,
                    "building_code": row["building_code"],
                    "decision": req.decision,
                    "status": new_status,
                    "note": req.note,
                },
                now_iso=now_iso,
            )
            updated = conn.execute("SELECT * FROM submissions WHERE id = ?", (submission_id,)).fetchone()
            return self._row_to_submission(updated)

    # ------------------------------------------------------------------
    # Overview Stats
    # ------------------------------------------------------------------

    def get_overview_stats(self) -> OverviewStats:
        self.reap_stale()
        with self._read_conn() as conn:
            b = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(AVG(coverage_pct), 0.0) AS avg_cov FROM buildings"
            ).fetchone()
            t = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
                    SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done,
                    SUM(CASE WHEN status IN ('blocked', 'failed') THEN 1 ELSE 0 END) AS blocked
                FROM tasks
                """
            ).fetchone()
            w = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status IN ('online', 'working') THEN 1 ELSE 0 END) AS online
                FROM workers
                """
            ).fetchone()
            e = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN campus_verified = 1 THEN 1 ELSE 0 END) AS verified
                FROM evidence_items
                """
            ).fetchone()
            s = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved
                FROM submissions
                """
            ).fetchone()
        return OverviewStats(
            buildings_total=int(b["total"] or 0),
            tasks_pending=int(t["pending"] or 0),
            tasks_running=int(t["running"] or 0),
            tasks_done=int(t["done"] or 0),
            tasks_blocked=int(t["blocked"] or 0),
            workers_online=int(w["online"] or 0),
            workers_total=int(w["total"] or 0),
            evidence_total=int(e["total"] or 0),
            evidence_verified=int(e["verified"] or 0),
            submissions_pending=int(s["pending"] or 0),
            submissions_approved=int(s["approved"] or 0),
            avg_coverage_pct=round(float(b["avg_cov"] or 0.0), 1),
        )
