"""Light SSRF guard: keep the program from opening private/internal addresses.

Internal addresses are blocked (192.168.x.x, 10.x.x.x,
172.16-31.x.x, localhost, loopback, link-local, ::1, ...) when they show up
in grabbed, playlist-derived, or sniffed links, while public IP links and
normal hostnames keep working.

Deliberate limitation: no DNS resolution is performed. A public hostname
that resolves to a private address (DNS rebinding) is NOT caught; checking
DNS would slow every lookup and can break CDN setups. Only literal IP
hosts, localhost, and *.local names are judged.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse


def blocked_url_reason(url: str) -> str | None:
    """Return an Indonesian reason if url must not be opened, else None.

    Only http/https URLs with a public host pass. Literal private,
    loopback, link-local, reserved, multicast, and unspecified IPs are
    blocked, as are localhost and *.local hostnames. Public IPs
    (e.g. 8.8.8.8, 172.32.0.1) and normal hostnames are allowed.
    """
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return "URL tidak valid"
    if parsed.scheme.lower() not in ("http", "https"):
        return f"Skema URL tidak didukung: {parsed.scheme or '(kosong)'} (hanya http/https)"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "URL tidak memiliki host"
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return f"Alamat internal diblokir: {host} (jaringan lokal/rumah/kantor)"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None  # Normal hostname; no DNS check by design (see module doc).
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return f"Alamat internal diblokir: {host} (jaringan lokal/rumah/kantor)"
    return None


def is_private_url(url: str) -> bool:
    """Return True if the guard blocks this URL (see blocked_url_reason)."""
    return blocked_url_reason(url) is not None
