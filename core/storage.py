"""Persistent storage, link parsing, filename sanitization, and log management."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from core.config import DOWNLOADS_DIR, FILE_DONE, FILE_FAIL, FOLDER_PATTERNS, LINKS_DIR

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_IGNORED_TXT_FILES = {FILE_DONE, FILE_FAIL, "requirements.txt"}


@dataclass(frozen=True)
class LinkItem:
    """Represents a grabbed or queued video link with its human-readable label."""

    url: str
    name: str = "Tanpa Nama"


def normalize_url(url: str) -> str:
    """Normalize a URL by stripping whitespace and URL fragments while keeping path/query."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if not parsed.scheme:
        return cleaned
    # Drop #fragment only; keep trailing slash semantics safe via normalized comparison helper.
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))


def url_key(url: str) -> str:
    """Return canonical comparison key for deduplication and downloaded.txt lookup."""
    return normalize_url(url).rstrip("/")


def url_to_dirname(url: str) -> str:
    """Convert a target URL into a safe Windows directory name (max 120 chars)."""
    clean = re.sub(r"^https?://", "", url.strip()).rstrip("/")
    safe_name = re.sub(r'[\\/*?:"<>|]', "_", clean) or "links"
    return safe_name[:120].rstrip(" .") or "links"


def url_to_filename(url: str) -> str:
    """Convert a target URL into a safe Windows .txt filename (max 120 char stem)."""
    return f"{url_to_dirname(url)}.txt"


def extract_url_only(raw_line: str) -> str:
    """Strip optional ' <Name>' suffix from a link line or pasted text."""
    return raw_line.strip().split(" <", 1)[0].strip()


def short_url(url: str) -> str:
    """Return compact display label without http(s):// prefix and trailing slash."""
    return re.sub(r"^https?://", "", url.strip()).rstrip("/")


def is_folder_link(url: str) -> bool:
    """Return True when the URL matches known folder/listing path patterns."""
    lower = url.lower()
    return any(pat in lower for pat in FOLDER_PATTERNS)


def is_pagination_url(url: str) -> bool:
    """Return True when a folder URL represents a pagination link (?p=, ?page=, /page/N)."""
    if not is_folder_link(url):
        return False
    parsed = urlparse(url)
    qs = parse_qs(parsed.query.lower())
    if "p" in qs or "page" in qs:
        return True
    return bool(re.search(r"/page/\d+/?$", parsed.path.lower()))


def is_nav_folder_label(label: str) -> bool:
    """Return True for pagination/navigation button labels like '← Back', '→', '«', '»'."""
    cleaned = " ".join((label or "").strip().lower().split())
    return cleaned in {"←", "→", "«", "»", "← back", "back", "next", "prev", "previous"}


def clean_name(text: str, fallback_url: str) -> str:
    """Normalize display name for storage inside 'URL <Name>' without breaking delimiters."""
    if not text or not text.strip():
        part = unquote(fallback_url.rstrip("/").split("/")[-1])
        text = part if part else "Tanpa Nama"
    return " ".join(text.split()).replace("<", "(").replace(">", ")")


def sanitize_filename(name: str, fallback: str = "video") -> str:
    """Sanitize a label into a safe Windows filename stem (without extension)."""
    candidate = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "_", (name or "").strip())
    candidate = re.sub(r"\s+", " ", candidate).strip(" .")
    if not candidate or candidate == "Tanpa Nama":
        candidate = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "_", fallback.strip()).strip(" .") or "video"
    if candidate.upper() in _WINDOWS_RESERVED:
        candidate = f"_{candidate}"
    return candidate[:120].rstrip(" .") or "video"


def resolve_unique_path(out_dir: str, stem: str, ext: str) -> str:
    """Return a non-colliding destination path in out_dir (ignoring active .part files)."""
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    safe_stem = sanitize_filename(stem)
    candidate = os.path.join(out_dir, f"{safe_stem}{safe_ext}")
    if not os.path.exists(candidate):
        return candidate
    idx = 1
    while True:
        numbered = os.path.join(out_dir, f"{safe_stem} ({idx}){safe_ext}")
        if not os.path.exists(numbered):
            return numbered
        idx += 1


def _atomic_write_text(filepath: str, content: str) -> None:
    """Write text atomically using a temporary file in the same directory."""
    directory = os.path.dirname(os.path.abspath(filepath)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".txt", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def load_links(filename: str | None) -> dict[str, str]:
    """Load 'URL <Name>' pairs from a .txt file into an ordered dict."""
    data: dict[str, str] = {}
    if not filename or not os.path.exists(filename):
        return data
    with open(filename, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if " <" in line and line.endswith(">"):
                url, name = line.split(" <", 1)
                data[url.strip()] = name[:-1].strip() or "Tanpa Nama"
            else:
                data[line] = "Tanpa Nama"
    return data


def save_links(filename: str, data: dict[str, str]) -> None:
    """Persist URL -> Name dictionary atomically in 'URL <Name>' format."""
    lines = [f"{url} <{name}>\n" for url, name in data.items()]
    _atomic_write_text(filename, "".join(lines))


def load_link_items(filename: str) -> list[LinkItem]:
    """Load valid HTTP(S) links together with their saved names."""
    items: list[LinkItem] = []
    for url, name in load_links(filename).items():
        if url.startswith(("http://", "https://")):
            items.append(LinkItem(url=url, name=name))
    return items


def load_done_keys(filepath: str = FILE_DONE) -> set[str]:
    """Load canonical URL keys from downloaded.txt."""
    if not os.path.exists(filepath):
        return set()
    with open(filepath, "r", encoding="utf-8") as f:
        return {url_key(line) for line in f if line.strip()}


def append_done(url: str, filepath: str = FILE_DONE) -> None:
    """Append a completed URL to downloaded.txt if not already present."""
    key = url_key(url)
    existing = load_done_keys(filepath)
    if key in existing:
        return
    with open(filepath, "a", encoding="utf-8", newline="\n") as f:
        f.write(normalize_url(url) + "\n")


def _load_failures_map(filepath: str = FILE_FAIL) -> dict[str, tuple[str, str]]:
    """Return mapping of canonical url_key -> (original_url, reason)."""
    failures: dict[str, tuple[str, str]] = {}
    if not os.path.exists(filepath):
        return failures
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if " | " in line:
                raw_url, reason = line.split(" | ", 1)
            else:
                raw_url, reason = line, "Gagal sebelumnya"
            raw_url = extract_url_only(raw_url)
            if raw_url:
                failures[url_key(raw_url)] = (raw_url, reason.strip())
    return failures


def _save_failures_map(failures: dict[str, tuple[str, str]], filepath: str = FILE_FAIL) -> None:
    lines = [f"{raw_url} | {reason}\n" for raw_url, reason in failures.values()]
    _atomic_write_text(filepath, "".join(lines))


def record_failure(url: str, reason: str, filepath: str = FILE_FAIL) -> None:
    """Record or update a failed URL in failed.txt without duplicating entries."""
    failures = _load_failures_map(filepath)
    clean_reason = " ".join(reason.split()) or "Unknown error"
    failures[url_key(url)] = (normalize_url(url), clean_reason)
    _save_failures_map(failures, filepath)


def remove_failure(url: str, filepath: str = FILE_FAIL) -> None:
    """Remove a URL from failed.txt after a successful download."""
    if not os.path.exists(filepath):
        return
    failures = _load_failures_map(filepath)
    key = url_key(url)
    if key in failures:
        del failures[key]
        _save_failures_map(failures, filepath)


def load_failed_items(filepath: str = FILE_FAIL) -> list[LinkItem]:
    """Load unique failed URLs as LinkItem instances for retrying."""
    failures = _load_failures_map(filepath)
    return [
        LinkItem(url=raw_url, name=clean_name("", raw_url))
        for raw_url, _ in failures.values()
        if raw_url.startswith(("http://", "https://"))
    ]


def list_link_txt_files(directory: str = ".") -> list[str]:
    """List sorted .txt link list files in directory, excluding internal log files."""
    if not os.path.isdir(directory):
        return []
    files = []
    for entry in os.listdir(directory):
        if not entry.lower().endswith(".txt"):
            continue
        if entry.lower() in _IGNORED_TXT_FILES:
            continue
        full_path = os.path.join(directory, entry)
        if os.path.isfile(full_path):
            files.append(entry)
    return sorted(files)


@dataclass(frozen=True)
class LinkSource:
    """Represents either a list-folder directory or a standalone .txt link file."""

    kind: str  # "folder" or "file"
    path: str
    label: str
    file_count: int = 1


def list_link_sources(base_dir: str = ".", links_dir: str = LINKS_DIR) -> list[LinkSource]:
    """Discover both list-folder directories inside links/ and standalone .txt files."""
    sources: list[LinkSource] = []

    if os.path.isdir(links_dir):
        for entry in sorted(os.listdir(links_dir)):
            if entry.startswith((".", "_")):
                continue
            full_path = os.path.join(links_dir, entry)
            if os.path.isdir(full_path):
                txts = list_link_txt_files(full_path)
                if txts:
                    sources.append(LinkSource(
                        kind="folder",
                        path=full_path,
                        label=entry,
                        file_count=len(txts),
                    ))
            elif entry.lower().endswith(".txt") and entry.lower() not in _IGNORED_TXT_FILES:
                sources.append(LinkSource(
                    kind="file",
                    path=full_path,
                    label=os.path.join(links_dir, entry),
                    file_count=1,
                ))

    for fname in list_link_txt_files(base_dir):
        path = fname if base_dir == "." else os.path.join(base_dir, fname)
        sources.append(LinkSource(kind="file", path=path, label=fname, file_count=1))

    return sources


def clean_local_path(raw: str) -> str:
    """Clean quotes and PowerShell drag-drop prefixes from a pasted filesystem path."""
    cleaned = raw.strip()
    if cleaned.startswith("& "):
        cleaned = cleaned[2:].strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return os.path.normpath(cleaned) if cleaned else ""


def resolve_source_from_path(raw_path: str) -> LinkSource | None:
    """Resolve an existing local .txt file or folder directory into a LinkSource."""
    cleaned = clean_local_path(raw_path)
    if not cleaned or not os.path.exists(cleaned):
        return None
    if os.path.isfile(cleaned) and cleaned.lower().endswith(".txt"):
        return LinkSource(
            kind="file",
            path=cleaned,
            label=os.path.basename(cleaned),
            file_count=1,
        )
    if os.path.isdir(cleaned):
        txts = list_link_txt_files(cleaned)
        return LinkSource(
            kind="folder",
            path=cleaned,
            label=os.path.basename(os.path.abspath(cleaned)),
            file_count=len(txts),
        )
    return None


def resolve_download_out_dir(
    txt_path: str,
    downloads_dir: str = DOWNLOADS_DIR,
    links_dir: str = LINKS_DIR,
) -> str:
    """Map a .txt path inside links/ to a mirrored downloads/ subdirectory."""
    abs_txt = os.path.abspath(txt_path)
    abs_links = os.path.abspath(links_dir)
    try:
        if os.path.commonpath([abs_txt, abs_links]) == abs_links:
            rel = os.path.relpath(abs_txt, abs_links)
            return os.path.join(downloads_dir, os.path.splitext(rel)[0])
    except ValueError:
        pass
    stem = os.path.splitext(os.path.basename(abs_txt))[0]
    return os.path.join(downloads_dir, stem)
