"""Passwords, signed session cookies and login throttling."""

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, URLSafeTimedSerializer

SESSION_COOKIE = "cw_session"
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD_LENGTH = 12

_hasher = PasswordHasher()
# Checked when the address is unknown, so that both cases take the same time.
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def password_tag(password_hash: str) -> str:
    """Ties a session to the password: changing the password ends old sessions."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Session:
    csrf: str
    user_id: int | None = None
    tenant_id: int | None = None
    tag: str = ""


class SessionSigner:
    """Sessions live in a signed cookie. The user is still loaded from the database on every
    request, so a deactivated account loses access at once."""

    def __init__(self, secret: str) -> None:
        self._serializer = URLSafeTimedSerializer(secret, salt="cellwatch-session")

    def dump(self, session: Session) -> str:
        return self._serializer.dumps(
            [session.csrf, session.user_id, session.tenant_id, session.tag]
        )

    def load(self, cookie: str | None) -> Session | None:
        if not cookie:
            return None
        try:
            return Session(*self._serializer.loads(cookie, max_age=SESSION_SECONDS))
        except (BadSignature, TypeError):
            return None


def new_csrf() -> str:
    return secrets.token_urlsafe(24)


def csrf_matches(session: Session, token: str | None) -> bool:
    return token is not None and hmac.compare_digest(session.csrf.encode(), token.encode())


class LoginThrottle:
    """At most ``limit`` failures per key and window. In memory: the API runs as one process."""

    def __init__(self, limit: int = 8, window_s: float = 300) -> None:
        self._limit = limit
        self._window_s = window_s
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._failures.get(key, []) if now - t < self._window_s]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)
            return len(recent) >= self._limit

    def failed(self, key: str) -> None:
        with self._lock:
            if len(self._failures) > 10_000:
                self._failures.clear()
            self._failures.setdefault(key, []).append(time.monotonic())

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
