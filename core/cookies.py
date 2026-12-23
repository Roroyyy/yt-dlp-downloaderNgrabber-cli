"""Netscape cookies.txt parsing and matching.

The user's cookies.txt (exported from their browser) is the login state they already
uses with yt-dlp directly. This module lets every path in the program use
that same file: yt-dlp, native download, grabber, lightweight sniff, and the
Playwright sniffer. Cookie values are never printed or logged anywhere.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class CookieRecord:
    """One cookie line from a Netscape cookies.txt file."""

    domain: str
    include_subdomains: bool
    path: str
    secure: bool
    expiry: int
    name: str
    value: str


# path -> (mtime, size, records); re-read only when the file changes.
_CACHE: dict[str, tuple[float, int, tuple[CookieRecord, ...]]] = {}


@dataclass(frozen=True)
class CookieParseResult:
    records: tuple[CookieRecord, ...]
    expired: int = 0
    malformed: int = 0


def inspect_cookies_text(text: str, now: float | None = None) -> CookieParseResult:
    """Parse Netscape cookies.txt, counting expired/malformed lines."""
    current = time.time() if now is None else now
    records: list[CookieRecord] = []
    expired = 0
    malformed = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            malformed += 1
            continue
        domain, include_sub, path, secure, expiry_raw, name = (p.strip() for p in parts[:6])
        value = "\t".join(parts[6:]).strip()
        if not domain or not name:
            malformed += 1
            continue
        try:
            expiry = int(float(expiry_raw)) if expiry_raw else 0
        except ValueError:
            malformed += 1
            continue
        if expiry and expiry < current:
            expired += 1
            continue
        records.append(
            CookieRecord(
                domain=domain.lower(),
                include_subdomains=include_sub.upper() == "TRUE" or domain.startswith("."),
                path=path or "/",
                secure=secure.upper() == "TRUE",
                expiry=expiry,
                name=name,
                value=value,
            )
        )
    return CookieParseResult(tuple(records), expired, malformed)


def parse_cookies_text(text: str, now: float | None = None) -> tuple[CookieRecord, ...]:
    """Parse Netscape cookies.txt content (expired/malformed skipped)."""
    return inspect_cookies_text(text, now).records


def load_cookie_records(path: str) -> tuple[CookieRecord, ...]:
    """Load cookies.txt records, cached by mtime+size. Missing file -> ()."""
    if not path:
        return ()
    try:
        stat = os.stat(path)
    except OSError:
        return ()
    cached = _CACHE.get(path)
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            records = parse_cookies_text(f.read())
    except OSError:
        return ()
    _CACHE[path] = (stat.st_mtime, stat.st_size, records)
    return records


def _domain_matches(record: CookieRecord, host: str) -> bool:
    domain = record.domain.lstrip(".")
    if host == domain:
        return True
    return record.include_subdomains and host.endswith("." + domain)


def cookies_for_url(records: tuple[CookieRecord, ...], url: str) -> dict[str, str]:
    """Return name->value cookies that apply to url (domain/path/secure)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return {}
    url_path = parsed.path or "/"
    result: dict[str, str] = {}
    for record in records:
        if record.secure and parsed.scheme != "https":
            continue
        if not _domain_matches(record, host):
            continue
        if not url_path.startswith(record.path):
            continue
        result[record.name] = record.value
    return result


def merge_cookie_records(
    records: tuple[CookieRecord, ...],
    extra: dict[str, str],
    extra_domain: str,
) -> tuple[CookieRecord, ...]:
    """Merge sniffed cookies over file records; sniffed wins same name+domain.

    Sniffed cookies are the freshest state from the page itself, so they
    replace a file cookie with the same name on the same domain. File
    cookies for other domains are kept untouched.
    """
    domain = (extra_domain or "").lower().lstrip(".")
    kept = [
        r for r in records
        if not (r.name in extra and r.domain.lstrip(".") == domain)
    ]
    for name, value in extra.items():
        kept.append(
            CookieRecord(
                domain=domain or "example.com",
                include_subdomains=False,
                path="/",
                secure=False,
                expiry=0,
                name=name,
                value=value,
            )
        )
    return tuple(kept)


def seed_requests_session(session: Any, records: tuple[CookieRecord, ...]) -> None:
    """Load records into a requests session jar; requests does the matching."""
    for record in records:
        try:
            session.cookies.set(
                record.name,
                record.value,
                domain=record.domain,
                path=record.path,
                secure=record.secure,
                expires=record.expiry or None,
            )
        except Exception:
            continue


def playwright_cookies(records: tuple[CookieRecord, ...]) -> list[dict[str, Any]]:
    """Convert records to Playwright context.add_cookies() dicts."""
    cookies: list[dict[str, Any]] = []
    for record in records:
        cookie: dict[str, Any] = {
            "name": record.name,
            "value": record.value,
            "domain": record.domain,
            "path": record.path,
            "secure": record.secure,
        }
        if record.expiry:
            cookie["expires"] = record.expiry
        cookies.append(cookie)
    return cookies


@dataclass(frozen=True)
class CookieMergeReport:
    added: int = 0
    updated: int = 0
    expired_removed: int = 0
    malformed_removed: int = 0
    duplicates_removed: int = 0
    total: int = 0
    domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class CookieStatus:
    exists: bool
    total: int = 0
    expired: int = 0
    malformed: int = 0
    domains: tuple[str, ...] = ()


def _record_key(record: CookieRecord) -> tuple[str, str, str]:
    return (record.domain.lstrip(".").lower(), record.path or "/", record.name)


def clean_cookie_records(
    records: tuple[CookieRecord, ...], now: float | None = None
) -> tuple[tuple[CookieRecord, ...], int, int]:
    """Drop expired + duplicates (later record wins). Returns (kept, expired, dupes)."""
    current = time.time() if now is None else now
    kept: dict[tuple[str, str, str], CookieRecord] = {}
    expired = 0
    dupes = 0
    for record in records:
        if record.expiry and record.expiry < current:
            expired += 1
            continue
        key = _record_key(record)
        if key in kept:
            dupes += 1
        kept[key] = record
    return tuple(kept.values()), expired, dupes


def records_to_text(records: tuple[CookieRecord, ...]) -> str:
    lines = ["# Netscape HTTP Cookie File", ""]
    for r in records:
        def field(v: str) -> str:
            return v.replace("\t", " ").replace("\r", " ").replace("\n", " ")
        lines.append("\t".join([
            field(r.domain),
            "TRUE" if r.include_subdomains else "FALSE",
            field(r.path or "/"),
            "TRUE" if r.secure else "FALSE",
            str(r.expiry or 0),
            field(r.name),
            field(r.value),
        ]))
    return "\n".join(lines) + "\n"


def save_cookie_records(path: str, records: tuple[CookieRecord, ...]) -> None:
    """Atomically save records, keeping one .bak of the previous file."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    if os.path.isfile(path):
        shutil.copyfile(path, path + ".bak")
    fd, tmp = tempfile.mkstemp(prefix=".cookies-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(records_to_text(records))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _CACHE.pop(path, None)


def merge_and_save_cookies(
    path: str,
    new_records: tuple[CookieRecord, ...],
    *,
    new_expired: int = 0,
    new_malformed: int = 0,
    now: float | None = None,
) -> CookieMergeReport:
    """Merge new records into the combined file; newest wins, auto-clean."""
    existing_text = ""
    if os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            existing_text = f.read()
    existing = inspect_cookies_text(existing_text, now) if existing_text else CookieParseResult(())
    existing_keys = {_record_key(r) for r in existing.records}
    added = updated = 0
    seen_new: set[tuple[str, str, str]] = set()
    for record in new_records:
        key = _record_key(record)
        if key in seen_new:
            continue
        seen_new.add(key)
        if key in existing_keys:
            updated += 1
        else:
            added += 1
    merged, expired_clean, dupes = clean_cookie_records(existing.records + new_records, now)
    save_cookie_records(path, merged)
    return CookieMergeReport(
        added=added,
        updated=updated,
        expired_removed=existing.expired + new_expired + expired_clean,
        malformed_removed=existing.malformed + new_malformed,
        duplicates_removed=dupes,
        total=len(merged),
        domains=tuple(sorted({r.domain.lstrip(".") for r in merged})),
    )


def clean_and_save_cookies(path: str, now: float | None = None) -> CookieMergeReport:
    """Clean the stored file in place (expired/duplicates/malformed out)."""
    if not os.path.isfile(path):
        return CookieMergeReport()
    with open(path, encoding="utf-8", errors="replace") as f:
        parsed = inspect_cookies_text(f.read(), now)
    kept, expired_clean, dupes = clean_cookie_records(parsed.records, now)
    save_cookie_records(path, kept)
    return CookieMergeReport(
        expired_removed=parsed.expired + expired_clean,
        malformed_removed=parsed.malformed,
        duplicates_removed=dupes,
        total=len(kept),
        domains=tuple(sorted({r.domain.lstrip(".") for r in kept})),
    )


def cookies_status(path: str, now: float | None = None) -> CookieStatus:
    if not path or not os.path.isfile(path):
        return CookieStatus(exists=False)
    with open(path, encoding="utf-8", errors="replace") as f:
        parsed = inspect_cookies_text(f.read(), now)
    kept, _, _ = clean_cookie_records(parsed.records, now)
    return CookieStatus(
        exists=True,
        total=len(kept),
        expired=parsed.expired,
        malformed=parsed.malformed,
        domains=tuple(sorted({r.domain.lstrip(".") for r in kept})),
    )


def parse_cookie_header(header: str, domain: str) -> tuple[CookieRecord, ...]:
    """Convert a pasted Cookie header + domain into records."""
    host = (domain or "").strip().lower()
    host = host.removeprefix("https://").removeprefix("http://").split("/")[0].split(":")[0]
    if not host or "." not in host:
        return ()
    records: list[CookieRecord] = []
    for part in header.strip().removeprefix("Cookie:").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name:
            records.append(CookieRecord(
                domain="." + host.lstrip("."),
                include_subdomains=True,
                path="/",
                secure=True,
                expiry=0,
                name=name,
                value=value,
            ))
    return tuple(records)
