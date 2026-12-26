"""What every request to another system shares: a time limit, knowing an
expired CSRF token when SAP says so, and knowing a refusal of the document
from one that says nothing about it.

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


# Refusals that are about who asked, or when, and not about what was sent: a
# login that is wrong or not allowed, a request that took too long, too many.
NOT_ABOUT_THE_DOCUMENT = (401, 403, 408, 429)


def try_again(error: urllib.error.HTTPError) -> bool:
    """Whether the same request may be answered another way later (#110): the
    system said it could not (a 5xx), or refused for a reason that has nothing
    to do with the document. A document given up for a login that was refused
    is lost, though nothing is wrong with it. Any other 4xx is an answer."""
    return error.code >= 500 or error.code in NOT_ABOUT_THE_DOCUMENT


# Answered by a gateway between us and the system, not by the system: a bad
# answer from it (502), or none in time (504).
FROM_A_GATEWAY = (502, 504)


def may_be_done(error: urllib.error.HTTPError) -> bool:
    """Whether a write refused this way may have been done all the same
    (#98). A gateway that gave up waiting says nothing of what the system
    behind it did, which is the same as no answer at all: sent again, a write
    the system did is done twice."""
    return error.code in FROM_A_GATEWAY


def never_sent(error: OSError) -> bool:
    """Whether a request that failed without an HTTP answer never reached the
    system whole, so the system did nothing (#98). `urllib` wraps in a
    `URLError` what goes wrong connecting and sending: a connection refused,
    a name not found, a time limit run out before the request was sent. What
    goes wrong after, waiting for the answer, comes as it is: a `TimeoutError`
    or a connection reset, and the system may have done the write."""
    return (isinstance(error, urllib.error.URLError)
            and not isinstance(error, urllib.error.HTTPError))
