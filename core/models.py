"""Shared data models passed across grabber, sniffer, downloader, and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


@dataclass(frozen=True)
class StreamInfo:
    """Resolved media stream metadata captured by the sniffer."""

    stream_url: str
    referer: str
    user_agent: str
    cookies: dict[str, str] = field(default_factory=dict)
    page_title: str = ""
    content_type: str = ""
    apply_stream_headers: bool = True


@dataclass(frozen=True)
class SniffResult:
    """Result of sniffing a video page."""

    stream: StreamInfo | None = None
    error: str | None = None


class DownloadStrategy(str, Enum):
    """Preferred download strategy."""

    AUTO = "auto"
    DIRECT = "direct"
    SNIFF = "sniff"
    NATIVE = "native"


@dataclass(frozen=True)
class DownloadResult:
    """Outcome of downloading a stream to disk."""

    success: bool
    file_path: str | None = None
    bytes_written: int = 0
    error: str | None = None


@dataclass(frozen=True)
class ProgressSnapshot:
    """Progress telemetry reported to the terminal UI."""

    percent: float
    downloaded_bytes: int
    total_bytes: int | None
    speed_bps: float
    detail: str = ""

