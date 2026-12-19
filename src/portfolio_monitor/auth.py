from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
from collections import deque

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 5
FAILURE_WINDOW = 900
GLOBAL_FAILURES = 30
COOKIE_NAME = "pem_session"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=64 * 1024 * 1024, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


class Sessions:
    def __init__(self, key: str, clock=time.time):
        if len(key) < 32:
            raise ValueError("session key must be at least 32 characters")
        self._key = key.encode()
        self.clock = clock

    def issue(self) -> str:
        payload = _b64(json.dumps({"exp": int(self.clock()) + SESSION_SECONDS, "n": secrets.token_hex(8)}).encode())
        return f"{payload}.{_b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())}"

    def valid(self, token: str | None) -> bool:
        if not token or token.count(".") != 1:
            return False
        payload, signature = token.split(".")
        try:
            expected = _b64(hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(signature.encode("ascii"), expected.encode("ascii")):
                return False
        except UnicodeEncodeError:
            return False
        try:
            data = json.loads(_unb64(payload))
        except ValueError:
            return False
        return isinstance(data, dict) and isinstance(data.get("exp"), int) and data["exp"] > self.clock()


class LoginLimiter:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._attempts: dict[str, deque] = {}
        self._global: deque = deque()
        self._lock = threading.Lock()

    def _prune(self, q: deque) -> deque:
        while q and self.clock() - q[0][0] > FAILURE_WINDOW:
            q.popleft()
        return q

    def reserve(self, client: str) -> object | None:
        with self._lock:
            mine = self._prune(self._attempts.setdefault(client, deque()))
            if len(mine) >= MAX_FAILURES or len(self._prune(self._global)) >= GLOBAL_FAILURES:
                return None
            ticket = (self.clock(), object())
            mine.append(ticket)
            self._global.append(ticket)
            return ticket

    def succeeded(self, client: str, ticket: object) -> None:
        with self._lock:
            for q in (self._attempts.get(client, deque()), self._global):
                if ticket in q:
                    q.remove(ticket)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-passwd", description="Print a password hash for secrets [app].")
    parser.parse_args(argv)
    password = getpass.getpass("New password: ")
    if len(password) < 12 or password != getpass.getpass("Repeat: "):
        print("passwords differ or are shorter than 12 characters", file=sys.stderr)
        return 2
    print(f'password_hash = "{hash_password(password)}"')
    print(f'session_key = "{secrets.token_urlsafe(48)}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
