"""Network address validation helpers."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def is_loopback_url(url: str | None) -> bool:
    """Return True if ``url`` targets ``localhost`` or a loopback IP address."""
    host = (urlsplit(url or "").hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
