"""What every request to another system shares: a time limit, and knowing
an expired CSRF token when SAP says so.

Python waits for an answer for ever unless told otherwise, so a system that
took the connection and said nothing stopped the program for good (#81).
Every request here passes `timeout=net.TIMEOUT`; one that runs out raises an
`OSError` (a `TimeoutError`, or a `URLError` if it ran out connecting), which
`bank_messages.call` reports as `NO_ANSWER` and the rest raise.
"""
from __future__ import annotations

import urllib.error

# Seconds to wait to connect, and then for each read. Read at each request,
# so a test or a caller can change it.
TIMEOUT = 60.0


def token_expired(error: urllib.error.HTTPError) -> bool:
    """Whether SAP refused a write for its CSRF token alone: 403 with
    `x-csrf-token: Required`. The answer is a new token and the same request
    again, once (#80); any other 403 is a refusal."""
    return (error.code == 403
            and (error.headers.get("x-csrf-token") or "").strip().lower() == "required")
