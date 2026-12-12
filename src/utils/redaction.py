"""Helpers for keeping user input and signed URLs out of logs."""

import re
from urllib.parse import urlsplit, urlunsplit


_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.I)
_NETWORK_TEXT = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|//)\S+"
    r"|\[?(?:[0-9a-f]{0,4}:){2,}[0-9a-f:.]*(?:%[\w-]+)?\]?(?::\d+)?"
    r"|(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?"
    r"|(?:[\w-]+\.)+[a-z]{2,63}\b(?::\d+)?(?:[/?#]\S*)?"
    r"|\blocalhost\b(?::\d+)?"
)


def discord_text(value: object) -> str:
    """Keep network identifiers out of notification context and track names."""
    return _NETWORK_TEXT.sub("[…]", str(value))


def error_summary(error: BaseException) -> str:
    """Only controlled error categories and an optional HTTP code reach Discord."""
    status = re.search(r"\bHTTP(?: Error)?\s+([45]\d\d)\b", str(error), re.I)
    if status:
        return f"HTTP {status[1]}"
    if isinstance(error, TimeoutError):
        return "Timeout"
    if isinstance(error, OSError):
        return "I/O error"
    return "Request failed"


def redact_input(value: object, limit: int = 120) -> str:
    """Return a log-safe representation of a URL, query, or arbitrary value."""
    if value is None:
        return "None"

    text = str(value)
    def _redact_url(match: re.Match[str]) -> str:
        try:
            parts = urlsplit(match.group(0))
        except ValueError:
            return "[invalid URL]"
        return urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))

    text = _URL_PATTERN.sub(_redact_url, text)

    if len(text) > limit:
        return f"{text[:limit]}..."
    return text
