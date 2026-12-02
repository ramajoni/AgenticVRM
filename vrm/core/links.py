"""Signed case links: how a customer binds a CRM-created case to their chat.

A Telegram bot cannot message anyone first, so the case starts unbound and the customer opens
https://t.me/<bot>?start=<token>. The token carries the URID, an expiry and an HMAC; the URID alone
is only a correlation id and opens nothing. Telegram allows 64 characters of [A-Za-z0-9_-] here.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time

TOKEN_RE = re.compile(r"^(VRM\d{6}-[A-Z0-9]{6})_([0-9a-z]{1,8})_([0-9a-f]{16})$")


def _sig(secret: str, urid: str, expires: int) -> str:
    return hmac.new(secret.encode(), f"bind|{urid}|{expires}".encode(), hashlib.sha256).hexdigest()[:16]


def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out or "0"


def make_bind_token(secret: str, urid: str, ttl_seconds: int = 14 * 86400, now: float | None = None) -> str:
    expires = int((now or time.time()) + ttl_seconds)
    return f"{urid}_{_b36(expires)}_{_sig(secret, urid, expires)}"


def read_bind_token(secret: str, token: str, now: float | None = None) -> str | None:
    """The URID, or None if the token is malformed, forged or expired."""
    m = TOKEN_RE.match(token or "")
    if not m:
        return None
    urid, exp36, sig = m.groups()
    expires = int(exp36, 36)
    if not hmac.compare_digest(sig, _sig(secret, urid, expires)) or expires < (now or time.time()):
        return None
    return urid


def case_token(secret: str, case, ttl_days: int = 30) -> str:
    """The case's link token, the same every time it is sent: its expiry counts from the case's creation."""
    return make_bind_token(secret, case.urid, ttl_days * 86400, now=case.created_at.timestamp())


def primary(link: dict) -> str:
    """The link to give the customer: the one the configuration prefers, else Telegram, else web."""
    return link.get("primary") or link.get("telegram") or link.get("web") or ""


EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[A-Za-z]{2,}$")


def normalize_email(raw) -> str | None:
    email = str(raw or "").strip().lower()
    return email if EMAIL_RE.match(email) else None


def telegram_link(bot_username: str, token: str) -> str:
    return f"https://t.me/{bot_username.lstrip('@')}?start={token}"
