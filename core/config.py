"""Centralized configuration, constants, and URL filtering rules."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FILE_DONE = "downloaded.txt"
FILE_FAIL = "failed.txt"
DOWNLOADS_DIR = "downloads"
LINKS_DIR = "links"
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")

DEFAULT_STRATEGY = "auto"

YTDLP_PRESETS: dict[str, tuple[str, list[str]]] = {
    "auto": ("Auto", []),
    "mp4_best": (
        "MP4 Terbaik (Hemat kompatibel HP)",
        [
            "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "--merge-output-format", "mp4",
        ],
    ),
    "mp4_720": (
        "MP4 Maks 720p",
        [
            "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]/b",
            "--merge-output-format", "mp4",
        ],
    ),
    "mp4_480": (
        "MP4 Hemat Kuota (480p)",
        [
            "-f", "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480][ext=mp4]/bv*[height<=480]+ba/b[height<=480]/b",
            "--merge-output-format", "mp4",
        ],
    ),
    "audio_mp3": (
        "Audio Saja (MP3)",
        ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"],
    ),
}


def is_termux_env() -> bool:
    """Return True when running inside Termux on Android."""
    prefix = os.environ.get("PREFIX", "")
    return "com.termux" in prefix or os.path.isdir("/data/data/com.termux/files/usr")


def get_downloads_dir(fallback: str = DOWNLOADS_DIR) -> str:
    """Return Android shared Download dir on Termux when accessible, else local downloads/."""
    if is_termux_env():
        for candidate in (
            os.path.expanduser("~/storage/downloads"),
            "/sdcard/Download",
            "/storage/emulated/0/Download",
        ):
            if os.path.isdir(candidate) and os.access(candidate, os.W_OK):
                return os.path.join(candidate, "yt-dlp-downloader")
    return fallback

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
}

FOLDER_PATTERNS = ("/f/", "/folder/")

# Host-level ad / tracker domains or subdomains (checked against netloc only).
AD_HOST_PATTERNS = (
    "assets.",
    ".assets.",
    "ads.",
    ".ads.",
    "adserver",
    "adservice",
    "doubleclick",
    "googlesyndication",
    "exoclick",
    "tsyndicate",
    "trafficjunky",
    "juicyads",
    "popads",
    "propeller",
    "clickadu",
    "adsterra",
)

# Bounded path/query ad tokens so legitimate segments like /uploads/ or /downloads/ pass.
AD_TOKEN_RE = re.compile(
    r"(?:^|[/?&=_.-])(ad|ads|advert|adserver|adservice|vast|vpaid|banner|promo)(?:$|[/?&=_.-])",
    re.IGNORECASE,
)

STREAM_CONTENT_TYPES = (
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
)

CONTENT_TYPE_EXT_MAP = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/mp2t": ".ts",
    "application/vnd.apple.mpegurl": ".m3u8",
    "application/x-mpegurl": ".m3u8",
}


@dataclass(frozen=True)
class SnifferConfig:
    """Tuning parameters for the Playwright network sniffer."""

    wait_sec: float = 20.0
    goto_timeout_ms: int = 30000
    max_clicks: int = 6
    click_interval_sec: float = 1.5
    poll_interval_ms: int = 350
    viewport_width: int = 1280
    viewport_height: int = 720
    cookies_file: str = COOKIES_FILE
    # SSRF guard: private/internal addresses are blocked. Only tests that
    # serve fixtures on 127.0.0.1 may enable this; the menu never does.
    allow_private_urls: bool = False


@dataclass(frozen=True)
class DownloadConfig:
    """Tuning parameters for the stream downloader."""

    engine: str = "yt-dlp"
    fallback_to_native: bool = True
    format_preset: str = "auto"
    cookies_file: str = COOKIES_FILE
    timeout_sec: int = 30
    chunk_size: int = 65536
    max_retries: int = 3
    retry_backoff_sec: float = 1.5
    hls_segment_workers: int = 4
    batch_workers: int = 2
    no_playlist: bool = True
    use_cookie_temp_file: bool = True
    # Two output choices only: "mp4" or "mp3" (never .ts from HLS).
    output_format: str = "mp4"
    # SSRF guard: private/internal addresses are blocked. Only tests that
    # serve fixtures on 127.0.0.1 may enable this; the menu never does.
    allow_private_urls: bool = False


def is_ad_url(url: str) -> bool:
    """Return True if the URL belongs to a known ad/tracker host or bounded ad path."""
    parsed = urlparse(url.lower())
    host = parsed.netloc
    if any(pat in host for pat in AD_HOST_PATTERNS):
        return True
    path_and_query = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    return bool(AD_TOKEN_RE.search(path_and_query))


def is_candidate_stream_url(url: str) -> bool:
    """Return True if URL matches known stream URL structures."""
    url_lower = url.lower()
    if is_ad_url(url_lower):
        return False
    return ("/s/" in url_lower and "/i/" in url_lower) or ".m3u8" in url_lower

