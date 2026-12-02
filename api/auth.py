"""Password login with a signed, http-only cookie. admin = DASHBOARD_PASSWORD, viewer = VIEWER_PASSWORD (optional)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from fastapi import Depends, HTTPException, Request, Response

from bot.config import env

COOKIE, TTL = "nexus_session", 12 * 3600
_KEY = secrets.token_bytes(32)          # new on every start: a restart logs everyone out
_fails: list = []
MAX_FAILS, WINDOW = 8, 300              # for the whole server (behind the proxy every client has the same address)


def _sign(body: bytes) -> str:
    return hmac.new(_KEY, body, hashlib.sha256).hexdigest()


def make_token(role: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"r": role, "e": int(time.time()) + TTL}).encode())
    return body.decode() + "." + _sign(body)


def read_token(tok: str):
    try:
        body, sig = tok.split(".")
        if not hmac.compare_digest(sig, _sign(body.encode())):
            return None
        d = json.loads(base64.urlsafe_b64decode(body))
        return d["r"] if d["e"] > time.time() else None
    except Exception:  # noqa
        return None


def _same(a: str, b: str) -> bool:
    return bool(b) and hmac.compare_digest(a.encode(), b.encode())


def login(password: str, request: Request, response: Response) -> str:
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < WINDOW]
    if len(_fails) >= MAX_FAILS:
        raise HTTPException(429, "Too many wrong passwords. Try again in a few minutes.")
    admin_pw, viewer_pw = env("DASHBOARD_PASSWORD"), env("VIEWER_PASSWORD")
    if not admin_pw:
        raise HTTPException(503, "DASHBOARD_PASSWORD is not set in .env")
    role = "admin" if _same(password, admin_pw) else "viewer" if _same(password, viewer_pw) else None
    if role is None:
        _fails.append(now)
        raise HTTPException(401, "Wrong password")
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, make_token(role), max_age=TTL, httponly=True, samesite="strict", secure=https, path="/")
    return role


def origins() -> list:
    """Frontend addresses allowed to call this API (CORS_ORIGINS in .env, comma separated)."""
    return [x.strip().rstrip("/") for x in env("CORS_ORIGINS").split(",") if x.strip() and x.strip() != "*"]


def user(request: Request) -> str:
    h = request.headers.get("authorization", "")
    role = read_token(h[7:] if h.startswith("Bearer ") else request.cookies.get(COOKIE, ""))
    if not role:
        raise HTTPException(401, "Please log in")
    return role


def control_on() -> bool:
    return env("API_ALLOW_CONTROL") == "1"


def broker_admin(request: Request, role: str = Depends(user)) -> str:
    """Broker login and API keys: admin only, from our own page. Works even when bot controls are off."""
    if role != "admin":
        raise HTTPException(403, "View-only login")
    if request.headers.get("x-requested-with") != "nexus":
        raise HTTPException(403, "Bad request origin")
    return role


def admin(request: Request, role: str = Depends(user)) -> str:
    """Every changing call: admin only, our own page only, and only where control is switched on (the server)."""
    if role != "admin":
        raise HTTPException(403, "View-only login")
    if request.headers.get("x-requested-with") != "nexus":
        raise HTTPException(403, "Bad request origin")
    if not control_on():
        raise HTTPException(403, "Controls are off on this computer (API_ALLOW_CONTROL is not 1)")
    return role
