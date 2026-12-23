"""HTML link grabber with pagination handling and per-folder .txt organization."""

from __future__ import annotations

import os
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from core.config import COOKIES_FILE, DEFAULT_HEADERS, LINKS_DIR
from core.cookies import load_cookie_records, seed_requests_session
from core.urls import blocked_url_reason
from core.storage import (
    clean_name,
    extract_url_only,
    is_folder_link,
    is_nav_folder_label,
    is_pagination_url,
    load_links,
    normalize_url,
    sanitize_filename,
    save_links,
    url_key,
    url_to_dirname,
    url_to_filename,
)


@dataclass(frozen=True)
class GrabOptions:
    """All grab settings in one packet; defaults match the old grab_url params."""

    keyword: str = ""
    folder_label: str = ""
    recursive: bool = False
    per_folder: bool = False
    max_depth: int = 3
    max_pages: int = 2000
    timeout_sec: int = 15
    links_root: str = LINKS_DIR
    delay_sec: float = 0.0
    max_retries: int = 0
    retry_backoff_sec: float = 1.0
    cookies_file: str = COOKIES_FILE
    # Only for local test fixtures; production never enables this.
    allow_private_urls: bool = False


@dataclass(frozen=True)
class GrabResult:
    """Summary returned after grabbing links from a target URL."""

    filename: str | None
    added: int
    total: int
    folders_crawled: int = 1
    folder_dir: str | None = None
    files_created: int = 0
    error: str | None = None
    # (url, error) for pages that failed while the rest of the grab continued.
    failed_pages: tuple[tuple[str, str], ...] = ()


def clean_target_url(raw_input: str) -> str:
    """Strip pasted ' <Name>' metadata and ensure an http(s):// scheme."""
    cleaned = extract_url_only(raw_input).split()[0] if raw_input.strip() else ""
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned
    return normalize_url(cleaned)

_SRC_SET_DESCRIPTOR_RE = re.compile(r"(\d+(?:\.\d+)?)(w|x)$")
_M3U8_URL_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?\.m3u8(?:[?#][^\s"'<>\\]*)?""",
    re.IGNORECASE,
)


def _parse_srcset(value: str) -> list[tuple[str, float]]:
    """Parse srcset into (url, priority) pairs; higher priority wins."""
    candidates: list[tuple[str, float]] = []
    for part in value.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        priority = 1.0
        if len(bits) > 1:
            match = _SRC_SET_DESCRIPTOR_RE.search(bits[1])
            if match:
                priority = float(match.group(1))
        candidates.append((bits[0], priority))
    return candidates


def _best_srcset(value: str) -> str | None:
    candidates = _parse_srcset(value)
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[1])[0]


def _extract_m3u8_urls(html: str) -> list[str]:
    """Find http(s) .m3u8 URLs in HTML, including JS-escaped slashes."""
    normalized = html.replace("\\/", "/")
    urls: list[str] = []
    for match in _M3U8_URL_RE.finditer(normalized):
        url = match.group(0).rstrip(")],;,\"'")
        if url.startswith(("http://", "https://")):
            urls.append(url)
    return urls


def _add_found_url(
    found: dict[str, str],
    base_url: str,
    base_key: str,
    raw_url: str,
    name: str,
) -> None:
    """Add one normalized HTTP(S) URL unless it is the base page or invalid."""
    raw_url = (raw_url or "").strip()
    if not raw_url or raw_url.startswith(("data:", "blob:", "#", "javascript:", "mailto:", "tel:")):
        return
    full_url = normalize_url(urljoin(base_url, raw_url))
    if not full_url.startswith(("http://", "https://")):
        return
    if url_key(full_url) == base_key:
        return
    found.setdefault(full_url, clean_name(name, full_url))

def extract_links_from_html(base_url: str, html: str) -> dict[str, str]:
    """Extract HTTP(S) links from <a href>, lazy media attrs, and inline m3u8 JSON."""
    soup = BeautifulSoup(html, "html.parser")
    base_key = url_key(base_url)
    found: dict[str, str] = {}

    for tag in soup.find_all("a", href=True):
        raw_href = (tag.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        raw_name = tag.get_text(" ", strip=True) or tag.get("title") or ""
        if not raw_name:
            img = tag.find("img", alt=True)
            raw_name = img["alt"] if img else ""
        _add_found_url(found, base_url, base_key, raw_href, raw_name)

    # Lazy anchors may hide the real URL in data-src when href is a placeholder.
    for tag in soup.find_all("a"):
        href = (tag.get("href") or "").strip()
        if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        raw_src = (tag.get("data-src") or "").strip()
        if not raw_src:
            continue
        raw_name = tag.get("title") or tag.get_text(" ", strip=True)
        _add_found_url(found, base_url, base_key, raw_src, raw_name)

    for tag in soup.find_all(["video", "source"]):
        srcset = (tag.get("srcset") or tag.get("data-srcset") or "").strip()
        raw_url = _best_srcset(srcset) if srcset else ""
        if not raw_url:
            raw_url = (tag.get("data-src") or tag.get("src") or "").strip()
        if not raw_url:
            continue
        raw_name = tag.get("title") or ""
        _add_found_url(found, base_url, base_key, raw_url, raw_name)

    for raw_url in _extract_m3u8_urls(html):
        _add_found_url(found, base_url, base_key, raw_url, "Stream (m3u8)")

    return found


def _site_host(url: str) -> str:
    """Hostname for same-site comparison; www.example.com == example.com."""
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _should_follow_pagination(url: str, label: str, visited: set[str]) -> bool:
    """Return True for forward pagination links not yet visited (skipping redundant ?p=1)."""
    if label.strip().lower() in {"←", "«", "← back", "back", "prev", "previous"}:
        return False
    k = url_key(url)
    base_no_p1 = re.sub(r"[?&]p=1$", "", k)
    if k in visited:
        return False
    if k.endswith("?p=1") and base_no_p1 in visited:
        return False
    return True


def _fetch_page(
    session: requests.Session,
    url: str,
    timeout_sec: int,
    max_retries: int,
    retry_backoff_sec: float,
) -> requests.Response:
    """GET a page, retrying transient network/5xx/429 failures when asked."""
    last_error: requests.RequestException | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = session.get(url, timeout=timeout_sec)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 400 <= status < 500 and status != 429:
                raise
            last_error = exc
        except requests.RequestException as exc:
            last_error = exc
        if attempt < max_retries:
            time.sleep(retry_backoff_sec * (attempt + 1))
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"Gagal mengambil {url}")


def grab_url(
    raw_input: str,
    options: GrabOptions | None = None,
    session: requests.Session | None = None,
    status_cb: Callable[[str], None] | None = None,
) -> GrabResult:
    """Fetch target URL and persist links either into one .txt or one .txt per sub-folder.

    When grab_url creates its own session it is seeded with the user's
    cookies.txt; an injected session is left untouched (tests own it).
    Session and status_cb are runtime dependencies, not options.
    """
    opts = options if options is not None else GrabOptions()
    keyword = opts.keyword
    folder_label = opts.folder_label
    recursive = opts.recursive
    per_folder = opts.per_folder
    max_depth = opts.max_depth
    max_pages = opts.max_pages
    timeout_sec = opts.timeout_sec
    links_root = opts.links_root
    delay_sec = opts.delay_sec
    max_retries = opts.max_retries
    retry_backoff_sec = opts.retry_backoff_sec
    cookies_file = opts.cookies_file
    allow_private_urls = opts.allow_private_urls
    target_url = clean_target_url(raw_input)
    if not target_url:
        return GrabResult(filename=None, added=0, total=0, folders_crawled=0, error="URL kosong")
    # SSRF guard also for a private target the user pasted, per explicit
    # approval; allow_private_urls exists only for local test fixtures.
    if not allow_private_urls:
        reason = blocked_url_reason(target_url)
        if reason:
            return GrabResult(
                filename=None, added=0, total=0, folders_crawled=0, error=reason
            )

    kw = keyword.strip().lower()
    base_label = folder_label.strip()

    own_session = session is None
    sess = session or requests.Session()
    sess.headers.update(DEFAULT_HEADERS)
    if own_session:
        seed_requests_session(sess, load_cookie_records(cookies_file))

    # Queue items: (url, depth, bucket_name, sub_prefix)
    visited: set[str] = {url_key(target_url)}
    queue: deque[tuple[str, int, str | None, str]] = deque([(target_url, 0, None, base_label)])
    added = 0
    folders_crawled = 0

    if per_folder:
        folder_dir = os.path.join(links_root, url_to_dirname(target_url))
        single_file: str | None = None
        buckets: dict[str, dict[str, str]] = {}
    else:
        folder_dir = None
        single_file = os.path.join(links_root, url_to_filename(target_url))
        buckets = {"_single": load_links(single_file)}

    def _get_bucket(bucket_stem: str) -> dict[str, str]:
        if bucket_stem not in buckets:
            assert folder_dir is not None
            existing_path = os.path.join(folder_dir, f"{bucket_stem}.txt")
            buckets[bucket_stem] = load_links(existing_path)
        return buckets[bucket_stem]

    def _flush_results() -> tuple[int, int]:
        if per_folder and folder_dir is not None:
            os.makedirs(folder_dir, exist_ok=True)
            written_files = 0
            total_links = 0
            for stem, entries in buckets.items():
                if not entries:
                    continue
                save_links(os.path.join(folder_dir, f"{stem}.txt"), entries)
                written_files += 1
                total_links += len(entries)
            return written_files, total_links
        assert single_file is not None
        entries = buckets["_single"]
        if entries:
            save_links(single_file, entries)
            return 1, len(entries)
        return 0, 0

    start_host = _site_host(target_url)
    failed_pages: list[tuple[str, str]] = []
    pages_ok = 0

    try:
        while queue and folders_crawled < max_pages:
            current_url, depth, bucket_name, sub_prefix = queue.popleft()
            if status_cb:
                status_cb(f"Mengambil {current_url} (depth {depth})...")

            if delay_sec > 0 and folders_crawled > 0:
                time.sleep(delay_sec)

            # folders_crawled counts attempted pages (success + failure).
            folders_crawled += 1
            try:
                resp = _fetch_page(
                    sess,
                    current_url,
                    timeout_sec,
                    max_retries,
                    retry_backoff_sec,
                )
                if not allow_private_urls and getattr(resp, "url", None):
                    reason = blocked_url_reason(resp.url)
                    if reason:
                        raise ValueError(f"Redirect ke {reason[0].lower()}{reason[1:]}")
                found = extract_links_from_html(resp.url or current_url, resp.text)
                for link_url, name in found.items():
                    # Discovered private/internal links are neither crawled
                    # nor recorded, so they never reach the download stage.
                    if not allow_private_urls and blocked_url_reason(link_url):
                        continue
                    if is_folder_link(link_url):
                        # Only crawl folder/pagination links on the start site;
                        # external video links below are still recorded.
                        same_site = _site_host(link_url) == start_host
                        if is_pagination_url(link_url):
                            if (
                                same_site
                                and (recursive or per_folder)
                                and _should_follow_pagination(link_url, name, visited)
                            ):
                                visited.add(url_key(link_url))
                                queue.append((link_url, depth, bucket_name, sub_prefix))
                            continue

                        if is_nav_folder_label(name):
                            continue

                        if recursive or per_folder:
                            if same_site and depth < max_depth:
                                k = url_key(link_url)
                                if k not in visited:
                                    visited.add(k)
                                    if per_folder and depth == 0:
                                        top_name = f"{base_label} - {name}" if base_label else name
                                        queue.append((link_url, 1, sanitize_filename(top_name, "_root"), ""))
                                    else:
                                        child_prefix = f"{sub_prefix} - {name}" if sub_prefix else name
                                        queue.append((link_url, depth + 1, bucket_name, child_prefix))
                            continue

                    labeled_name = f"{sub_prefix} - {name}" if sub_prefix else name
                    if kw and kw not in f"{link_url} {labeled_name}".lower():
                        continue

                    target_stem = (bucket_name or "_root") if per_folder else "_single"
                    target_dict = _get_bucket(target_stem)
                    if link_url not in target_dict or target_dict[link_url] == "Tanpa Nama":
                        target_dict[link_url] = labeled_name
                        added += 1
                pages_ok += 1
            except Exception as exc:
                # One bad page must not abandon the rest of the queue.
                # KeyboardInterrupt is BaseException and still propagates.
                failed_pages.append((current_url, str(exc)))
                if status_cb:
                    status_cb(f"Gagal mengambil {current_url}: {exc} (lanjut ke halaman lain)")

        files_created, total_links = _flush_results()
        if failed_pages and pages_ok == 0 and total_links == 0:
            # Nothing at all could be fetched (e.g. the root page failed):
            # keep reporting this as a failed grab, as before.
            return GrabResult(
                filename=single_file,
                folder_dir=folder_dir,
                files_created=files_created,
                added=added,
                total=total_links,
                folders_crawled=folders_crawled,
                error=failed_pages[0][1],
                failed_pages=tuple(failed_pages),
            )
        return GrabResult(
            filename=single_file,
            folder_dir=folder_dir,
            files_created=files_created,
            added=added,
            total=total_links,
            folders_crawled=folders_crawled,
            failed_pages=tuple(failed_pages),
        )
    except Exception as exc:
        if added > 0:
            _flush_results()
        return GrabResult(
            filename=single_file,
            folder_dir=folder_dir,
            added=added,
            total=sum(len(v) for v in buckets.values()),
            folders_crawled=folders_crawled,
            error=str(exc),
            failed_pages=tuple(failed_pages),
        )
    finally:
        if own_session:
            sess.close()
