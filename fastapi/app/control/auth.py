"""Đăng nhập portal bằng SSO Keycloak (OIDC Authorization Code + PKCE), phiên phía server, vai trò theo nhóm LDAP.

- Phiên nằm trong Redis (cookie chỉ chứa id ngẫu nhiên, HttpOnly, SameSite=Lax), hết hạn khi nhàn rỗi 30 phút
  hoặc sau 8 giờ.
- Mỗi 5 phút, phiên được kiểm lại với Keycloak bằng refresh token: user bị khóa, bị đăng xuất khỏi Keycloak hoặc
  bị rút khỏi nhóm LDAP thì mất quyền ở lần kiểm kế tiếp (không phải chờ token hết hạn 2 ngày như Fusio).
- Request ghi (POST/PUT/PATCH/DELETE) phải kèm header X-CSRF-Token khớp với phiên.
- Hệ thống tích hợp (SSA) gọi thay mặt người dùng: gửi token của chính người đó ở Authorization: Bearer (aud
  dapi-portal). Không có phiên, không cần CSRF; vai trò vẫn lấy theo nhóm LDAP trong token.
- Phiên giữ access token của người dùng (làm mới bằng refresh token khi sắp hết hạn): control plane dùng token này
  đăng nhập StarRocks bằng đúng danh tính người dùng khi soạn, chạy thử, đăng API.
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
from pydantic import BaseModel, Field

from app.guard import Deny, verify_jwt

from . import db
from . import settings as S
from .rt import http, jwks, redis

COOKIE = "dapi_session"

# 21/12/2026: người dùng nào đăng nhập SSA cũng xem được danh mục API, gửi phiếu yêu cầu (PYC) và tự tạo client
# Keycloak để gọi API đã được duyệt. Tạo/sửa API, duyệt phiếu, cấp/thu quyền, số liệu gọi và audit chỉ dành cho admin.
_ALL = {"admin", "engineer", "user"}
PERMS: dict[str, set[str]] = {
    "catalog.read": _ALL,           # danh mục API (OpenAPI, bảng, mô tả)
    "request.create": _ALL,         # gửi / hủy phiếu yêu cầu của chính mình
    "client.self": _ALL,            # tạo / tạo lại secret / thu hồi client của chính mình
    "api.read": {"admin"},
    "api.edit": {"admin"},
    "api.publish": {"admin"},       # rollback, ngừng hỗ trợ, gỡ, runtime
    "request.review": {"admin"},    # duyệt / từ chối phiếu
    "grant.manage": {"admin"},      # cấp / sửa / thu quyền gọi API của người dùng, thu hồi client của người khác
    "usage.read": {"admin"},
    "audit.read": {"admin"},
}


class User(BaseModel):
    sub: str
    username: str
    name: str = ""
    email: str = ""
    roles: list[str]
    groups: list[str] = []
    csrf: str = ""
    via: str = "portal"                    # portal (phiên SSO) | bearer (hệ thống tích hợp chuyển token sang)
    token: str = Field("", exclude=True)   # access token của người dùng: KHÔNG trả ra API, KHÔNG ghi log

    def can(self, perm: str) -> bool:
        return bool(set(self.roles) & PERMS[perm])


def clean_groups(groups: list[str] | None) -> list[str]:
    return sorted({g.lstrip("/") for g in (groups or [])})


def roles_from_groups(groups: list[str] | None) -> list[str]:
    """Vai trò theo nhóm LDAP; ai đăng nhập được Keycloak realm cũng có vai trò "user"."""
    groups = clean_groups(groups)
    return sorted({"user"} | {r for r, g in S.ROLE_GROUPS.items() if g in groups})


def _access(tok: dict) -> dict:
    return {"at": tok.get("access_token", ""), "at_exp": time.time() + int(tok.get("expires_in", 60))}


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


async def login(request: Request, next: str = "/portal/") -> RedirectResponse:
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    if not next.startswith("/portal/"):
        next = "/portal/"
    await redis.set(f"dapi:oidc:{state}", json.dumps({"v": verifier, "n": nonce, "next": next}), ex=600)
    params = {
        "client_id": S.PORTAL_CLIENT_ID, "response_type": "code", "scope": "openid profile email",
        "redirect_uri": f"{S.PORTAL_URL}/portal/auth/callback", "state": state, "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
    }
    return RedirectResponse(f"{S.OIDC_PUBLIC}/auth?{urllib.parse.urlencode(params)}", status_code=302)


def _page(title: str, message: str, status: int) -> HTMLResponse:
    html = (f"<!doctype html><meta charset=utf-8><title>{title}</title>"
            "<body style='font-family:system-ui;max-width:560px;margin:80px auto;color:#1f2937'>"
            f"<h2>{title}</h2><p>{message}</p><p><a href='/portal/auth/login'>Sign in again</a></p></body>")
    return HTMLResponse(html, status_code=status)


async def _verify_id_token(id_token: str, nonce: Optional[str]) -> dict:
    claims = await verify_jwt(jwks, id_token, S.PORTAL_CLIENT_ID, S.ISSUER, typ="ID")
    if nonce is not None and claims.get("nonce") != nonce:
        raise Deny(401, "INVALID_NONCE", "Sai nonce")
    return claims


async def callback(request: Request, code: str = "", state: str = "", error: str = "") -> HTMLResponse:
    from . import audit  # tránh import vòng

    if error:
        return _page("Sign-in failed", f"Keycloak returned an error: {error}", 401)
    raw = await redis.getdel(f"dapi:oidc:{state}") if state else None
    if not raw:
        return _page("Sign-in session expired", "Please sign in again.", 400)
    pending = json.loads(raw)
    r = await http.post(f"{S.OIDC_INTERNAL}/token", auth=(S.PORTAL_CLIENT_ID, S.PORTAL_CLIENT_SECRET), data={
        "grant_type": "authorization_code", "code": code, "code_verifier": pending["v"],
        "redirect_uri": f"{S.PORTAL_URL}/portal/auth/callback"})
    if r.status_code != 200:
        return _page("Sign-in failed", f"Token exchange failed with HTTP {r.status_code}.", 401)
    tok = r.json()
    try:
        claims = await _verify_id_token(tok["id_token"], pending["n"])
    except Deny as d:
        return _page("Sign-in failed", d.message, 401)
    username = claims.get("preferred_username") or claims["sub"]
    roles = roles_from_groups(claims.get("groups"))
    if not roles:
        await audit.write(username, "auth.denied", "user", username,
                          {"groups": claims.get("groups", [])}, request)
        return _page("Access denied",
                     f"Account <b>{username}</b> is not a member of {' or '.join(S.ROLE_GROUPS.values())}.", 403)
    await db.execute(
        "INSERT INTO app_user (sub, username, name, email, roles, last_login) VALUES (%s, %s, %s, %s, %s, now()) "
        "ON CONFLICT (sub) DO UPDATE SET username = EXCLUDED.username, name = EXCLUDED.name, "
        "email = EXCLUDED.email, roles = EXCLUDED.roles, last_login = now()",
        claims["sub"], username, claims.get("name", ""), claims.get("email", ""), roles)
    sid = secrets.token_urlsafe(32)
    now = time.time()
    session = {"sub": claims["sub"], "username": username, "name": claims.get("name", ""),
               "email": claims.get("email", ""), "roles": roles, "groups": clean_groups(claims.get("groups")),
               "csrf": secrets.token_urlsafe(24), "rt": tok.get("refresh_token"), "idt": tok["id_token"],
               "created": now, "checked": now, **_access(tok)}
    await redis.set(f"dapi:sess:{sid}", json.dumps(session), ex=S.SESSION_IDLE_SEC)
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
    session.update(rt=tok.get("refresh_token", session["rt"]), idt=tok["id_token"], roles=roles,
                   groups=clean_groups(claims.get("groups")), checked=time.time(), **_access(tok))
    return session


async def _load_session(request: Request) -> tuple[Optional[str], Optional[dict]]:
    sid = request.cookies.get(COOKIE)
    if not sid:
        return None, None
    raw = await redis.get(f"dapi:sess:{sid}")
    return sid, (json.loads(raw) if raw else None)


async def _bearer_user(request: Request, token: str) -> User:
    """Token người dùng do hệ thống tích hợp (SSA) chuyển sang. Kiểm chữ ký, issuer, hạn, audience dapi-portal."""
    try:
        claims = await verify_jwt(jwks, token, S.USER_TOKEN_AUDIENCE, S.ISSUER, typ="Bearer")
    except Deny as d:
        raise HTTPException(d.status if d.status in (401, 503) else 401, d.message) from None
    username = claims.get("preferred_username") or claims["sub"]
    groups = clean_groups(claims.get("groups"))
    roles = roles_from_groups(groups)
    if not roles:
        raise HTTPException(403, f"Account {username} is not a member of {' or '.join(S.ROLE_GROUPS.values())}")
    return User(sub=claims["sub"], username=username, name=claims.get("name", ""), email=claims.get("email", ""),
                roles=roles, groups=groups, via=f"bearer:{claims.get('azp', '?')}", token=token)


async def current_user(request: Request) -> User:
    authz = request.headers.get("authorization", "")
    if authz[:7].lower() == "bearer ":
        return await _bearer_user(request, authz[7:].strip())
    sid, session = await _load_session(request)
    if not session:
        raise HTTPException(401, "Not signed in or session expired")
    now = time.time()
    if now - session["created"] > S.SESSION_MAX_SEC:
        await redis.delete(f"dapi:sess:{sid}")
        raise HTTPException(401, "Session expired. Sign in again.")
    # Access token sắp hết hạn (hoặc phiên cũ chưa có) -> làm mới luôn, như một lần kiểm lại với Keycloak
    if now - session["checked"] > S.SESSION_RECHECK_SEC or session.get("at_exp", 0) - now < 60:
        before = list(session["roles"])
        session = await _recheck(session)
        if session is None:
            from . import audit
            await redis.delete(f"dapi:sess:{sid}")
            await audit.write("system", "auth.session_revoked", "session", sid[:8],
                              {"reason": "Keycloak refused the refresh or the user left the group"}, request)
            raise HTTPException(401, "Session revoked: account disabled, signed out of SSO, or access removed")
        if session["roles"] != before:
            from . import audit
            await audit.write(session["username"], "auth.roles_changed", "user", session["username"],
                              {"before": before, "after": session["roles"]}, request)
    await redis.set(f"dapi:sess:{sid}", json.dumps(session), ex=S.SESSION_IDLE_SEC)  # gia hạn nhàn rỗi
    user = User(**{k: session[k] for k in ("sub", "username", "name", "email", "roles", "csrf")},
                groups=session.get("groups", []), token=session.get("at", ""))
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(sent, user.csrf):
            raise HTTPException(403, "Missing or invalid X-CSRF-Token")
    return user


def require(perm: str):
    async def dep(user: User = Depends(current_user)) -> User:
        if not user.can(perm):
            raise HTTPException(403, f"Role {', '.join(user.roles)} lacks permission {perm}")
        return user
    return dep


async def logout(request: Request, user: User = Depends(current_user)) -> JSONResponse:
    from . import audit
    sid, session = await _load_session(request)
    await redis.delete(f"dapi:sess:{sid}")
    await audit.write(user, "auth.logout", "user", user.username, None, request)
    params = {"client_id": S.PORTAL_CLIENT_ID, "post_logout_redirect_uri": f"{S.PORTAL_URL}/portal/"}
    if session and session.get("idt"):
        params["id_token_hint"] = session["idt"]
    resp = JSONResponse({"redirect": f"{S.OIDC_PUBLIC}/logout?{urllib.parse.urlencode(params)}"})
    resp.delete_cookie(COOKIE, path="/portal")
    return resp
