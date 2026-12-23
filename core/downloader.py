"""Stream downloader supporting yt-dlp (default) and native Python HTTP/HLS fallback."""

from __future__ import annotations

import hashlib
import json
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable
from urllib.parse import unquote, urljoin, urlparse

import requests

from core.config import COOKIES_FILE, CONTENT_TYPE_EXT_MAP, YTDLP_PRESETS, DownloadConfig
from core.cookies import (
    CookieRecord,
    cookies_for_url,
    load_cookie_records,
    merge_cookie_records,
    seed_requests_session,
)
from core.models import DownloadResult, ProgressSnapshot, StreamInfo
from core.storage import resolve_unique_path, sanitize_filename
from core.urls import blocked_url_reason

ProgressCallback = Callable[[ProgressSnapshot], None]

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\*/(\d+)", re.IGNORECASE)
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


@dataclass(frozen=True)
class _HlsKey:
    method: str
    uri: str | None
    iv: bytes | None
    keyformat: str | None = None
    # Each #EXT-X-KEY occurrence is its own epoch, even when URI/IV repeat:
    # the key bytes at that URI may have rotated between occurrences.
    epoch: int = 0


@dataclass(frozen=True)
class _HlsSegment:
    index: int
    url: str
    key: _HlsKey | None


class _CancelledError(Exception):
    """Raised internally when user cancels active download."""


def is_hls_stream(url: str, content_type: str = "") -> bool:
    """Return True if the stream is an HLS playlist based on URL or Content-Type."""
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl"):
        return True
    path_lower = urlparse(url).path.lower()
    return path_lower.endswith(".m3u8") or ".m3u8" in url.lower()


def _build_session(stream: StreamInfo, cookies_file: str = COOKIES_FILE) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": stream.user_agent,
        "Referer": stream.referer,
        "Accept-Encoding": "identity;q=1, *;q=0",
    })
    # The user's cookies.txt first (jar does domain/path matching), then sniffed
    # cookies override: they are the freshest state from the page itself.
    seed_requests_session(session, load_cookie_records(cookies_file))
    if stream.cookies:
        session.cookies.update(stream.cookies)
    return session


def _extract_filename_from_disposition(header_val: str | None) -> str | None:
    if not header_val:
        return None
    match_utf8 = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", header_val, re.IGNORECASE)
    if match_utf8:
        return unquote(match_utf8.group(1)).strip(' "\'')
    match_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', header_val, re.IGNORECASE)
    if match_plain:
        return unquote(match_plain.group(1)).strip(' "\'')
    return None


def _guess_extension(url: str, content_type: str = "", default_ext: str = ".mp4") -> str:
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in CONTENT_TYPE_EXT_MAP and CONTENT_TYPE_EXT_MAP[ct] != ".m3u8":
        return CONTENT_TYPE_EXT_MAP[ct]
    path = urlparse(url).path.lower()
    for ext in (".mp4", ".webm", ".mkv", ".mov", ".ts", ".m4v"):
        if path.endswith(ext):
            return ext
    return default_ext


_MEDIA_EXT_RE = re.compile(r"(?:\.(?:mp4|mkv|webm|mov|ts|m4v|avi|flv))+$", re.IGNORECASE)


def _strip_media_ext(name: str) -> str:
    """Remove trailing media extensions (including duplicates like .mp4.mp4) from a title."""
    stripped = _MEDIA_EXT_RE.sub("", (name or "").strip()).strip(" .")
    return stripped or (name or "").strip()


def _choose_stem(preferred_name: str, stream: StreamInfo, disposition_name: str | None = None) -> str:
    if preferred_name and preferred_name.strip() and preferred_name.strip() != "Tanpa Nama":
        return sanitize_filename(_strip_media_ext(preferred_name))
    if stream.page_title and stream.page_title.strip():
        return sanitize_filename(_strip_media_ext(stream.page_title))
    if disposition_name:
        return sanitize_filename(_strip_media_ext(disposition_name))
    tail = unquote(urlparse(stream.referer or stream.stream_url).path.rstrip("/").split("/")[-1])
    return sanitize_filename(_strip_media_ext(tail) or "video")


def _parse_attributes(attr_line: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for key, val in _ATTR_RE.findall(attr_line):
        attrs[key.upper()] = val.strip('"')
    return attrs


def _parse_iv(iv_hex: str | None, media_sequence: int) -> bytes:
    if iv_hex:
        cleaned = iv_hex.lower().removeprefix("0x").zfill(32)
        return bytes.fromhex(cleaned[-32:])
    return media_sequence.to_bytes(16, "big")


def _decrypt_aes128(data: bytes, key_bytes: bytes, iv: bytes) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key_bytes), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _CancelledError()


def _part_sidecar_path(part_path: str) -> str:
    return part_path + ".json"


def _read_part_sidecar(part_path: str) -> dict | None:
    """Return sidecar metadata, None if absent, {} if present but unreadable."""
    sidecar_path = _part_sidecar_path(part_path)
    if not os.path.exists(sidecar_path):
        return None
    try:
        with open(sidecar_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_part_sidecar(
    part_path: str,
    stream: StreamInfo,
    total_bytes: int | None,
    headers: object,
) -> None:
    """Record which URL a .part belongs to so a later resume can verify identity."""
    get = getattr(headers, "get", None)
    data = {
        "url": stream.stream_url,
        "total_bytes": total_bytes,
        "etag": get("ETag") if get else None,
        "last_modified": get("Last-Modified") if get else None,
    }
    sidecar_path = _part_sidecar_path(part_path)
    tmp_path = sidecar_path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_path, sidecar_path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _discard_part(part_path: str) -> None:
    for path in (part_path, _part_sidecar_path(part_path)):
        try:
            os.remove(path)
        except OSError:
            pass


def _remove_part_sidecar(part_path: str) -> None:
    try:
        os.remove(_part_sidecar_path(part_path))
    except OSError:
        pass


def _download_direct(
    stream: StreamInfo,
    out_dir: str,
    preferred_name: str,
    config: DownloadConfig,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> DownloadResult:
    if not config.allow_private_urls:
        reason = blocked_url_reason(stream.stream_url)
        if reason:
            return DownloadResult(success=False, error=reason)
    session = _build_session(stream, config.cookies_file)
    stem = _choose_stem(preferred_name, stream)
    ext = _guess_extension(stream.stream_url, stream.content_type, ".mp4")
    target_path = resolve_unique_path(out_dir, stem, ext)
    part_path = target_path + ".part"

    last_error = "Gagal mengunduh stream"
    try:
        for attempt in range(config.max_retries + 1):
            restarts = 0
            while True:
                try:
                    _check_cancel(cancel_event)
                    existing = os.path.getsize(part_path) if os.path.exists(part_path) else 0
                    sidecar = _read_part_sidecar(part_path)
                    if existing > 0 and sidecar is not None:
                        known_total = sidecar.get("total_bytes")
                        if sidecar.get("url") != stream.stream_url or (
                            isinstance(known_total, int) and existing > known_total
                        ):
                            # .part belongs to another URL (or is already oversized):
                            # never mix bytes from two sources.
                            _discard_part(part_path)
                            existing = 0
                            sidecar = None
                    elif existing == 0 and sidecar is not None and sidecar.get("url") != stream.stream_url:
                        _remove_part_sidecar(part_path)
                        sidecar = None
                    # A legacy .part without sidecar is kept (deleting the user's
                    # existing partials would lose data); it may only resume
                    # after the Content-Range start check below, and a sidecar
                    # is written before any new bytes land.
                    req_headers = {"Range": f"bytes={existing}-"}

                    with session.get(
                        stream.stream_url,
                        headers=req_headers,
                        stream=True,
                        timeout=config.timeout_sec,
                    ) as resp:
                        if resp.status_code == 416:
                            total_match = _CONTENT_RANGE_TOTAL_RE.search(resp.headers.get("Content-Range", ""))
                            known_total = sidecar.get("total_bytes") if sidecar else None
                            if (
                                total_match
                                and existing == int(total_match.group(1))
                                and existing > 0
                                and not (isinstance(known_total, int) and known_total != existing)
                            ):
                                os.replace(part_path, target_path)
                                _remove_part_sidecar(part_path)
                                return DownloadResult(success=True, file_path=target_path, bytes_written=existing)
                            if existing == 0:
                                raise IOError("HTTP 416 untuk download baru")
                            _discard_part(part_path)
                            restarts += 1
                            if restarts > 2:
                                raise IOError("Resume tidak konsisten (416), menyerah")
                            continue

                        if resp.status_code >= 500 or resp.status_code == 429:
                            raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                        resp.raise_for_status()
                        # Redirects are followed by requests; refuse to keep
                        # bytes that ultimately came from an internal address.
                        if not config.allow_private_urls and getattr(resp, "url", None):
                            reason = blocked_url_reason(resp.url)
                            if reason:
                                raise IOError(f"Redirect ke {reason[0].lower()}{reason[1:]}")

                        # Refine extension/stem once on first fresh response if needed.
                        if attempt == 0 and restarts == 0 and existing == 0:
                            disp_name = _extract_filename_from_disposition(resp.headers.get("Content-Disposition"))
                            new_ext = _guess_extension(stream.stream_url, resp.headers.get("Content-Type", ""), ext)
                            new_stem = _choose_stem(preferred_name, stream, disp_name)
                            if new_ext != ext or new_stem != stem:
                                target_path = resolve_unique_path(out_dir, new_stem, new_ext)
                                part_path = target_path + ".part"

                        if existing > 0 and sidecar:
                            identity_changed = any(
                                sidecar.get(key)
                                and resp.headers.get(header)
                                and sidecar.get(key) != resp.headers.get(header)
                                for key, header in (("etag", "ETag"), ("last_modified", "Last-Modified"))
                            )
                            if identity_changed:
                                _discard_part(part_path)
                                restarts += 1
                                if restarts > 2:
                                    raise IOError("File di server berubah, resume dibatalkan")
                                continue

                        if resp.status_code == 206:
                            cr_match = _CONTENT_RANGE_RE.search(resp.headers.get("Content-Range", ""))
                            if cr_match is None:
                                if existing == 0:
                                    raise IOError("HTTP 206 tanpa Content-Range")
                                _discard_part(part_path)
                                restarts += 1
                                if restarts > 2:
                                    raise IOError("Resume tanpa Content-Range, menyerah")
                                continue
                            range_start = int(cr_match.group(1))
                            range_end = int(cr_match.group(2))
                            if cr_match.group(3) != "*":
                                total_bytes: int | None = int(cr_match.group(3))
                            else:
                                cl = resp.headers.get("Content-Length")
                                total_bytes = existing + int(cl) if cl and cl.isdigit() else None
                            known_total = sidecar.get("total_bytes") if sidecar else None
                            if (
                                range_start != existing
                                or range_end < range_start
                                or (total_bytes is not None and range_end >= total_bytes)
                                or (
                                    isinstance(known_total, int)
                                    and total_bytes is not None
                                    and known_total != total_bytes
                                )
                            ):
                                if existing == 0:
                                    raise IOError(
                                        f"Content-Range tidak masuk akal untuk download baru: "
                                        f"{resp.headers.get('Content-Range', '')}"
                                    )
                                # Server is sending from a different offset (or a
                                # different file): appending would mix sources.
                                _discard_part(part_path)
                                restarts += 1
                                if restarts > 2:
                                    raise IOError("Resume tidak konsisten (Content-Range), menyerah")
                                continue
                            mode = "ab" if existing > 0 else "wb"
                            downloaded = existing
                        else:
                            mode = "wb"
                            downloaded = 0
                            cl = resp.headers.get("Content-Length")
                            total_bytes = int(cl) if cl and cl.isdigit() else None

                        _write_part_sidecar(part_path, stream, total_bytes, resp.headers)

                        start_t = time.monotonic()
                        session_bytes = 0
                        last_report = 0.0

                        with open(part_path, mode) as out_file:
                            for chunk in resp.iter_content(chunk_size=config.chunk_size):
                                _check_cancel(cancel_event)
                                if not chunk:
                                    continue
                                out_file.write(chunk)
                                chunk_len = len(chunk)
                                downloaded += chunk_len
                                session_bytes += chunk_len

                                now = time.monotonic()
                                if progress_cb and (now - last_report >= 0.15):
                                    elapsed = max(now - start_t, 0.001)
                                    pct = (downloaded / total_bytes * 100.0) if total_bytes else 0.0
                                    progress_cb(ProgressSnapshot(
                                        percent=min(pct, 100.0),
                                        downloaded_bytes=downloaded,
                                        total_bytes=total_bytes,
                                        speed_bps=session_bytes / elapsed,
                                    ))
                                    last_report = now

                        if total_bytes is not None and downloaded > total_bytes:
                            _discard_part(part_path)
                            raise IOError(
                                f"Ukuran melebihi total dari server ({downloaded}/{total_bytes} bytes)"
                            )

                        if total_bytes is not None and downloaded < total_bytes:
                            raise IOError(f"Stream terputus ({downloaded}/{total_bytes} bytes)")

                        if downloaded == 0:
                            raise IOError("File stream kosong (0 bytes)")

                        if progress_cb:
                            elapsed = max(time.monotonic() - start_t, 0.001)
                            progress_cb(ProgressSnapshot(
                                percent=100.0,
                                downloaded_bytes=downloaded,
                                total_bytes=total_bytes or downloaded,
                                speed_bps=session_bytes / elapsed,
                            ))

                        os.replace(part_path, target_path)
                        _remove_part_sidecar(part_path)
                        return DownloadResult(success=True, file_path=target_path, bytes_written=downloaded)

                except _CancelledError:
                    return DownloadResult(success=False, error="Dibatalkan pengguna")
                except (requests.RequestException, IOError) as exc:
                    last_error = str(exc)
                    break

            if attempt < config.max_retries:
                time.sleep(config.retry_backoff_sec * (attempt + 1))

        return DownloadResult(success=False, error=last_error)
    finally:
        session.close()

def _resolve_media_playlist(
    session: requests.Session,
    playlist_url: str,
    timeout_sec: int,
    allow_private_urls: bool = False,
) -> tuple[str, str]:
    """Fetch playlist and follow master variant with highest BANDWIDTH if needed."""
    resp = session.get(playlist_url, timeout=timeout_sec)
    resp.raise_for_status()
    text = resp.text
    final_url = resp.url or playlist_url
    if not allow_private_urls:
        reason = blocked_url_reason(final_url)
        if reason:
            raise ValueError(f"Redirect playlist ke {reason[0].lower()}{reason[1:]}")

    if "#EXT-X-STREAM-INF" not in text:
        return final_url, text

    lines = [ln.strip() for ln in text.splitlines()]
    # Separate audio renditions (#EXT-X-MEDIA TYPE=AUDIO with its own URI)
    # are not muxed by the native engine; downloading only the video variant
    # would silently produce a silent video, so reject clearly instead.
    audio_groups: set[str] = set()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_attributes(line.split(":", 1)[1])
            if attrs.get("TYPE", "").upper() == "AUDIO" and attrs.get("URI"):
                audio_groups.add(attrs.get("GROUP-ID", ""))
    best_bw = -1
    best_uri: str | None = None
    best_audio_group: str | None = None
    for idx, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            attrs = _parse_attributes(line.split(":", 1)[1] if ":" in line else "")
            bw_str = attrs.get("BANDWIDTH", "0")
            bw = int(bw_str) if bw_str.isdigit() else 0
            # Find next non-empty, non-comment URI line.
            for j in range(idx + 1, len(lines)):
                if lines[j] and not lines[j].startswith("#"):
                    if bw >= best_bw:
                        best_bw = bw
                        best_uri = urljoin(final_url, lines[j])
                        best_audio_group = attrs.get("AUDIO")
                    break

    if best_audio_group is not None and best_audio_group in audio_groups:
        raise ValueError(
            "HLS dengan audio terpisah (EXT-X-MEDIA) belum didukung "
            "mode Native; coba mode Auto/Direct yt-dlp"
        )

    if not best_uri:
        raise ValueError("Master playlist .m3u8 tidak memiliki varian stream")

    if not allow_private_urls:
        reason = blocked_url_reason(best_uri)
        if reason:
            raise ValueError(f"Varian playlist HLS: {reason}")
    sub_resp = session.get(best_uri, timeout=timeout_sec)
    sub_resp.raise_for_status()
    if not allow_private_urls and getattr(sub_resp, "url", None):
        reason = blocked_url_reason(sub_resp.url)
        if reason:
            raise ValueError(f"Redirect varian playlist ke {reason[0].lower()}{reason[1:]}")
    return (sub_resp.url or best_uri), sub_resp.text


def _parse_media_playlist(
    playlist_url: str,
    text: str,
) -> tuple[str | None, int, list[_HlsSegment]]:
    """Parse #EXT-X-MAP, #EXT-X-MEDIA-SEQUENCE, #EXT-X-KEY, and segment URLs."""
    init_url: str | None = None
    media_sequence = 0
    current_key: _HlsKey | None = None
    key_epoch = 0
    segments: list[_HlsSegment] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-BYTERANGE"):
            raise ValueError(
                "HLS dengan EXT-X-BYTERANGE belum didukung mode Native; "
                "coba mode Auto/Direct yt-dlp"
            )
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            val = line.split(":", 1)[1].strip()
            if val.isdigit():
                media_sequence = int(val)
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _parse_attributes(line.split(":", 1)[1])
            if attrs.get("BYTERANGE"):
                raise ValueError(
                    "HLS dengan EXT-X-BYTERANGE belum didukung mode Native; "
                    "coba mode Auto/Direct yt-dlp"
                )
            uri = attrs.get("URI")
            if uri:
                new_init_url = urljoin(playlist_url, uri)
                if segments and new_init_url != init_url:
                    raise ValueError(
                        "HLS dengan EXT-X-MAP yang berubah di tengah stream "
                        "belum didukung mode Native; coba mode Auto/Direct yt-dlp"
                    )
                init_url = new_init_url
        elif line.startswith("#EXT-X-KEY:"):
            attrs = _parse_attributes(line.split(":", 1)[1])
            method = attrs.get("METHOD", "NONE").upper()
            keyformat = attrs.get("KEYFORMAT")
            key_epoch += 1
            if method == "NONE" and not keyformat:
                current_key = None
            else:
                key_uri = attrs.get("URI")
                iv_raw = attrs.get("IV")
                iv_bytes = _parse_iv(iv_raw, media_sequence + len(segments)) if iv_raw else None
                current_key = _HlsKey(
                    method=method,
                    uri=urljoin(playlist_url, key_uri) if key_uri and method != "NONE" else None,
                    iv=iv_bytes,
                    keyformat=keyformat,
                    epoch=key_epoch,
                )
        elif not line.startswith("#"):
            segments.append(_HlsSegment(
                index=len(segments),
                url=urljoin(playlist_url, line),
                key=current_key,
            ))

    return init_url, media_sequence, segments


def _probe_segment_sizes(
    session: requests.Session,
    segments: list[_HlsSegment],
    timeout_sec: int,
    workers: int,
) -> dict[int, int]:
    """HEAD each segment to learn its size; missing entries mean total stays unknown."""
    sizes: dict[int, int] = {}

    def probe(seg: _HlsSegment) -> None:
        try:
            resp = session.head(seg.url, timeout=timeout_sec)
            if resp.status_code != 200:
                return
            length = resp.headers.get("Content-Length", "")
            if length.isdigit():
                sizes[seg.index] = int(length)
        except requests.RequestException:
            return

    if not segments:
        return sizes
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(segments)))) as pool:
        list(pool.map(probe, segments))
    return sizes


def _convert_with_ffmpeg(src_path: str, dst_path: str, output_format: str) -> bool:
    """Convert media to MP4 (stream copy) or MP3 (audio extract) via ffmpeg.

    False when ffmpeg is missing/fails; partial output is removed.
    """
    if not ffmpeg_available():
        return False
    if output_format.strip().lower() == "mp3":
        codec_args = ["-vn", "-codec:a", "libmp3lame", "-q:a", "2"]
    else:
        codec_args = ["-c", "copy"]
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                src_path,
                *codec_args,
                dst_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        try:
            os.remove(dst_path)
        except OSError:
            pass
        return False

    if proc.returncode != 0 or not os.path.isfile(dst_path) or os.path.getsize(dst_path) == 0:
        try:
            os.remove(dst_path)
        except OSError:
            pass
        return False
    return True


def _remux_to_mp4(src_path: str, dst_path: str) -> bool:
    """Remux a media file to MP4 with stream copy; False when ffmpeg is missing/fails."""
    return _convert_with_ffmpeg(src_path, dst_path, "mp4")


def _download_hls(
    stream: StreamInfo,
    out_dir: str,
    preferred_name: str,
    config: DownloadConfig,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> DownloadResult:
    if not config.allow_private_urls:
        reason = blocked_url_reason(stream.stream_url)
        if reason:
            return DownloadResult(success=False, error=reason)
    session = _build_session(stream, config.cookies_file)
    url_hash = hashlib.sha1(stream.stream_url.encode("utf-8")).hexdigest()[:10]
    tmp_dir = os.path.join(out_dir, f".hls_tmp_{url_hash}")

    try:
        _check_cancel(cancel_event)
        media_url, media_text = _resolve_media_playlist(
            session, stream.stream_url, config.timeout_sec, config.allow_private_urls
        )
        init_url, media_seq, segments = _parse_media_playlist(media_url, media_text)
        if not segments:
            return DownloadResult(success=False, error="Playlist .m3u8 kosong")

        # SSRF guard for playlist-derived URLs: a public playlist must not
        # point segments/keys/init at the user's own network. Checked before any
        # probe or fetch of those URLs.
        if not config.allow_private_urls:
            derived = [("init HLS", init_url)] if init_url else []
            derived += [("segmen HLS", seg.url) for seg in segments]
            derived += [
                ("key HLS", seg.key.uri)
                for seg in segments
                if seg.key is not None and seg.key.uri
            ]
            for label, derived_url in derived:
                reason = blocked_url_reason(derived_url)
                if reason:
                    return DownloadResult(
                        success=False, error=f"{label}: {reason}"
                    )

        os.makedirs(tmp_dir, exist_ok=True)
        output_format = "mp3" if config.output_format.strip().lower() == "mp3" else "mp4"
        stem = _choose_stem(preferred_name, stream)
        target_path = resolve_unique_path(out_dir, stem, f".{output_format}")
        part_path = target_path + ".part"

        total_segs = len(segments)
        total_bytes: int | None = None
        sizes = _probe_segment_sizes(
            session,
            segments,
            config.timeout_sec,
            min(8, config.hls_segment_workers),
        )
        if len(sizes) == total_segs:
            total_bytes = sum(sizes.values())

        # Fetch AES keys once per #EXT-X-KEY epoch, not per URI: the bytes at
        # a repeated URI may have rotated since the previous occurrence.
        key_cache: dict[int, bytes] = {}
        for seg in segments:
            if seg.key:
                if seg.key.keyformat and seg.key.keyformat != "identity":
                    return DownloadResult(
                        success=False,
                        error=f"KEYFORMAT HLS tidak didukung: {seg.key.keyformat}",
                    )
                if seg.key.method == "NONE":
                    continue
                if seg.key.method != "AES-128":
                    return DownloadResult(success=False, error=f"Metode enkripsi HLS tidak didukung: {seg.key.method}")
                if not seg.key.uri:
                    return DownloadResult(success=False, error="HLS AES-128 tidak memiliki URI key")
                if seg.key.epoch not in key_cache:
                    _check_cancel(cancel_event)
                    k_resp = session.get(seg.key.uri, timeout=config.timeout_sec)
                    k_resp.raise_for_status()
                    if len(k_resp.content) != 16:
                        return DownloadResult(
                            success=False,
                            error=(
                                f"Ukuran key HLS AES-128 tidak valid: "
                                f"{len(k_resp.content)} bytes (harus 16 bytes)"
                            ),
                        )
                    key_cache[seg.key.epoch] = k_resp.content

        init_path = os.path.join(tmp_dir, "init.bin")
        if init_url and not (os.path.exists(init_path) and os.path.getsize(init_path) > 0):
            _check_cancel(cancel_event)
            i_resp = session.get(init_url, timeout=config.timeout_sec)
            i_resp.raise_for_status()
            with open(init_path, "wb") as f:
                f.write(i_resp.content)

        completed_count = 0
        downloaded_bytes = 0
        lock = threading.Lock()
        start_t = time.monotonic()

        def fetch_segment(seg: _HlsSegment) -> str:
            _check_cancel(cancel_event)
            seg_path = os.path.join(tmp_dir, f"seg_{seg.index:06d}.bin")
            if os.path.exists(seg_path) and os.path.getsize(seg_path) > 0:
                size = os.path.getsize(seg_path)
                with lock:
                    nonlocal completed_count, downloaded_bytes
                    completed_count += 1
                    downloaded_bytes += size
                return seg_path

            last_exc: Exception | None = None
            for attempt in range(config.max_retries + 1):
                _check_cancel(cancel_event)
                try:
                    resp = session.get(seg.url, timeout=config.timeout_sec)
                    if resp.status_code >= 500 or resp.status_code == 429:
                        raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                    resp.raise_for_status()
                    raw_data = resp.content
                    if seg.key and seg.key.uri:
                        iv = seg.key.iv or _parse_iv(None, media_seq + seg.index)
                        raw_data = _decrypt_aes128(raw_data, key_cache[seg.key.epoch], iv)

                    tmp_seg = seg_path + ".tmp"
                    with open(tmp_seg, "wb") as f:
                        f.write(raw_data)
                    os.replace(tmp_seg, seg_path)

                    with lock:
                        completed_count += 1
                        downloaded_bytes += len(raw_data)
                        if progress_cb:
                            elapsed = max(time.monotonic() - start_t, 0.001)
                            if total_bytes is not None:
                                pct = min(downloaded_bytes / total_bytes * 100.0, 100.0)
                            else:
                                pct = (completed_count / total_segs) * 100.0
                            progress_cb(ProgressSnapshot(
                                percent=pct,
                                downloaded_bytes=downloaded_bytes,
                                total_bytes=total_bytes,
                                speed_bps=downloaded_bytes / elapsed,
                                detail=f"seg {completed_count}/{total_segs}",
                            ))
                    return seg_path
                except _CancelledError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt < config.max_retries:
                        time.sleep(config.retry_backoff_sec * (attempt + 1))

            raise IOError(f"Segmen {seg.index} gagal: {last_exc}")

        with ThreadPoolExecutor(max_workers=config.hls_segment_workers) as pool:
            futures = [pool.submit(fetch_segment, seg) for seg in segments]
            for fut in as_completed(futures):
                _check_cancel(cancel_event)
                fut.result()

        # Assemble in strict segment order.
        total_written = 0
        with open(part_path, "wb") as out_f:
            if init_url and os.path.exists(init_path):
                with open(init_path, "rb") as inf:
                    data = inf.read()
                    out_f.write(data)
                    total_written += len(data)
            for seg in segments:
                seg_path = os.path.join(tmp_dir, f"seg_{seg.index:06d}.bin")
                with open(seg_path, "rb") as sf:
                    shutil.copyfileobj(sf, out_f, length=config.chunk_size)
                    total_written += os.path.getsize(seg_path)

        if total_written == 0:
            return DownloadResult(success=False, error="Hasil penggabungan HLS kosong")

        # HLS output rule: is only ever MP4 or MP3, never .ts.
        # fMP4 (EXT-X-MAP init + segments) is already MP4, so MP4 output
        # needs no conversion; everything else goes through ffmpeg and a
        # missing/failing ffmpeg is an honest failure, not a .ts fallback.
        final_path = target_path
        if init_url and output_format == "mp4":
            os.replace(part_path, target_path)
        elif not ffmpeg_available():
            try:
                os.remove(part_path)
            except OSError:
                pass
            return DownloadResult(
                success=False,
                error=(
                    f"ffmpeg tidak ditemukan, hasil HLS tidak bisa diubah "
                    f"jadi {output_format.upper()} (instal ffmpeg dulu)"
                ),
            )
        elif _convert_with_ffmpeg(part_path, target_path, output_format):
            try:
                os.remove(part_path)
            except OSError:
                pass
            total_written = os.path.getsize(target_path)
        else:
            try:
                os.remove(part_path)
            except OSError:
                pass
            return DownloadResult(
                success=False,
                error=f"ffmpeg gagal mengubah hasil HLS jadi {output_format.upper()}",
            )

        if progress_cb:
            elapsed = max(time.monotonic() - start_t, 0.001)
            final_total = total_bytes if total_bytes == downloaded_bytes else downloaded_bytes
            progress_cb(ProgressSnapshot(
                percent=100.0,
                downloaded_bytes=downloaded_bytes,
                total_bytes=final_total,
                speed_bps=downloaded_bytes / elapsed,
                detail=f"seg {total_segs}/{total_segs}",
            ))
        return DownloadResult(success=True, file_path=final_path, bytes_written=total_written)

    except _CancelledError:
        return DownloadResult(success=False, error="Dibatalkan pengguna")
    except Exception as exc:
        return DownloadResult(success=False, error=str(exc))
    finally:
        _cleanup_hls_tmp(tmp_dir)
        session.close()


_PROGRESS_PIPE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)%\|([^|]*)\|([^|]*)\|([^|]*)\s*$")
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


def _parse_int_opt(val: str) -> int | None:
    try:
        return int(float(val.strip()))
    except (ValueError, TypeError):
        return None


def _parse_float_opt(val: str) -> float:
    try:
        return float(val.strip())
    except (ValueError, TypeError):
        return 0.0


def _resolve_ytdlp_out_template(out_dir: str, preferred_name: str, stream: StreamInfo) -> tuple[str, str | None]:
    """Build yt-dlp -o template preserving <Nama>/page_title without overwriting completed files."""
    has_preferred = bool(preferred_name and preferred_name.strip() and preferred_name.strip() != "Tanpa Nama")
    has_title = bool(stream.page_title and stream.page_title.strip())
    if not has_preferred and not has_title:
        return os.path.join(out_dir, "%(title)s.%(ext)s"), None

    base_stem = sanitize_filename(_strip_media_ext(preferred_name if has_preferred else stream.page_title))
    stem = base_stem
    idx = 1
    while any(
        os.path.isfile(os.path.join(out_dir, fname))
        and os.path.splitext(fname)[0] == stem
        and not fname.endswith((".part", ".ytdl", ".tmp"))
        for fname in os.listdir(out_dir)
    ):
        stem = f"{base_stem} ({idx})"
        idx += 1
    # Escape "%" so a title like "%(title)s" stays literal in the -o template
    # instead of being expanded by yt-dlp. The returned stem stays unescaped:
    # it must match the real filename (yt-dlp renders "%%" back to "%").
    template_base = os.path.join(out_dir, stem).replace("%", "%%")
    return f"{template_base}.%(ext)s", stem


def _find_downloaded_file(out_dir: str, stem: str | None) -> str | None:
    if not stem or not os.path.isdir(out_dir):
        return None
    for fname in os.listdir(out_dir):
        if fname.endswith((".part", ".ytdl", ".tmp")):
            continue
        if os.path.splitext(fname)[0] == stem:
            path = os.path.join(out_dir, fname)
            if os.path.isfile(path):
                return path
    return None


def _resolve_ytdlp_executable() -> list[str]:
    """Return yt-dlp command prefix (PATH/CWD binary first, then python -m yt_dlp)."""
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    return ["yt-dlp"]


def _cookie_field(value: str) -> str:
    """Strip tab/newline so a cookie value can never break the file format."""
    return value.replace("\t", " ").replace("\r", "").replace("\n", "")


def build_cookie_temp_file(
    cookies: dict[str, str],
    domain: str = "",
    records: tuple[CookieRecord, ...] | None = None,
) -> tuple[str, Callable[[], None]]:
    """Write a Netscape cookie file with 0600 perms and return a cleanup callback.

    With ``records`` given, those records are written as-is (domains, paths
    and flags preserved) and ``cookies``/``domain`` are ignored; callers pass
    already-merged records. Otherwise the plain dict is written for domain.
    """
    fd, path = tempfile.mkstemp(prefix="yt-dlp-cookies-", suffix=".txt")

    def _cleanup() -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

    lines = ["# Netscape HTTP Cookie File", ""]
    if records is not None:
        for record in records:
            lines.append(
                "\t".join([
                    _cookie_field(record.domain),
                    "TRUE" if record.include_subdomains else "FALSE",
                    _cookie_field(record.path or "/"),
                    "TRUE" if record.secure else "FALSE",
                    str(record.expiry),
                    _cookie_field(record.name),
                    _cookie_field(record.value),
                ])
            )
    else:
        cookie_domain = domain or "example.com"
        for name, value in cookies.items():
            lines.append(
                f"{_cookie_field(cookie_domain)}\tFALSE\t/\tFALSE\t0\t"
                f"{_cookie_field(name)}\t{_cookie_field(value)}"
            )

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
            fd = -1
    except Exception:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        _cleanup()
        raise
    return path, _cleanup


def ytdlp_available() -> bool:
    """Return True when a yt-dlp executable or module is available."""
    return bool(shutil.which("yt-dlp") or importlib.util.find_spec("yt_dlp") is not None)


def ffmpeg_available() -> bool:
    """Return True when ffmpeg is available on PATH."""
    return shutil.which("ffmpeg") is not None


def _cleanup_hls_tmp(tmp_dir: str) -> None:
    """Remove temporary HLS files, ignoring already-missing paths."""
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _download_with_ytdlp(
    stream: StreamInfo,
    out_dir: str,
    preferred_name: str,
    config: DownloadConfig,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> DownloadResult:
    """Download stream using yt-dlp subprocess with optional captured sniffer headers."""
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, error="Dibatalkan pengguna")

    out_template, stem = _resolve_ytdlp_out_template(out_dir, preferred_name, stream)
    existing_files: set[str] = set()
    if os.path.isdir(out_dir):
        existing_files = {
            fname for fname in os.listdir(out_dir)
            if not fname.endswith((".part", ".ytdl", ".tmp"))
        }
    cmd = [
        *_resolve_ytdlp_executable(),
        "--quiet",
        "--no-warnings",
        "--newline",
        "--progress",
        "--progress-template",
        "download:%(progress._percent_str)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.speed)s",
        "--no-overwrites",
    ]
    # Format MP3 selalu memaksa preset audio; MP4 memakai preset kualitas
    # pilihan (preset audio lama tidak boleh bocor ke output MP4).
    if config.output_format.strip().lower() == "mp3":
        preset_entry = YTDLP_PRESETS.get("audio_mp3")
    elif config.format_preset == "audio_mp3":
        preset_entry = YTDLP_PRESETS.get("mp4_best")
    else:
        preset_entry = YTDLP_PRESETS.get(config.format_preset)
    if preset_entry and preset_entry[1]:
        cmd.extend(preset_entry[1])

    # The user's cookies.txt is always used. Without sniffed cookies it is passed
    # as-is; with sniffed cookies both are merged below (sniffed wins).
    cookies_file_exists = bool(
        config.cookies_file and os.path.isfile(config.cookies_file)
    )
    if cookies_file_exists and not stream.cookies:
        cmd.extend(["--cookies", config.cookies_file])

    if stream.apply_stream_headers:
        cmd.extend([
            "--user-agent", stream.user_agent,
            "--referer", stream.referer,
            "--add-header", "Accept-Encoding: identity;q=1, *;q=0",
        ])

    cookie_cleanup: Callable[[], None] | None = None
    if stream.cookies:
        file_records = (
            load_cookie_records(config.cookies_file) if cookies_file_exists else ()
        )
        if config.use_cookie_temp_file:
            cookie_domain = (
                urlparse(stream.referer or stream.stream_url).hostname or ""
            )
            merged = merge_cookie_records(file_records, stream.cookies, cookie_domain)
            cookie_path, cookie_cleanup = build_cookie_temp_file(
                stream.cookies, cookie_domain, records=merged
            )
            cmd.extend(["--cookies", cookie_path])
        else:
            merged_cookies = {
                **cookies_for_url(file_records, stream.stream_url),
                **stream.cookies,
            }
            cookie_hdr = "; ".join(f"{k}={v}" for k, v in merged_cookies.items())
            cmd.extend(["--add-header", f"Cookie: {cookie_hdr}"])

    if config.no_playlist:
        cmd.append("--no-playlist")

    # "--" stops option parsing so a URL starting with "-" is never
    # interpreted as a yt-dlp flag.
    cmd.extend(["-o", out_template, "--", stream.stream_url])

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        if cookie_cleanup is not None:
            cookie_cleanup()
        return DownloadResult(success=False, error="yt-dlp tidak ditemukan di folder ini atau PATH")
    except Exception as exc:
        if cookie_cleanup is not None:
            cookie_cleanup()
        return DownloadResult(success=False, error=f"Gagal menjalankan yt-dlp: {exc}")

    stop_watcher = threading.Event()
    watcher_thread: threading.Thread | None = None
    if cancel_event is not None:
        def _watch_cancel() -> None:
            while not stop_watcher.wait(0.2):
                if cancel_event.is_set():
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    break

        watcher_thread = threading.Thread(target=_watch_cancel, daemon=True)
        watcher_thread.start()

    last_downloaded = 0
    error_lines: deque[str] = deque(maxlen=5)

    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue

                pipe_match = _PROGRESS_PIPE_RE.match(line)
                if pipe_match:
                    pct = min(float(pipe_match.group(1)), 100.0)
                    dl_b = _parse_int_opt(pipe_match.group(2)) or last_downloaded
                    tot_b = _parse_int_opt(pipe_match.group(3))
                    spd = _parse_float_opt(pipe_match.group(4))
                    last_downloaded = max(last_downloaded, dl_b)
                    if progress_cb:
                        progress_cb(ProgressSnapshot(
                            percent=pct,
                            downloaded_bytes=dl_b,
                            total_bytes=tot_b,
                            speed_bps=spd,
                        ))
                    continue

                pct_match = _PERCENT_RE.search(line)
                if pct_match and "%" in line and "error" not in line.lower():
                    pct = min(float(pct_match.group(1)), 100.0)
                    if progress_cb:
                        progress_cb(ProgressSnapshot(
                            percent=pct,
                            downloaded_bytes=last_downloaded,
                            total_bytes=None,
                            speed_bps=0.0,
                        ))
                    continue

                error_lines.append(line)

        proc.wait()
    finally:
        stop_watcher.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=1.0)
        if cookie_cleanup is not None:
            cookie_cleanup()

    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, error="Dibatalkan pengguna")

    if proc.returncode == 0:
        final_file = _find_downloaded_file(out_dir, stem)
        if final_file is None and stem is None and os.path.isdir(out_dir):
            candidates = [
                os.path.join(out_dir, fname)
                for fname in os.listdir(out_dir)
                if fname not in existing_files
                and not fname.endswith((".part", ".ytdl", ".tmp"))
                and os.path.isfile(os.path.join(out_dir, fname))
            ]
            if candidates:
                final_file = max(candidates, key=lambda path: os.path.getmtime(path))
        if final_file and os.path.exists(final_file):
            last_downloaded = max(last_downloaded, os.path.getsize(final_file))
            return DownloadResult(success=True, file_path=final_file, bytes_written=last_downloaded)
        return DownloadResult(success=False, error="yt-dlp menyatakan berhasil tetapi file hasil tidak ditemukan")

    err_msg = " | ".join(error_lines) if error_lines else f"yt-dlp gagal (kode {proc.returncode})"
    return DownloadResult(success=False, error=err_msg)


def _download_native(
    stream: StreamInfo,
    out_dir: str,
    preferred_name: str,
    cfg: DownloadConfig,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> DownloadResult:
    if is_hls_stream(stream.stream_url, stream.content_type):
        return _download_hls(stream, out_dir, preferred_name, cfg, progress_cb, cancel_event)
    result = _download_direct(stream, out_dir, preferred_name, cfg, progress_cb, cancel_event)
    # Direct file + format MP3: ambil audionya saja. MP4 membiarkan
    # container asli file direct (keputusan MP4/MP3 untuk streaming).
    if (
        result.success
        and result.file_path
        and cfg.output_format.strip().lower() == "mp3"
        and os.path.splitext(result.file_path)[1].lower() != ".mp3"
    ):
        stem = os.path.splitext(os.path.basename(result.file_path))[0]
        mp3_path = resolve_unique_path(out_dir, stem, ".mp3")
        if not ffmpeg_available():
            return DownloadResult(
                success=False,
                error=(
                    "ffmpeg tidak ditemukan, file tidak bisa diubah jadi MP3 "
                    f"(file asli tetap di {result.file_path})"
                ),
            )
        if not _convert_with_ffmpeg(result.file_path, mp3_path, "mp3"):
            return DownloadResult(
                success=False,
                error=(
                    "ffmpeg gagal mengubah file jadi MP3 "
                    f"(file asli tetap di {result.file_path})"
                ),
            )
        try:
            os.remove(result.file_path)
        except OSError:
            pass
        return DownloadResult(
            success=True,
            file_path=mp3_path,
            bytes_written=os.path.getsize(mp3_path),
        )
    return result


def download_stream(
    stream: StreamInfo,
    out_dir: str,
    preferred_name: str = "",
    config: DownloadConfig | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> DownloadResult:
    """Download a captured media stream via yt-dlp (default) with optional native fallback."""
    os.makedirs(out_dir, exist_ok=True)
    cfg = config or DownloadConfig()
    # SSRF guard at the door: covers yt-dlp (which fetches by itself),
    # native direct, and the HLS playlist URL alike. Applies also to a
    # private URL the user pasted, per explicit approval.
    if not cfg.allow_private_urls:
        reason = blocked_url_reason(stream.stream_url)
        if reason:
            return DownloadResult(success=False, error=reason)
    if cfg.engine == "yt-dlp":
        yt_res = _download_with_ytdlp(stream, out_dir, preferred_name, cfg, progress_cb, cancel_event)
        if yt_res.success or not cfg.fallback_to_native or not stream.apply_stream_headers:
            return yt_res
        if cancel_event is not None and cancel_event.is_set():
            return yt_res
        native_res = _download_native(stream, out_dir, preferred_name, cfg, progress_cb, cancel_event)
        if native_res.success:
            return native_res
        return DownloadResult(
            success=False,
            error=f"{yt_res.error} | fallback native: {native_res.error}",
        )
    return _download_native(stream, out_dir, preferred_name, cfg, progress_cb, cancel_event)
