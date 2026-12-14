"""Gmail → candidate items (read-only, scope gmail.readonly). Nothing is sent, deleted or modified.

Email content is untrusted data: only text is extracted, links are not opened, attachments are not run,
and instructions inside an email are never executed. Extraction produces *candidates* in the Sources inbox
that the user confirms; nothing goes to the calendar or task list automatically.
"""
import base64
import re
from typing import Any, Dict, List

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
MAX_BODY = 20_000


def _header(msg: Dict[str, Any], name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _text(part: Dict[str, Any]) -> str:
    if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
        raw = part["body"]["data"]
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
    for p in part.get("parts", []) or []:
        t = _text(p)
        if t:
            return t
    if part.get("mimeType") == "text/html" and part.get("body", {}).get("data"):
        raw = part["body"]["data"]
        html = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
        return re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", html))
    return ""


def message_text(msg: Dict[str, Any]) -> Dict[str, Any]:
    body = re.sub(r"[ \t]+", " ", _text(msg.get("payload", {})))[:MAX_BODY]
    parts = msg.get("payload", {}).get("parts", []) or []
    return {
        "external_id": "gmail:" + msg["id"], "subject": _header(msg, "Subject")[:300], "from": _header(msg, "From")[:300],
        "body": body, "is_invitation": any(p.get("mimeType") == "text/calendar" for p in parts)
        or bool(re.search(r"(?i)\binvitation\b|dəvət", _header(msg, "Subject"))),
    }
