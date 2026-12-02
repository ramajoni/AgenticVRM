"""Console accounts: each RM, approver and admin signs in with a username and password.

- Passwords are stored as scrypt hashes with a per-user salt, never in clear.
- A session is an HttpOnly, SameSite=Strict cookie holding the username, an expiry and an HMAC. Every API call that
  uses it must also send `X-Console: 1`, so another site cannot call the API on a signed-in user's behalf.
- Five wrong passwords lock a username for ten minutes.
- The console key (CONSOLE_KEY) still works in the X-Console-Key header for scripts, and it is what creates the first
  admin account. After that, admins add the other users in the console (Configuration > Users).
- Approvals (maker-checker) use the signed-in username, so the approver really is someone else.

  GET  /api/session                     who is signed in, and whether the first admin still has to be set up
  POST /api/session/setup               first admin (console key + username + name + password); only while no user exists
  POST /api/session/login               username + password -> session cookie
  POST /api/session/logout
  POST /api/session/password            change your own password (current + new)
  GET  /api/users                       admin: the accounts
  POST /api/users                       admin: add an account
  POST /api/users/{username}/enable|disable|password   admin: manage an account
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field

COOKIE = "vrm_console"
SESSION_SECONDS = 12 * 3600
LOCK_AFTER, LOCK_SECONDS = 5, 600
MIN_PASSWORD = 10
USERNAME_RE = re.compile(r"[a-z][a-z0-9._-]{2,31}")
_DUMMY_HASH = None  # computed lazily: unknown usernames take as long as known ones


@dataclass
class User:
    username: str
    name: str
    role: str  # admin | rm

    @property
    def is_person(self) -> bool:
        return self.username != "console-key"


KEY_USER = User("console-key", "Console key", "admin")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def check_password_rules(password: str, username: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(422, f"Use at least {MIN_PASSWORD} characters for the password.")
    if username.lower() in password.lower():
        raise HTTPException(422, "The password must not contain the username.")


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=200)


class SetupIn(BaseModel):
    console_key: str = Field(max_length=200)
    username: str = Field(max_length=64)
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(max_length=200)


class NewUserIn(BaseModel):
    username: str = Field(max_length=64)
    name: str = Field(min_length=1, max_length=80)
    role: Literal["admin", "rm"] = "rm"
    password: str = Field(max_length=200)


class PasswordIn(BaseModel):
    password: str = Field(max_length=200)
    current: str | None = Field(default=None, max_length=200)


class Accounts:
    def __init__(self, store, secret: str, console_key: str, *, secure_cookie: bool = False, clock=time.time):
        if not secret:
            raise ValueError("console sessions need a secret")
        self.store, self.console_key, self.secure_cookie, self.clock = store, console_key, secure_cookie, clock
        self.key = hashlib.sha256(f"console-session|{secret}".encode()).digest()
        self.failures: dict[str, list[float]] = {}
        self.router = self._router()

    # ---------------------------------------------------------------- sessions
    def _sign(self, username: str, expires: int) -> str:
        mac = hmac.new(self.key, f"{username}|{expires}".encode(), hashlib.sha256).hexdigest()[:32]
        return f"{username}.{expires}.{mac}"

    def _read(self, cookie: str | None) -> str | None:
        try:
            username, expires, mac = (cookie or "").rsplit(".", 2)
            ok = hmac.compare_digest(self._sign(username, int(expires)), cookie) and int(expires) > self.clock()
            return username if ok else None
        except ValueError:
            return None

    def _start(self, response: Response, username: str) -> None:
        response.set_cookie(COOKIE, self._sign(username, int(self.clock()) + SESSION_SECONDS), max_age=SESSION_SECONDS,
                            httponly=True, samesite="strict", secure=self.secure_cookie, path="/api")

    def _user(self, username: str | None) -> User | None:
        row = self.store.get_user(username) if username else None
        return User(row["username"], row["name"], row["role"]) if row and not row["disabled"] else None

    def require(self, x_console_key: str = Header(default=""), x_console: str = Header(default=""),
                vrm_console: str | None = Cookie(default=None)) -> User:
        """The signed-in user (or the console key, for scripts). FastAPI dependency for every console route."""
        if x_console_key:
            if self.console_key and hmac.compare_digest(x_console_key, self.console_key):
                return KEY_USER
            raise HTTPException(401, "invalid console key")
        user = self._user(self._read(vrm_console)) if x_console == "1" else None
        if not user:
            raise HTTPException(401, "sign in required")
        return user

    def require_admin(self, user: User) -> User:
        if user.role != "admin":
            raise HTTPException(403, "Only an admin can do that.")
        return user

    # ---------------------------------------------------------------- sign-in protection
    def _locked(self, username: str) -> bool:
        now = self.clock()
        recent = [t for t in self.failures.get(username, []) if now - t < LOCK_SECONDS]
        self.failures[username] = recent
        return len(recent) >= LOCK_AFTER

    def _check(self, username: str, password: str) -> dict | None:
        global _DUMMY_HASH
        row = self.store.get_user(username)
        if row is None:
            _DUMMY_HASH = _DUMMY_HASH or hash_password(secrets.token_hex(8))
            verify_password(password, _DUMMY_HASH)  # same work either way: no hint which usernames exist
            return None
        return row if verify_password(password, row["password_hash"]) and not row["disabled"] else None

    # ---------------------------------------------------------------- routes
    def _router(self) -> APIRouter:
        r = APIRouter()
        store, now_iso = self.store, lambda: datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()

        def guard(x_console: str = Header(default="")) -> None:  # sign-in forms are not callable from other sites
            if x_console != "1":
                raise HTTPException(400, "missing X-Console header")

        def public(row) -> dict:
            return {"username": row["username"], "name": row["name"], "role": row["role"],
                    "disabled": bool(row["disabled"]), "created_at": row["created_at"]}

        @r.get("/api/session")
        def session(vrm_console: str | None = Cookie(default=None)) -> dict:
            user = self._user(self._read(vrm_console))
            return {"user": user.__dict__ if user else None, "setup_needed": store.user_count() == 0}

        @r.post("/api/session/setup", dependencies=[Depends(guard)])
        def setup(body: SetupIn, response: Response) -> dict:
            if store.user_count():
                raise HTTPException(409, "The first admin already exists. Sign in instead.")
            if not self.console_key or not hmac.compare_digest(body.console_key, self.console_key):
                raise HTTPException(401, "That console key is not right.")
            username = body.username.strip().lower()
            if not USERNAME_RE.fullmatch(username):
                raise HTTPException(422, "Username: 3-32 lower-case letters, digits, '.', '_' or '-', starting with a letter.")
            check_password_rules(body.password, username)
            store.add_user(username, body.name.strip(), "admin", hash_password(body.password), now_iso())
            self._start(response, username)
            return {"user": self._user(username).__dict__}

        @r.post("/api/session/login", dependencies=[Depends(guard)])
        def login(body: LoginIn, response: Response) -> dict:
            username = body.username.strip().lower()
            if self._locked(username):
                raise HTTPException(429, "Too many wrong passwords. Try again in 10 minutes.")
            row = self._check(username, body.password)
            if not row:
                self.failures.setdefault(username, []).append(self.clock())
                raise HTTPException(401, "Wrong username or password.")
            self.failures.pop(username, None)
            self._start(response, username)
            return {"user": self._user(username).__dict__}

        @r.post("/api/session/logout", dependencies=[Depends(guard)])
        def logout(response: Response) -> dict:
            response.delete_cookie(COOKIE, path="/api")
            return {"ok": True}

        @r.post("/api/session/password")
        def change_own(body: PasswordIn, user: User = Depends(self.require)) -> dict:
            if not user.is_person:
                raise HTTPException(400, "Sign in as a person to change a password.")
            if not body.current or not self._check(user.username, body.current):
                raise HTTPException(401, "Your current password is not right.")
            check_password_rules(body.password, user.username)
            store.update_user(user.username, password_hash=hash_password(body.password), password_changed_at=now_iso())
            return {"ok": True}

        @r.get("/api/users")
        def users(user: User = Depends(self.require)) -> list[dict]:
            self.require_admin(user)
            return [public(u) for u in store.users()]

        @r.post("/api/users", status_code=201)
        def add(body: NewUserIn, user: User = Depends(self.require)) -> dict:
            self.require_admin(user)
            username = body.username.strip().lower()
            if not USERNAME_RE.fullmatch(username):
                raise HTTPException(422, "Username: 3-32 lower-case letters, digits, '.', '_' or '-', starting with a letter.")
            if store.get_user(username):
                raise HTTPException(409, "That username is taken.")
            check_password_rules(body.password, username)
            store.add_user(username, body.name.strip(), body.role, hash_password(body.password), now_iso())
            return public(store.get_user(username))

        def target(username: str, user: User) -> dict:
            self.require_admin(user)
            row = store.get_user(username)
            if not row:
                raise HTTPException(404, "no such user")
            return row

        @r.post("/api/users/{username}/disable")
        def disable(username: str, user: User = Depends(self.require)) -> dict:
            row = target(username, user)
            if row["username"] == user.username:
                raise HTTPException(409, "You cannot disable your own account.")
            if row["role"] == "admin" and sum(1 for u in store.users() if u["role"] == "admin" and not u["disabled"]) <= 1:
                raise HTTPException(409, "Keep at least one admin.")
            store.update_user(username, disabled=1)
            return public(store.get_user(username))

        @r.post("/api/users/{username}/enable")
        def enable(username: str, user: User = Depends(self.require)) -> dict:
            target(username, user)
            store.update_user(username, disabled=0)
            return public(store.get_user(username))

        @r.post("/api/users/{username}/password")
        def reset(username: str, body: PasswordIn, user: User = Depends(self.require)) -> dict:
            target(username, user)
            check_password_rules(body.password, username)
            store.update_user(username, password_hash=hash_password(body.password), password_changed_at=now_iso())
            return {"ok": True}

        return r
