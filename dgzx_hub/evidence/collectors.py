"""Four-track compliant reference evidence collectors for DGZX (东莞中学莞城本部).

Tracks:
1. `wechat_seed`: Live polite check of `mp.weixin.qq.com` URLs. If WeChat returns
   an anti-bot verification gate (`wappoc_appmsgcaptcha` / `环境异常`), NEVER
   bypass or solve it — immediately log to `pending_human_capture.jsonl` with
   status `awaiting_human_snapshot` and actionable browser Ctrl+S instructions.
   When article HTML (`#js_content`) is accessible, extracts `msg_title`,
   publish timestamp (`ct`), account name, `data-src` images (`mmbiz.qpic.cn`),
   and surrounding captions.
2. `wechat_snapshot`: Ingests human-saved `.mhtml` / `.mht` (via stdlib `email`
   MIME parser, 100% offline-capable!) or `.html` / `.htm` (+ sibling `_files/`)
   or direct local photos from `runtime/evidence/inbox_snapshots/`.
3. `web_reprint`: Parses allowlisted public news/reprint pages (`sohu.com`,
   `pc.nfnews.com`, `dg.gov.cn`, etc.), strictly scoping DOM extraction to main
   article body containers to skip site chrome/nav icons.
4. `web_image_search`: Compliant public image discovery via
   `image.baidu.com/search/acjson` (split-transport `prefer="proxy"`) with DGZX
   莞城本部 query expansion and obvious wrong-campus pre-filtering.
"""

from __future__ import annotations

import datetime
import email
import email.policy
import hashlib
import html as html_lib
import json
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from pydantic import BaseModel, Field

from . import OFFICIAL_WECHAT_BIZ
from .transport import SplitTransport, domain_of

# Building code -> Chinese query expansion terms for 东莞中学莞城本部
BUILDING_QUERY_TERMS: dict[str, list[str]] = {
    "MAIN-ROOF": ["新教学楼", "教学楼 航拍", "校园 航拍"],
    "MAIN-01": ["新教学楼", "教学楼", "校园建筑"],
    "MAIN_NEW": ["新教学楼", "教学楼"],
    "ROOM-01": ["新教学楼 教室", "新教学楼", "教室"],
    "GYM-01": ["体育馆", "篮球赛", "运动场"],
    "NORTH-GATE": ["校门", "北门", "东正路"],
    "SOUTH-FIELD": ["操场", "运动场", "田径场"],
    "REF-01": ["校园", "新教学楼", "体育馆"],
    "SCALE-01": ["校园", "新教学楼"],
    "CAMPUS": ["校园", "新教学楼", "体育馆"],
}

# Distractor campuses/schools excluded from web search candidates before download
WRONG_CAMPUS_KEYWORDS: tuple[str, ...] = (
    "松山湖",
    "初中部",
    "原莞城一中",
    "莞城一中",
    "东华高级中学",
    "东华中学",
    "南城学校",
    "虎门",
    "万江",
    "长安",
    "石龙",
    "大朗",
    "厚街",
    "茶山",
    "清溪",
    "凤岗",
    "塘厦",
)

# Chrome/UI/icon URL tokens excluded from article image extraction
CHROME_IMAGE_TOKENS: tuple[str, ...] = (
    "favicon",
    "avatar",
    "headimg",
    "qrcode",
    "qr_code",
    "ercode",
    "logo",
    "icon",
    "sprite",
    "badge",
    "emoji",
    "smiley",
    "loading",
    "placeholder",
    "southcn.com/public/",
    "nfwwxgzh",
    "m-nav-",
    "m_more",
    "share_",
    "wx_share",
    ".svg",
    ".gif",
    ".ico",
    "stat.php",
    "beacon",
    "pixel",
    "mmbiz_gif",
)

ALLOWLIST_REPRINT_DOMAINS: tuple[str, ...] = (
    "sohu.com",
    "nfnews.com",
    "southcn.com",
    "dg.gov.cn",
    "sun0769.com",
    "timedg.com",
    "baijiahao.baidu.com",
    "news.qq.com",
    "163.com",
    "sina.com.cn",
)


class SeedEntry(BaseModel):
    url: str
    building_code: str = "CAMPUS"
    hint_era: str = "2025"
    account: str = ""
    license_scope: str = "public_ref"
    note: str = ""
    raw_line: str = ""


class WeChatArticleMeta(BaseModel):
    biz: str | None = None
    mid: str | None = None
    idx: str | None = None
    sn: str | None = None
    account_name: str | None = None
    is_official_biz: bool = False


class CandidateImage(BaseModel):
    image_url: str
    page_url: str
    domain: str
    track: str  # wechat_seed | wechat_snapshot | web_reprint | web_image_search | alumni_local
    article_title: str = ""
    surrounding_caption: str = ""
    publish_time_iso: str | None = None
    capture_batch_id: str = ""
    building_code: str = "CAMPUS"
    hint_era: str = "2025"
    wechat: WeChatArticleMeta | None = None
    license_scope: str = "public_ref"
    width_hint: int | None = None
    height_hint: int | None = None
    referer: str | None = None
    local_source_path: str | None = None
    embedded_bytes: bytes | None = Field(default=None, exclude=True)


@dataclass
class CollectionResult:
    track: str
    source_ref: str
    status: str  # ok | awaiting_human_snapshot | empty | error | blocked
    blocked_reason: str | None = None
    article_title: str = ""
    publish_time_iso: str | None = None
    candidates: list[CandidateImage] = field(default_factory=list)
    pending_capture_entry: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)


def parse_seed_file(seed_path: Path) -> list[SeedEntry]:
    """Parse wechat_seed_urls.txt supporting both pipe-metadata and plain URL lines."""
    if not seed_path.exists():
        return []
    entries: list[SeedEntry] = []
    for raw in seed_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        url = parts[0]
        if not url:
            continue
        kv: dict[str, str] = {}
        for p in parts[1:]:
            if "=" in p:
                k, v = p.split("=", 1)
                kv[k.strip().lower()] = v.strip()
        entries.append(
            SeedEntry(
                url=url,
                building_code=kv.get("building", "CAMPUS"),
                hint_era=kv.get("hint_era", kv.get("era", "2025")),
                account=kv.get("account", ""),
                license_scope=kv.get("license", "public_ref"),
                note=kv.get("note", ""),
                raw_line=line,
            )
        )
    return entries


def parse_wechat_url_params(url: str) -> WeChatArticleMeta:
    q = parse_qs(urlparse(url).query)
    biz = (q.get("__biz") or [None])[0]
    mid = (q.get("mid") or [None])[0]
    idx = (q.get("idx") or [None])[0]
    sn = (q.get("sn") or [None])[0]
    official_name = OFFICIAL_WECHAT_BIZ.get(biz or "")
    return WeChatArticleMeta(
        biz=biz,
        mid=mid,
        idx=idx,
        sn=sn,
        account_name=official_name,
        is_official_biz=official_name is not None,
    )


def _is_chrome_or_icon_url(url: str, width_hint: int | None = None, height_hint: int | None = None) -> bool:
    low = url.lower().strip()
    if not low or low.startswith("data:") or low.startswith("javascript:"):
        return True
    if any(tok in low for tok in CHROME_IMAGE_TOKENS):
        return True
    if width_hint is not None and width_hint > 0 and width_hint < 260:
        return True
    if height_hint is not None and height_hint > 0 and height_hint < 180:
        return True
    return False


def _clean_text(s: str, max_len: int = 180) -> str:
    txt = html_lib.unescape(s or "")
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:max_len]


def _extract_iso_date_from_text(text: str) -> str | None:
    if not text:
        return None
    # ISO YYYY-MM-DD or YYYY/MM/DD
    m = re.search(r"(20[12]\d)[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Compact YYYYMMDD in image/article paths (e.g. /images03/20211121/)
    m2 = re.search(r"/(20[12]\d)(0[1-9]|1[0-2])([0-2]\d|3[01])/", text)
    if m2:
        return f"{m2.group(1)}-{m2.group(2)}-{m2.group(3)}"
    return None


def _extract_wechat_html_metadata(html_text: str, page_url: str) -> tuple[str, str | None, WeChatArticleMeta]:
    wx = parse_wechat_url_params(page_url)

    title = ""
    for pat in (
        r'var\s+msg_title\s*=\s*["\']([^"\']+)["\']',
        r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']',
        r'<h1[^>]*id=["\']activity-name["\'][^>]*>(.*?)</h1>',
        r"<title[^>]*>(.*?)</title>",
    ):
        m = re.search(pat, html_text, re.S | re.I)
        if m:
            title = _clean_text(re.sub(r"<[^>]+>", "", m.group(1)), max_len=140)
            if title:
                break

    publish_iso: str | None = None
    for pat in (
        r'var\s+ct\s*=\s*["\'](\d{9,11})["\']',
        r'create_time\s*:\s*JsDecode\(["\'](\d{9,11})["\']\)',
        r'oriCreateTime\s*=\s*["\'](\d{9,11})["\']',
        r'publish_time\s*=\s*["\'](\d{4}-\d{2}-\d{2})["\']',
    ):
        m = re.search(pat, html_text, re.I)
        if m:
            val = m.group(1)
            if val.isdigit():
                dt = datetime.datetime.fromtimestamp(int(val), tz=datetime.timezone.utc)
                publish_iso = dt.strftime("%Y-%m-%d")
            else:
                publish_iso = val
            break
    if not publish_iso:
        publish_iso = _extract_iso_date_from_text(html_text[:20000])

    for pat in (
        r'var\s+nickname\s*=\s*htmlDecode\(["\']([^"\']+)["\']\)',
        r'var\s+nickname\s*=\s*["\']([^"\']+)["\']',
        r'id=["\']js_name["\'][^>]*>\s*([^<]+)<',
    ):
        m = re.search(pat, html_text, re.S | re.I)
        if m:
            nick = _clean_text(m.group(1), max_len=60)
            if nick:
                wx.account_name = nick
                break

    if not wx.biz:
        mb = re.search(r'var\s+biz\s*=\s*["\']([^"\']+)["\']', html_text)
        if mb:
            wx.biz = mb.group(1)
            if wx.biz in OFFICIAL_WECHAT_BIZ:
                wx.is_official_biz = True
                if not wx.account_name:
                    wx.account_name = OFFICIAL_WECHAT_BIZ[wx.biz]

    return title, publish_iso, wx


class _ArticleBodyExtractor(HTMLParser):
    """Stateful stdlib HTML parser extracting images + nearby text inside a scoped container."""

    VOID_TAGS = frozenset(
        {"img", "br", "hr", "meta", "link", "input", "source", "area", "base", "col", "embed", "param", "track", "wbr"}
    )

    def __init__(
        self,
        *,
        target_ids: set[str] | None = None,
        target_class_tokens: tuple[str, ...] = (),
        target_tags: set[str] | None = None,
        require_container: bool = False,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.target_ids = target_ids or set()
        self.target_class_tokens = tuple(t.lower() for t in target_class_tokens)
        self.target_tags = target_tags or set()
        self.require_container = require_container

        self._depth = 0
        self._in_container_depth: int | None = None
        self._skip_depth: int | None = None
        self._recent_text: list[str] = []
        self._pending_after_img_idx: list[int] = []
        self.found_container = False
        self.images: list[dict[str, Any]] = []

    def _matches_container(self, tag: str, attrs_map: dict[str, str]) -> bool:
        el_id = (attrs_map.get("id") or "").strip().lower()
        el_cls = (attrs_map.get("class") or "").lower()
        if el_id and el_id in self.target_ids:
            return True
        if tag in self.target_tags:
            return True
        if self.target_class_tokens and any(tok in el_cls for tok in self.target_class_tokens):
            return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attrs_map = {k.lower(): (v or "") for k, v in attrs}
        is_void = tag_l in self.VOID_TAGS
        if not is_void:
            self._depth += 1

        if tag_l in ("script", "style", "noscript", "nav", "footer", "header"):
            if not is_void and self._skip_depth is None:
                self._skip_depth = self._depth
            return

        if self._skip_depth is not None:
            return

        if self._in_container_depth is None and self._matches_container(tag_l, attrs_map):
            self._in_container_depth = self._depth
            self.found_container = True

        active = (not self.require_container) or (self._in_container_depth is not None)
        if active and tag_l == "img":
            # Prefer data-src (WeChat lazy-loading) then data-original then src
            raw_src = (
                attrs_map.get("data-src")
                or attrs_map.get("data-original")
                or attrs_map.get("data-actualsrc")
                or attrs_map.get("src")
                or ""
            ).strip()
            if not raw_src:
                return
            w_hint = _parse_int(attrs_map.get("data-w") or attrs_map.get("width"))
            h_hint = _parse_int(attrs_map.get("data-h") or attrs_map.get("height"))
            alt = _clean_text(attrs_map.get("alt") or attrs_map.get("title") or "", max_len=120)
            prev_caption = _clean_text(" ".join(self._recent_text[-3:]), max_len=160)
            idx = len(self.images)
            self.images.append(
                {
                    "src": raw_src,
                    "fallback_src": (attrs_map.get("src") or "").strip(),
                    "width_hint": w_hint,
                    "height_hint": h_hint,
                    "alt": alt,
                    "prev_text": prev_caption,
                    "next_text": "",
                    "in_container": self._in_container_depth is not None,
                }
            )
            self._pending_after_img_idx.append(idx)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self.VOID_TAGS:
            return
        if self._skip_depth is not None and self._depth <= self._skip_depth:
            self._skip_depth = None
        if self._in_container_depth is not None and self._depth <= self._in_container_depth:
            self._in_container_depth = None
        self._depth = max(0, self._depth - 1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth is not None:
            return
        active = (not self.require_container) or (self._in_container_depth is not None)
        if not active:
            return
        txt = _clean_text(data, max_len=160)
        if not txt:
            return
        self._recent_text.append(txt)
        if len(self._recent_text) > 10:
            self._recent_text = self._recent_text[-10:]
        if self._pending_after_img_idx:
            for idx in self._pending_after_img_idx:
                if not self.images[idx]["next_text"]:
                    self.images[idx]["next_text"] = txt
            self._pending_after_img_idx.clear()


def _parse_int(val: str | None) -> int | None:
    if not val:
        return None
    s = str(val).strip()
    # Ignore CSS relative dimensions like "100%" or "auto" or "50vw"
    if "%" in s or any(u in s.lower() for u in ("vw", "vh", "em", "rem", "auto")):
        return None
    m = re.match(r"^(\d+)(?:\.\d+)?(?:px)?$", s, re.I)
    return int(m.group(1)) if m else None


def _compose_caption(img_rec: dict[str, Any]) -> str:
    parts = [img_rec.get("alt") or "", img_rec.get("next_text") or "", img_rec.get("prev_text") or ""]
    dedup: list[str] = []
    for p in parts:
        p = _clean_text(p, max_len=120)
        if p and p not in dedup:
            dedup.append(p)
    return _clean_text(" | ".join(dedup), max_len=200)


def _batch_id_from_source(source: str) -> str:
    return "BATCH-" + hashlib.sha256(source.encode("utf-8", errors="ignore")).hexdigest()[:10]


def record_pending_human_capture(
    pending_jsonl: Path,
    *,
    url: str,
    reason: str,
    building_code: str = "CAMPUS",
    hint_era: str = "2025",
    account: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Append a gated WeChat URL to pending_human_capture.jsonl (deduped by URL)."""
    pending_jsonl.parent.mkdir(parents=True, exist_ok=True)
    wx = parse_wechat_url_params(url)
    entry: dict[str, Any] = {
        "url": url,
        "status": "awaiting_human_snapshot",
        "blocked_reason": reason,
        "building_code": building_code,
        "hint_era": hint_era,
        "account": account or wx.account_name or "",
        "wechat_biz": wx.biz,
        "note": note,
        "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "instructions": (
            "在本地 Chrome/Edge 或微信 PC 端打开链接并自行完成可见验证，"
            "按 Ctrl+S 保存为网页(.mhtml 或 完整.html)，放入 runtime/evidence/inbox_snapshots/ "
            "或通过 POST /api/evidence/import-snapshot 上传入库。"
        ),
    }

    existing_urls: set[str] = set()
    if pending_jsonl.exists():
        for line in pending_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if obj.get("url"):
                    existing_urls.add(obj["url"])
            except Exception:
                continue

    if url not in existing_urls:
        with pending_jsonl.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_pending_human_captures(pending_jsonl: Path) -> list[dict[str, Any]]:
    if not pending_jsonl.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in pending_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Track 1: WeChat Official Account live seed fetcher (strict gate compliance)
# ---------------------------------------------------------------------------
def collect_wechat_seed(
    transport: SplitTransport,
    url: str,
    *,
    pending_jsonl: Path,
    building_code: str = "CAMPUS",
    hint_era: str = "2025",
    account: str = "",
    license_scope: str = "public_ref",
    note: str = "",
    limit: int = 12,
) -> CollectionResult:
    """Politely fetch a mp.weixin.qq.com URL; NEVER bypass verification gates."""
    res = transport.get(url, prefer="direct", allow_fallback=True, check_gate=True)
    if res.error:
        return CollectionResult(
            track="wechat_seed",
            source_ref=url,
            status="error",
            errors=[res.error],
        )

    if res.blocked_reason:
        pending = record_pending_human_capture(
            pending_jsonl,
            url=url,
            reason=res.blocked_reason,
            building_code=building_code,
            hint_era=hint_era,
            account=account,
            note=note,
        )
        return CollectionResult(
            track="wechat_seed",
            source_ref=url,
            status="awaiting_human_snapshot",
            blocked_reason=res.blocked_reason,
            pending_capture_entry=pending,
        )

    html_text = res.text()
    title, publish_iso, wx = _extract_wechat_html_metadata(html_text, url)
    if account and not wx.account_name:
        wx.account_name = account

    parser = _ArticleBodyExtractor(target_ids={"js_content"}, require_container=True)
    parser.feed(html_text)
    if not parser.found_container:
        # Treat missing #js_content on a WeChat article as gated/unavailable rather than scraping chrome
        pending = record_pending_human_capture(
            pending_jsonl,
            url=url,
            reason="wechat_missing_js_content",
            building_code=building_code,
            hint_era=hint_era,
            account=account or (wx.account_name or ""),
            note=note,
        )
        return CollectionResult(
            track="wechat_seed",
            source_ref=url,
            status="awaiting_human_snapshot",
            blocked_reason="wechat_missing_js_content",
            article_title=title,
            publish_time_iso=publish_iso,
            pending_capture_entry=pending,
        )

    batch_id = _batch_id_from_source(url)
    seen_urls: set[str] = set()
    candidates: list[CandidateImage] = []
    for img in parser.images:
        img_url = urljoin(url, img["src"])
        if img_url in seen_urls or _is_chrome_or_icon_url(img_url, img["width_hint"], img["height_hint"]):
            continue
        seen_urls.add(img_url)
        candidates.append(
            CandidateImage(
                image_url=img_url,
                page_url=url,
                domain=domain_of(url) or "mp.weixin.qq.com",
                track="wechat_seed",
                article_title=title,
                surrounding_caption=_compose_caption(img),
                publish_time_iso=publish_iso,
                capture_batch_id=batch_id,
                building_code=building_code,
                hint_era=hint_era,
                wechat=wx,
                license_scope=license_scope,
                width_hint=img["width_hint"],
                height_hint=img["height_hint"],
                referer="https://mp.weixin.qq.com/",
            )
        )
        if len(candidates) >= limit:
            break

    return CollectionResult(
        track="wechat_seed",
        source_ref=url,
        status="ok" if candidates else "empty",
        article_title=title,
        publish_time_iso=publish_iso,
        candidates=candidates,
    )


# ---------------------------------------------------------------------------
# Track 2: Human-saved WeChat .mhtml / .html snapshot & local photo import
# ---------------------------------------------------------------------------
def _decode_mime_part(part: Any) -> str:
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    for enc in (charset, "utf-8", "gb18030"):
        try:
            return payload.decode(enc)
        except Exception:
            continue
    return payload.decode("utf-8", errors="replace")


def collect_wechat_snapshot(
    snapshot_path: Path,
    *,
    building_code: str = "CAMPUS",
    hint_era: str = "2025",
    license_scope: str = "public_ref",
    limit: int = 25,
) -> CollectionResult:
    """Ingest a human-saved WeChat .mhtml/.mht, .html/.htm (+_files), or direct local image."""
    p = Path(snapshot_path)
    if not p.exists():
        return CollectionResult(
            track="wechat_snapshot",
            source_ref=str(p),
            status="error",
            errors=[f"snapshot_not_found: {p}"],
        )

    suffix = p.suffix.lower()
    batch_id = _batch_id_from_source(str(p.resolve()))

    # Direct alumni/local photo drop
    if suffix in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
        raw_bytes = p.read_bytes()
        sidecar = p.with_suffix(".json")
        meta: dict[str, Any] = {}
        if sidecar.exists():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        cand = CandidateImage(
            image_url=f"file://{p.resolve().as_posix()}",
            page_url=meta.get("page_url", f"file://{p.resolve().as_posix()}"),
            domain="local_snapshot",
            track="alumni_local",
            article_title=meta.get("article_title", p.stem),
            surrounding_caption=meta.get("caption", ""),
            publish_time_iso=meta.get("publish_time_iso") or _extract_iso_date_from_text(p.name),
            capture_batch_id=batch_id,
            building_code=meta.get("building_code", building_code),
            hint_era=meta.get("hint_era", hint_era),
            license_scope=meta.get("license_scope", license_scope),
            local_source_path=str(p.resolve()),
            embedded_bytes=raw_bytes,
        )
        return CollectionResult(
            track="wechat_snapshot",
            source_ref=str(p),
            status="ok",
            article_title=cand.article_title,
            publish_time_iso=cand.publish_time_iso,
            candidates=[cand],
        )

    html_text = ""
    canonical_url = f"file://{p.resolve().as_posix()}"
    embedded_assets: dict[str, bytes] = {}

    if suffix in (".mhtml", ".mht"):
        raw = p.read_bytes()
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        snap_loc = msg.get("Snapshot-Content-Location") or msg.get("Content-Location")
        if snap_loc:
            canonical_url = str(snap_loc).strip()
        parts = list(msg.walk()) if msg.is_multipart() else [msg]
        for part in parts:
            ctype = (part.get_content_type() or "").lower()
            loc = (part.get("Content-Location") or "").strip()
            cid = (part.get("Content-ID") or "").strip().strip("<>")
            if ctype == "text/html" and not html_text:
                html_text = _decode_mime_part(part)
                if loc and canonical_url.startswith("file://"):
                    canonical_url = loc
            elif ctype.startswith("image/"):
                payload = part.get_payload(decode=True)
                if payload:
                    if loc:
                        embedded_assets[loc] = payload
                        embedded_assets[loc.split("?")[0]] = payload
                    if cid:
                        embedded_assets[f"cid:{cid}"] = payload
    elif suffix in (".html", ".htm"):
        raw = p.read_bytes()
        for enc in ("utf-8", "gb18030"):
            try:
                html_text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if not html_text:
            html_text = raw.decode("utf-8", errors="replace")
        m_url = re.search(r'<meta\s+property=["\']og:url["\']\s+content=["\']([^"\']+)["\']', html_text, re.I)
        if m_url:
            canonical_url = m_url.group(1).strip()
    else:
        return CollectionResult(
            track="wechat_snapshot",
            source_ref=str(p),
            status="error",
            errors=[f"unsupported_snapshot_ext: {suffix}"],
        )

    if not html_text:
        return CollectionResult(
            track="wechat_snapshot",
            source_ref=str(p),
            status="error",
            errors=["no_html_part_found_in_snapshot"],
        )

    title, publish_iso, wx = _extract_wechat_html_metadata(html_text, canonical_url)

    # Prefer #js_content (WeChat article body), fallback to <article>/whole doc
    parser = _ArticleBodyExtractor(target_ids={"js_content"}, require_container=True)
    parser.feed(html_text)
    if not parser.found_container or not parser.images:
        parser = _ArticleBodyExtractor(
            target_ids={"mp-editor", "content", "article"},
            target_tags={"article"},
            require_container=False,
        )
        parser.feed(html_text)

    seen_keys: set[str] = set()
    candidates: list[CandidateImage] = []
    for img in parser.images:
        raw_src = img["src"]
        fb_src = img.get("fallback_src") or ""
        blob: bytes | None = None
        local_file: str | None = None
        resolved_url = raw_src

        # 1. Check MHTML embedded MIME parts
        for key in (raw_src, raw_src.split("?")[0], fb_src, fb_src.split("?")[0]):
            if key and key in embedded_assets:
                blob = embedded_assets[key]
                resolved_url = key
                break

        # 2. Check relative sibling files for "Save Webpage, Complete" (.html + _files/)
        if blob is None:
            for rel_candidate in (fb_src, raw_src):
                if rel_candidate and not rel_candidate.startswith(("http://", "https://", "cid:", "data:")):
                    candidate_path = (p.parent / rel_candidate).resolve()
                    if candidate_path.is_file():
                        blob = candidate_path.read_bytes()
                        local_file = str(candidate_path)
                        resolved_url = raw_src if raw_src.startswith("http") else f"file://{candidate_path.as_posix()}"
                        break

        if blob is None and resolved_url.startswith(("http://", "https://")):
            if _is_chrome_or_icon_url(resolved_url, img["width_hint"], img["height_hint"]):
                continue
        elif blob is None:
            continue

        dedup_key = resolved_url if resolved_url.startswith("http") else hashlib.sha256(blob).hexdigest()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        candidates.append(
            CandidateImage(
                image_url=resolved_url,
                page_url=canonical_url,
                domain=domain_of(canonical_url) or "mp.weixin.qq.com",
                track="wechat_snapshot",
                article_title=title or p.stem,
                surrounding_caption=_compose_caption(img),
                publish_time_iso=publish_iso,
                capture_batch_id=batch_id,
                building_code=building_code,
                hint_era=hint_era,
                wechat=wx if (wx.biz or wx.account_name or "weixin.qq.com" in canonical_url) else None,
                license_scope=license_scope,
                width_hint=img["width_hint"],
                height_hint=img["height_hint"],
                referer="https://mp.weixin.qq.com/",
                local_source_path=local_file or str(p.resolve()),
                embedded_bytes=blob,
            )
        )
        if len(candidates) >= limit:
            break

    return CollectionResult(
        track="wechat_snapshot",
        source_ref=str(p),
        status="ok" if candidates else "empty",
        article_title=title or p.stem,
        publish_time_iso=publish_iso,
        candidates=candidates,
    )


# ---------------------------------------------------------------------------
# Track 3: Public Web Reprints & News Articles (Sohu, Nanfang+, dg.gov.cn)
# ---------------------------------------------------------------------------
def _extract_article_title_and_date(html_text: str, url: str) -> tuple[str, str | None]:
    title = ""
    for pat in (
        r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']',
        r"<h1[^>]*>(.*?)</h1>",
        r"<title[^>]*>(.*?)</title>",
    ):
        m = re.search(pat, html_text, re.S | re.I)
        if m:
            title = _clean_text(re.sub(r"<[^>]+>", "", m.group(1)), max_len=140)
            if title:
                break

    publish_iso: str | None = None
    for pat in (
        r'<meta\s+(?:property|name)=["\'](?:og:release_date|publishdate|pubdate|article:published_time)["\']\s+content=["\']([^"\']+)["\']',
        r'id=["\']news-time["\'][^>]*>(.*?)<',
        r'class=["\'][^"\']*(?:pub_time|pubtime|time|date)[^"\']*["\'][^>]*>(.*?)<',
    ):
        m = re.search(pat, html_text, re.S | re.I)
        if m:
            publish_iso = _extract_iso_date_from_text(m.group(1))
            if publish_iso:
                break
    if not publish_iso:
        publish_iso = _extract_iso_date_from_text(url) or _extract_iso_date_from_text(html_text[:12000])
    return title, publish_iso


def collect_web_reprint(
    transport: SplitTransport,
    url: str,
    *,
    building_code: str = "CAMPUS",
    hint_era: str = "2025",
    license_scope: str = "public_ref",
    limit: int = 10,
) -> CollectionResult:
    """Fetch and parse a public news/reprint page, scoping extraction to the article body."""
    res = transport.get(url, prefer="direct", allow_fallback=True, check_gate=True)
    if res.error:
        return CollectionResult(track="web_reprint", source_ref=url, status="error", errors=[res.error])
    if res.blocked_reason:
        return CollectionResult(
            track="web_reprint",
            source_ref=url,
            status="blocked",
            blocked_reason=res.blocked_reason,
        )

    html_text = res.text()
    dom = domain_of(res.final_url)
    title, publish_iso = _extract_article_title_and_date(html_text, res.final_url)

    # Domain-specific article body containers so we never scrape nav/footer icons
    if "sohu.com" in dom:
        target_ids = {"mp-editor", "articleContent"}
        target_cls = ("article", "article-text", "text-content")
        target_tags = {"article"}
    elif "nfnews.com" in dom or "southcn.com" in dom:
        target_ids = {"content", "article-content", "nf-content"}
        target_cls = ("article-content", "detail-content", "content-body", "news-content", "nf-article")
        target_tags = {"article"}
    elif "dg.gov.cn" in dom:
        target_ids = {"zoom", "content", "article"}
        target_cls = ("article", "content", "zwgk", "detail")
        target_tags = {"article"}
    else:
        target_ids = {"mp-editor", "js_content", "article", "content", "main-content"}
        target_cls = ("article-content", "article-body", "post-content", "entry-content")
        target_tags = {"article", "main"}

    parser = _ArticleBodyExtractor(
        target_ids=target_ids,
        target_class_tokens=target_cls,
        target_tags=target_tags,
        require_container=True,
    )
    parser.feed(html_text)

    # Fallback: if a news page uses JS/non-standard markup without matching container,
    # scan full document with strict URL allow-patterns for real content photo CDNs.
    raw_images = parser.images
    if not raw_images:
        fb_parser = _ArticleBodyExtractor(require_container=False)
        fb_parser.feed(html_text)
        raw_images = [
            im
            for im in fb_parser.images
            if any(
                cdn in (im["src"] or "").lower()
                for cdn in ("itc.cn", "sohucs.com", "qpic.cn", "nfasset", "nfnews", "bdstatic.com", "uploads")
            )
        ]

    batch_id = _batch_id_from_source(res.final_url)
    seen: set[str] = set()
    candidates: list[CandidateImage] = []
    for img in raw_images:
        img_url = urljoin(res.final_url, img["src"])
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        if img_url in seen or _is_chrome_or_icon_url(img_url, img["width_hint"], img["height_hint"]):
            continue
        seen.add(img_url)
        img_date = publish_iso or _extract_iso_date_from_text(img_url)
        candidates.append(
            CandidateImage(
                image_url=img_url,
                page_url=res.final_url,
                domain=dom,
                track="web_reprint",
                article_title=title,
                surrounding_caption=_compose_caption(img),
                publish_time_iso=img_date,
                capture_batch_id=batch_id,
                building_code=building_code,
                hint_era=hint_era,
                license_scope=license_scope,
                width_hint=img["width_hint"],
                height_hint=img["height_hint"],
                referer=res.final_url,
            )
        )
        if len(candidates) >= limit:
            break

    return CollectionResult(
        track="web_reprint",
        source_ref=res.final_url,
        status="ok" if candidates else "empty",
        article_title=title,
        publish_time_iso=publish_iso,
        candidates=candidates,
    )


# ---------------------------------------------------------------------------
# Track 4: Compliant Public Image Search (Baidu Image acjson + optional API)
# ---------------------------------------------------------------------------
def build_dgzx_queries(
    building_code: str = "CAMPUS",
    user_query: str | None = None,
    era: str = "2025",
) -> list[str]:
    """Expand a target building code / request into focused 东莞中学莞城本部 queries."""
    queries: list[str] = []
    if user_query and user_query.strip():
        q = user_query.strip()
        if "东莞中学" not in q:
            q = f"东莞中学 {q}"
        queries.append(q)

    terms = BUILDING_QUERY_TERMS.get(building_code.upper(), BUILDING_QUERY_TERMS["CAMPUS"])
    for t in terms:
        q = f"东莞中学 {t}"
        if era and era not in ("2025", "") and len(era) == 4 and era not in q:
            q = f"{q} {era}"
        if q not in queries:
            queries.append(q)
    return queries[:4]


def collect_web_image_search(
    transport: SplitTransport,
    *,
    building_code: str = "CAMPUS",
    query: str | None = None,
    era: str = "2025",
    limit: int = 8,
    max_queries: int = 2,
) -> CollectionResult:
    """Compliant public image search via image.baidu.com/search/acjson (split-transport)."""
    queries = build_dgzx_queries(building_code=building_code, user_query=query, era=era)[:max_queries]
    candidates: list[CandidateImage] = []
    seen_urls: set[str] = set()
    errors: list[str] = []

    for q in queries:
        res = transport.get(
            "https://image.baidu.com/search/acjson",
            params={
                "tn": "resultjson_com",
                "ipn": "rj",
                "ct": 201326592,
                "fp": "result",
                "word": q,
                "rn": max(12, limit * 2),
                "pn": 0,
            },
            prefer="proxy",  # Empirically verified: proxy returns full JSON hits; direct can return 0
            allow_fallback=True,
            check_gate=True,
        )
        if res.error:
            errors.append(res.error)
            continue
        if res.blocked_reason:
            errors.append(res.blocked_reason)
            continue

        try:
            payload = json.loads(res.text())
        except Exception as exc:
            errors.append(f"baidu_acjson_parse_error:{exc}")
            continue

        rows = [x for x in payload.get("data", []) if isinstance(x, dict) and x.get("thumbURL")]
        for item in rows:
            title = _clean_text(item.get("fromPageTitleEnc") or item.get("fromPageTitle") or "", max_len=140)
            # Pre-filter obvious wrong campuses (e.g. 松山湖 / 初中部) before downloading
            if any(bad in title for bad in WRONG_CAMPUS_KEYWORDS):
                continue

            w = _parse_int(item.get("width"))
            h = _parse_int(item.get("height"))
            if w and h and max(w, h) < 500:
                continue

            rep = item.get("replaceUrl") or []
            rep0 = rep[0] if (isinstance(rep, list) and rep and isinstance(rep[0], dict)) else {}
            obj_url = (rep0.get("ObjURL") or rep0.get("ObjUrl") or "").strip()
            from_url = (rep0.get("FromURL") or rep0.get("FromUrl") or "").strip()
            hover_url = (item.get("hoverURL") or item.get("middleURL") or item.get("thumbURL") or "").strip()
            img_url = obj_url or hover_url
            if not img_url or img_url in seen_urls or _is_chrome_or_icon_url(img_url, w, h):
                continue
            seen_urls.add(img_url)

            page_url = from_url or "https://image.baidu.com/"
            candidates.append(
                CandidateImage(
                    image_url=img_url,
                    page_url=page_url,
                    domain=domain_of(page_url) or "image.baidu.com",
                    track="web_image_search",
                    article_title=title,
                    surrounding_caption=f"search_query={q}",
                    publish_time_iso=_extract_iso_date_from_text(img_url)
                    or _extract_iso_date_from_text(page_url),
                    capture_batch_id=_batch_id_from_source(page_url or q),
                    building_code=building_code,
                    hint_era=era,
                    license_scope="public_ref",
                    width_hint=w,
                    height_hint=h,
                    referer="https://image.baidu.com/",
                )
            )
            if len(candidates) >= limit:
                break
        if len(candidates) >= limit:
            break

    # Optional API-keyed Bocha/Tavily discovery if configured by operator
    if len(candidates) < limit and os.environ.get("BOCHA_API_KEY"):
        _append_bocha_reprint_candidates(
            transport, queries[0], building_code, era, limit - len(candidates), candidates, seen_urls, errors
        )

    return CollectionResult(
        track="web_image_search",
        source_ref="; ".join(queries),
        status="ok" if candidates else ("error" if errors else "empty"),
        candidates=candidates,
        errors=errors,
    )


def _append_bocha_reprint_candidates(
    transport: SplitTransport,
    query: str,
    building_code: str,
    era: str,
    remaining: int,
    candidates: list[CandidateImage],
    seen_urls: set[str],
    errors: list[str],
) -> None:
    """Optional compliant Bocha Web Search API adapter when BOCHA_API_KEY is configured."""
    api_key = os.environ.get("BOCHA_API_KEY", "").strip()
    if not api_key or remaining <= 0:
        return
    try:
        resp = transport._proxy_client.post(
            "https://api.bochaai.com/v1/web-search",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"query": query, "freshness": "noLimit", "summary": False, "count": 5},
            timeout=15.0,
        )
        if resp.status_code != 200:
            return
        data = resp.json().get("data", {})
        for img in data.get("images", {}).get("value", []):
            u = img.get("contentUrl") or ""
            if not u or u in seen_urls or _is_chrome_or_icon_url(u):
                continue
            seen_urls.add(u)
            page = img.get("hostPageUrl") or ""
            candidates.append(
                CandidateImage(
                    image_url=u,
                    page_url=page,
                    domain=domain_of(page) or domain_of(u),
                    track="web_image_search",
                    article_title=_clean_text(img.get("name") or "", max_len=140),
                    surrounding_caption=f"bocha_query={query}",
                    capture_batch_id=_batch_id_from_source(page or u),
                    building_code=building_code,
                    hint_era=era,
                    license_scope="public_ref",
                    width_hint=_parse_int(img.get("width")),
                    height_hint=_parse_int(img.get("height")),
                    referer=page or None,
                )
            )
            if len(candidates) >= remaining:
                break
    except Exception as exc:
        errors.append(f"bocha_api_error:{exc}")
