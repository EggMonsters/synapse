"""Direct, proxy-free, no-redirect JSON HTTP transport for model providers."""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class DirectOnly(HTTPRedirectHandler):
    """Block HTTP redirects to prevent credential leakage or SSRF hops."""

    def redirect_request(self, *args: Any) -> None:
        return None


def request_json(
    url: str,
    body: dict[str, Any] | None = None,
    timeout: float = 5,
    key: str = "",
) -> Any:
    """Send a direct JSON GET/POST request bypassing system proxies and redirects."""
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = Request(url, data=data, headers={"Content-Type": "application/json"})
    if key:
        req.add_header("Authorization", "Bearer " + key)
    try:
        with build_opener(ProxyHandler({}), DirectOnly()).open(req, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} · {exc.reason}") from exc
