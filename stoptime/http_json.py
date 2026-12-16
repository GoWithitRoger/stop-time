"""Small standard-library JSON-over-HTTPS helper (no redirects, bounded size).

Used for the optional Google Routes request. An adapter may use it too.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from stoptime.errors import DataSourceError

MAX_RESPONSE_BYTES = 10 * 1024 * 1024


class HttpJsonError(DataSourceError):
    def __init__(self, status: Optional[int], url: str, payload: Any, message: str):
        super().__init__(message, status)
        self.url = url
        self.payload = payload


class _NoRedirectHandler(HTTPRedirectHandler):
    """Keep credentials on the exact requested origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _parse_json_bytes(data: bytes) -> Any:
    text = data.decode("utf-8", "replace")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text[:4000]}


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    form: Optional[Dict[str, Any]] = None,
    body: Any = None,
    timeout: float = 30.0,
) -> Any:
    hdrs = {
        "Accept": "application/json",
        "User-Agent": "stop-time/0.1",
    }
    if headers:
        hdrs.update(headers)

    data: Optional[bytes] = None
    if form is not None:
        data = urlencode({k: "" if v is None else str(v) for k, v in form.items()}).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif body is not None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")

    req = Request(url, data=data, headers=hdrs, method=method)
    opener = build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            payload_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(payload_bytes) > MAX_RESPONSE_BYTES:
                raise HttpJsonError(None, url, None, "Response exceeded the 10 MiB safety limit")
            return _parse_json_bytes(payload_bytes)
    except HTTPError as e:
        with e:
            error_bytes = e.read(MAX_RESPONSE_BYTES + 1)
        if len(error_bytes) > MAX_RESPONSE_BYTES:
            raise HttpJsonError(e.code, url, None, f"HTTP {e.code}; response exceeded the 10 MiB safety limit") from None
        payload = _parse_json_bytes(error_bytes)
        msg: Optional[str] = None
        if isinstance(payload, dict):
            msg = (
                payload.get("error_description")
                or payload.get("message")
                or payload.get("error")
            )
        if not msg:
            msg = f"HTTP {e.code}"
        raise HttpJsonError(e.code, url, payload, str(msg)) from None
    except URLError as e:
        raise HttpJsonError(None, url, None, f"Network error: {e.reason}") from None
    except (TimeoutError, socket.timeout) as e:
        raise HttpJsonError(None, url, None, f"Network timeout: {e}") from None
