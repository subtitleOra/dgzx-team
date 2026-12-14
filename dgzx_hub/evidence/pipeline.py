"""End-to-end DGZX Evidence Scout, Sanitization, Gate & Localization orchestrator.

Callable from:
- CLI: `python -m dgzx_hub.evidence.pipeline ...`
- Resident alumni worker (`dgzx_hub/worker_cli.py`) via Python API or HTTP Hub mode
- FastAPI Hub routes (`dgzx_hub/evidence/router.py`)

Pipeline stages:
  Collect (Track 1-4) -> Sanitize (Download, SHA-256/dHash dedup, Quality gate,
  YuNet Face Blur, Plate Blur, EXIF Strip) -> Verify Gate (6.3 Astra multimodal
  or heuristic fallback) -> Localize (Level 1 default / Level 2 pycolmap+school.db
  metric pose upgrade) -> Persist (`evidence_meta.json` + Hub AssetStore + HubDB).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from . import resolve_runtime_paths
from .collectors import (
    CandidateImage,
    CollectionResult,
    collect_web_image_search,
    collect_web_reprint,
    collect_wechat_seed,
    collect_wechat_snapshot,
    parse_seed_file,
    read_pending_human_captures,
)
from .gate import VerificationVerdict, verify_with_astra
from .localize import LocalizationResult, localize_image
from .sanitize import DedupIndex, SanitizeResult, ingest_and_sanitize_candidate
from .transport import SplitTransport, domain_of


class EvidenceMetaRecord(BaseModel):
    schema_version: str = "1.0"
    evidence_id: str
    capture_batch_id: str
    source: dict[str, Any]
    files: dict[str, Any]
    privacy: dict[str, Any]
    verification: dict[str, Any]
    localization: dict[str, Any]
    binding: dict[str, Any]
    hub_sync: dict[str, Any] = Field(default_factory=dict)


class ScoutRunSummary(BaseModel):
    run_id: str
    mode: str
    started_at: str
    finished_at: str
    sources_processed: int = 0
    candidates_found: int = 0
    ingested: int = 0
    duplicates_skipped: int = 0
    rejected_quality: int = 0
    download_failed: int = 0
    pending_human_captures: int = 0
    level2_promoted: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)
    pending_entries: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class EvidenceScoutPipeline:
    """Orchestrates compliant collection, privacy sanitization, verification, and localization."""

    def __init__(
        self,
        *,
        evidence_root: Path | None = None,
        models_dir: Path | None = None,
        work_dir: Path | None = None,
        repo_root: Path | None = None,
        hub_url: str | None = None,
        hub_token: str | None = None,
        sync_local_hub: bool = True,
        db: Any = None,
        asset_store: Any = None,
    ) -> None:
        paths = resolve_runtime_paths()
        self.repo_root = Path(repo_root) if repo_root else paths["repo_root"]
        self.evidence_root = Path(evidence_root) if evidence_root else paths["evidence_root"]
        self.models_dir = Path(models_dir) if models_dir else paths["models_dir"]
        self.work_dir = Path(work_dir) if work_dir else paths["work_dir"]
        self.hub_url = hub_url.rstrip("/") if hub_url else None
        self.hub_token = hub_token or os.environ.get("DGZX_TOKEN", "")
        self.sync_local_hub = sync_local_hub
        self._db = db
        self._asset_store = asset_store

        # Ensure standard runtime directory layout (strictly outside Git via runtime/)
        for sub in (
            self.evidence_root / "raw" / "images",
            self.evidence_root / "sanitized" / "images",
            self.evidence_root / "derived" / "poses",
            self.evidence_root / "inbox_snapshots",
            self.evidence_root / "index" / "requests",
            self.models_dir,
        ):
            sub.mkdir(parents=True, exist_ok=True)

        self.pending_jsonl = self.evidence_root / "pending_human_capture.jsonl"
        self.meta_index_path = self.evidence_root / "index" / "evidence_meta.json"
        self.dedup_index = DedupIndex(self.evidence_root / "index" / "dedup.sqlite")

    def _ensure_local_hub_handles(self) -> tuple[Any, Any]:
        if self._db is not None and self._asset_store is not None:
            return self._db, self._asset_store
        if not self.sync_local_hub:
            return None, None
        try:
            from dgzx_hub.assets import AssetStore  # type: ignore
            from dgzx_hub.config import get_settings  # type: ignore
            from dgzx_hub.db import HubDB  # type: ignore

            settings = get_settings()
            if self._db is None:
                self._db = HubDB(settings.db_path)
            if self._asset_store is None:
                self._asset_store = AssetStore(settings.assets_dir, self._db)
            return self._db, self._asset_store
        except Exception:
            return None, None

    def load_evidence_meta(self) -> dict[str, Any]:
        if not self.meta_index_path.is_file():
            return {"schema_version": "1.0", "updated_at": "", "items": {}}
        try:
            data = json.loads(self.meta_index_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), dict):
                return data
        except Exception:
            pass
        return {"schema_version": "1.0", "updated_at": "", "items": {}}

    def upsert_evidence_meta(self, record: EvidenceMetaRecord) -> None:
        catalog = self.load_evidence_meta()
        catalog["schema_version"] = "1.0"
        catalog["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        catalog["items"][record.evidence_id] = record.model_dump()
        tmp = self.meta_index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.meta_index_path)

    def _choose_holdout_split(self, building_code: str, capture_batch_id: str) -> str:
        """Reserve independent capture batches as `holdout_qa` for blind QA review."""
        catalog = self.load_evidence_meta()
        items = catalog.get("items", {})
        batches_for_building: list[str] = []
        for rec in items.values():
            binding = rec.get("binding") or {}
            b_codes = binding.get("task_codes") or []
            if building_code in b_codes:
                bid = rec.get("capture_batch_id", "")
                if bid and bid not in batches_for_building:
                    batches_for_building.append(bid)
        if capture_batch_id in batches_for_building:
            # Keep same batch in same split
            for rec in items.values():
                if rec.get("capture_batch_id") == capture_batch_id:
                    return str((rec.get("binding") or {}).get("split", "fit"))
        # Reserve every 3rd distinct capture batch as holdout_qa
        if len(batches_for_building) >= 2 and (len(batches_for_building) % 3 == 2):
            return "holdout_qa"
        return "fit"

    def _rel_path_str(self, path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = Path(path_str)
        try:
            return p.resolve().relative_to(self.evidence_root.resolve()).as_posix()
        except Exception:
            return p.as_posix()

    def _sync_record_to_hub(
        self,
        record: EvidenceMetaRecord,
        sanitized_path: Path,
        candidate: CandidateImage,
        verdict: VerificationVerdict,
        loc: LocalizationResult,
    ) -> dict[str, Any]:
        """Store ONLY the sanitized JPEG in Hub assets and upsert evidence metadata in Hub DB."""
        asset_sha256: str | None = None
        asset_url: str | None = None
        hub_evidence_id: str | None = None

        # Mode A: Remote HTTP Hub (used by alumni worker_cli.py)
        if self.hub_url:
            headers = {"Authorization": f"Bearer {self.hub_token}"} if self.hub_token else {}
            try:
                with httpx.Client(timeout=20.0, trust_env=False) as client:
                    with sanitized_path.open("rb") as fh:
                        up = client.post(
                            f"{self.hub_url}/api/assets",
                            headers=headers,
                            files={"file": (sanitized_path.name, fh, "image/jpeg")},
                            data={"kind": "evidence_sanitized"},
                        )
                    if up.status_code in (200, 201):
                        aj = up.json()
                        asset_sha256 = aj.get("sha256")
                        asset_url = aj.get("url")

                    payload = self._build_hub_evidence_payload(
                        record, candidate, verdict, loc, asset_sha256=asset_sha256
                    )
                    ev_resp = client.post(
                        f"{self.hub_url}/api/evidence",
                        headers=headers,
                        json=payload,
                    )
                    if ev_resp.status_code in (200, 201):
                        hub_evidence_id = ev_resp.json().get("id")
                    return {
                        "mode": "http",
                        "asset_sha256": asset_sha256,
                        "asset_url": asset_url,
                        "hub_evidence_id": hub_evidence_id,
                    }
            except Exception as exc:
                return {"mode": "http_error", "error": str(exc)}

        # Mode B: Local direct HubDB + AssetStore (used by FastAPI router & local CLI)
        db, asset_store = self._ensure_local_hub_handles()
        if db is None or asset_store is None:
            return {"mode": "standalone_local_only"}

        try:
            from dgzx_hub.models import EvidenceCreateRequest  # type: ignore

            asset_rec = asset_store.register_local_file(
                sanitized_path,
                filename=f"{record.evidence_id}_sanitized.jpg",
                content_type="image/jpeg",
                kind="evidence_sanitized",
                metadata={
                    "evidence_id": record.evidence_id,
                    "privacy_sanitized": True,
                    "faces_blurred": record.privacy.get("yunet_faces_blurred", 0),
                    "plates_blurred": record.privacy.get("plates_blurred", 0),
                },
            )
            asset_sha256 = asset_rec.sha256
            asset_url = asset_rec.url

            payload = self._build_hub_evidence_payload(
                record, candidate, verdict, loc, asset_sha256=asset_sha256
            )
            ev_req = EvidenceCreateRequest(**payload)
            ev_item = db.upsert_evidence(ev_req, actor="evidence-scout", emit_audit=True)
            hub_evidence_id = ev_item.id
            return {
                "mode": "local_db",
                "asset_sha256": asset_sha256,
                "asset_url": asset_url,
                "hub_evidence_id": hub_evidence_id,
            }
        except Exception as exc:
            return {"mode": "local_db_error", "error": f"{type(exc).__name__}: {exc}"}

    def _build_hub_evidence_payload(
        self,
        record: EvidenceMetaRecord,
        candidate: CandidateImage,
        verdict: VerificationVerdict,
        loc: LocalizationResult,
        *,
        asset_sha256: str | None,
    ) -> dict[str, Any]:
        track_map = {
            "wechat_seed": "wechat_mp",
            "wechat_snapshot": "wechat_mp",
            "web_reprint": "web_search",
            "web_image_search": "web_search",
            "alumni_local": "alumni_upload",
        }
        era_label_map = {
            "baseline_2025_compatible": "2025 现状",
            "construction_phase_2020_2022": "施工期历史 (2020–2022)",
            "pre_2021_demolished_old_bldg": "历史旧照 (2021年前)",
            "pre_2025_south_field_renovation": "南区改造前旧照",
            "undated_needs_check": "待核验年代",
        }
        payload = record.model_dump()
        payload.update(
            {
                "id": record.evidence_id,
                "building_code": candidate.building_code or (verdict.building_tags[0] if verdict.building_tags else "CAMPUS"),
                "title": candidate.article_title or record.evidence_id,
                "source_type": track_map.get(candidate.track, "web_search"),
                "source_name": (
                    candidate.wechat.account_name
                    if (candidate.wechat and candidate.wechat.account_name)
                    else candidate.domain
                ),
                "source_url": candidate.page_url or candidate.image_url,
                "article_title": candidate.article_title,
                "published_at": candidate.publish_time_iso,
                "era": (candidate.publish_time_iso or candidate.hint_era or "2025")[:7],
                "era_label": era_label_map.get(verdict.era_match, verdict.era_match),
                "campus_verified": verdict.campus_verified,
                "campus_confidence": verdict.confidence,
                "campus_notes": verdict.rationale,
                "official_biz": candidate.wechat.biz if candidate.wechat else None,
                "level": loc.level,
                "privacy_sanitized": True,
                "faces_blurred": record.privacy.get("yunet_faces_blurred", 0),
                "plates_blurred": record.privacy.get("plates_blurred", 0),
                "asset_sha256": asset_sha256,
                "local_path": record.files.get("sanitized_relpath"),
                "caption": candidate.surrounding_caption,
                "tags": list(dict.fromkeys([candidate.building_code, *verdict.building_tags, verdict.view_type])),
                "metadata": {
                    "era_match": verdict.era_match,
                    "evidence_tier": verdict.evidence_tier,
                    "media_authenticity": verdict.media_authenticity,
                    "split": record.binding.get("split"),
                    "capture_batch_id": record.capture_batch_id,
                    "blur_laplacian": record.files.get("blur_laplacian"),
                    "dhash64": record.files.get("dhash64"),
                    "localization_status": loc.status,
                },
            }
        )
        return payload

    def _process_candidates(
        self,
        candidates: list[CandidateImage],
        *,
        transport: SplitTransport,
        use_vlm: bool,
        attempt_level2: bool,
        use_geocalib: bool,
        summary: ScoutRunSummary,
        skip_dedup: bool = False,
    ) -> None:
        yunet_path = self.models_dir / "face_detection_yunet_2023mar.onnx"
        poses_dir = self.evidence_root / "derived" / "poses"

        for cand in candidates:
            san: SanitizeResult = ingest_and_sanitize_candidate(
                cand,
                evidence_root=self.evidence_root,
                models_dir=self.models_dir,
                transport=transport,
                dedup_index=self.dedup_index,
                skip_dedup=skip_dedup,
            )
            if not san.ok:
                if san.status in ("duplicate_exact", "duplicate_perceptual"):
                    summary.duplicates_skipped += 1
                elif san.status == "rejected_quality":
                    summary.rejected_quality += 1
                else:
                    summary.download_failed += 1
                    summary.errors.append(f"{cand.image_url[:80]} -> {san.status}: {san.reason}")
                continue

            sanitized_path = Path(san.sanitized_path or "")
            raw_path = Path(san.raw_path or "") if san.raw_path else None

            verdict = verify_with_astra(
                sanitized_path,
                cand,
                width=san.width,
                height=san.height,
                use_vlm=use_vlm,
                raw_image_path=raw_path,
                yunet_model_path=yunet_path if yunet_path.exists() else None,
            )

            loc = localize_image(
                sanitized_path,
                building_code=cand.building_code,
                view_type=verdict.view_type,
                attempt_level2=attempt_level2 and (verdict.evidence_tier != "rejected"),
                use_geocalib=use_geocalib,
                work_dir=self.work_dir,
                pose_output_dir=poses_dir,
                sha256=san.sha256,
            )
            if loc.level == 2:
                summary.level2_promoted += 1

            split = self._choose_holdout_split(cand.building_code, cand.capture_batch_id)
            record = EvidenceMetaRecord(
                evidence_id=san.evidence_id or f"EV-{(san.sha256 or '')[:12]}",
                capture_batch_id=cand.capture_batch_id,
                source={
                    "track": cand.track,
                    "page_url": cand.page_url,
                    "image_url": cand.image_url,
                    "domain": cand.domain,
                    "fetch_status": "ok",
                    "wechat": cand.wechat.model_dump() if cand.wechat else None,
                    "article_title": cand.article_title,
                    "surrounding_caption": cand.surrounding_caption,
                    "publish_time_iso": cand.publish_time_iso or san.exif_date_iso,
                    "fetched_at_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "license_scope": cand.license_scope,
                    "allow_llm_vision": cand.license_scope in ("public_ref", "alumni_authorized"),
                },
                files={
                    "raw_relpath": self._rel_path_str(san.raw_path),
                    "sanitized_relpath": self._rel_path_str(san.sanitized_path),
                    "sha256": san.sha256,
                    "dhash64": san.dhash64,
                    "width": san.width,
                    "height": san.height,
                    "original_format": san.original_format,
                    "blur_laplacian": san.blur_laplacian,
                    "soft_blur_warning": san.soft_blur_warning,
                    "exif_stripped": san.exif_stripped,
                },
                privacy={
                    "yunet_used": san.yunet_used,
                    "yunet_faces_blurred": san.faces_blurred,
                    "plates_blurred": san.plates_blurred,
                    "vlm_privacy_check": verdict.privacy_residual_risk,
                    "privacy_reblurred": verdict.privacy_reblurred,
                },
                verification=verdict.model_dump(),
                localization=loc.model_dump(),
                binding={
                    "task_codes": [cand.building_code],
                    "building_tags": verdict.building_tags,
                    "evidence_class": "imagery",
                    "split": split,
                },
            )

            hub_sync = self._sync_record_to_hub(record, sanitized_path, cand, verdict, loc)
            record.hub_sync = hub_sync
            self.upsert_evidence_meta(record)

            summary.ingested += 1
            summary.items.append(
                {
                    "evidence_id": record.evidence_id,
                    "building_code": cand.building_code,
                    "track": cand.track,
                    "title": cand.article_title[:60],
                    "size": f"{san.width}x{san.height}",
                    "blur_laplacian": san.blur_laplacian,
                    "faces_blurred": san.faces_blurred,
                    "plates_blurred": san.plates_blurred,
                    "campus_match": verdict.campus_match,
                    "era_match": verdict.era_match,
                    "evidence_tier": verdict.evidence_tier,
                    "level": loc.level,
                    "localization_status": loc.status,
                    "sanitized_path": san.sanitized_path,
                    "asset_sha256": hub_sync.get("asset_sha256"),
                    "hub_evidence_id": hub_sync.get("hub_evidence_id"),
                }
            )

    def _collect_single_url(
        self,
        transport: SplitTransport,
        url: str,
        *,
        building_code: str,
        hint_era: str,
        account: str,
        license_scope: str,
        note: str,
        limit: int,
    ) -> CollectionResult:
        dom = domain_of(url)
        if dom == "mp.weixin.qq.com" or dom.endswith(".weixin.qq.com"):
            return collect_wechat_seed(
                transport,
                url,
                pending_jsonl=self.pending_jsonl,
                building_code=building_code,
                hint_era=hint_era,
                account=account,
                license_scope=license_scope,
                note=note,
                limit=limit,
            )
        if Path(url).exists():
            return collect_wechat_snapshot(
                Path(url),
                building_code=building_code,
                hint_era=hint_era,
                license_scope=license_scope,
                limit=limit,
            )
        return collect_web_reprint(
            transport,
            url,
            building_code=building_code,
            hint_era=hint_era,
            license_scope=license_scope,
            limit=limit,
        )

    def run_urls(
        self,
        urls: list[str],
        *,
        building_code: str = "CAMPUS",
        hint_era: str = "2025",
        limit_per_url: int = 5,
        use_vlm: bool = False,
        attempt_level2: bool = False,
        use_geocalib: bool = False,
    ) -> ScoutRunSummary:
        summary = ScoutRunSummary(
            run_id="SCOUT-" + uuid.uuid4().hex[:8],
            mode="urls",
            started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            finished_at="",
        )
        with SplitTransport() as transport:
            for u in urls:
                summary.sources_processed += 1
                col = self._collect_single_url(
                    transport,
                    u,
                    building_code=building_code,
                    hint_era=hint_era,
                    account="",
                    license_scope="public_ref",
                    note="",
                    limit=limit_per_url,
                )
                summary.candidates_found += len(col.candidates)
                if col.pending_capture_entry:
                    summary.pending_human_captures += 1
                    summary.pending_entries.append(col.pending_capture_entry)
                summary.errors.extend(col.errors)
                if col.candidates:
                    self._process_candidates(
                        col.candidates,
                        transport=transport,
                        use_vlm=use_vlm,
                        attempt_level2=attempt_level2,
                        use_geocalib=use_geocalib,
                        summary=summary,
                    )
        summary.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return summary

    def run_seed_file(
        self,
        seed_path: Path | None = None,
        *,
        building_filter: str | None = None,
        limit_per_url: int = 5,
        use_vlm: bool = False,
        attempt_level2: bool = False,
        use_geocalib: bool = False,
    ) -> ScoutRunSummary:
        summary = ScoutRunSummary(
            run_id="SCOUT-" + uuid.uuid4().hex[:8],
            mode="seed_file",
            started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            finished_at="",
        )
        paths_to_read: list[Path] = []
        if seed_path is not None:
            paths_to_read.append(Path(seed_path))
        else:
            repo_seed = self.repo_root / "wechat_seed_urls.txt"
            if repo_seed.is_file():
                paths_to_read.append(repo_seed)
            try:
                from dgzx_hub.config import get_settings  # type: ignore

                cfg_seed = Path(get_settings().wechat_seed_file)
                if cfg_seed.is_file() and cfg_seed.resolve() not in {p.resolve() for p in paths_to_read}:
                    paths_to_read.append(cfg_seed)
            except Exception:
                pass

        seen_urls: set[str] = set()
        entries = []
        for sp in paths_to_read:
            for e in parse_seed_file(sp):
                if e.url not in seen_urls:
                    seen_urls.add(e.url)
                    if building_filter and e.building_code.upper() != building_filter.upper():
                        continue
                    entries.append(e)

        with SplitTransport() as transport:
            for e in entries:
                summary.sources_processed += 1
                col = self._collect_single_url(
                    transport,
                    e.url,
                    building_code=e.building_code,
                    hint_era=e.hint_era,
                    account=e.account,
                    license_scope=e.license_scope,
                    note=e.note,
                    limit=limit_per_url,
                )
                summary.candidates_found += len(col.candidates)
                if col.pending_capture_entry:
                    summary.pending_human_captures += 1
                    summary.pending_entries.append(col.pending_capture_entry)
                summary.errors.extend(col.errors)
                if col.candidates:
                    self._process_candidates(
                        col.candidates,
                        transport=transport,
                        use_vlm=use_vlm,
                        attempt_level2=attempt_level2,
                        use_geocalib=use_geocalib,
                        summary=summary,
                    )

        summary.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return summary

    def run_active_request(
        self,
        *,
        building_code: str = "CAMPUS",
        query: str | None = None,
        era: str = "2025",
        limit: int = 5,
        use_vlm: bool = False,
        attempt_level2: bool = False,
        use_geocalib: bool = False,
        request_id: str | None = None,
    ) -> ScoutRunSummary:
        req_id = request_id or ("REQ-" + uuid.uuid4().hex[:8])
        summary = ScoutRunSummary(
            run_id=req_id,
            mode="active_search",
            started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            finished_at="",
        )
        req_record = {
            "request_id": req_id,
            "schema_version": "1.0",
            "building_code": building_code,
            "query": query,
            "target_era": era,
            "limit": limit,
            "status": "searching",
            "created_at": summary.started_at,
        }
        req_file = self.evidence_root / "index" / "requests" / f"{req_id}.json"
        req_file.write_text(json.dumps(req_record, ensure_ascii=False, indent=2), encoding="utf-8")

        with SplitTransport() as transport:
            summary.sources_processed = 1
            col = collect_web_image_search(
                transport,
                building_code=building_code,
                query=query,
                era=era,
                limit=limit,
            )
            summary.candidates_found = len(col.candidates)
            summary.errors.extend(col.errors)
            if col.candidates:
                self._process_candidates(
                    col.candidates,
                    transport=transport,
                    use_vlm=use_vlm,
                    attempt_level2=attempt_level2,
                    use_geocalib=use_geocalib,
                    summary=summary,
                )

        summary.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        req_record["status"] = "fulfilled" if summary.ingested > 0 else "exhausted"
        req_record["matched_evidence_ids"] = [it["evidence_id"] for it in summary.items]
        req_record["finished_at"] = summary.finished_at
        req_file.write_text(json.dumps(req_record, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary

    def import_snapshot(
        self,
        snapshot_path: Path,
        *,
        building_code: str = "CAMPUS",
        hint_era: str = "2025",
        license_scope: str = "public_ref",
        limit: int = 20,
        use_vlm: bool = False,
        attempt_level2: bool = False,
        use_geocalib: bool = False,
        skip_dedup: bool = False,
    ) -> ScoutRunSummary:
        summary = ScoutRunSummary(
            run_id="SNAP-" + uuid.uuid4().hex[:8],
            mode="wechat_snapshot",
            started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            finished_at="",
        )
        summary.sources_processed = 1
        col = collect_wechat_snapshot(
            Path(snapshot_path),
            building_code=building_code,
            hint_era=hint_era,
            license_scope=license_scope,
            limit=limit,
        )
        summary.candidates_found = len(col.candidates)
        summary.errors.extend(col.errors)
        if col.candidates:
            with SplitTransport() as transport:
                self._process_candidates(
                    col.candidates,
                    transport=transport,
                    use_vlm=use_vlm,
                    attempt_level2=attempt_level2,
                    use_geocalib=use_geocalib,
                    summary=summary,
                    skip_dedup=skip_dedup,
                )
        summary.finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return summary

    def list_pending_captures(self) -> list[dict[str, Any]]:
        return read_pending_human_captures(self.pending_jsonl)


def _cli_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DGZX Evidence Scout, Sanitization & Localization CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_seed = sub.add_parser("seed", help="Process URLs from wechat_seed_urls.txt or explicit URLs")
    p_seed.add_argument("--seed-file", type=Path, default=None)
    p_seed.add_argument("--url", action="append", default=[])
    p_seed.add_argument("--building", default=None)
    p_seed.add_argument("--limit", type=int, default=5)
    p_seed.add_argument("--use-vlm", action="store_true")
    p_seed.add_argument("--attempt-level2", action="store_true")
    p_seed.add_argument("--hub-url", default=None)

    p_search = sub.add_parser("search", help="Run compliant active web image search for DGZX")
    p_search.add_argument("--building", default="MAIN-01")
    p_search.add_argument("--query", default=None)
    p_search.add_argument("--era", default="2025")
    p_search.add_argument("--limit", type=int, default=5)
    p_search.add_argument("--use-vlm", action="store_true")
    p_search.add_argument("--attempt-level2", action="store_true")
    p_search.add_argument("--hub-url", default=None)

    p_snap = sub.add_parser("import-snapshot", help="Import human-saved .mhtml/.html WeChat snapshot or photo")
    p_snap.add_argument("path", type=Path)
    p_snap.add_argument("--building", default="CAMPUS")
    p_snap.add_argument("--era", default="2025")
    p_snap.add_argument("--limit", type=int, default=20)
    p_snap.add_argument("--use-vlm", action="store_true")
    p_snap.add_argument("--attempt-level2", action="store_true")
    p_snap.add_argument("--hub-url", default=None)

    sub.add_parser("pending", help="List verify-gated WeChat URLs awaiting human snapshot")

    args = ap.parse_args(argv)
    hub_url = getattr(args, "hub_url", None)
    pipe = EvidenceScoutPipeline(hub_url=hub_url)

    if args.cmd == "pending":
        print(json.dumps(pipe.list_pending_captures(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "seed":
        if args.url:
            res = pipe.run_urls(
                args.url,
                building_code=args.building or "CAMPUS",
                limit_per_url=args.limit,
                use_vlm=args.use_vlm,
                attempt_level2=args.attempt_level2,
            )
        else:
            res = pipe.run_seed_file(
                args.seed_file,
                building_filter=args.building,
                limit_per_url=args.limit,
                use_vlm=args.use_vlm,
                attempt_level2=args.attempt_level2,
            )
        print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "search":
        res = pipe.run_active_request(
            building_code=args.building,
            query=args.query,
            era=args.era,
            limit=args.limit,
            use_vlm=args.use_vlm,
            attempt_level2=args.attempt_level2,
        )
        print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "import-snapshot":
        res = pipe.import_snapshot(
            args.path,
            building_code=args.building,
            hint_era=args.era,
            limit=args.limit,
            use_vlm=args.use_vlm,
            attempt_level2=args.attempt_level2,
        )
        print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
