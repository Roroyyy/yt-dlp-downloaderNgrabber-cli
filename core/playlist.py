"""Playlist detection and flat playlist listing via yt-dlp.

The HTML grabber cannot read JavaScript playlist pages (e.g. YouTube).
yt-dlp understands those sites, so playlist URLs are listed through it
without downloading anything.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from urllib.parse import parse_qs, urlparse

from core.config import COOKIES_FILE

_PLAYLIST_PATH_RE = re.compile(
    r"/(playlist|playlists|sets|album|albums|channel|channels|user|users)/", re.IGNORECASE
)


def is_playlist_url(url: str) -> bool:
    """Heuristic: does this URL look like a playlist/channel listing?"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    query = parse_qs(parsed.query)
    if query.get("list"):
        return True
    return bool(_PLAYLIST_PATH_RE.search(parsed.path or ""))


def fetch_playlist_items(url: str) -> tuple[list[tuple[str, str]], str | None]:
    """Return ([(url, title), ...], error) using yt-dlp flat extraction."""
    exe = shutil.which("yt-dlp")
    cmd = [exe] if exe else ["python", "-m", "yt_dlp"]
    cmd += [
        "--flat-playlist",
        "--no-warnings",
        "--print", "%(webpage_url)s\t%(title)s",
    ]
    if os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    cmd += ["--", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f"yt-dlp tidak bisa dijalankan: {exc}"
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        item_url, _, title = line.partition("\t")
        item_url = item_url.strip()
        if not item_url.startswith(("http://", "https://")) or item_url in seen:
            continue
        seen.add(item_url)
        items.append((item_url, title.strip() or "Tanpa Nama"))
    if not items:
        err = (proc.stderr or "").strip().splitlines()
        detail = err[-1] if err else "playlist kosong atau tidak didukung yt-dlp"
        return [], detail
    return items, None
