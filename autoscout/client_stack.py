"""The HTTP client's TLS stack, named in every refusal and checked at Stage 0 (#1247).

An edge that refuses a client by its TLS fingerprint answers the first request
with the same 401/403/429 a volume limit gives. Verso's Shopify edge refused
the server's Python, linked to OpenSSL 3.0.13, with HTTP 429 on the first
request of every night, while the same user agent from the same IP got 200
with OpenSSL 3.5. A refusal therefore records the client's Python and OpenSSL
versions and whether any request to the source had succeeded before it, so
the two causes read differently in the diagnostics.
"""

from __future__ import annotations

import platform
import ssl
from collections.abc import Mapping
from typing import Any

# The HTTP statuses a site refuses the collector with.
REFUSAL_HTTP_STATUSES = frozenset({401, 403, 429})

CLIENT_TLS_FIELD = "client_tls"
FIRST_REQUEST_FIELD = "refused_on_first_request"
# Whether any request to the source got through before a tracked fetch failed.
SOURCE_REACHED_FIELD = "source_reached"

FIRST_REQUEST_REFUSAL_HINT = (
    "refused on the first request: this points at the client's TLS fingerprint, not at request volume"
)


def client_tls() -> dict[str, str]:
    """The Python version and the OpenSSL it is linked to, as this process runs."""
    return {"python": platform.python_version(), "openssl": ssl.OPENSSL_VERSION}


def refusal_debug(*, first_request: bool | None = None) -> dict[str, Any]:
    """The diagnostics a refused live request carries: the client stack, and the first-request marker when known."""
    debug: dict[str, Any] = {CLIENT_TLS_FIELD: client_tls()}
    if first_request is not None:
        debug[FIRST_REQUEST_FIELD] = first_request
    return debug


def refusal_note(debug: Mapping[str, Any]) -> str:
    """One developer-facing line part naming the client stack of a refusal; ``""`` when *debug* names none."""
    stack = debug.get(CLIENT_TLS_FIELD)
    if not isinstance(stack, Mapping):
        return ""
    note = f"client python {stack.get('python', '?')}, {stack.get('openssl', '?')}"
    if debug.get(FIRST_REQUEST_FIELD) is True:
        note += f"; {FIRST_REQUEST_REFUSAL_HINT}"
    return note
