"""Terminal UI helpers: single-key input, ANSI safety, responsive cards, and progress rendering."""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading

try:
    import msvcrt
except ImportError:  # Non-Windows fallback (e.g. CI / tests)
    msvcrt = None  # type: ignore[assignment]

_ANSI_ESCAPE_RE = re.compile(r"\033\[[0-9;]*m")


def enable_ansi_windows() -> bool:
    """Enable ANSI VT100 escape sequences on Windows 10+ consoles when interactive."""
    if os.name != "nt" or not sys.stdout.isatty():
        return sys.stdout.isatty()
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
    except Exception:
        pass
    return False


_ANSI_ENABLED = enable_ansi_windows()


def supports_unicode() -> bool:
    """Return True if stdout encoding can safely render Unicode box/block glyphs."""
    enc = (getattr(sys.stdout, "encoding", None) or "").lower()
    return "utf" in enc


def style(text: str, code: str) -> str:
    """Wrap text with ANSI SGR code when ANSI is active."""
    if not _ANSI_ENABLED:
        return text
    return f"\033[{code}m{text}\033[0m"


def visible_len(text: str) -> int:
    """Return printable character length ignoring ANSI SGR escape sequences."""
    return len(_ANSI_ESCAPE_RE.sub("", text))


def clear_screen() -> None:
    """Clear interactive terminal screen cleanly without affecting non-TTY test runs."""
    if not sys.stdout.isatty():
        return
    if _ANSI_ENABLED:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
    else:
        os.system("cls" if os.name == "nt" else "clear")


def read_key() -> str:
    """Read a single keypress without Enter on Windows, with input() fallback."""
    if msvcrt is not None and sys.stdin.isatty():
        return msvcrt.getwch()
    raw = input().strip()
    return raw[:1] if raw else ""


def pause_for_menu() -> None:
    """Wait for Enter so results stay readable before the menu clears the screen.

    No-op when stdin is not a TTY (tests / piped runs never hang). Ctrl+C or
    EOF during the pause just returns to the menu instead of crashing.
    """
    if not sys.stdin.isatty():
        return
    try:
        input("\nTekan Enter untuk kembali ke menu...")
    except (KeyboardInterrupt, EOFError):
        print()


def format_bytes(num_bytes: int | float) -> str:
    """Format byte count into human-readable units."""
    val = float(max(num_bytes, 0))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


def format_duration(seconds: float) -> str:
    """Format elapsed seconds into compact m:ss or Xs text."""
    secs = max(int(round(seconds)), 0)
    mins, rem = divmod(secs, 60)
    if mins > 0:
        return f"{mins}m {rem:02d}s"
    return f"{rem}s"


def format_eta(downloaded_bytes: int, total_bytes: int | None, speed_bps: float) -> str:
    """Format remaining ETA when total_bytes and speed_bps are valid."""
    if not total_bytes or total_bytes <= downloaded_bytes or speed_bps <= 1024:
        return ""
    rem_sec = (total_bytes - downloaded_bytes) / speed_bps
    if rem_sec > 86400:
        return ""
    return f"ETA {format_duration(rem_sec)}"


def terminal_width(default: int = 80) -> int:
    """Return current terminal column width safely."""
    try:
        return max(shutil.get_terminal_size((default, 24)).columns, 40)
    except Exception:
        return default


def truncate_label(label: str, max_len: int) -> str:
    """Truncate long URL labels from the middle so domain and ID stay visible."""
    if max_len <= 6 or len(label) <= max_len:
        return label[:max_len]
    keep_left = (max_len - 3) // 2
    keep_right = max_len - 3 - keep_left
    return f"{label[:keep_left]}...{label[-keep_right:]}"


def truncate_end(text: str, max_len: int) -> str:
    """Truncate text at the end with '...' when exceeding max_len."""
    if max_len <= 4 or len(text) <= max_len:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def build_bar(percent: float, width: int = 10) -> str:
    """Build smooth Unicode block bar (with ASCII '=' fallback)."""
    clamped = max(0.0, min(percent, 100.0))
    filled = int((clamped / 100.0) * width)
    empty = max(0, width - filled)
    if supports_unicode():
        return ("█" * filled) + ("░" * empty)
    return ("=" * filled) + ("-" * empty)


def key_badge(key: str, color: str = "1;36") -> str:
    """Return colored [key] badge."""
    return style(f"[{key}]", color)


def format_menu_row(
    key: str,
    label: str,
    hint: str = "",
    color: str = "1;36",
    max_width: int = 76,
) -> str:
    """Format a menu row with left-aligned label and right-aligned parenthetical hint."""
    left = f" {key_badge(key, color)} {label}"
    if not hint:
        return left
    total_w = min(terminal_width() - 1, max_width)
    left_len = visible_len(left)
    hint_styled = style(hint, "90")
    gap = total_w - left_len - len(hint)
    if gap >= 2:
        return f"{left}{' ' * gap}{hint_styled}"
    return f"{left}  {hint_styled}"


def render_box(title: str, lines: list[str], border_color: str = "36", max_width: int = 76) -> str:
    """Render a terminal-width-safe box with optional ANSI border color."""
    cols = min(terminal_width() - 1, max_width)
    inner = max(30, cols - 4)
    uni = supports_unicode()
    tl, tr, bl, br, hz, vt = ("╭", "╮", "╰", "╯", "─", "│") if uni else ("+", "+", "+", "+", "-", "|")

    clean_title = truncate_end(title, max(12, inner - 4))
    title_seg = f" {clean_title} "
    top_fill = max(1, inner + 1 - len(title_seg))
    top_line = f"{tl}{hz}{title_seg}{hz * top_fill}{tr}"
    bot_line = f"{bl}{hz * (inner + 2)}{br}"

    rendered = [style(top_line, border_color)]
    left_b = style(vt, border_color)
    right_b = style(vt, border_color)

    for raw in lines:
        plain_len = visible_len(raw)
        if plain_len > inner:
            # Strip ANSI before truncating so escape codes are never sliced mid-sequence.
            plain = _ANSI_ESCAPE_RE.sub("", raw)
            content = truncate_end(plain, inner)
            pad = inner - len(content)
        else:
            content = raw
            pad = inner - plain_len
        rendered.append(f"{left_b} {content}{' ' * pad} {right_b}")

    rendered.append(style(bot_line, border_color))
    return "\n".join(rendered)


class StatusPrinter:
    """Thread-safe terminal status printer that prevents line-wrapping corruption."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_was_inline = False

    def print_inline(self, label: str, status_text: str) -> None:
        """Overwrite current terminal line cleanly without wrapping."""
        with self._lock:
            cols = terminal_width()
            plain_status = _ANSI_ESCAPE_RE.sub("", status_text)
            max_label = max(14, cols - len(plain_status) - 4)
            short = truncate_label(label, max_label)
            line = f"{short} {status_text}"
            if visible_len(line) >= cols:
                line = f"{short} {truncate_end(plain_status, max(8, cols - len(short) - 2))}"
            if _ANSI_ENABLED:
                sys.stdout.write(f"\r{line}\033[K")
            else:
                padded = line.ljust(min(cols - 1, len(line) + 10))
                sys.stdout.write(f"\r{padded}")
            sys.stdout.flush()
            self._last_was_inline = True

    def print_final(self, label: str, status_text: str, color_code: str | None = None) -> None:
        """Commit a completed/skipped/failed status line with newline."""
        with self._lock:
            cols = terminal_width()
            plain_status = _ANSI_ESCAPE_RE.sub("", status_text)
            max_label = max(14, cols - len(plain_status) - 4)
            short = truncate_label(label, max_label)
            badge = style(status_text, color_code) if color_code else status_text
            prefix = "\r" if self._last_was_inline else ""
            if _ANSI_ENABLED:
                sys.stdout.write(f"{prefix}{short} {badge}\033[K\n")
            else:
                raw_len = len(short) + 1 + len(plain_status)
                pad = " " * max(0, min(cols - 1, 78) - raw_len)
                sys.stdout.write(f"{prefix}{short} {badge}{pad}\n")
            sys.stdout.flush()
            self._last_was_inline = False

    def print_line(self, text: str) -> None:
        """Print a plain informational line cleanly even if inline progress was active."""
        with self._lock:
            if self._last_was_inline:
                sys.stdout.write("\n")
                self._last_was_inline = False
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
