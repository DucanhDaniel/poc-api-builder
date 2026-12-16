"""Data API Platform — control plane (portal quản trị).

  uvicorn app.control.app:app --port 8095 --workers 1    (1 worker: các job nền chạy đúng một bản)
"""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

os.environ.setdefault("API_STARTUP_LOAD", "false")

from fastapi import Depends, FastAPI, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from . import access, apis, audit, auth, db, jobs, policy, ssa, systems, usage  # noqa: E402
from . import settings as S  # noqa: E402
from .auth import User, current_user, require  # noqa: E402
from .rt import http, redis  # noqa: E402

log = logging.getLogger("dap.portal")
UI_DIR = Path(__file__).with_name("ui")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.pool.open(wait=True, timeout=60)
    await db.migrate()
    await ssa.migrate()
    for ev in await apis.sync_from_files():
        log.info("Đối chiếu apis/: %s", ev)
    for ev in await apis.provision_access():
        log.info("Quyền đọc của API: %s", ev)
    log.info("Đối soát chính sách: %s", await policy.reconcile())
    tasks = jobs.start()
    yield
    for t in tasks:
        t.cancel()
    await db.pool.close()
    await http.aclose()


app = FastAPI(title="Data API Platform", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.path.startswith("/portal/") and not request.url.path.startswith("/portal/static/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers.setdefault("Content-Security-Policy",
                            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                            "frame-ancestors 'none'; form-action 'self' " + S.KC_PUBLIC)
    return resp


app.add_api_route("/portal/auth/login", auth.login, methods=["GET"])
app.add_api_route("/portal/auth/callback", auth.callback, methods=["GET"])
app.add_api_route("/portal/auth/logout", auth.logout, methods=["POST"])
for r in (apis.router, systems.router, usage.router, audit.router, ssa.router):
    app.include_router(r)
app.mount("/portal/static", StaticFiles(directory=UI_DIR), name="static")


@app.get("/portal/api/me")
async def me(user: User = Depends(current_user)) -> dict:
    return {**user.model_dump(), "permissions": sorted(p for p in auth.PERMS if user.can(p)),
            "public_api_url": S.PUBLIC_API_URL,
            "token_url": S.TOKEN_URL, "share_caps": S.SHARE_CAPS, "share_defaults": S.SHARE_DEFAULTS}


@app.get("/portal/api/overview")
async def overview(user: User = Depends(require("api.read"))) -> dict:
    counts = await db.fetchrow("""
        SELECT count(*) FILTER (WHERE status = 'published') AS published,
               count(*) FILTER (WHERE status = 'draft') AS drafts,
               count(*) FILTER (WHERE status = 'published' AND health = 'error') AS unhealthy,
               (SELECT count(*) FROM system WHERE status = 'active') AS systems_active,
               (SELECT count(*) FROM system WHERE status = 'suspended') AS systems_suspended,
               (SELECT count(*) FROM credential WHERE status = 'expiring') AS creds_expiring
        FROM api""")
    alerts = []
    for r in await db.fetch("SELECT name, health_detail FROM api WHERE status = 'published' AND health = 'error'"):
        alerts.append({"level": "error", "text": f"{r['name']} failed its health check: {r['health_detail']}",
                       "link": f"#/apis/{r['name']}"})
    for r in await db.fetch("SELECT name, owner_group, owner_access, owner_access_detail FROM api "
                            "WHERE status = 'published' AND owner_access IN ('lost', 'unassigned')"):
        text = (f"{r['name']}: owner group {r['owner_group']} has lost access to the data. Transfer ownership."
                if r["owner_access"] == "lost" else f"{r['name']} has no owner group")
        alerts.append({"level": "warn", "text": text, "link": f"#/apis/{r['name']}"})
    for r in await db.fetch("SELECT client_id, system_code, expires_at FROM credential WHERE status = 'expiring' "
                            "AND expires_at < now() + interval '3 days'"):
        alerts.append({"level": "warn", "text": f"Credential {r['client_id']} expires {r['expires_at']:%d %b %H:%M}",
                       "link": f"#/systems/{r['system_code']}"})
    for r in await db.fetch("""
            SELECT a.name, (SELECT count(DISTINCT u.system_code) FROM usage_event u WHERE u.api_name = a.name
                            AND u.ts > now() - interval '7 days' AND u.status < 400) AS callers
            FROM api a JOIN api_version v ON v.api_name = a.name AND v.state = 'published'
            WHERE a.status = 'published' AND v.spec->>'stability' = 'deprecated'"""):
        if r["callers"]:
            alerts.append({"level": "warn", "text": f"{r['name']} is deprecated but was called by "
                                                    f"{r['callers']} system(s) in the last 7 days",
                           "link": f"#/apis/{r['name']}"})
    rt = await apis.runtime_status(4)
    if not rt["reachable"]:
        alerts.append({"level": "error", "text": f"Data API unreachable: {rt['error']}", "link": "#/"})
    for pid, w in rt["workers"].items():
        if w.get("last_error"):
            alerts.append({"level": "error", "text": f"Data API worker {pid} rejected the API definitions: {w['last_error']}",
                           "link": "#/apis"})
    return {"counts": counts, "alerts": alerts}


@app.get("/portal/health")
async def health() -> dict:
    await db.fetch("SELECT 1")
    await redis.ping()
    return {"status": "ok"}


@app.get("/portal/")
async def index() -> FileResponse:
    return FileResponse(UI_DIR / "index.html", media_type="text/html; charset=utf-8")


@app.get("/portal/ssa")
async def ssa_page() -> FileResponse:
    """SSA trên PoC: SQL Editor (lưu query, chạy SQL, Share as API) và Admin › API Access. Xem control/ssa.py."""
    return FileResponse(UI_DIR / "ssa.html", media_type="text/html; charset=utf-8")


@app.get("/portal/ssa-mock")
async def ssa_mock() -> RedirectResponse:
    return RedirectResponse("/portal/ssa")


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/portal/")


@app.exception_handler(access.IdentityError)
async def identity_error(request: Request, exc: access.IdentityError) -> JSONResponse:
    # Không đăng nhập được StarRocks bằng danh tính người dùng: báo rõ, không phải lỗi máy chủ
    return JSONResponse({"detail": str(exc)}, status_code=403)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    log.exception("Lỗi không xử lý: %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)
