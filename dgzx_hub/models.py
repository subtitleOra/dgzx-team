"""Pydantic v2 request and response models for DGZX Collaboration Hub API."""
from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator


# ---------------------------------------------------------------------------
# Health & Overview
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    repo_root: str
    codex_exe: Optional[str] = None
    blender_exe: Optional[str] = None
    pycolmap_available: bool = False
    data_ready: bool = False
    revision: list[str] = Field(default_factory=list)
    work_dir: Optional[str] = None
    pilot_blend: Optional[str] = None
    allow_local_dashboard: bool = True
    is_dev_token: bool = False


class OverviewStats(BaseModel):
    buildings_total: int = 0
    tasks_pending: int = 0
    tasks_running: int = 0
    tasks_done: int = 0
    tasks_blocked: int = 0
    workers_online: int = 0
    workers_total: int = 0
    evidence_total: int = 0
    evidence_verified: int = 0
    submissions_pending: int = 0
    submissions_approved: int = 0
    avg_coverage_pct: float = 0.0


class AuditEventRecord(BaseModel):
    id: int
    event_type: str
    entity_type: str
    entity_id: str
    actor: str = "system"
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str


# ---------------------------------------------------------------------------
# Buildings
# ---------------------------------------------------------------------------


class BuildingUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    short_name: Optional[str] = None
    zone: str = "北区"
    status: str = "pending"
    coverage_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    target_era: str = "2025"
    description: str = ""
    polygon: list[list[float]] = Field(default_factory=list)
    label_pos: Optional[list[float]] = None
    world_bbox: Optional[dict[str, float]] = None
    base_z: Optional[float] = None
    fitted_z: Optional[float] = None
    datum_shift_m: Optional[float] = None
    datum_warning: Optional[str] = None
    holdout_median_m: Optional[float] = None
    holdout_p90_m: Optional[float] = None
    blender_objects: list[str] = Field(default_factory=list)
    camera_refs: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class BuildingRecord(BaseModel):
    code: str
    name: str
    short_name: str = ""
    zone: str = "北区"
    status: str = "pending"
    coverage_pct: float = 0.0
    target_era: str = "2025"
    description: str = ""
    polygon: list[list[float]] = Field(default_factory=list)
    label_pos: list[float] = Field(default_factory=list)
    world_bbox: Optional[dict[str, float]] = None
    base_z: Optional[float] = None
    fitted_z: Optional[float] = None
    datum_shift_m: Optional[float] = None
    datum_warning: Optional[str] = None
    holdout_median_m: Optional[float] = None
    holdout_p90_m: Optional[float] = None
    blender_objects: list[str] = Field(default_factory=list)
    camera_refs: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    active_worker_id: Optional[str] = None
    active_worker_name: Optional[str] = None
    evidence_count: int = 0
    evidence_verified_count: int = 0
    tasks_pending: int = 0
    tasks_running: int = 0
    tasks_done: int = 0
    updated_at: str


class OverviewResponse(BaseModel):
    campus_name: str = "东莞中学 · 莞城本部"
    baseline_year: int = 2025
    baseline_id: str = "pilot-03-5a679b9a"
    datum_summary: dict[str, Any] = Field(default_factory=dict)
    map_bounds: dict[str, Any] = Field(default_factory=dict)
    stats: OverviewStats
    buildings: list[BuildingRecord] = Field(default_factory=list)
    recent_events: list[AuditEventRecord] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------


class AssetRecord(BaseModel):
    sha256: str
    size_bytes: int
    content_type: str
    filename: str
    url: str
    kind: str = "generic"
    deduplicated: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class AssetManifestItem(BaseModel):
    sha256: str
    filename: str
    content_type: str
    size_bytes: int
    kind: str = "generic"
    url: str


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------


class WorkerRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    worker_id: Optional[str] = None
    name: Optional[str] = None
    hostname: str = ""
    gpu_name: str = ""
    vram_gb: float = 0.0
    model_name: str = "gpt-6.3-astra"
    capabilities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _ensure_identity(self) -> "WorkerRegisterRequest":
        if not self.worker_id and not self.name:
            raise ValueError("Either worker_id or name must be provided")
        if not self.worker_id:
            self.worker_id = self.name
        if not self.name:
            self.name = self.worker_id
        return self


class WorkerHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: Optional[str] = None
    gpu_name: Optional[str] = None
    vram_gb: Optional[float] = None
    model_name: Optional[str] = None
    capabilities: Optional[list[str]] = None
    current_task_id: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None


class WorkerRecord(BaseModel):
    worker_id: str
    name: str
    hostname: str = ""
    gpu_name: str = ""
    vram_gb: float = 0.0
    model_name: str = "gpt-6.3-astra"
    capabilities: list[str] = Field(default_factory=list)
    status: str = "online"
    current_task_id: Optional[str] = None
    current_task_title: Optional[str] = None
    current_lease_expires_at: Optional[str] = None
    tasks_completed: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)
    registered_at: str
    last_seen_at: str


# ---------------------------------------------------------------------------
# Tasks & Leasing
# ---------------------------------------------------------------------------


class TaskCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    code: Optional[str] = None
    building_code: str = Field(..., min_length=1, max_length=64)
    stage: str = Field(..., min_length=1, max_length=64)
    title: Optional[str] = None
    description: str = ""
    priority: int = Field(default=50, ge=0, le=1000)
    required_capabilities: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(default=3, ge=1, le=20)
    created_by: str = "dashboard"

    @model_validator(mode="after")
    def _fill_title(self) -> "TaskCreateRequest":
        if not self.title:
            self.title = f"{self.building_code} · {self.stage}"
        return self


class TaskRecord(BaseModel):
    id: str
    code: Optional[str] = None
    building_code: str
    stage: str
    title: str
    description: str = ""
    priority: int = 50
    status: str = "pending"
    required_capabilities: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)
    assigned_worker_id: Optional[str] = None
    lease_expires_at: Optional[str] = None
    progress_pct: float = 0.0
    progress_message: str = ""
    attempt: int = 0
    max_attempts: int = 3
    result: Optional[dict[str, Any]] = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    created_by: str = "system"
    created_at: str
    updated_at: str
    completed_at: Optional[str] = None


class TaskClaimRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    worker_id: str = Field(..., min_length=1, max_length=128)
    capabilities: list[str] = Field(default_factory=list)
    lease_seconds: Optional[int] = Field(default=None, ge=5, le=3600)
    revision: Optional[list[str]] = None


class TaskClaimResponse(BaseModel):
    task: Optional[TaskRecord] = None
    lease_token: Optional[str] = None
    lease_expires_at: Optional[str] = None
    asset_manifest: list[AssetManifestItem] = Field(default_factory=list)
    revision: list[str] = Field(default_factory=list)


class TaskHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    worker_id: str = Field(..., min_length=1, max_length=128)
    lease_token: str = Field(..., min_length=8)
    progress_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    message: Optional[str] = None
    extend_seconds: Optional[int] = Field(default=None, ge=5, le=3600)


class TaskHeartbeatResponse(BaseModel):
    ok: bool = True
    task_id: str
    lease_expires_at: str
    progress_pct: float = 0.0
    progress_message: str = ""


class TaskCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    worker_id: str = Field(..., min_length=1, max_length=128)
    lease_token: str = Field(..., min_length=8)
    status: str = "done"
    result: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    evidence_requests: list[dict[str, Any]] = Field(default_factory=list)
    building_metrics: Optional[dict[str, Any]] = None
    follow_up_tasks: list[dict[str, Any]] = Field(default_factory=list)


class TaskCompleteResponse(BaseModel):
    ok: bool = True
    task: TaskRecord
    created_evidence_requests: list[str] = Field(default_factory=list)
    created_follow_up_tasks: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Evidence & Active Evidence Seeking
# ---------------------------------------------------------------------------


class EvidenceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    building_code: str = "CAMPUS"
    title: str = ""
    source_type: str = "web_search"  # aerial | wechat_mp | web_search | alumni_upload | official_doc
    source_name: str = ""
    source_url: str = ""
    article_title: str = ""
    published_at: Optional[str] = None
    era: str = "2025"
    era_label: Optional[str] = None
    campus_verified: bool = False
    campus_confidence: float = 0.0
    campus_notes: str = ""
    official_biz: Optional[str] = None
    level: int = Field(default=1, ge=1, le=2)
    privacy_sanitized: bool = True
    faces_blurred: int = 0
    plates_blurred: int = 0
    asset_sha256: Optional[str] = None
    local_path: Optional[str] = None
    camera_pose: Optional[dict[str, Any]] = None
    caption: str = ""
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_nested_evidence_meta(cls, data: Any) -> Any:
        """Accept both flat API payloads and nested `evidence_meta.json` records."""
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if "evidence_id" in out and not out.get("id"):
            out["id"] = out["evidence_id"]

        source = out.get("source")
        if isinstance(source, dict):
            track = source.get("track", "")
            track_map = {
                "wechat_seed": "wechat_mp",
                "wechat_snapshot": "wechat_mp",
                "web_reprint": "web_search",
                "web_image_search": "web_search",
                "alumni_local": "alumni_upload",
            }
            if track and "source_type" not in out:
                out["source_type"] = track_map.get(track, track)
            out.setdefault("source_url", source.get("page_url") or source.get("image_url") or "")
            out.setdefault("article_title", source.get("article_title") or "")
            out.setdefault("published_at", source.get("publish_time_iso"))
            out.setdefault("caption", source.get("surrounding_caption") or "")
            wechat = source.get("wechat")
            if isinstance(wechat, dict):
                out.setdefault("official_biz", wechat.get("biz"))
                out.setdefault("source_name", wechat.get("account_name") or "微信公众号")

        files = out.get("files")
        if isinstance(files, dict):
            if files.get("sha256") and not out.get("asset_sha256"):
                out["asset_sha256"] = files["sha256"]
            if files.get("sanitized_relpath") and not out.get("local_path"):
                out["local_path"] = files["sanitized_relpath"]

        privacy = out.get("privacy")
        if isinstance(privacy, dict):
            out.setdefault("faces_blurred", int(privacy.get("yunet_faces_blurred", 0) or 0))
            out.setdefault("plates_blurred", int(privacy.get("plates_blurred", 0) or 0))
            if "privacy_sanitized" not in out:
                out["privacy_sanitized"] = privacy.get("vlm_privacy_check") != "unblurred_face_or_plate_detected"

        verif = out.get("verification")
        if isinstance(verif, dict):
            if "campus_verified" not in out:
                out["campus_verified"] = (
                    verif.get("evidence_tier") == "verified_2025"
                    or verif.get("campus_match") in ("confirmed", "guancheng_main", True)
                )
            out.setdefault("campus_confidence", float(verif.get("confidence", 0.0) or 0.0))
            out.setdefault("campus_notes", verif.get("rationale") or "")
            btags = verif.get("building_tags")
            if isinstance(btags, list) and btags and out.get("building_code") in (None, "", "CAMPUS"):
                out["building_code"] = str(btags[0])

        loc = out.get("localization")
        if isinstance(loc, dict):
            if "level" not in out and loc.get("level") in (1, 2):
                out["level"] = int(loc["level"])
            if loc.get("extrinsics") and not out.get("camera_pose"):
                out["camera_pose"] = {
                    "method": loc.get("method"),
                    "camera_model": loc.get("camera_model"),
                    "intrinsics": loc.get("intrinsics"),
                    "extrinsics": loc.get("extrinsics"),
                    "inliers": loc.get("inliers"),
                    "reproj_rmse_px": loc.get("reproj_rmse_px"),
                    "pose_frozen": loc.get("pose_frozen", True),
                }

        if not out.get("title"):
            out["title"] = out.get("article_title") or out.get("caption")[:64] or out.get("source_url") or "Evidence Item"
        return out


class EvidenceItem(BaseModel):
    id: str
    building_code: str
    title: str
    source_type: str
    source_name: str = ""
    source_url: str = ""
    article_title: str = ""
    published_at: Optional[str] = None
    era: str = "2025"
    era_label: str = "2025 现状"
    campus_verified: bool = False
    campus_confidence: float = 0.0
    campus_notes: str = ""
    official_biz: Optional[str] = None
    level: int = 1
    privacy_sanitized: bool = True
    faces_blurred: int = 0
    plates_blurred: int = 0
    asset_sha256: Optional[str] = None
    thumbnail_url: Optional[str] = None
    camera_pose: Optional[dict[str, Any]] = None
    caption: str = ""
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class EvidenceRequestCreate(BaseModel):
    model_config = ConfigDict(extra="allow")

    building_code: str = Field(..., min_length=1, max_length=64)
    query: str = ""
    reason: str = ""
    gap_type: str = "missing_viewpoint"
    target_views: list[str] = Field(default_factory=list)
    target_era: str = "2025"
    need_level2_pose: bool = False
    suggested_queries_zh: list[str] = Field(default_factory=list)
    requested_by: str = "dashboard"
    task_id: Optional[str] = None
    priority: int = Field(default=75, ge=0, le=1000)

    @model_validator(mode="before")
    @classmethod
    def _normalize_astra_request(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if "target_building" in out and not out.get("building_code"):
            out["building_code"] = out["target_building"]
        if "requester_agent" in out and not out.get("requested_by"):
            out["requested_by"] = out["requester_agent"]
        if "requester" in out and not out.get("requested_by"):
            out["requested_by"] = out["requester"]
        if "era" in out and not out.get("target_era"):
            out["target_era"] = out["era"]
        if not out.get("query") and out.get("suggested_queries_zh"):
            queries = out["suggested_queries_zh"]
            if isinstance(queries, list) and queries:
                out["query"] = str(queries[0])
        if not out.get("reason") and out.get("required_detail_questions"):
            qs = out["required_detail_questions"]
            if isinstance(qs, list):
                out["reason"] = "；".join(str(x) for x in qs)
        return out


class EvidenceRequestRecord(BaseModel):
    id: str
    building_code: str
    query: str = ""
    reason: str = ""
    gap_type: str = "missing_viewpoint"
    target_views: list[str] = Field(default_factory=list)
    target_era: str = "2025"
    need_level2_pose: bool = False
    requested_by: str = "dashboard"
    source_task_id: Optional[str] = None
    scout_task_id: Optional[str] = None
    status: str = "queued"
    matched_evidence_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class EvidenceRequestResponse(BaseModel):
    request: EvidenceRequestRecord
    task: TaskRecord


class SeedUrlsRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    urls: list[str] = Field(..., min_length=1)
    building_code: str = "CAMPUS"
    note: str = ""
    submitted_by: str = "dashboard"


class SeedUrlsResponse(BaseModel):
    added_count: int
    total_urls: int
    urls: list[str]
    seed_file: str
    task: TaskRecord


# ---------------------------------------------------------------------------
# Submissions & Review Gate
# ---------------------------------------------------------------------------


class SubmissionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    building_code: str = Field(..., min_length=1, max_length=64)
    task_id: Optional[str] = None
    worker_id: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=256)
    summary: str = ""
    baseline_id: Optional[str] = None
    branch_or_path: str = ""
    critic_verdict: str = "PENDING"
    critic_score: Optional[float] = None
    critic_defects: list[Any] = Field(default_factory=list)
    critic_report: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    diagnostic_asset_sha256: Optional[str] = None
    artifact_assets: list[dict[str, Any]] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class SubmissionReviewRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    decision: Literal["approve", "reject"]
    reviewer: str = Field(default="maintainer", min_length=1, max_length=128)
    note: str = ""


class SubmissionRecord(BaseModel):
    id: str
    building_code: str
    task_id: Optional[str] = None
    worker_id: Optional[str] = None
    title: str
    summary: str = ""
    baseline_id: str = "pilot-03-5a679b9a"
    branch_or_path: str = ""
    status: str = "pending"
    critic_verdict: str = "PENDING"
    critic_score: Optional[float] = None
    critic_defects: list[Any] = Field(default_factory=list)
    critic_report: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    diagnostic_asset_sha256: Optional[str] = None
    diagnostic_image_url: Optional[str] = None
    artifact_assets: list[dict[str, Any]] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    reviewer: Optional[str] = None
    review_note: Optional[str] = None
    reviewed_at: Optional[str] = None
    created_at: str
    updated_at: str
