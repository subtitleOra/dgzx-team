"""Split-transport compliant HTTP client for the DGZX Evidence Scout.

Key design rules (empirically verified on this Windows host):
1. Maintain separate `proxy_client` (trust_env=True) and `direct_client`
   (trust_env=False) sessions. On hosts with an overseas proxy configured:
   - Search APIs (e.g. `image.baidu.com/search/acjson`) and GitHub/HuggingFace
     model downloads work best via `proxy_client`.
   - Domestic Chinese news sites (`sohu.com`, `nfnews.com`, `dg.gov.cn`) and
     domestic image CDNs (`itc.cn`, `bdstatic.com`, `mmbiz.qpic.cn`) often hit
     `SSL: UNEXPECTED_EOF_WHILE_READING` over a proxy and work cleanly via
     `direct_client`.
   - Transport-level network/TLS errors fall back once to the alternate client.
2. Strict compliance: NEVER solve, click through, wait out, or bypass CAPTCHAs
   or anti-bot verification gates (e.g. WeChat `wappoc_appmsgcaptcha` / `环境异常`,
   Baidu `wappass`, Cloudflare Turnstile). Detect them cleanly and stop.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HTML_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

DEFAULT_IMAGE_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# Domains that generally prefer direct (no-proxy) connection in CN environments
DOMESTIC_DIRECT_DOMAINS: tuple[str, ...] = (
    "sohu.com",
    "itc.cn",
    "sohucs.com",
    "nfnews.com",
    "southcn.com",
    "dg.gov.cn",
    "mmbiz.qpic.cn",
    "mp.weixin.qq.com",
    "bdstatic.com",
    "pics0.baidu.com",
    "pics1.baidu.com",
    "pics2.baidu.com",
    "pics3.baidu.com",
    "pics4.baidu.com",
    "pics5.baidu.com",
    "pics6.baidu.com",
    "pics7.baidu.com",
    "img0.baidu.com",
    "img1.baidu.com",
    "img2.baidu.com",
    "gimg2.baidu.com",
    "xhscdn.com",
    "sinaimg.cn",
)

# Domains empirically preferring the system/env proxy
PROXY_PREFERRED_DOMAINS: tuple[str, ...] = (
    "image.baidu.com",
    "github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "huggingface.co",
    "api.tavily.com",
    "google.serper.dev",
    "api.search.brave.com",
)

WECHAT_GATE_MARKERS: tuple[str, ...] = (
    "wappoc_appmsgcaptcha",
    "secitptpage/verify",
    "当前环境异常",
    "环境异常",
    "完成验证后即可继续访问",
    "去验证",
    "weui-msg__title",
)

GENERAL_GATE_MARKERS: tuple[str, ...] = (
    "wappass.baidu.com",
    "cf-challenge",
    "challenge-platform",
    "challenges.cloudflare.com",
    "turnstile",
    "g-recaptcha",
    "hcaptcha",
    "anomaly-modal",
    "antispider",
)


def domain_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def preferred_mode_for_url(url: str) -> Literal["direct", "proxy"]:
    host = domain_of(url)
    for d in PROXY_PREFERRED_DOMAINS:
        if host == d or host.endswith("." + d):
            return "proxy"
    for d in DOMESTIC_DIRECT_DOMAINS:
        if host == d or host.endswith("." + d):
            return "direct"
    return "direct"


def detect_anti_bot_gate(url: str, status_code: int, text: str) -> str | None:
    """Detect WeChat verification gates or anti-bot/CAPTCHA challenges.

    Returns a descriptive gate reason string if gated, or None if clean.
    NEVER attempts to solve or bypass any gate.
    """
    host = domain_of(url)
    lower = text[:25000].lower()

    if host == "mp.weixin.qq.com" or host.endswith(".weixin.qq.com"):
        for marker in WECHAT_GATE_MARKERS:
            if marker.lower() in lower:
                # WeChat articles with normal body have id="js_content"
                if 'id="js_content"' not in lower:
                    return f"wechat_verify_gate:{marker}"
        if "/s" in urlparse(url).path and 'id="js_content"' not in lower and len(text) < 30000:
            if "verify" in lower or "captcha" in lower or "验证" in text[:25000]:
                return "wechat_verify_gate:missing_js_content"

    if status_code in (202, 403, 429):
        for marker in GENERAL_GATE_MARKERS:
            if marker in lower:
                return f"http_{status_code}_gate:{marker}"

    for marker in GENERAL_GATE_MARKERS:
        if marker in lower:
            return f"anti_bot_gate:{marker}"

    return None


@dataclass
class FetchResult:
    url: str
    final_url: str
    status_code: int
    content: bytes
    content_type: str
    transport_used: str
    blocked_reason: str | None = None
    error: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and self.blocked_reason is None and 200 <= self.status_code < 300

    def text(self, default_encoding: str = "utf-8") -> str:
        if not self.content:
            return ""
        # Try UTF-8 first, then GB18030 for legacy Chinese portals
        for enc in (default_encoding, "utf-8", "gb18030"):
            try:
                return self.content.decode(enc)
            except UnicodeDecodeError:
                continue
        return self.content.decode("utf-8", errors="replace")


class SplitTransport:
    """Polite, rate-limited dual httpx transport (proxy + direct fallback)."""

    def __init__(
        self,
        timeout_s: float = 18.0,
        default_min_interval_s: float = 1.0,
        wechat_min_interval_s: float = 5.0,
    ) -> None:
        self.timeout_s = timeout_s
        self.default_min_interval_s = default_min_interval_s
        self.wechat_min_interval_s = wechat_min_interval_s
        self._lock = threading.Lock()
        self._last_hit: dict[str, float] = {}

        self._proxy_client = httpx.Client(
            follow_redirects=True,
            timeout=timeout_s,
            trust_env=True,
            headers=DEFAULT_HTML_HEADERS,
        )
        self._direct_client = httpx.Client(
            follow_redirects=True,
            timeout=timeout_s,
            trust_env=False,
            headers=DEFAULT_HTML_HEADERS,
        )

    def close(self) -> None:
        self._proxy_client.close()
        self._direct_client.close()

    def __enter__(self) -> "SplitTransport":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _polite_wait(self, url: str) -> None:
        host = domain_of(url)
        min_gap = (
            self.wechat_min_interval_s
            if host.endswith("weixin.qq.com")
            else self.default_min_interval_s
        )
        if min_gap <= 0:
            return
        with self._lock:
            now = time.monotonic()
            last = self._last_hit.get(host, 0.0)
            wait = min_gap - (now - last)
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def _get_client(self, mode: Literal["direct", "proxy"]) -> httpx.Client:
        return self._proxy_client if mode == "proxy" else self._direct_client

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        prefer: Literal["auto", "direct", "proxy"] = "auto",
        allow_fallback: bool = True,
        check_gate: bool = True,
        max_bytes: int = 25 * 1024 * 1024,
    ) -> FetchResult:
        """Fetch URL using preferred transport; fallback ONLY on network/TLS errors."""
        self._polite_wait(url)
        primary: Literal["direct", "proxy"] = (
            preferred_mode_for_url(url) if prefer == "auto" else prefer
        )
        modes: list[Literal["direct", "proxy"]] = [primary]
        if allow_fallback:
            modes.append("proxy" if primary == "direct" else "direct")

        last_err: str | None = None
        for mode in modes:
            client = self._get_client(mode)
            try:
                resp = client.get(url, params=params, headers=headers)
                raw = resp.content[:max_bytes]
                ct = resp.headers.get("content-type", "")
                res = FetchResult(
                    url=url,
                    final_url=str(resp.url),
                    status_code=resp.status_code,
                    content=raw,
                    content_type=ct,
                    transport_used=mode,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                )
                if check_gate and any(
                    tok in ct.lower() for tok in ("text/", "html", "json", "xml", "")
                ):
                    if not ct.lower().startswith("image/"):
                        res.blocked_reason = detect_anti_bot_gate(
                            res.final_url, res.status_code, res.text()
                        )
                return res
            except (
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.ConnectTimeout,
                httpx.RemoteProtocolError,
                httpx.ProxyError,
            ) as exc:
                last_err = f"{mode}:{type(exc).__name__}: {exc}"
                continue
            except Exception as exc:
                return FetchResult(
                    url=url,
                    final_url=url,
                    status_code=0,
                    content=b"",
                    content_type="",
                    transport_used=mode,
                    error=f"{mode}:{type(exc).__name__}: {exc}",
                )

        return FetchResult(
            url=url,
            final_url=url,
            status_code=0,
            content=b"",
            content_type="",
            transport_used=modes[-1],
            error=last_err or "unknown_transport_error",
        )

    def download_image(
        self,
        image_url: str,
        *,
        referer: str | None = None,
        prefer: Literal["auto", "direct", "proxy"] = "auto",
        max_bytes: int = 20 * 1024 * 1024,
    ) -> FetchResult:
        """Download image bytes with appropriate Referer (including mmbiz.qpic.cn handling)."""
        host = domain_of(image_url)
        ref_candidates: list[str | None] = []
        if host.endswith("qpic.cn") or host.endswith("qlogo.cn"):
            ref_candidates = ["https://mp.weixin.qq.com/", referer, None]
        elif referer:
            ref_candidates = [referer, None]
        else:
            ref_candidates = [None]

        # Deduplicate while preserving order
        seen: set[str | None] = set()
        ordered_refs: list[str | None] = []
        for r in ref_candidates:
            if r not in seen:
                seen.add(r)
                ordered_refs.append(r)

        last_res: FetchResult | None = None
        for ref in ordered_refs:
            hdrs = dict(DEFAULT_IMAGE_HEADERS)
            if ref:
                hdrs["Referer"] = ref
            res = self.get(
                image_url,
                headers=hdrs,
                prefer=prefer,
                allow_fallback=True,
                check_gate=False,
                max_bytes=max_bytes,
            )
            last_res = res
            if res.ok and len(res.content) >= 512:
                # Make sure we did not get an HTML error page masquerading as 200
                ct = res.content_type.lower()
                if "text/html" not in ct:
                    return res
        return last_res or FetchResult(
            url=image_url,
            final_url=image_url,
            status_code=0,
            content=b"",
            content_type="",
            transport_used="direct",
            error="download_failed",
        )
