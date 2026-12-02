"""One HTTPS request. Kept apart so tests, and a front end with its own proxy, can replace it."""

from __future__ import annotations

import http.client
import logging
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import __version__
from .messages import UserError

log = logging.getLogger(__name__)

# Nothing fpv-flasher fetches is near this size; more means something is wrong.
MAX_BYTES = 64 * 1024 * 1024


def request(url: str, body: bytes | None = None, timeout: float = 30.0) -> tuple[int, bytes]:
    """GET `url`, or POST `body` as JSON. Returns (HTTP status, content).

    A status that is not a success is returned, not raised: the caller knows what it means.
    Not reaching the server at all raises E_NETWORK.
    """
    host = urlsplit(url).hostname or url
    if urlsplit(url).scheme != "https":
        raise UserError("E_NETWORK", host=host, detail="only https addresses are used")
    headers = {"User-Agent": f"fpv-flasher/{__version__}", "Accept": "*/*"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers),  # noqa: S310
                                    timeout=timeout) as response:
            data = response.read(MAX_BYTES + 1)
            status = response.status
    except urllib.error.HTTPError as exc:
        log.info("%s answered HTTP %s", url, exc.code)
        try:
            return exc.code, exc.read(MAX_BYTES)
        except (OSError, http.client.HTTPException):
            return exc.code, b""
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        log.info("could not reach %s: %r", url, exc)
        reason = getattr(exc, "reason", None) or exc
        raise UserError("E_NETWORK", host=host, detail=str(reason) or type(exc).__name__) from None
    if len(data) > MAX_BYTES:
        raise UserError("E_SERVICE", host=host, detail="it sent far more data than any firmware file holds")
    log.info("%s %s: HTTP %s, %d bytes", "POST" if body is not None else "GET", url, status, len(data))
    return status, data
