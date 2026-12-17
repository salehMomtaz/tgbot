"""Single source of truth for reading Netscape-format cookie lines.

Netscape/Chrome cookie exports prefix HttpOnly cookies with ``#HttpOnly_``
(e.g. ``#HttpOnly_.instagram.com`` for ``sessionid``).  The prefix is not a
comment marker — the line is a real cookie.  Every reader must strip it BEFORE
deciding the line is a comment.  Several hand-rolled readers got this wrong
(which broke sessionid detection and the IG session-dead latch for browser
exports), so all of them route through :func:`parse_cookie_line` now.
"""
from __future__ import annotations

HTTPONLY_PREFIX = "#HttpOnly_"


def parse_cookie_line(raw: str) -> list[str] | None:
    """Return the 7+ Netscape fields of *raw*, or None for comments/invalid lines.

    The input line is not mutated.  The returned domain field has the
    ``#HttpOnly_`` prefix removed; callers that round-trip the original line
    should keep using the original raw string.
    """
    line = raw.rstrip("\r\n")
    if line.startswith(HTTPONLY_PREFIX):
        line = line[len(HTTPONLY_PREFIX):]
    elif not line or line.startswith("#"):
        return None
    parts = line.split("\t")
    if len(parts) < 7:
        return None
    return parts
