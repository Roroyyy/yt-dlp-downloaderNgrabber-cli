"""CLI Link Grabber & Auto-Sniff Video Downloader (yt-dlp + native fallback)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from typing import Callable

from core.config import (
    BASE_DIR,
    COOKIES_FILE,
    FILE_DONE,
    FILE_FAIL,
    LINKS_DIR,
    USER_AGENT,
    YTDLP_PRESETS,
    DEFAULT_STRATEGY,
    DownloadConfig,
    SnifferConfig,
    get_downloads_dir,
)
from core.downloader import download_stream, ffmpeg_available, ytdlp_available
from core.grabber import GrabOptions, grab_url
from core.playlist import fetch_playlist_items, is_playlist_url
from core.models import DownloadResult, DownloadStrategy, ProgressSnapshot, SniffResult, StreamInfo
from core.sniffer import SnifferEngine, is_playwright_available, sniff_lightweight_http
from core.storage import (
    LinkItem,
    LinkSource,
    append_done,
    extract_url_only,
    is_folder_link,
    list_link_sources,
    list_link_txt_files,
    load_done_keys,
    load_failed_items,
    load_link_items,
    load_links,
    record_failure,
    remove_failure,
    resolve_download_out_dir,
    resolve_source_from_path,
    save_links,
    sanitize_filename,
    short_url,
    url_key,
)
from core.ui import (
    StatusPrinter,
    build_bar,
    clear_screen,
    format_bytes,
    format_duration,
    format_eta,
    format_menu_row,
    key_badge,
    pause_for_menu,
    read_key,
    render_box,
    style,
    terminal_width,
    truncate_end,
)

def _get_ytdlp_version() -> str:
    """Prefer the yt-dlp executable so --version matches the actual engine."""
    try:
        exe = shutil.which("yt-dlp")
        if exe:
            proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                return (proc.stdout or proc.stderr).strip() or "unknown"
    except Exception:
        pass
    try:
        return version("yt-dlp")
    except PackageNotFoundError:
        return "unknown"


YTDLP_VERSION = _get_ytdlp_version()


def _get_ffmpeg_version() -> str:
    try:
        exe = shutil.which("ffmpeg")
        if exe:
            proc = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                first = (proc.stdout or proc.stderr).strip().splitlines()
                if first:
                    return first[0].strip()
    except Exception:
        pass
    return "tidak ditemukan"

os.chdir(BASE_DIR)
os.environ.pop("NODE_EXTRA_CA_CERTS", None)


def _grab_playlist(url: str) -> LinkSource | None:
    """Grab a playlist/channel listing via yt-dlp into links/<host>-playlist.txt."""
    keyword = input("Filter kata kunci judul (Enter jika ambil semua): ").strip().lower()
    print("Mengambil daftar playlist lewat yt-dlp...")
    items, error = fetch_playlist_items(url)
    if error:
        if "Hostname mismatch" in error or "CERTIFICATE_VERIFY_FAILED" in error:
            print(style("Gagal: sertifikat situs tidak cocok. Biasanya ini tanda "
                        "situs diblokir provider, atau VPN/antivirus memeriksa "
                        "koneksi. Coba buka link-nya di browser; kalau muncul "
                        "halaman blokir, pakai VPN atau ganti DNS.", "31"))
        else:
            print(style(f"Gagal mengambil playlist: {error}", "31"))
        return None
    if keyword:
        items = [(u, t) for u, t in items if keyword in t.lower()]
    if not items:
        print(style("Tidak ada item yang cocok di playlist itu.", "33"))
        return None
    from urllib.parse import urlparse

    host = sanitize_filename(urlparse(url).hostname or "playlist")
    os.makedirs(LINKS_DIR, exist_ok=True)
    filename = os.path.join(LINKS_DIR, f"{host}-playlist.txt")
    existing = load_links(filename) if os.path.isfile(filename) else {}
    before = len(existing)
    for item_url, title in items:
        existing[item_url] = title
    save_links(filename, existing)
    print(style(
        f"Selesai! {len(existing) - before} link baru disimpan ke -> {filename} "
        f"(Total: {len(existing)} link). Download lewat menu [3].", "32"))
    return LinkSource(kind="file", path=filename, label=filename, file_count=1)


def _prompt_grab() -> LinkSource | None:
    raw_input = input("\nPaste URL target: ").strip()
    if not raw_input:
        print(style("Input URL kosong, dibatalkan.", "33"))
        return None

    if is_playlist_url(raw_input):
        return _grab_playlist(raw_input)

    keyword = input("Filter kata kunci (Enter jika ambil semua): ").strip()
    folder_label = input("Tambahkan nama folder/grup opsional (Enter untuk lewati): ").strip()
    rec_ans = input("Ambil semua sub-folder di dalamnya? [y/N]: ").strip().lower()
    recursive = rec_ans in ("y", "yes", "ya")

    per_folder = False
    if recursive:
        pf_ans = input("Pisahkan jadi 1 file .txt per sub-folder di dalam links\\? [Y/n]: ").strip().lower()
        per_folder = pf_ans not in ("n", "no", "tidak")

    result = grab_url(
        raw_input,
        options=GrabOptions(
            keyword=keyword,
            folder_label=folder_label,
            recursive=recursive,
            per_folder=per_folder,
            delay_sec=0.5,
            max_retries=2,
        ),
        status_cb=lambda msg: print(f"  {msg}"),
    )
    if result.error:
        print(style(f"Gagal mengambil halaman: {result.error}", "31"))
        return None

    if result.failed_pages:
        print(style(f"{len(result.failed_pages)} halaman gagal diambil (grab tetap dilanjutkan):", "33"))
        for failed_url, failed_error in result.failed_pages[:10]:
            print(style(f"  - {failed_url}: {failed_error}", "33"))
        if len(result.failed_pages) > 10:
            print(style(f"  ... dan {len(result.failed_pages) - 10} halaman gagal lainnya.", "33"))

    if result.total == 0:
        print(
            style(
                "Tidak ada link ditemukan di halaman tersebut. Grabber hanya membaca HTML "
                "dan tidak menjalankan JavaScript, jadi halaman yang link-nya dimuat "
                "JavaScript tidak akan tergrab (playlist/channel diambil lewat yt-dlp). "
                "Jika itu link 1 video, gunakan menu [2] Download langsung.",
                "33",
            )
        )
        return None

    if per_folder and result.folder_dir:
        print(
            style(
                f"Selesai! {result.added} link baru disimpan ke {result.files_created} file .txt "
                f"di -> {result.folder_dir} (Total: {result.total} link, halaman dipindai: {result.folders_crawled})",
                "32",
            )
        )
        return LinkSource(
            kind="folder",
            path=result.folder_dir,
            label=os.path.basename(result.folder_dir),
            file_count=result.files_created,
        )

    if result.filename:
        print(
            style(
                f"Selesai! {result.added} link baru disimpan ke -> {result.filename} "
                f"(Total: {result.total} link, halaman dipindai: {result.folders_crawled})",
                "32",
            )
        )
        return LinkSource(kind="file", path=result.filename, label=result.filename, file_count=1)
    return None


def _handle_download_outcome(
    item: LinkItem,
    result: DownloadResult,
    done_keys: set[str],
    state_lock: threading.Lock,
    printer: StatusPrinter,
    stats: dict[str, int],
) -> None:
    label = short_url(item.url)
    if result.success:
        size_txt = format_bytes(result.bytes_written)
        printer.print_final(label, f"==========100% ({size_txt})", "32")
        with state_lock:
            append_done(item.url, FILE_DONE)
            remove_failure(item.url, FILE_FAIL)
            done_keys.add(url_key(item.url))
            stats["ok"] += 1
    else:
        reason = result.error or "Download gagal"
        printer.print_final(label, f"[GAGAL] {reason}", "31")
        with state_lock:
            record_failure(item.url, reason, FILE_FAIL)
            stats["fail"] += 1


def _download_direct_with_fallback(
    item: LinkItem,
    out_dir: str,
    dl_config: DownloadConfig,
    progress_cb: Callable[[ProgressSnapshot], None] | None,
    cancel_event: threading.Event,
) -> DownloadResult:
    """Try yt-dlp directly on item.url, then fall back to browserless HTML stream lookup."""
    direct_stream = StreamInfo(
        stream_url=item.url,
        referer=item.url,
        user_agent=USER_AGENT,
        apply_stream_headers=False,
    )
    res = download_stream(
        stream=direct_stream,
        out_dir=out_dir,
        preferred_name=item.name,
        config=dl_config,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )
    if res.success or cancel_event.is_set():
        return res

    light_res = sniff_lightweight_http(item.url)
    if light_res.stream:
        return download_stream(
            stream=light_res.stream,
            out_dir=out_dir,
            preferred_name=item.name,
            config=dl_config,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
    if light_res.error and "butuh Playwright" in light_res.error and res.error:
        return DownloadResult(success=False, error=f"{res.error} ({light_res.error})")
    return res


def resolve_download_strategy(
    requested: str | None,
    has_playwright: bool,
    use_sniffer: bool = True,
) -> DownloadStrategy:
    """Resolve CLI strategy, downgrading SNIFF when Playwright is unavailable."""
    value = (requested or DEFAULT_STRATEGY).strip().lower()
    if value == DownloadStrategy.DIRECT.value:
        return DownloadStrategy.DIRECT
    if value == DownloadStrategy.SNIFF.value:
        if not has_playwright or not use_sniffer:
            return DownloadStrategy.DIRECT
        return DownloadStrategy.SNIFF
    if value == DownloadStrategy.NATIVE.value:
        return DownloadStrategy.NATIVE
    return DownloadStrategy.AUTO


def mode_label_text(strategy: DownloadStrategy, preset_label: str = "") -> str:
    """Plain menu label naming the actual strategy (preset only for DIRECT)."""
    if strategy == DownloadStrategy.DIRECT:
        return f"Direct yt-dlp ({preset_label})" if preset_label else "Direct yt-dlp"
    if strategy == DownloadStrategy.SNIFF:
        return "Sniff Playwright"
    if strategy == DownloadStrategy.NATIVE:
        return "Native"
    return "Auto (yt-dlp dulu, fallback sniff/native)"


def next_download_strategy(current: DownloadStrategy, has_playwright: bool) -> DownloadStrategy:
    """Cycle AUTO -> DIRECT -> SNIFF -> NATIVE -> AUTO, skipping SNIFF without Playwright."""
    order = [
        DownloadStrategy.AUTO,
        DownloadStrategy.DIRECT,
        DownloadStrategy.SNIFF,
        DownloadStrategy.NATIVE,
    ]
    idx = order.index(current)
    while True:
        idx = (idx + 1) % len(order)
        candidate = order[idx]
        if candidate == DownloadStrategy.SNIFF and not has_playwright:
            continue
        return candidate


def toggle_output_format(current: str) -> str:
    """Flip the two output choices allowed: MP4 <-> MP3."""
    return "mp3" if current.strip().lower() == "mp4" else "mp4"


def output_format_label(output_format: str) -> str:
    """Menu label for the chosen output format."""
    return "MP3" if output_format.strip().lower() == "mp3" else "MP4"


def parse_yes_no(raw: str) -> bool | None:
    """Parse a [Y/n] answer: True=yes, False=no, None=tidak dikenal (tanya ulang)."""
    value = raw.strip().lower()
    if value in ("", "y", "ya", "yes"):
        return True
    if value in ("n", "no", "tidak"):
        return False
    return None


def parse_workers(raw: str) -> int | None:
    """Parse worker choice: Enter/1 -> 1, 2 -> 2, selain itu None (tanya ulang)."""
    value = raw.strip()
    if value in ("", "1"):
        return 1
    if value == "2":
        return 2
    return None


def _module_available(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


def _chromium_available() -> bool:
    """True if Playwright's Chromium browser binary is actually installed."""
    if not is_playwright_available():
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            return os.path.exists(pw.chromium.executable_path)
    except Exception:
        return False


def _is_termux() -> bool:
    return bool(os.environ.get("TERMUX_VERSION")) or "com.termux" in os.environ.get("PREFIX", "")


def _preflight_items() -> list[tuple[str, bool, str]]:
    """(name, ok, detail) for every tool the program needs, checked up front."""
    py_ok = sys.version_info >= (3, 10)
    pw_ok = is_playwright_available()
    chromium_ok = _chromium_available() if pw_ok else False
    termux = _is_termux()
    install_hint = "bash termux/setup_termux.sh" if termux else "jalankan install.bat"
    return [
        (
            "Python",
            py_ok,
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            if py_ok
            else "versi terlalu lama, butuh Python 3.10+ "
            + ("(pkg install python)" if termux else "(python.org)"),
        ),
        (
            "yt-dlp",
            ytdlp_available(),
            YTDLP_VERSION
            if ytdlp_available()
            else f"tidak ditemukan, mode Auto/Direct terganggu ({install_hint})",
        ),
        (
            "ffmpeg",
            ffmpeg_available(),
            "tersedia"
            if ffmpeg_available()
            else "tidak ditemukan, konversi MP4/MP3 hasil streaming akan gagal "
            + ("(pkg install ffmpeg)" if termux else "(winget install Gyan.FFmpeg)"),
        ),
        (
            "Playwright + Chromium",
            pw_ok and chromium_ok,
            "tersedia"
            if pw_ok and chromium_ok
            else (
                "mode Sniff tidak tersedia di Termux, mode lain tetap jalan"
                if termux
                else "browser Chromium belum terpasang, mode Sniff tidak bisa "
                "(python -m playwright install chromium)"
                if pw_ok
                else f"tidak terpasang, mode Sniff tidak bisa ({install_hint})"
            ),
        ),
        (
            "requests",
            _module_available("requests"),
            "tersedia"
            if _module_available("requests")
            else f"tidak terpasang, grab/native terganggu ({install_hint})",
        ),
        (
            "cryptography",
            _module_available("cryptography"),
            "tersedia"
            if _module_available("cryptography")
            else "tidak terpasang, streaming HLS terkunci (AES) tidak bisa dibuka "
            f"({install_hint})",
        ),
    ]


def preflight_report() -> list[str]:
    """Human-readable OK/KURANG lines shown once at startup."""
    return [
        f"[{'OK' if ok else 'KURANG'}] {name}: {detail}"
        for name, ok, detail in _preflight_items()
    ]


def check_tools(require_ffmpeg: bool = True, require_playwright: bool = False) -> list[str]:
    """Return non-fatal preflight problems (empty when everything is present)."""
    problems: list[str] = []
    for name, ok, detail in _preflight_items():
        if ok:
            continue
        if name == "ffmpeg" and not require_ffmpeg:
            continue
        if name == "Playwright + Chromium" and not require_playwright:
            continue
        problems.append(f"{name}: {detail}")
    return problems


def _yt_dlp_page_attempt(
    item: LinkItem,
    out_dir: str,
    dl_config: DownloadConfig,
    progress_cb: Callable[[ProgressSnapshot], None] | None,
    cancel_event: threading.Event,
) -> DownloadResult:
    """Try yt-dlp on the page URL without falling back to native (keeps stages separate)."""
    page_stream = StreamInfo(
        stream_url=item.url,
        referer=item.url,
        user_agent=USER_AGENT,
        apply_stream_headers=False,
    )
    cfg = replace(dl_config, fallback_to_native=False)
    return download_stream(
        stream=page_stream,
        out_dir=out_dir,
        preferred_name=item.name,
        config=cfg,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def _download_native_item(
    item: LinkItem,
    out_dir: str,
    dl_config: DownloadConfig,
    progress_cb: Callable[[ProgressSnapshot], None] | None,
    cancel_event: threading.Event,
) -> DownloadResult:
    """Download a page/stream URL with the native engine (last-resort path)."""
    stream = StreamInfo(
        stream_url=item.url,
        referer=item.url,
        user_agent=USER_AGENT,
        apply_stream_headers=False,
    )
    return download_stream(
        stream=stream,
        out_dir=out_dir,
        preferred_name=item.name,
        config=replace(dl_config, engine="native"),
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def download_item_auto(
    item: LinkItem,
    out_dir: str,
    preferred_name: str,
    dl_cfg: DownloadConfig,
    sniffer: SnifferEngine | None,
    progress_cb: Callable[[ProgressSnapshot], None] | None,
    cancel_event: threading.Event,
) -> DownloadResult:
    """AUTO: yt-dlp page -> lightweight -> sniffer -> native."""
    res = _yt_dlp_page_attempt(item, out_dir, dl_cfg, progress_cb, cancel_event)
    if res.success:
        return res

    last_error = res.error or "yt-dlp page gagal"
    last_stream: StreamInfo | None = None

    light_res = sniff_lightweight_http(item.url)
    if light_res.stream:
        last_stream = light_res.stream
        res = download_stream(
            stream=light_res.stream,
            out_dir=out_dir,
            preferred_name=preferred_name,
            config=dl_cfg,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )
        if res.success:
            return res
        last_error = f"yt-dlp: {last_error} | lightweight: {res.error}"
    else:
        last_error = f"yt-dlp: {last_error} | lightweight: {light_res.error}"

    if sniffer is not None:
        try:
            sniff_res = sniffer.sniff(item.url)
        except Exception as exc:
            sniff_res = SniffResult(stream=None, error=f"sniffer error: {exc}")
        if sniff_res.stream:
            last_stream = sniff_res.stream
            res = download_stream(
                stream=sniff_res.stream,
                out_dir=out_dir,
                preferred_name=preferred_name,
                config=dl_cfg,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if res.success:
                return res
            last_error = f"{last_error} | sniffer: {res.error}"
        else:
            last_error = f"{last_error} | sniffer: {sniff_res.error}"

    native_stream = last_stream or StreamInfo(
        stream_url=item.url,
        referer=item.url,
        user_agent=USER_AGENT,
        apply_stream_headers=False,
    )
    res = download_stream(
        stream=native_stream,
        out_dir=out_dir,
        preferred_name=preferred_name,
        config=replace(dl_cfg, engine="native"),
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )
    if res.success:
        return res
    return DownloadResult(
        success=False,
        error=f"{last_error} | native: {res.error}",
    )


def _download_with_strategy(
    item: LinkItem,
    out_dir: str,
    dl_config: DownloadConfig,
    sniffer: SnifferEngine | None,
    progress_cb: Callable[[ProgressSnapshot], None] | None,
    cancel_event: threading.Event,
    printer: StatusPrinter,
    inline_status: bool,
    strategy: DownloadStrategy,
) -> DownloadResult:
    label = short_url(item.url)
    if strategy == DownloadStrategy.AUTO:
        if inline_status:
            printer.print_inline(label, "[AUTO...]")
        else:
            printer.print_line(f"{label} {style('[AUTO...]', '36')}")
        return download_item_auto(
            item=item,
            out_dir=out_dir,
            preferred_name=item.name,
            dl_cfg=dl_config,
            sniffer=sniffer,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    if strategy == DownloadStrategy.DIRECT:
        if inline_status:
            printer.print_inline(label, "[yt-dlp...]")
        else:
            printer.print_line(f"{label} {style('[yt-dlp...]', '36')}")
        return _download_direct_with_fallback(item, out_dir, dl_config, progress_cb, cancel_event)

    if strategy == DownloadStrategy.SNIFF:
        if sniffer is None:
            return _download_direct_with_fallback(item, out_dir, dl_config, progress_cb, cancel_event)
        if inline_status:
            printer.print_inline(label, "[SNIFF...]")
        else:
            printer.print_line(f"{label} {style('[SNIFF...]', '36')}")
        try:
            sniff_res = sniffer.sniff(item.url)
        except Exception as exc:
            # One sniffer crash fails only this item; the batch continues.
            return DownloadResult(success=False, error=f"sniffer error: {exc}")
        if not sniff_res.stream:
            return DownloadResult(success=False, error=sniff_res.error or "Stream tidak tertangkap")
        return download_stream(
            stream=sniff_res.stream,
            out_dir=out_dir,
            preferred_name=item.name,
            config=dl_config,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
        )

    # NATIVE
    if inline_status:
        printer.print_inline(label, "[NATIVE...]")
    else:
        printer.print_line(f"{label} {style('[NATIVE...]', '36')}")
    stream = StreamInfo(
        stream_url=item.url,
        referer=item.url,
        user_agent=USER_AGENT,
        apply_stream_headers=False,
    )
    return download_stream(
        stream=stream,
        out_dir=out_dir,
        preferred_name=item.name,
        config=replace(dl_config, engine="native"),
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def process_items(
    items: list[LinkItem],
    out_dir: str,
    workers: int = 1,
    sniffer_cfg: SnifferConfig | None = None,
    dl_cfg: DownloadConfig | None = None,
    confirm_each: bool = False,
    confirm_cb: Callable[[LinkItem], str] | None = None,
    use_sniffer: bool = True,
    strategy: str = DEFAULT_STRATEGY,
) -> dict[str, int]:
    """Download LinkItems via yt-dlp (with Playwright sniffer or direct Termux mode)."""
    video_items = [it for it in items if not is_folder_link(it.url)]
    if not video_items:
        print(style("\nTidak ada link video untuk diunduh (hanya folder atau kosong).", "33"))
        return {"ok": 0, "skip": 0, "fail": 0}

    os.makedirs(out_dir, exist_ok=True)
    done_keys = load_done_keys(FILE_DONE)
    state_lock = threading.Lock()
    printer = StatusPrinter()
    cancel_event = threading.Event()
    stats = {"ok": 0, "skip": 0, "fail": 0}

    effective_workers = 1 if confirm_each else max(1, min(workers, len(video_items)))
    dl_config = dl_cfg or DownloadConfig(batch_workers=effective_workers)
    effective_strategy = resolve_download_strategy(strategy, is_playwright_available(), use_sniffer)
    effective_use_sniffer = effective_strategy in (DownloadStrategy.AUTO, DownloadStrategy.SNIFF)
    if effective_strategy == DownloadStrategy.AUTO and effective_workers > 1:
        # Sniffer uses a single browser context; keep AUTO sequential for safety.
        print(style("Mode Auto jalan satu-satu demi keamanan (sniffer satu browser), pilihan Cepat 2-worker tidak dipakai.", "33"))
        effective_workers = 1
    if effective_strategy == DownloadStrategy.AUTO and not is_playwright_available():
        print(style("Playwright tidak terpasang: AUTO turun ke direct (yt-dlp -> lightweight -> native).", "33"))
        effective_strategy = DownloadStrategy.DIRECT
        effective_use_sniffer = False
    started_at = time.monotonic()
    sniffer_ctx = SnifferEngine(config=sniffer_cfg) if effective_use_sniffer else nullcontext(None)

    total_videos = len(video_items)
    print()
    try:
        with sniffer_ctx as sniffer:
            if effective_workers == 1:
                idx = 0
                while idx < total_videos:
                    if cancel_event.is_set():
                        break
                    item = video_items[idx]
                    idx += 1
                    q_tag = f"[{idx}/{total_videos}] " if total_videos > 1 else ""
                    label = f"{q_tag}{short_url(item.url)}"
                    if url_key(item.url) in done_keys:
                        printer.print_final(label, "[SKIP]", "33")
                        stats["skip"] += 1
                        continue

                    def on_progress(snap: ProgressSnapshot, lbl: str = label) -> None:
                        bar = style(build_bar(snap.percent), "34")
                        eta = format_eta(snap.downloaded_bytes, snap.total_bytes, snap.speed_bps)
                        eta_txt = f" {eta}" if eta else ""
                        extra = f"({format_bytes(snap.downloaded_bytes)} @ {format_bytes(snap.speed_bps)}/s{eta_txt})"
                        printer.print_inline(lbl, f"{bar} {int(snap.percent)}% {extra}")

                    res = _download_with_strategy(
                        item=item,
                        out_dir=out_dir,
                        dl_config=dl_config,
                        sniffer=sniffer,
                        progress_cb=on_progress,
                        cancel_event=cancel_event,
                        printer=printer,
                        inline_status=True,
                        strategy=effective_strategy,
                    )
                    _handle_download_outcome(item, res, done_keys, state_lock, printer, stats)

                    if confirm_each and not cancel_event.is_set():
                        while idx < len(video_items):
                            if url_key(video_items[idx].url) in done_keys:
                                skip_lbl = short_url(video_items[idx].url)
                                printer.print_final(skip_lbl, "[SKIP]", "33")
                                stats["skip"] += 1
                                idx += 1
                                continue
                            next_item = video_items[idx]
                            if confirm_cb is not None:
                                decision = confirm_cb(next_item).strip().lower()
                            else:
                                next_label = next_item.name if next_item.name != "Tanpa Nama" else short_url(next_item.url)
                                decision = input(
                                    style(
                                        f"Lanjut download berikutnya ({next_label})? [Y=lanjut / s=lewati / n=stop]: ",
                                        "36",
                                    )
                                ).strip().lower()

                            if decision in ("", "y", "yes", "ya"):
                                break
                            if decision in ("s", "skip", "lewati"):
                                printer.print_final(short_url(next_item.url), "[LEWATI]", "33")
                                idx += 1
                                continue
                            if decision in ("n", "no", "tidak", "0", "stop"):
                                cancel_event.set()
                                break
                            print(style("Pilihan tidak dikenal. Ketik Y, s, atau n.", "33"))
            else:
                # Pipelined mode: main thread runs sniffer (if enabled) sequentially,
                # background pool downloads concurrently.
                futures: dict[Future[DownloadResult], LinkItem] = {}
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    try:
                        for item in video_items:
                            if cancel_event.is_set():
                                break
                            label = short_url(item.url)
                            with state_lock:
                                already_done = url_key(item.url) in done_keys
                            if already_done:
                                printer.print_final(label, "[SKIP]", "33")
                                stats["skip"] += 1
                                continue

                            milestone_step = {"next": 25}

                            def on_milestone(
                                snap: ProgressSnapshot,
                                lbl: str = label,
                                gate: dict[str, int] = milestone_step,
                            ) -> None:
                                if snap.percent >= gate["next"] and gate["next"] < 100:
                                    bar = build_bar(snap.percent)
                                    printer.print_line(
                                        f"{lbl} {bar}{int(snap.percent)}% "
                                        f"({format_bytes(snap.downloaded_bytes)} @ {format_bytes(snap.speed_bps)}/s)"
                                    )
                                    while gate["next"] <= snap.percent:
                                        gate["next"] += 25

                            if effective_strategy == DownloadStrategy.DIRECT:
                                printer.print_line(f"{label} {style('[yt-dlp...]', '36')}")
                                fut = pool.submit(
                                    _download_direct_with_fallback,
                                    item,
                                    out_dir,
                                    dl_config,
                                    on_milestone,
                                    cancel_event,
                                )
                            elif effective_strategy == DownloadStrategy.NATIVE:
                                printer.print_line(f"{label} {style('[NATIVE...]', '36')}")
                                fut = pool.submit(
                                    _download_native_item,
                                    item,
                                    out_dir,
                                    dl_config,
                                    on_milestone,
                                    cancel_event,
                                )
                            else:  # SNIFF
                                printer.print_line(f"{label} {style('[SNIFF...]', '36')}")
                                sniff_res = sniffer.sniff(item.url)
                                if not sniff_res.stream:
                                    reason = sniff_res.error or "Stream tidak tertangkap"
                                    printer.print_final(label, f"[GAGAL] {reason}", "31")
                                    with state_lock:
                                        record_failure(item.url, reason, FILE_FAIL)
                                        stats["fail"] += 1
                                    continue
                                fut = pool.submit(
                                    download_stream,
                                    sniff_res.stream,
                                    out_dir,
                                    item.name,
                                    dl_config,
                                    on_milestone,
                                    cancel_event,
                                )
                            futures[fut] = item

                        for fut in as_completed(futures):
                            item = futures[fut]
                            try:
                                res = fut.result()
                            except Exception as exc:
                                res = DownloadResult(success=False, error=str(exc))
                            _handle_download_outcome(item, res, done_keys, state_lock, printer, stats)
                    except BaseException:
                        cancel_event.set()
                        raise

    except KeyboardInterrupt:
        cancel_event.set()
        print(style("\nProses dihentikan oleh pengguna (file .part disimpan untuk resume).", "33"))

    elapsed = format_duration(time.monotonic() - started_at)
    summary_lines = [
        f"Berhasil : {style(str(stats['ok']), '1;32')}   "
        f"Skip : {style(str(stats['skip']), '1;33')}   "
        f"Gagal : {style(str(stats['fail']), '1;31' if stats['fail'] else '32')}",
        f"Durasi   : {elapsed}   Output : {out_dir}",
    ]
    print("\n" + render_box("RINGKASAN DOWNLOAD", summary_lines, border_color="36"))
    return stats


def _ask_workers() -> int:
    while True:
        mode_raw = input("Mode paralel? [1=Normal / 2=Cepat 2-worker] (default 1): ")
        workers = parse_workers(mode_raw)
        if workers is not None:
            return workers
        print(style("Pilihan tidak dikenal. Ketik 1, 2, atau Enter untuk Normal.", "33"))


def _pick_source(sources: list[LinkSource], allow_path: bool = True) -> LinkSource | None:
    if sources:
        print()
        for i, src in enumerate(sources, 1):
            if src.kind == "folder":
                print(f"[{i}] [FOLDER] {src.label} ({src.file_count} file .txt)")
            else:
                print(f"[{i}] [FILE]   {src.label}")
    else:
        print(style("\nBelum ada daftar file di links\\. Kamu tetap bisa paste/drag path.", "33"))

    prompt = (
        "Pilih nomor atau drag/paste path .txt/folder (Enter untuk batal): "
        if allow_path
        else "Pilih nomor (Enter untuk batal): "
    )
    raw = input(prompt).strip()
    if not raw:
        return None
    if raw.isdigit() and 1 <= int(raw) <= len(sources):
        return sources[int(raw) - 1]
    if allow_path:
        src = resolve_source_from_path(raw)
        if src is not None:
            if src.kind == "folder" and src.file_count == 0:
                print(style(f"Folder '{src.label}' tidak berisi file .txt.", "33"))
                return None
            return src
    print(style("Pilihan atau path tidak valid.", "31"))
    return None


def _ask_download_mode(txt_name: str, video_items: list[LinkItem]) -> str:
    """Prompt user whether to download all links, pick 1-by-1, or confirm after each video."""
    done_keys = load_done_keys(FILE_DONE)
    pending = sum(1 for it in video_items if url_key(it.url) not in done_keys)
    while True:
        print(style(f"\nMode download [{txt_name}] ({pending}/{len(video_items)} belum diunduh):", "1;36"))
        print("[1] Langsung download semua list link")
        print("[2] Download 1 per 1 (pilih video dari daftar)")
        print("[3] Download 1 per 1 dengan perizinan setelah tiap video")
        print("[0] Batal")
        choice = input("Pilih mode [default 1]: ").strip()
        if choice in ("", "1"):
            return "all"
        if choice == "2":
            return "pick"
        if choice == "3":
            return "confirm"
        if choice == "0":
            return "cancel"
        print(style("Pilihan tidak valid. Masukkan 1, 2, 3, atau 0.", "31"))


def _make_dl_config(workers: int, format_preset: str, output_format: str = "mp4", no_playlist: bool = True) -> DownloadConfig:
    return DownloadConfig(
        batch_workers=max(1, workers),
        format_preset=format_preset,
        output_format=output_format,
        no_playlist=no_playlist,
    )


def _ask_format_preset(current_preset: str = "mp4_best") -> str:
    """Prompt user to select a yt-dlp quality/format preset for Direct mode."""
    if not sys.stdin.isatty():
        return current_preset
    keys = [key for key in YTDLP_PRESETS if key != "audio_mp3"]
    print(style("\nPilih Kualitas MP4 (Direct yt-dlp):", "1;36"))
    for i, key in enumerate(keys, 1):
        desc = YTDLP_PRESETS[key][0]
        mark = " (aktif)" if key == current_preset else ""
        print(f"[{i}] {desc}{mark}")
    raw = input(f"Pilih nomor [Enter = tetap '{YTDLP_PRESETS[current_preset][0]}']: ").strip()
    if not raw:
        return current_preset
    if raw.isdigit() and 1 <= int(raw) <= len(keys):
        return keys[int(raw) - 1]
    print(style("Pilihan tidak valid, memakai preset sebelumnya.", "33"))
    return current_preset


def _browse_videos_and_download(
    txt_name: str,
    video_items: list[LinkItem],
    out_dir: str,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> None:
    """Interactive video picker allowing the user to download individual videos 1 by 1."""
    done_keys = load_done_keys(FILE_DONE)
    filter_kw = ""
    page = 0
    page_size = 25

    while True:
        filtered = [
            it for it in video_items
            if not filter_kw or filter_kw in f"{it.name} {it.url}".lower()
        ]
        if not filtered:
            print(style(f"\nTidak ada video cocok dengan '{filter_kw}'. Filter direset.", "33"))
            filter_kw = ""
            filtered = video_items

        total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        chunk = filtered[start : start + page_size]

        print(style(f"\n=== Daftar Video: {txt_name} ({len(filtered)} video) ===", "1;36"))
        if filter_kw:
            print(style(f"Filter aktif: '{filter_kw}'", "36"))
        max_title = max(20, terminal_width() - 18)
        for offset, item in enumerate(chunk, 1):
            idx = start + offset
            is_done = url_key(item.url) in done_keys
            badge = style("[SUDAH]", "32") if is_done else style("[BELUM]", "33")
            title = item.name if item.name != "Tanpa Nama" else short_url(item.url)
            print(f"{key_badge(str(idx), '36')} {badge} {truncate_end(title, max_title)}")

        print(
            style(
                f"\nHal {page + 1}/{total_pages} | "
                "Ketik nomor, [n]ext, [p]rev, [f]ilter, [0] kembali: ",
                "36",
            ),
            end="",
            flush=True,
        )
        cmd = input().strip()
        cmd_lower = cmd.lower()

        if cmd_lower in ("", "0"):
            return
        if cmd_lower == "n":
            page = (page + 1) % total_pages
            continue
        if cmd_lower == "p":
            page = (page - 1) % total_pages
            continue
        if cmd_lower == "f" or cmd_lower.startswith("f "):
            filter_kw = cmd[1:].strip().lower() if len(cmd) > 1 else input("Cari judul/URL video: ").strip().lower()
            page = 0
            continue
        if cmd.isdigit() and 1 <= int(cmd) <= len(filtered):
            chosen = filtered[int(cmd) - 1]
            process_items(
                [chosen],
                out_dir,
                workers=1,
                dl_cfg=_make_dl_config(1, format_preset, output_format, no_playlist=no_playlist),
                use_sniffer=use_sniffer,
                strategy=strategy,
            )
            done_keys = load_done_keys(FILE_DONE)
            continue

        print(style("Perintah atau nomor video tidak valid.", "31"))


def _download_txt_file(
    txt_path: str,
    workers: int | None = None,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> bool:
    """Load items from txt_path and download according to selected mode."""
    items = load_link_items(txt_path)
    video_items = [it for it in items if not is_folder_link(it.url)]
    if not video_items:
        print(style(f"File {os.path.basename(txt_path)} tidak berisi link video HTTP(S) yang valid.", "33"))
        return False

    dl_root = downloads_root or get_downloads_dir()
    out_dir = resolve_download_out_dir(txt_path, dl_root, LINKS_DIR)
    if workers is not None:
        process_items(
            video_items,
            out_dir,
            workers=workers,
            dl_cfg=_make_dl_config(workers, format_preset, output_format, no_playlist=no_playlist),
            use_sniffer=use_sniffer,
            strategy=strategy,
        )
        return True

    mode = _ask_download_mode(os.path.basename(txt_path), video_items)
    if mode == "cancel":
        return False
    if mode == "pick":
        _browse_videos_and_download(
            os.path.basename(txt_path),
            video_items,
            out_dir,
            use_sniffer=use_sniffer,
            format_preset=format_preset,
            output_format=output_format,
            strategy=strategy,
            no_playlist=no_playlist,
        )
        return True
    if mode == "confirm":
        process_items(
            video_items,
            out_dir,
            workers=1,
            dl_cfg=_make_dl_config(1, format_preset, output_format, no_playlist=no_playlist),
            confirm_each=True,
            use_sniffer=use_sniffer,
            strategy=strategy,
        )
        return True

    chosen_workers = _ask_workers()
    process_items(
        video_items,
        out_dir,
        workers=chosen_workers,
        dl_cfg=_make_dl_config(chosen_workers, format_preset, output_format, no_playlist=no_playlist),
        use_sniffer=use_sniffer,
        strategy=strategy,
    )
    return True


def _download_source(
    src: LinkSource,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> LinkSource:
    """Execute download workflow for either a folder Source or a single .txt Source."""
    if src.kind == "folder":
        _browse_folder_and_download(
            src,
            use_sniffer=use_sniffer,
            format_preset=format_preset,
            output_format=output_format,
            downloads_root=downloads_root,
            strategy=strategy,
            no_playlist=no_playlist,
        )
        return src
    _download_txt_file(
        src.path,
        use_sniffer=use_sniffer,
        format_preset=format_preset,
        output_format=output_format,
        downloads_root=downloads_root,
        strategy=strategy,
        no_playlist=no_playlist,
    )
    return src


def _browse_folder_and_download(
    folder_src: LinkSource,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> None:
    all_files = list_link_txt_files(folder_src.path)
    if not all_files:
        print(style(f"\nFolder {folder_src.label} kosong.", "33"))
        return

    done_keys = load_done_keys(FILE_DONE)
    filter_kw = ""
    page = 0
    page_size = 25

    while True:
        filtered = [f for f in all_files if not filter_kw or filter_kw in f.lower()]
        if not filtered:
            print(style(f"\nTidak ada file cocok dengan '{filter_kw}'. Filter direset.", "33"))
            filter_kw = ""
            filtered = all_files

        total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        chunk = filtered[start : start + page_size]

        print(style(f"\n=== Folder: {folder_src.label} ({len(filtered)} file) ===", "1;36"))
        if filter_kw:
            print(style(f"Filter aktif: '{filter_kw}'", "36"))
        max_fname = max(18, terminal_width() - 24)
        for offset, fname in enumerate(chunk, 1):
            idx = start + offset
            items = [it for it in load_link_items(os.path.join(folder_src.path, fname)) if not is_folder_link(it.url)]
            total_v = len(items)
            done_v = sum(1 for it in items if url_key(it.url) in done_keys)
            if total_v > 0 and done_v == total_v:
                prog_badge = style(f"({done_v}/{total_v})", "32")
            elif done_v > 0:
                prog_badge = style(f"({done_v}/{total_v})", "33")
            else:
                prog_badge = style(f"(0/{total_v})", "90")
            print(f"{key_badge(str(idx), '36')} {truncate_end(fname, max_fname)} {prog_badge}")

        print(
            style(
                f"\nHal {page + 1}/{total_pages} | "
                "Ketik nomor, [n]ext, [p]rev, [f]ilter, [a]ll, [0] kembali: ",
                "36",
            ),
            end="",
            flush=True,
        )
        cmd = input().strip()
        cmd_lower = cmd.lower()

        if cmd_lower in ("", "0"):
            return
        if cmd_lower == "n":
            page = (page + 1) % total_pages
            continue
        if cmd_lower == "p":
            page = (page - 1) % total_pages
            continue
        if cmd_lower == "f" or cmd_lower.startswith("f "):
            filter_kw = cmd[1:].strip().lower() if len(cmd) > 1 else input("Cari nama folder: ").strip().lower()
            page = 0
            continue
        if cmd_lower == "a":
            workers = _ask_workers()
            for fname in filtered:
                txt_path = os.path.join(folder_src.path, fname)
                print(style(f"\n--- Mengunduh folder: {fname} ---", "36"))
                _download_txt_file(
                    txt_path,
                    workers,
                    use_sniffer=use_sniffer,
                    format_preset=format_preset,
                    output_format=output_format,
                    downloads_root=downloads_root,
                    strategy=strategy,
                    no_playlist=no_playlist,
                )
            done_keys = load_done_keys(FILE_DONE)
            continue
        if cmd.isdigit() and 1 <= int(cmd) <= len(filtered):
            fname = filtered[int(cmd) - 1]
            txt_path = os.path.join(folder_src.path, fname)
            if os.path.isfile(txt_path) and _download_txt_file(
                txt_path,
                use_sniffer=use_sniffer,
                format_preset=format_preset,
                output_format=output_format,
                downloads_root=downloads_root,
                strategy=strategy,
                no_playlist=no_playlist,
            ):
                done_keys = load_done_keys(FILE_DONE)
            continue

        print(style("Perintah atau nomor tidak valid.", "31"))


def _menu_download_txt(
    active_source: LinkSource | None,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> LinkSource | None:
    sources = list_link_sources(".", LINKS_DIR)
    chosen = _pick_source(sources, allow_path=True)
    if chosen is None:
        return active_source
    return _download_source(
        chosen,
        use_sniffer=use_sniffer,
        format_preset=format_preset,
        output_format=output_format,
        downloads_root=downloads_root,
        strategy=strategy,
        no_playlist=no_playlist,
    )


def _download_raw_target(
    raw: str,
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> LinkSource | None:
    """Resolve raw URL or local .txt/folder path and execute download."""
    dl_root = downloads_root or get_downloads_dir()
    if not raw.lower().startswith(("http://", "https://")):
        local_src = resolve_source_from_path(raw)
        if local_src is not None:
            if local_src.kind == "folder" and local_src.file_count == 0:
                print(style(f"Folder '{local_src.label}' tidak berisi file .txt.", "33"))
                return None
            return _download_source(
                local_src,
                use_sniffer=use_sniffer,
                format_preset=format_preset,
                output_format=output_format,
                downloads_root=dl_root,
                strategy=strategy,
                no_playlist=no_playlist,
            )

    url = extract_url_only(raw)
    if not url.startswith(("http://", "https://")):
        if "." in url and " " not in url and "\\" not in url and "/" not in url.split(".", 1)[0]:
            url = "https://" + url
        else:
            print(style("Format URL atau path lokal tidak valid.", "31"))
            return None

    name = "Tanpa Nama"
    if " <" in raw and raw.endswith(">"):
        name = raw.rsplit(" <", 1)[1][:-1].strip() or "Tanpa Nama"

    if is_playlist_url(url) and no_playlist:
        print("\nLink ini terlihat seperti playlist/channel.")
        ans = input("Download semua isinya? [y = semua / Enter = satu saja]: ").strip().lower()
        if ans in ("y", "yes", "ya", "semua"):
            no_playlist = False

    out_dir = os.path.join(dl_root, "manual") if use_sniffer else dl_root
    process_items(
        [LinkItem(url=url, name=name)],
        out_dir,
        workers=1,
        dl_cfg=_make_dl_config(1, format_preset, output_format, no_playlist=no_playlist),
        use_sniffer=use_sniffer,
        strategy=strategy,
    )
    return None


def _menu_download_paste(
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> LinkSource | None:
    raw = input("\nPaste link video atau drag/paste path .txt/folder: ").strip()
    if not raw:
        print(style("Input kosong, dibatalkan.", "33"))
        return None
    return _download_raw_target(
        raw,
        use_sniffer=use_sniffer,
        format_preset=format_preset,
        output_format=output_format,
        downloads_root=downloads_root,
        strategy=strategy,
        no_playlist=no_playlist,
    )


def _menu_retry_failed(
    use_sniffer: bool = True,
    format_preset: str = "auto",
    output_format: str = "mp4",
    downloads_root: str | None = None,
    strategy: str = DEFAULT_STRATEGY,
    no_playlist: bool = True,
) -> None:
    failed_items = load_failed_items(FILE_FAIL)
    if not failed_items:
        print(style("\nTidak ada link gagal di failed.txt.", "32"))
        return
    print(f"\nDitemukan {len(failed_items)} link gagal di {FILE_FAIL}.")
    while True:
        confirm = parse_yes_no(input("Mulai retry semua link gagal? [Y/n]: "))
        if confirm is not None:
            break
        print(style("Pilihan tidak dikenal. Ketik y/Enter untuk lanjut, n untuk batal.", "33"))
    if not confirm:
        return
    dl_root = downloads_root or get_downloads_dir()
    process_items(
        failed_items,
        os.path.join(dl_root, "retry"),
        workers=1,
        dl_cfg=_make_dl_config(1, format_preset, output_format, no_playlist=no_playlist),
        use_sniffer=use_sniffer,
        strategy=strategy,
    )


def _describe_active_source(src: LinkSource | None) -> str:
    if src is None:
        return "Belum ada target aktif"
    if src.kind == "folder":
        count = len(list_link_txt_files(src.path))
        return f"[FOLDER] {src.label} ({count} file .txt)"
    if os.path.exists(src.path):
        return f"{src.label} ({len(load_links(src.path))} link)"
    return "Belum ada target aktif"


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CLI Link Grabber & Downloader")
    parser.add_argument("--url", help="Langsung unduh URL atau file .txt tanpa membuka menu")
    parser.add_argument("--direct", action="store_true", help="Gunakan mode Direct yt-dlp (tanpa Playwright)")
    parser.add_argument(
        "--version",
        action="version",
        version=(
            "Link Grabber & Downloader | "
            f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} | "
            f"yt-dlp {YTDLP_VERSION} | "
            f"ffmpeg {_get_ffmpeg_version()}"
        ),
    )
    parser.add_argument(
        "--strategy",
        choices=[s.value for s in DownloadStrategy],
        default=None,
        help="Strategi unduh: auto, direct, sniff, native",
    )
    parser.add_argument(
        "--preset",
        choices=list(YTDLP_PRESETS.keys()),
        help="Preset kualitas yt-dlp untuk mode Direct",
    )
    playlist_group = parser.add_mutually_exclusive_group()
    playlist_group.add_argument(
        "--no-playlist",
        dest="no_playlist",
        action="store_true",
        default=True,
        help="Jangan ekspor playlist (default)",
    )
    playlist_group.add_argument(
        "--playlist",
        dest="no_playlist",
        action="store_false",
        help="Izinkan ekspor playlist",
    )
    parser.add_argument("--out", help="Folder output download kustom")
    return parser.parse_args(argv)


def _cookies_status_line() -> str:
    from core.cookies import cookies_status

    status = cookies_status(COOKIES_FILE)
    if not status.exists or status.total == 0:
        return "belum ada"
    extra = f", {status.expired} kedaluwarsa" if status.expired else ""
    return f"aktif ({status.total} cookie{extra})"


def _print_cookie_report(report, source: str) -> None:
    if source == "pembersihan":
        print(style("Cookies sudah dibersihkan.", "32"))
    else:
        print(style(f"Cookies dari {source} sudah disimpan.", "32"))
    print(
        f"Baru: {report.added} | Diperbarui: {report.updated} | "
        f"Kedaluwarsa dibuang: {report.expired_removed} | "
        f"Rusak dibuang: {report.malformed_removed} | "
        f"Duplikat dibuang: {report.duplicates_removed}"
    )
    print(f"Total sekarang: {report.total} cookie")
    if report.domains:
        shown = ", ".join(report.domains[:8])
        more = f" (+{len(report.domains) - 8} domain lain)" if len(report.domains) > 8 else ""
        print(f"Domain: {shown}{more}")
    print(f"Disimpan di: {COOKIES_FILE}")
    print("Download berikutnya otomatis memakai cookies ini.")


def _merge_cookies_text(text: str, source: str) -> None:
    from core.cookies import inspect_cookies_text, merge_and_save_cookies

    parsed = inspect_cookies_text(text)
    if not parsed.records:
        print(style("Tidak ada cookie valid yang terbaca. Cookies lama tidak diubah.", "33"))
        if parsed.expired:
            print(f"({parsed.expired} cookie sudah kedaluwarsa, export ulang yang segar.)")
        return
    report = merge_and_save_cookies(
        COOKIES_FILE, parsed.records,
        new_expired=parsed.expired, new_malformed=parsed.malformed,
    )
    _print_cookie_report(report, source)


def _cookies_from_path(path: str) -> None:
    path = os.path.expanduser(path.strip().strip('"').strip("'"))
    if not path or not os.path.isfile(path):
        print(style(f"File tidak ditemukan: {path or '(kosong)'}", "33"))
        return
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError as exc:
        print(style(f"File tidak bisa dibaca: {exc}", "33"))
        return
    _merge_cookies_text(text, f"file {path}")


def _cookies_from_file_menu() -> None:
    if _is_termux():
        print("\nAmbil cookies dari file:")
        print(format_menu_row("1", "Cari otomatis di folder Download HP"))
        print(format_menu_row("2", "Masukkan lokasi file manual"))
        print(format_menu_row("0", "Kembali", color="90"))
        print("Pilih: ", end="", flush=True)
        pilih = read_key()
        print(pilih)
        if pilih == "1":
            import glob

            candidates: list[str] = []
            for folder in (
                os.path.expanduser("~/storage/downloads"),
                "/sdcard/Download",
                "/storage/emulated/0/Download",
            ):
                candidates.extend(glob.glob(os.path.join(folder, "cookies*.txt")))
            candidates = [c for c in dict.fromkeys(candidates) if os.path.isfile(c)]
            if candidates:
                newest = max(candidates, key=os.path.getmtime)
                print(f"Ketemu: {newest}")
                _cookies_from_path(newest)
                return
            print(style("cookies.txt tidak ketemu di folder Download HP.", "33"))
            print("Simpan file-nya di folder Download, atau pakai pilihan manual.")
            print("Kalau Termux belum boleh akses penyimpanan, jalankan: termux-setup-storage")
            return
        if pilih != "2":
            return
    _cookies_from_path(input("\nLokasi file cookies.txt: "))


def _read_clipboard_text() -> str | None:
    """Read OS clipboard text (not terminal paste, which truncates long text).

    Windows: PowerShell Get-Clipboard (any terminal). Termux: termux-clipboard-get
    (needs Termux:API). Linux: wl-paste/xclip/xsel when present.
    """
    commands: list[list[str]] = []
    if os.name == "nt":
        commands.append([
            "powershell", "-NoProfile", "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
        ])
    elif _is_termux():
        commands.append(["termux-clipboard-get"])
    else:
        commands.extend([["wl-paste"], ["xclip", "-selection", "clipboard", "-o"],
                         ["xsel", "--clipboard", "--output"]])
    for cmd in commands:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout
    return None


def _cookies_clipboard_menu() -> None:
    print("\nCopy dulu isi cookies.txt-nya (Ctrl+C), lalu program membaca clipboard.")
    text = _read_clipboard_text()
    if not text:
        print(style("Clipboard kosong atau tidak bisa dibaca.", "33"))
        if _is_termux():
            print("Di Termux perlu aplikasi Termux:API + paket termux-api.")
            print("Atau pakai cara Dari file di folder Download.")
        else:
            print("Pastikan isi cookies.txt sudah di-copy, lalu ulangi.")
        return
    _merge_cookies_text(text, "clipboard")


def _cookies_paste_menu() -> None:
    print("\nTempel isi cookies.txt di bawah ini.")
    print("Selesai menempel, tekan Enter di baris kosong untuk menyimpan.")
    lines: list[str] = []
    while True:
        line = input()
        if not line.strip():
            break
        lines.append(line)
    if not lines:
        print(style("Tidak ada yang ditempel, dibatalkan.", "33"))
        return
    _merge_cookies_text("\n".join(lines), "tempelan")


def _cookies_header_menu() -> None:
    from core.cookies import merge_and_save_cookies, parse_cookie_header

    domain = input("\nCookie ini untuk domain apa? (contoh: youtube.com) ").strip()
    header = input("Tempel header Cookie-nya: ").strip()
    records = parse_cookie_header(header, domain)
    if not records:
        print(style("Domain atau header Cookie tidak terbaca. Cookies lama tidak diubah.", "33"))
        return
    _print_cookie_report(merge_and_save_cookies(COOKIES_FILE, records), "header Cookie")


def _cookies_from_browser_menu() -> None:
    browsers = [("1", "Chrome", "chrome"), ("2", "Brave", "brave"), ("3", "Firefox", "firefox")]
    print("\nAmbil cookies langsung dari browser:")
    for key, label, _ in browsers:
        print(format_menu_row(key, label))
    print(format_menu_row("0", "Kembali", color="90"))
    print("Pilih: ", end="", flush=True)
    pilih = read_key()
    print(pilih)
    chosen = next((b for b in browsers if b[0] == pilih), None)
    if not chosen:
        return
    _, label, browser = chosen
    from core.downloader import _resolve_ytdlp_executable

    fd, tmp = tempfile.mkstemp(prefix="cookies-browser-", suffix=".txt")
    os.close(fd)
    try:
        proc = subprocess.run(
            [*_resolve_ytdlp_executable(), "--cookies-from-browser", browser,
             "--cookies", tmp, "--skip-download", "--no-warnings",
             "https://example.com/"],
            capture_output=True, text=True, timeout=60,
        )
        text = ""
        if os.path.isfile(tmp):
            with open(tmp, encoding="utf-8", errors="replace") as f:
                text = f.read()
        from core.cookies import inspect_cookies_text

        if not inspect_cookies_text(text).records:
            print(style(f"Cookies dari {label} tidak terbaca.", "33"))
            print("Coba tutup browser-nya dulu, lalu ulangi. Atau pakai cara tempel/dari file.")
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            if detail:
                print(style(detail[-1][:200], "90"))
            return
        _merge_cookies_text(text, f"browser {label}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(style(f"Gagal mengambil cookies dari {label}: {exc}", "33"))
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _cookies_tutorial() -> None:
    print("\nCara ambil cookies (singkat):")
    if _is_termux():
        print("1. Di HP, pakai Kiwi Browser atau Firefox, pasang ekstensi export cookies.")
        print("2. Login ke situsnya, export jadi cookies.txt, simpan di folder Download.")
        print("3. Di menu ini pilih Dari file > Cari otomatis.")
        print("Cara lain: copy isi cookies.txt lalu pilih Tempel dari clipboard")
        print("(perlu Termux:API), tempel manual, atau tempel header Cookie.")
    else:
        print("Paling gampang: pilih Ambil dari browser di menu ini.")
        print("Kalau gagal, tutup browser dulu lalu ulangi.")
        print("Cara lain: export cookies.txt pakai ekstensi browser,")
        print("lalu pilih Dari file, atau copy isinya dan pilih Tempel dari clipboard.")
    print("Cookies itu seperti kunci login. Jangan bagikan ke siapa pun.")


def _menu_cookies() -> None:
    from core.cookies import clean_and_save_cookies, cookies_status

    termux = _is_termux()
    while True:
        clear_screen()
        status = cookies_status(COOKIES_FILE)
        print("\n" + render_box("COOKIES", [
            f"Status : {_cookies_status_line()}",
            f"File   : {COOKIES_FILE}",
        ], border_color="36"))
        options: list[tuple[str, str, Callable[[], None]]] = []
        if not termux:
            options.append(("1", "Ambil langsung dari browser", _cookies_from_browser_menu))
        options.append((str(len(options) + 1), "Tempel dari clipboard", _cookies_clipboard_menu))
        options.append((str(len(options) + 1), "Tempel isi manual", _cookies_paste_menu))
        options.append((str(len(options) + 1), "Dari file cookies.txt", _cookies_from_file_menu))
        if termux:
            options.append((str(len(options) + 1), "Tempel header Cookie", _cookies_header_menu))
        options.append((str(len(options) + 1), "Lihat status", lambda: print(
            f"\nStatus: {_cookies_status_line()}\n"
            f"Domain: {', '.join(status.domains[:12]) or '-'}\n"
            f"Disimpan di: {COOKIES_FILE}")))
        options.append((str(len(options) + 1), "Bersihkan cookies",
                        lambda: _print_cookie_report(clean_and_save_cookies(COOKIES_FILE), "pembersihan")))
        options.append((str(len(options) + 1), "Hapus cookies", _cookies_delete_menu))
        options.append((str(len(options) + 1), "Cara ambil cookies", _cookies_tutorial))
        for key, label, _ in options:
            print(format_menu_row(key, label))
        print(format_menu_row("0", "Kembali", color="90"))
        print("Pilih menu: ", end="", flush=True)
        pilih = read_key()
        print(pilih)
        if pilih == "0":
            return
        chosen = next((o for o in options if o[0] == pilih), None)
        if not chosen:
            print(style(f"Pilihan '{pilih}' tidak dikenal.", "33"))
        else:
            chosen[2]()
        pause_for_menu()


def _cookies_delete_menu() -> None:
    if not os.path.isfile(COOKIES_FILE):
        print(style("Belum ada cookies tersimpan.", "33"))
        return
    answer = input("\nHapus cookies tersimpan? Ketik ya untuk hapus: ").strip().lower()
    if answer not in ("ya", "y", "yes"):
        print("Dibatalkan.")
        return
    os.unlink(COOKIES_FILE)
    if os.path.isfile(COOKIES_FILE + ".bak"):
        os.unlink(COOKIES_FILE + ".bak")
    print(style("Cookies sudah dihapus, termasuk backup-nya.", "32"))



def main(argv: list[str] | None = None) -> None:
    """Interactive single-key CLI menu (or one-shot CLI mode via --url)."""
    args = _parse_cli_args(argv)
    # Preflight up front so missing tools are known before downloading,
    # not discovered mid-download. Non-fatal: some modes still work.
    report = preflight_report()
    print(style("Cek kebutuhan program:", "36"))
    for line in report:
        print(style(line, "32" if line.startswith("[OK]") else "33"))
    tool_problems = [line for line in report if line.startswith("[KURANG]")]
    if tool_problems and not args.url:
        # Menu clears the screen, so let the user read the warnings first.
        pause_for_menu()
    has_pw = is_playwright_available()
    requested_strategy = args.strategy or ("direct" if args.direct else DEFAULT_STRATEGY)
    resolved_strategy = resolve_download_strategy(requested_strategy, has_pw, use_sniffer=True)
    use_sniffer = resolved_strategy in (DownloadStrategy.AUTO, DownloadStrategy.SNIFF)
    downloads_root = args.out or get_downloads_dir()
    if args.preset:
        format_preset = args.preset
    elif resolved_strategy == DownloadStrategy.DIRECT:
        format_preset = "mp4_best"
    else:
        format_preset = "auto"
    output_format = "mp3" if format_preset == "audio_mp3" else "mp4"

    if args.url:
        if not use_sniffer and not args.preset and sys.stdin.isatty():
            format_preset = _ask_format_preset(format_preset)
        _download_raw_target(
            args.url,
            use_sniffer=use_sniffer,
            format_preset=format_preset,
            output_format=output_format,
            downloads_root=downloads_root,
            strategy=resolved_strategy.value,
            no_playlist=args.no_playlist,
        )
        return

    active_source: LinkSource | None = None
    while True:
        clear_screen()
        failed_count = len(load_failed_items(FILE_FAIL))
        active_preset = "auto" if use_sniffer else format_preset
        mode_label = style(
            mode_label_text(resolved_strategy, YTDLP_PRESETS[active_preset][0]),
            "32" if use_sniffer else "33",
        )
        fail_txt = style(str(failed_count), "1;31" if failed_count else "32")
        cookies_note = style(f" [cookies: {_cookies_status_line()}]", "32")
        status_card = render_box(
            "LINK GRABBER & DOWNLOADER",
            [
                f"Target : {_describe_active_source(active_source)}",
                f"Mode   : {mode_label}",
                f"Format : {output_format_label(output_format)} (streaming & yt-dlp)",
                f"Tools  : {'semua OK' if not tool_problems else str(len(tool_problems)) + ' kurang (lihat cek di awal)'}",
                f"Output : {downloads_root}{cookies_note}  |  Gagal: {fail_txt}",
            ],
            border_color="36",
        )
        print(f"\n{status_card}")
        print(format_menu_row("1", "Grab daftar link dari URL"))
        print(format_menu_row("2", "Download langsung", "(paste link / path .txt)"))
        print(format_menu_row("3", "Download dari daftar", "(.txt / folder)"))
        print(format_menu_row("4", "Retry link gagal", "(failed.txt)"))
        mode_hint = "(Auto / Direct / Sniff / Native)" if has_pw else "(Auto / Direct / Native, Sniff butuh Playwright)"
        print(format_menu_row("m", "Ganti mode", mode_hint, color="35"))
        print(format_menu_row("f", "Ganti format hasil", "(MP4 / MP3)", color="36"))
        print(format_menu_row("c", "Cookies", f"({_cookies_status_line()})", color="32"))
        if resolved_strategy == DownloadStrategy.DIRECT and output_format == "mp4":
            print(format_menu_row("k", "Pilih kualitas", "(MP4 / 720p / 480p)", color="33"))
        print(format_menu_row("0", "Keluar", color="90"))

        print("Pilih menu: ", end="", flush=True)
        try:
            pilih = read_key()
        except (KeyboardInterrupt, EOFError):
            print(style("\nKeluar.", "90"))
            break
        print(pilih)

        try:
            if pilih == "1":
                new_src = _prompt_grab()
                if new_src:
                    active_source = new_src
                pause_for_menu()

            elif pilih == "2":
                new_src = _menu_download_paste(
                    use_sniffer=use_sniffer,
                    format_preset=active_preset,
                    output_format=output_format,
                    downloads_root=downloads_root,
                    strategy=resolved_strategy.value,
                    no_playlist=args.no_playlist,
                )
                if new_src:
                    active_source = new_src
                pause_for_menu()

            elif pilih == "3":
                active_source = _menu_download_txt(
                    active_source,
                    use_sniffer=use_sniffer,
                    format_preset=active_preset,
                    output_format=output_format,
                    downloads_root=downloads_root,
                    strategy=resolved_strategy.value,
                    no_playlist=args.no_playlist,
                )
                pause_for_menu()

            elif pilih == "4":
                _menu_retry_failed(
                    use_sniffer=use_sniffer,
                    format_preset=active_preset,
                    output_format=output_format,
                    downloads_root=downloads_root,
                    strategy=resolved_strategy.value,
                    no_playlist=args.no_playlist,
                )
                pause_for_menu()

            elif pilih.lower() == "m":
                resolved_strategy = next_download_strategy(resolved_strategy, has_pw)
                if resolved_strategy == DownloadStrategy.DIRECT and not args.preset and output_format == "mp4":
                    format_preset = "mp4_best"
                use_sniffer = resolved_strategy in (DownloadStrategy.AUTO, DownloadStrategy.SNIFF)

            elif pilih.lower() == "f":
                output_format = toggle_output_format(output_format)
                if output_format == "mp3":
                    format_preset = "audio_mp3"
                elif format_preset == "audio_mp3":
                    format_preset = "mp4_best"

            elif pilih.lower() == "k" and resolved_strategy == DownloadStrategy.DIRECT and output_format == "mp4":
                format_preset = _ask_format_preset(format_preset)

            elif pilih.lower() == "c":
                _menu_cookies()

            elif pilih == "0":
                break

            else:
                print(style(f"Pilihan '{pilih}' tidak dikenal.", "33"))
                pause_for_menu()
        except (KeyboardInterrupt, EOFError):
            print(style("\nDibatalkan, kembali ke menu.", "33"))
            pause_for_menu()


if __name__ == "__main__":
    main()
