"""Browser sessions for the HTTPS Dashboard. No session state in the trading ledger."""

from collections import deque
from dataclasses import dataclass, field
from ipaddress import ip_address
import re
import secrets
from threading import BoundedSemaphore, Lock
from time import monotonic

NAME = "__Host-hyperfly"
LIFETIME = 12 * 3600
REMEMBER = 7 * 86400
_COOKIE_FLAGS = "; Path=/; Secure; HttpOnly; SameSite=Strict"
_CREDENTIAL = re.compile(
    r"HyperFly ([a-zA-Z0-9_][a-zA-Z0-9._-]{0,63}):(\$2[aby]\$\d\d\$[./a-zA-Z0-9]{53})"
)


@dataclass(frozen=True)
class Site:
    origin: str
    user: str
    password_hash: bytes = field(repr=False)


def proxy(headers):
    """Only Caddy supplies these fixed headers. Never use browser-forwarded IPs."""
    auth = headers.get_all("Authorization", [])
    clients = headers.get_all("X-HyperFly-Client", [])
    origins = headers.get_all("X-HyperFly-Origin", [])
    if not clients and not auth:
        # Direct loopback (including SSH tunnels) or an old Caddy that has
        # already authenticated the user and removed Authorization itself.
        return None, None
    if len(auth) != 1 or len(clients) != 1 or len(origins) != 1:
        raise ValueError
    match = _CREDENTIAL.fullmatch(auth[0])
    if not match:
        raise ValueError
    return Site(origins[0], match[1], match[2].encode("ascii")), str(ip_address(clients[0]))


def cookie_token(headers):
    values = []
    for line in headers.get_all("Cookie", []):
        for pair in line.split(";"):
            name, _, value = pair.strip().partition("=")
            if name == NAME:
                values.append(value)
    if len(values) == 1 and re.fullmatch("[A-Za-z0-9_-]{43}", values[0]):
        return values[0]
    return None


def cookie(token, remember=False):
    lifetime = "; Max-Age=0" if not token else f"; Max-Age={REMEMBER}" if remember else ""
    return f"{NAME}={token}{_COOKIE_FLAGS}{lifetime}"


class Sessions:
    """One short-lived, bounded store per Dashboard process, shared by its HTTP threads."""

    def __init__(self):
        self._lock = Lock()
        self._checks = BoundedSemaphore(2)
        self._attempts = deque()
        self._active = {}

    def valid(self, site, token):
        with self._lock:
            entry = self._active.get(token)
            if not entry:
                return False
            if entry[1] <= monotonic():
                del self._active[token]
                return False
            return entry[0] == site

    def revoke(self, token):
        with self._lock:
            self._active.pop(token, None)

    def _reserve(self, client):
        now = monotonic()
        with self._lock:
            while self._attempts and self._attempts[0][0] <= now - 60:
                self._attempts.popleft()
            if len(self._attempts) >= 60 or sum(ip == client for _, ip in self._attempts) >= 5:
                return False
            self._attempts.append((now, client))
        return True

    def login(self, site, client, previous, data):
        import bcrypt

        if not isinstance(data, dict) or set(data) != {"username", "password", "remember"}:
            raise ValueError
        user, password, remember = data["username"], data["password"], data["remember"]
        if not isinstance(user, str) or not isinstance(password, str) or type(remember) is not bool:
            raise ValueError
        raw = password.encode()
        if not raw or len(raw) > 72 or not user or len(user) > 64:
            raise ValueError
        if not self._reserve(client) or not self._checks.acquire(blocking=False):
            return 429, None
        try:
            # Do the same password work for an unknown username.
            if not bcrypt.checkpw(raw, site.password_hash) or user != site.user:
                return 401, None
        finally:
            self._checks.release()
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = monotonic()
            self._attempts = deque(item for item in self._attempts if item[1] != client)
            self._active = {key: entry for key, entry in self._active.items()
                            if key != previous and entry[1] > now}
            if len(self._active) >= 64:
                del self._active[next(iter(self._active))]
            self._active[token] = (site, now + (REMEMBER if remember else LIFETIME))
        return 200, cookie(token, remember)
