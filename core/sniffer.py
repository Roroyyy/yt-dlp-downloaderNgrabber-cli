"""Persistent Playwright browser sniffer with optional lightweight HTTP fallback."""

from __future__ import annotations

import importlib.util
import os
import re
import time
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from core.config import (
    COOKIES_FILE,
    DEFAULT_HEADERS,
    STREAM_CONTENT_TYPES,
    USER_AGENT,
    SnifferConfig,
    is_ad_url,
    is_candidate_stream_url,
)
from core.cookies import cookies_for_url, load_cookie_records, playwright_cookies
from core.models import SniffResult, StreamInfo
from core.urls import blocked_url_reason

_RAW_STREAM_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?(?:/s/[^\s"'<>\\]+?/i/[^\s"'<>\\]+|\.(?:m3u8|mp4)(?:[?#][^\s"'<>\\]*)?)""",
    re.IGNORECASE,
)


def is_playwright_available() -> bool:
    """Return True if the playwright package is installed in this Python environment."""
    return importlib.util.find_spec("playwright") is not None


def _extract_candidates_from_html(base_url: str, html: str) -> tuple[str, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").strip()
    candidates: list[str] = []

    for meta_attr, meta_names in (
        ("property", ("og:video", "og:video:url", "og:video:secure_url")),
        ("name", ("twitter:player:stream",)),
    ):
        for tag in soup.find_all("meta", attrs={meta_attr: True, "content": True}):
            if (tag.get(meta_attr) or "").lower() in meta_names:
                val = (tag.get("content") or "").strip()
                if val:
                    candidates.append(urljoin(base_url, val))

    for tag in soup.find_all(["video", "source"], src=True):
        src = (tag.get("src") or "").strip()
        if src and not src.startswith(("data:", "blob:")):
            candidates.append(urljoin(base_url, src))

    for match in _RAW_STREAM_RE.findall(html.replace("\\/", "/")):
        candidates.append(match)

    return title, candidates


def _verify_candidate(url: str, referer: str, cookies: dict[str, str], timeout_sec: int, allow_private_urls: bool = False) -> bool:
    """Check a candidate stream URL is actually served (200/206) before trusting it.

    Uses a ranged GET (bytes=0-0, streamed and closed at once) instead of HEAD,
    because many CDNs reject HEAD with 405 even for valid streams. The body is
    never downloaded: stream=True plus immediate close.
    """
    if not allow_private_urls and blocked_url_reason(url):
        return False
    headers = {**DEFAULT_HEADERS, "Referer": referer, "Range": "bytes=0-0"}
    try:
        resp = requests.get(
            url,
            headers=headers,
            cookies=cookies or None,
            timeout=timeout_sec,
            stream=True,
        )
    except Exception:
        return False
    try:
        return getattr(resp, "status_code", 200) in (200, 206)
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class _CaptureState:
    """Decides which browser response, if any, is the real stream.

    A candidate URL is only locked once the server answers 200/206, so a
    rejected (e.g. 403) preview/ad candidate never hijacks the capture.
    Generic video responses are kept as fallback only.
    """

    def __init__(self, raw_url: str, allow_private_urls: bool = False) -> None:
        self._raw_url = raw_url
        self._allow_private_urls = allow_private_urls
        self.captured: dict[str, str] = {"url": "", "referer": raw_url, "content_type": ""}
        self.fallback: dict[str, str] = {"url": "", "referer": raw_url, "content_type": ""}

    @property
    def captured_url(self) -> str:
        return self.captured["url"]

    def on_response(
        self,
        url: str,
        status: int,
        content_type: str = "",
        referer: str | None = None,
        content_length: str | None = None,
    ) -> None:
        if self.captured["url"]:
            return
        if is_ad_url(url):
            return
        if not self._allow_private_urls and blocked_url_reason(url):
            return
        if status not in (200, 206):
            return
        ct = (content_type or "").split(";", 1)[0].strip().lower()
        if is_candidate_stream_url(url):
            # Candidate URL shape is enough once the server said OK, whatever
            # the content-type; only an HTML page is clearly not a stream.
            if ct == "text/html":
                return
            self.captured["url"] = url
            if referer:
                self.captured["referer"] = referer
            if ct:
                self.captured["content_type"] = ct
            return
        if not any(ct.startswith(allowed) for allowed in STREAM_CONTENT_TYPES):
            return
        # Store generic video/* responses only as fallback so short pre-roll ads
        # never hijack capture before /s/.../i/... or .m3u8 appears.
        if content_length and content_length.isdigit() and int(content_length) < 512 * 1024 and "mpegurl" not in ct:
            return
        if not self.fallback["url"]:
            self.fallback["url"] = url
            self.fallback["referer"] = referer or self._raw_url
            self.fallback["content_type"] = ct

    def finalize(self) -> dict[str, str]:
        """Return captured stream info, falling back to generic video if needed."""
        if not self.captured["url"] and self.fallback["url"]:
            self.captured.update(self.fallback)
        return self.captured


def sniff_lightweight_http(
    raw_url: str,
    timeout_sec: int = 15,
    cookies_file: str = COOKIES_FILE,
    allow_private_urls: bool = False,
) -> SniffResult:
    """Best-effort browserless stream lookup via static HTML/JS and 1-hop embed inspection.

    The user's cookies.txt is sent with the page/embed requests and merged into
    the returned stream cookies; fresh page cookies win over file cookies.
    """
    if not allow_private_urls:
        reason = blocked_url_reason(raw_url)
        if reason:
            return SniffResult(stream=None, error=reason)
    file_records = load_cookie_records(cookies_file)
    try:
        resp = requests.get(
            raw_url,
            headers=DEFAULT_HEADERS,
            cookies=cookies_for_url(file_records, raw_url) or None,
            timeout=timeout_sec,
        )
        resp.raise_for_status()
    except Exception as exc:
        return SniffResult(stream=None, error=f"HTTP error: {exc}")

    final_url = resp.url or raw_url
    if not allow_private_urls:
        reason = blocked_url_reason(final_url)
        if reason:
            return SniffResult(stream=None, error=f"Redirect ke {reason[0].lower()}{reason[1:]}")
    html = resp.text
    title, candidates = _extract_candidates_from_html(final_url, html)

    page_cookies = resp.cookies.get_dict()
    for url in dict.fromkeys(candidates):
        if url.startswith(("http://", "https://")) and not is_ad_url(url):
            merged_cookies = {**cookies_for_url(file_records, url), **page_cookies}
            if not _verify_candidate(url, final_url, merged_cookies, timeout_sec, allow_private_urls):
                continue
            return SniffResult(
                stream=StreamInfo(
                    stream_url=url,
                    referer=final_url,
                    user_agent=USER_AGENT,
                    cookies=merged_cookies,
                    page_title=title,
                ),
                error=None,
            )

    # Check up to 2 player <iframe> embeds without launching a browser.
    soup = BeautifulSoup(html, "html.parser")
    for iframe in soup.find_all("iframe", src=True)[:2]:
        embed_url = urljoin(final_url, (iframe.get("src") or "").strip())
        if not embed_url.startswith(("http://", "https://")) or is_ad_url(embed_url):
            continue
        if not allow_private_urls and blocked_url_reason(embed_url):
            continue
        try:
            e_resp = requests.get(
                embed_url,
                headers={**DEFAULT_HEADERS, "Referer": final_url},
                cookies=cookies_for_url(file_records, embed_url) or None,
                timeout=timeout_sec,
            )
            e_resp.raise_for_status()
        except Exception:
            continue
        embed_referer = e_resp.url or embed_url
        if not allow_private_urls and blocked_url_reason(embed_referer):
            continue
        _, embed_candidates = _extract_candidates_from_html(embed_referer, e_resp.text)
        merged_cookies = {
            **cookies_for_url(file_records, embed_referer),
            **resp.cookies.get_dict(),
            **e_resp.cookies.get_dict(),
        }
        for url in dict.fromkeys(embed_candidates):
            if url.startswith(("http://", "https://")) and not is_ad_url(url):
                if not _verify_candidate(url, embed_referer, merged_cookies, timeout_sec, allow_private_urls):
                    continue
                return SniffResult(
                    stream=StreamInfo(
                        stream_url=url,
                        referer=e_resp.url or embed_url,
                        user_agent=USER_AGENT,
                        cookies=merged_cookies,
                        page_title=title,
                    ),
                    error=None,
                )

    return SniffResult(stream=None, error="Stream tidak ditemukan tanpa browser (butuh Playwright)")


def _seed_context_cookies(context: Any, cookies_file: str) -> None:
    """Seed a browser context with the user's cookies.txt so login pages open.

    Failures are ignored: sniffing without the file cookies is still better
    than not sniffing at all. Values are never logged.
    """
    cookies = playwright_cookies(load_cookie_records(cookies_file))
    if not cookies:
        return
    try:
        context.add_cookies(cookies)
    except Exception:
        pass


class SnifferEngine:
    """Manages a single reusable headless Chromium instance across batch URLs."""

    def __init__(self, config: SnifferConfig | None = None, headless: bool = True) -> None:
        self._config = config or SnifferConfig()
        self._headless = headless
        self._pw: Any = None
        self._browser: Any = None

    def __enter__(self) -> SnifferEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_browser(self) -> Any:
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            # Prevent Playwright's Node.js runtime from warning on stale CA env vars.
            os.environ.pop("NODE_EXTRA_CA_CERTS", None)
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=self._headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
        return self._browser

    def close(self) -> None:
        """Cleanly shut down the browser and Playwright runtime if started."""
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def sniff(self, raw_url: str) -> SniffResult:
        """Open raw_url in an isolated browser context and capture its real stream."""
        cfg = self._config
        if not cfg.allow_private_urls:
            reason = blocked_url_reason(raw_url)
            if reason:
                return SniffResult(stream=None, error=reason)
        state = _CaptureState(raw_url, cfg.allow_private_urls)

        def handle_response(response: Any) -> None:
            # Only a successful response may lock a candidate; a rejected
            # candidate is skipped and sniffing continues (see _CaptureState).
            state.on_response(
                response.url,
                response.status,
                response.headers.get("content-type") or "",
                response.request.headers.get("referer"),
                response.headers.get("content-length"),
            )

        browser = self._ensure_browser()
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": cfg.viewport_width, "height": cfg.viewport_height},
        )
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            window.open = () => null;
        """)
        _seed_context_cookies(context, cfg.cookies_file)

        page = context.new_page()
        page.on("popup", lambda popup: popup.close())
        page.on("response", handle_response)

        error_msg: str | None = None
        page_title = ""
        cookies_dict: dict[str, str] = {}

        try:
            page.goto(raw_url, wait_until="domcontentloaded", timeout=cfg.goto_timeout_ms)
            start = time.monotonic()
            clicks = 0

            while not state.captured_url and (time.monotonic() - start) < cfg.wait_sec:
                if clicks < cfg.max_clicks and (time.monotonic() - start) > (
                    cfg.click_interval_sec + clicks * cfg.click_interval_sec
                ):
                    clicks += 1
                    self._nudge_player(page, cfg, clicks)

                page.wait_for_timeout(cfg.poll_interval_ms)

        except Exception as exc:
            if "Timeout" in type(exc).__name__:
                error_msg = "Timeout saat memuat halaman"
            else:
                error_msg = f"Browser error: {exc}"

        captured = state.finalize()
        try:

            if captured["url"]:
                try:
                    page_title = (page.title() or "").strip()
                except Exception:
                    page_title = ""
                try:
                    raw_cookies = context.cookies([captured["url"], raw_url])
                    cookies_dict = {c["name"]: c["value"] for c in raw_cookies if "name" in c}
                except Exception:
                    cookies_dict = {}
            elif not error_msg:
                error_msg = f"Stream tidak terdeteksi dalam {int(cfg.wait_sec)} detik"
        finally:
            try:
                context.close()
            except Exception:
                pass

        if not captured["url"]:
            return SniffResult(stream=None, error=error_msg or "Stream tidak tertangkap")

        return SniffResult(
            stream=StreamInfo(
                stream_url=captured["url"],
                referer=captured["referer"] or raw_url,
                user_agent=USER_AGENT,
                cookies=cookies_dict,
                page_title=page_title,
                content_type=captured["content_type"],
            ),
            error=None,
        )

    @staticmethod
    def _nudge_player(page: Any, cfg: SnifferConfig, click_num: int = 1) -> None:
        """Click probable player overlays and trigger video.play() across frames."""
        clicked = False
        if click_num % 2 == 1:
            for selector in ("video", "[class*='play']", "[id*='play']", "iframe"):
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0:
                        box = loc.bounding_box()
                        if box and box["width"] >= 40 and box["height"] >= 40:
                            page.mouse.click(
                                box["x"] + box["width"] / 2,
                                box["y"] + box["height"] / 2,
                            )
                            clicked = True
                            break
                except Exception:
                    continue

        if not clicked:
            try:
                page.mouse.click(cfg.viewport_width / 2, cfg.viewport_height / 2)
            except Exception:
                pass

        for frame in page.frames:
            try:
                frame.evaluate("""() => {
                    document.querySelectorAll('video').forEach(v => {
                        v.muted = true;
                        v.play().catch(() => {});
                    });
                }""")
            except Exception:
                pass

