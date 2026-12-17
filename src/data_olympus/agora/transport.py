"""HTTP boundary shared by native MCP, REST and the web interface."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.requests import Request


def local_request(request: Request) -> bool:
    headers = request.headers
    return (request.client is not None and request.client.host in {"127.0.0.1", "::1"}
            and len(headers.getlist("host")) == 1
            and request.url.hostname in {"localhost", "127.0.0.1", "::1"}
            and not any(h == "forwarded" or h.startswith("x-forwarded-") for h in headers)
            and headers.get("sec-fetch-site", "same-origin") in {"same-origin", "none"}
            and all(value == f"{request.url.scheme}://{request.url.netloc}"
                    for value in headers.getlist("origin")))


def trusted_mcp() -> bool:
    from fastmcp.server.dependencies import get_http_request

    try:
        request = get_http_request()
    except RuntimeError:
        # In-process and stdio clients have no HTTP request.
        return True
    return local_request(request)
