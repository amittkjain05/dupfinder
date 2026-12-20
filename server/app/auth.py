# SPDX-License-Identifier: Apache-2.0
"""Authentication.

* Web UI: one admin password (PBKDF2 hash in .env). A successful login sets a signed,
  HttpOnly cookie that's valid for 30 days.
* Agents: send `X-Agent-Token`. Valid tokens are the server PC's AGENT_TOKEN from .env and the
  per-PC tokens handed out when another PC joins with a pairing code. Those can be revoked.
* Pairing codes: 6 characters, single use, valid for 10 minutes.

Failed logins and pairing attempts are rate-limited per client address.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import AgentKey, PairingCode, utcnow

COOKIE = "dupfinder_session"
SESSION_DAYS = 30
PAIRING_MINUTES = 10
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L


# ------------------------------------------------------------------ password
def hash_password(password: str, iterations: int = 600_000) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256:{iterations}:{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, expected = stored.split(":")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


def login_required() -> bool:
    s = get_settings()
    # Open to the network but no password set yet: lock the UI rather than leave it open.
    return bool(s.ui_password_hash or s.lan_url)


# ------------------------------------------------------------------ session cookie
def _secret() -> bytes:
    s = get_settings()
    # Changing the password (or the token) logs everyone out.
    base = s.session_secret or s.agent_token
    return hashlib.sha256(f"{base}|{s.ui_password_hash}".encode()).digest()


def make_session() -> str:
    expires = int(time.time()) + SESSION_DAYS * 86400
    sig = hmac.new(_secret(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def valid_session(value: str | None) -> bool:
    if not value or "." not in value:
        return False
    expires, sig = value.split(".", 1)
    good = hmac.new(_secret(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and expires.isdigit() and int(expires) > time.time()


def is_logged_in(request: Request) -> bool:
    return not login_required() or valid_session(request.cookies.get(COOKIE))


# ------------------------------------------------------------------ agent tokens
def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_agent_token(session: Session, token: str | None) -> str | None:
    """Returns the PC name for a valid token ("this PC" for the .env token), else None."""
    if not token:
        return None
    master = get_settings().agent_token
    if master and hmac.compare_digest(token, master):
        return "this PC"
    key = session.scalar(
        select(AgentKey).where(AgentKey.token_hash == token_hash(token), AgentKey.revoked_at.is_(None))
    )
    if key is None:
        return None
    now = utcnow()
    last = key.last_used_at
    if last is None or (now - (last if last.tzinfo else last.replace(tzinfo=now.tzinfo))) > timedelta(
        minutes=1
    ):
        key.last_used_at = now
        session.commit()
    return key.name


# ------------------------------------------------------------------ pairing
def new_pairing_code(session: Session) -> PairingCode:
    now = utcnow()
    for old in session.scalars(select(PairingCode).where(PairingCode.expires_at < now)):
        session.delete(old)
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
    pc = PairingCode(code=code, expires_at=now + timedelta(minutes=PAIRING_MINUTES))
    session.add(pc)
    session.commit()
    return pc


def redeem_pairing_code(session: Session, code: str, pc_name: str) -> str | None:
    """Returns a new agent token, or None if the code is wrong, used or expired."""
    code = (code or "").strip().upper().replace("-", "").replace(" ", "")
    pc = session.get(PairingCode, code)
    now = utcnow()
    if pc is None or pc.used_at is not None:
        return None
    expires = pc.expires_at if pc.expires_at.tzinfo else pc.expires_at.replace(tzinfo=now.tzinfo)
    if expires < now:
        return None
    token = secrets.token_urlsafe(32)
    pc.used_at, pc.used_by = now, pc_name[:200]
    session.add(AgentKey(name=pc_name[:200] or "PC", token_hash=token_hash(token)))
    session.commit()
    return token


# ------------------------------------------------------------------ rate limiting
class RateLimiter:
    """At most `limit` failures per `window` seconds per client address."""

    def __init__(self, limit: int = 10, window: int = 300):
        self.limit, self.window = limit, window
        self.failures: dict[str, deque[float]] = defaultdict(deque)

    def _recent(self, key: str) -> deque[float]:
        q = self.failures[key]
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        return len(self._recent(key)) >= self.limit

    def fail(self, key: str) -> None:
        self._recent(key).append(time.monotonic())

    def reset(self, key: str) -> None:
        self.failures.pop(key, None)


login_limiter = RateLimiter(limit=10, window=300)
pairing_limiter = RateLimiter(limit=10, window=300)


def client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"
