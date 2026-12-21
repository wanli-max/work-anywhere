"""Revocable browser sessions. Only token hashes are stored on disk."""

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

COOKIE_NAME = "__Host-workanywhere-session"
# A non-secret mode flag prevents a browser's old HTTP Basic cache from signing
# it back in after logout. This flag grants no access by itself.
BROWSER_COOKIE = "__Host-workanywhere-browser=1; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=31536000"
REMEMBER_SECONDS = 30 * 24 * 60 * 60
SESSION_SECONDS = 8 * 60 * 60
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")


def cookie_token(header):
    try:
        cookies = SimpleCookie()
        cookies.load(header or "")
        value = cookies[COOKIE_NAME].value if COOKIE_NAME in cookies else ""
        return value if TOKEN.fullmatch(value) else None
    except CookieError:
        return None


def session_cookie(token, remember=False):
    value = f"{COOKIE_NAME}={token}; Path=/; Secure; HttpOnly; SameSite=Lax"
    if not token:
        return value + "; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT"
    if remember:
        value += f"; Max-Age={REMEMBER_SECONDS}"
    return value


class SessionStore:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()
        self._initialized = False

    def connect(self):
        if not self._initialized or not self.path.exists():
            with self._lock:
                if not self._initialized or not self.path.exists():
                    self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
                    os.close(fd)
                    self.path.chmod(0o600)
                    init_db = sqlite3.connect(str(self.path), timeout=5)
                    try:
                        init_db.execute("PRAGMA journal_mode=WAL")
                        init_db.execute("CREATE TABLE IF NOT EXISTS sessions "
                                        "(token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, expires REAL NOT NULL)")
                        init_db.commit()
                    finally:
                        init_db.close()
                    self._initialized = True
        return sqlite3.connect(str(self.path), timeout=5)

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def create(self, username, remember):
        token = secrets.token_urlsafe(32)
        now = self.clock()
        db = self.connect()
        try:
            with db:
                db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
                db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                           (self.digest(token), username,
                            now + (REMEMBER_SECONDS if remember else SESSION_SECONDS)))
        finally:
            db.close()
        return token

    def user(self, token):
        if not token or not TOKEN.fullmatch(token) or not self.path.exists():
            return None
        db = self.connect()
        try:
            row = db.execute("SELECT username FROM sessions WHERE token_hash = ? AND expires > ?",
                             (self.digest(token), self.clock())).fetchone()
            return row[0] if row else None
        finally:
            db.close()

    def revoke(self, token):
        if not token or not TOKEN.fullmatch(token) or not self.path.exists():
            return
        db = self.connect()
        try:
            with db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (self.digest(token),))
        finally:
            db.close()
