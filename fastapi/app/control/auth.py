"""Đăng nhập portal bằng SSO Keycloak (OIDC Authorization Code + PKCE), phiên phía server, vai trò theo nhóm LDAP.

- Phiên nằm trong Redis (cookie chỉ chứa id ngẫu nhiên, HttpOnly, SameSite=Lax), hết hạn khi nhàn rỗi 30 phút
  hoặc sau 8 giờ.
- Mỗi 5 phút, phiên được kiểm lại với Keycloak bằng refresh token: user bị khóa, bị đăng xuất khỏi Keycloak hoặc
  bị rút khỏi nhóm LDAP thì mất quyền ở lần kiểm kế tiếp (không phải chờ token hết hạn 2 ngày như Fusio).
- Request ghi (POST/PUT/PATCH/DELETE) phải kèm header X-CSRF-Token khớp với phiên.
"""

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from app.guard import Deny, verify_jwt

from . import db
from . import settings as S
from .rt import http, jwks, redis

COOKIE = "dap_session"

PERMS: dict[str, set[str]] = {
    "api.read": {"admin", "engineer"},
    "api.edit": {"admin", "engineer"},
    "api.publish": {"admin"},       # rollback, ngừng hỗ trợ, gỡ (đăng bản mới chỉ cần api.edit)
    "system.read": {"admin", "engineer"},
    "system.manage": {"admin"},
    "usage.read": {"admin", "engineer"},
    "audit.read": {"admin"},
}


class User(BaseModel):
    sub: str
    username: str
    name: str = ""
    email: str = ""
    roles: list[str]
    csrf: str = ""

    def can(self, perm: str) -> bool:
        return bool(set(self.roles) & PERMS[perm])


def roles_from_groups(groups: list[str] | None) -> list[str]:
    groups = [g.lstrip("/") for g in (groups or [])]
    return sorted(r for r, g in S.ROLE_GROUPS.items() if g in groups)


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


async def login(request: Request, next: str = "/portal/") -> RedirectResponse:
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    if not next.startswith("/portal/"):
        next = "/portal/"
    await redis.set(f"dap:oidc:{state}", json.dumps({"v": verifier, "n": nonce, "next": next}), ex=600)
    params = {
        "client_id": S.PORTAL_CLIENT_ID, "response_type": "code", "scope": "openid profile email",
        "redirect_uri": f"{S.PORTAL_URL}/portal/auth/callback", "state": state, "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
    }
    return RedirectResponse(f"{S.OIDC_PUBLIC}/auth?{urllib.parse.urlencode(params)}", status_code=302)


def _page(title: str, message: str, status: int) -> HTMLResponse:
    html = (f"<!doctype html><meta charset=utf-8><title>{title}</title>"
            "<body style='font-family:system-ui;max-width:560px;margin:80px auto;color:#1f2937'>"
            f"<h2>{title}</h2><p>{message}</p><p><a href='/portal/auth/login'>Đăng nhập lại</a></p></body>")
    return HTMLResponse(html, status_code=status)


async def _verify_id_token(id_token: str, nonce: Optional[str]) -> dict:
    claims = await verify_jwt(jwks, id_token, S.PORTAL_CLIENT_ID, S.ISSUER, typ="ID")
    if nonce is not None and claims.get("nonce") != nonce:
        raise Deny(401, "INVALID_NONCE", "Sai nonce")
    return claims


async def callback(request: Request, code: str = "", state: str = "", error: str = "") -> HTMLResponse:
    from . import audit  # tránh import vòng

    if error:
        return _page("Không đăng nhập được", f"Keycloak trả lỗi: {error}", 401)
    raw = await redis.getdel(f"dap:oidc:{state}") if state else None
    if not raw:
        return _page("Phiên đăng nhập đã hết hạn", "Bắt đầu đăng nhập lại.", 400)
    pending = json.loads(raw)
    r = await http.post(f"{S.OIDC_INTERNAL}/token", auth=(S.PORTAL_CLIENT_ID, S.PORTAL_CLIENT_SECRET), data={
        "grant_type": "authorization_code", "code": code, "code_verifier": pending["v"],
        "redirect_uri": f"{S.PORTAL_URL}/portal/auth/callback"})
    if r.status_code != 200:
        return _page("Không đăng nhập được", f"Đổi code lấy token lỗi (HTTP {r.status_code}).", 401)
    tok = r.json()
    try:
        claims = await _verify_id_token(tok["id_token"], pending["n"])
    except Deny as d:
        return _page("Không đăng nhập được", d.message, 401)
    username = claims.get("preferred_username") or claims["sub"]
    roles = roles_from_groups(claims.get("groups"))
    if not roles:
        await audit.write(username, "auth.denied", "user", username,
                          {"groups": claims.get("groups", [])}, request)
        return _page("Không có quyền vào portal",
                     f"Tài khoản <b>{username}</b> không thuộc nhóm {' hoặc '.join(S.ROLE_GROUPS.values())}.", 403)
    await db.execute(
        "INSERT INTO app_user (sub, username, name, email, roles, last_login) VALUES (%s, %s, %s, %s, %s, now()) "
        "ON CONFLICT (sub) DO UPDATE SET username = EXCLUDED.username, name = EXCLUDED.name, "
        "email = EXCLUDED.email, roles = EXCLUDED.roles, last_login = now()",
        claims["sub"], username, claims.get("name", ""), claims.get("email", ""), roles)
    sid = secrets.token_urlsafe(32)
    now = time.time()
    session = {"sub": claims["sub"], "username": username, "name": claims.get("name", ""),
               "email": claims.get("email", ""), "roles": roles, "csrf": secrets.token_urlsafe(24),
               "rt": tok.get("refresh_token"), "idt": tok["id_token"], "created": now, "checked": now}
    await redis.set(f"dap:sess:{sid}", json.dumps(session), ex=S.SESSION_IDLE_SEC)
    await audit.write(User(**session), "auth.login", "user", username, {"roles": roles}, request)
    resp = RedirectResponse(pending.get("next") or "/portal/", status_code=302)
    resp.set_cookie(COOKIE, sid, httponly=True, secure=S.PORTAL_URL.startswith("https"), samesite="lax",
                    path="/portal", max_age=S.SESSION_MAX_SEC)
    return resp


async def _recheck(session: dict) -> Optional[dict]:
    """Hỏi lại Keycloak bằng refresh token. None = user không còn được vào portal."""
    if not session.get("rt"):
        return None
    r = await http.post(f"{S.OIDC_INTERNAL}/token", auth=(S.PORTAL_CLIENT_ID, S.PORTAL_CLIENT_SECRET),
                        data={"grant_type": "refresh_token", "refresh_token": session["rt"], "scope": "openid"})
    if r.status_code != 200:
        return None
    tok = r.json()
    try:
        claims = await _verify_id_token(tok["id_token"], None)
    except (Deny, KeyError):
        return None
    roles = roles_from_groups(claims.get("groups"))
    if not roles:
        return None
    session.update(rt=tok.get("refresh_token", session["rt"]), idt=tok["id_token"], roles=roles, checked=time.time())
    return session


async def _load_session(request: Request) -> tuple[Optional[str], Optional[dict]]:
    sid = request.cookies.get(COOKIE)
    if not sid:
        return None, None
    raw = await redis.get(f"dap:sess:{sid}")
    return sid, (json.loads(raw) if raw else None)


async def current_user(request: Request) -> User:
    sid, session = await _load_session(request)
    if not session:
        raise HTTPException(401, "Chưa đăng nhập hoặc phiên đã hết hạn")
    now = time.time()
    if now - session["created"] > S.SESSION_MAX_SEC:
        await redis.delete(f"dap:sess:{sid}")
        raise HTTPException(401, "Phiên đã hết hạn, đăng nhập lại")
    if now - session["checked"] > S.SESSION_RECHECK_SEC:
        before = list(session["roles"])
        session = await _recheck(session)
        if session is None:
            from . import audit
            await redis.delete(f"dap:sess:{sid}")
            await audit.write("system", "auth.session_revoked", "session", sid[:8],
                              {"reason": "Keycloak từ chối refresh hoặc user không còn trong nhóm"}, request)
            raise HTTPException(401, "Phiên bị thu hồi: tài khoản bị khóa, đăng xuất ở SSO hoặc mất quyền")
        if session["roles"] != before:
            from . import audit
            await audit.write(session["username"], "auth.roles_changed", "user", session["username"],
                              {"before": before, "after": session["roles"]}, request)
    await redis.set(f"dap:sess:{sid}", json.dumps(session), ex=S.SESSION_IDLE_SEC)  # gia hạn nhàn rỗi
    user = User(**{k: session[k] for k in ("sub", "username", "name", "email", "roles", "csrf")})
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(sent, user.csrf):
            raise HTTPException(403, "Thiếu hoặc sai X-CSRF-Token")
    return user


def require(perm: str):
    async def dep(user: User = Depends(current_user)) -> User:
        if not user.can(perm):
            raise HTTPException(403, f"Vai trò {', '.join(user.roles)} không có quyền {perm}")
        return user
    return dep


async def logout(request: Request, user: User = Depends(current_user)) -> JSONResponse:
    from . import audit
    sid, session = await _load_session(request)
    await redis.delete(f"dap:sess:{sid}")
    await audit.write(user, "auth.logout", "user", user.username, None, request)
    params = {"client_id": S.PORTAL_CLIENT_ID, "post_logout_redirect_uri": f"{S.PORTAL_URL}/portal/"}
    if session and session.get("idt"):
        params["id_token_hint"] = session["idt"]
    resp = JSONResponse({"redirect": f"{S.OIDC_PUBLIC}/logout?{urllib.parse.urlencode(params)}"})
    resp.delete_cookie(COOKIE, path="/portal")
    return resp
