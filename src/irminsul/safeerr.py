"""Phase 5 — content-free errors (single sanitizing helper).

The CLI is an agent-facing tool: stdout/stderr are visible to the agent and
land in transcripts. An error like ``embed failed: "my password is hunter2"``
would leak KB content that should only ever surface through the search
contract. Every exception shown to the user passes through `safe_exc`, which
reduces it to metadata: exception type + (for HTTP failures) the status code
and a short method/url-of-record. Neither the request nor response body is
ever included — httpx's `HTTPStatusError.__str__` DOES include the response
body, so it must never be stringified raw.

Callers still get the debugging they need: which leg failed, which status
(429/500/...), which provider op. The *type* of failure, not the *payload*.
"""

from __future__ import annotations

import httpx

# Defense in depth: even authored messages (RuntimeError/ValueError with safe
# metadata like key names / paths) are capped so a pathological embedded value
# can't slip through a buggy f-string.
_MAX = 200


def safe_exc(exc: BaseException) -> str:
    """Exception -> metadata-only string. Never payload (bodies, text, keys)."""
    name = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        # status + request target only; NEVER response text (may echo content)
        target = exc.request.url.path or "/"
        return f"{name} status={exc.response.status_code} op={exc.request.method} {target}"
    if isinstance(exc, httpx.HTTPError):
        return name
    msg = str(exc).strip()
    if len(msg) > _MAX:
        msg = msg[:_MAX] + "..."
    return f"{name}: {msg}" if msg else name
