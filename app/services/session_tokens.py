"""NextAuth session-cookie formatting, including browser-style chunks."""
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie

_TOKEN = re.compile(r"[A-Za-z0-9._~%\-]{16,32768}\Z")
_NAME = "__Secure-next-auth.session-token"


def normalize_session_token(value):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError("Invalid session credential")
    return value


def session_cookie_header(value):
    value = normalize_session_token(value)
    if len(value) <= 3800:
        return _NAME + "=" + value
    return "; ".join(f"{_NAME}.{index}={value[offset:offset + 3800]}"
                     for index, offset in enumerate(range(0, len(value), 3800)))


def rotated_session_token(data, headers):
    """Only adopt a complete, unambiguous credential from this response."""
    values = {}
    headers = headers or {}
    header_values = headers.get_list("set-cookie") if hasattr(headers, "get_list") else [headers.get("set-cookie", "")]
    try:
        for raw in header_values:
            cookies = SimpleCookie()
            cookies.load(raw or "")
            for name, cookie in cookies.items():
                match = re.fullmatch(re.escape(_NAME) + r"(?:\.(0|[1-9]\d*))?", name)
                if not match or cookie["domain"].lower().lstrip(".") not in ("", "chatgpt.com") or cookie["path"] not in ("", "/"):
                    continue
                if cookie["max-age"] and int(cookie["max-age"]) <= 0:
                    continue
                if cookie["expires"]:
                    expiry = parsedate_to_datetime(cookie["expires"])
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    if expiry <= datetime.now(timezone.utc):
                        continue
                key = None if match[1] is None else int(match[1])
                if key is not None and key > 15 or key in values and values[key] != cookie.value:
                    return None
                values[key] = cookie.value
        if None in values:
            if len(values) != 1:
                return None
            candidate = values[None]
        elif values:
            if set(values) != set(range(len(values))):
                return None
            candidate = "".join(values[index] for index in range(len(values)))
        else:
            candidate = data.get("sessionToken") or data.get("session_token")
        return normalize_session_token(candidate) if candidate else None
    except (TypeError, ValueError, OverflowError):
        return None
