"""Trang quản trị: nhập SQL trên web -> kiểm -> chạy thử -> đăng thành file YAML trong apis/.

Data API (app.main) tự quét apis/ và nạp API mới trong vài giây, không build, không restart.
Phần kiểm/phân tích/chạy thử nằm ở app.apitools (dùng chung với control plane app.control).

An toàn:
  - Chỉ nhận một câu SELECT/WITH, không ';' (ApiSpec). Lớp chặn thật là quyền của user api_reader (chỉ SELECT)
    và resource group rg_data_api trên StarRocks.
  - Mỗi lần đăng/xoá, bản cũ được chép vào apis-history/ (khôi phục = chép ngược lại vào apis/).
  - Dịch vụ này chỉ bind 127.0.0.1, không đi qua gateway, cần đăng nhập (HTTP Basic, mật khẩu trong .env).
"""

import datetime as dt
import json
import os
import re
import secrets
import urllib.request
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("API_STARTUP_LOAD", "false")  # chỉ dùng lại bộ kiểm, không tự phục vụ API

import yaml  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.security import HTTPBasic, HTTPBasicCredentials  # noqa: E402
from pydantic import BaseModel  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402

from app import apitools as tools  # noqa: E402

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
API_DIR = tools.API_DIR
DRAFT_DIR = Path(os.getenv("DRAFT_DIR", "/app/drafts"))
HISTORY_DIR = Path(os.getenv("HISTORY_DIR", "/app/apis-history"))
DATA_API_URL = os.getenv("DATA_API_URL", "http://data-api:8080")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_basic = HTTPBasic(realm="Lakehouse Data API admin")


def require_admin(cred: HTTPBasicCredentials = Depends(_basic)) -> str:
    ok_user = secrets.compare_digest(cred.username.encode(), ADMIN_USER.encode())
    ok_pwd = secrets.compare_digest(cred.password.encode(), ADMIN_PASSWORD.encode())
    if not (ok_user and ok_pwd):
        raise HTTPException(401, "Sai tài khoản", headers={"WWW-Authenticate": "Basic"})
    return cred.username


app = FastAPI(title="Lakehouse Data API — quản trị", docs_url=None, redoc_url=None, openapi_url=None,
              dependencies=[Depends(require_admin)])

clean_spec = tools.clean_spec
render_yaml = tools.render_yaml
_yaml_files = tools.yaml_files
_file_of = tools.file_of


def _check_name(name: str) -> None:
    if not NAME_RE.match(name or ""):
        raise HTTPException(400, "name chỉ gồm chữ thường, số, '_' và bắt đầu bằng chữ")


# --------------------------------------------------------------------------- endpoint

class SqlIn(BaseModel):
    sql: str
    param_types: dict[str, str] = {}


class SpecIn(BaseModel):
    spec: dict
    author: str = ""
    note: str = ""


class PreviewIn(BaseModel):
    spec: dict
    params: dict[str, Any] = {}


@app.get("/", include_in_schema=False)
async def ui() -> FileResponse:
    return FileResponse(Path(__file__).with_name("admin_ui.html"), media_type="text/html; charset=utf-8")


@app.post("/api/analyze")
async def analyze(body: SqlIn) -> dict:
    """Đọc SQL: tìm tham số :ten (đoán kiểu), chạy thử LIMIT 0 để lấy tên + kiểu cột trả về."""
    return await run_in_threadpool(tools.analyze_sql, body.sql, body.param_types)


@app.post("/api/validate")
async def validate(body: SpecIn, user: str = Depends(require_admin)) -> dict:
    return await run_in_threadpool(tools.check_spec, body.spec, body.author or user)


@app.post("/api/preview")
async def preview(body: PreviewIn) -> dict:
    return await tools.preview(body.spec, body.params)


@app.get("/api/apis")
async def list_apis() -> dict:
    def summarize(directory: Path) -> list[dict]:
        out = []
        for fname, text in _yaml_files(directory).items():
            try:
                d = yaml.safe_load(text) or {}
            except yaml.YAMLError:
                d = {}
            first = text.splitlines()[0] if text else ""
            out.append({"file": fname, "name": d.get("name"), "path": d.get("path"), "summary": d.get("summary"),
                        "group": d.get("group"), "origin": first[2:] if first.startswith(("# Tạo/sửa", "# Edited in")) else "file"})
        return out

    return {"published": summarize(API_DIR), "drafts": summarize(DRAFT_DIR), "live": await _live_status()}


@app.get("/api/apis/{name}")
async def get_api(name: str, source: str = "published") -> dict:
    _check_name(name)
    directory = DRAFT_DIR if source == "draft" else API_DIR
    fname = _file_of(directory, name)
    if not fname:
        raise HTTPException(404, "Không có API này")
    text = (directory / fname).read_text(encoding="utf-8")
    return {"file": fname, "yaml": text, "spec": yaml.safe_load(text)}


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")  # không khớp *.y*ml nên Data API không đọc phải file ghi dở
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _backup(fname: str, action: str) -> Optional[str]:
    src = API_DIR / fname
    if not src.exists():
        return None
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dst = HISTORY_DIR / f"{src.stem}.{stamp}.{action}{src.suffix}"
    _write_atomic(dst, src.read_text(encoding="utf-8"))
    return dst.name


@app.put("/api/drafts/{name}")
async def save_draft(name: str, body: SpecIn, user: str = Depends(require_admin)) -> dict:
    """Bản nháp không cần hợp lệ; chỉ lưu lại để làm tiếp."""
    _check_name(name)
    spec = clean_spec({**body.spec, "name": name})
    fname = _file_of(DRAFT_DIR, name) or f"{name}.yaml"
    _write_atomic(DRAFT_DIR / fname, render_yaml(spec, body.author or user, body.note))
    return {"ok": True, "file": fname}


@app.delete("/api/drafts/{name}")
async def delete_draft(name: str) -> dict:
    _check_name(name)
    if fname := _file_of(DRAFT_DIR, name):
        (DRAFT_DIR / fname).unlink()
    return {"ok": True}


@app.post("/api/publish")
async def publish(body: SpecIn, user: str = Depends(require_admin)) -> dict:
    author = body.author or user
    result = await run_in_threadpool(tools.check_spec, body.spec, author)
    if not result["ok"]:
        return result
    fname = result["file"]
    backup = _backup(fname, "before-publish")
    text = render_yaml(result["spec"], author, body.note)
    _write_atomic(API_DIR / fname, text)
    if draft := _file_of(DRAFT_DIR, result["spec"]["name"]):
        (DRAFT_DIR / draft).unlink()
    return {"ok": True, "file": fname, "yaml": text, "backup": backup,
            "published_at": dt.datetime.now(dt.timezone.utc)}


@app.delete("/api/apis/{name}")
async def unpublish(name: str) -> dict:
    _check_name(name)
    fname = _file_of(API_DIR, name)
    if not fname:
        raise HTTPException(404, "Không có API này")
    backup = _backup(fname, "before-delete")
    (API_DIR / fname).unlink()
    return {"ok": True, "backup": backup}


async def _live_status(samples: int = 4) -> dict:
    """Hỏi /_apis của Data API vài lần (mỗi lần có thể rơi vào worker khác) để biết bộ API đang phục vụ."""
    def fetch() -> dict:
        with urllib.request.urlopen(f"{DATA_API_URL}/_apis", timeout=2) as r:
            return json.load(r)

    workers: dict[int, dict] = {}
    try:
        for _ in range(samples):
            d = await run_in_threadpool(fetch)
            workers[d["worker_pid"]] = d
    except Exception as e:  # Data API chưa chạy / profile khác
        return {"reachable": False, "error": str(e)}
    names = [set(w["apis"]) for w in workers.values()]
    return {"reachable": True, "workers": len(workers),
            "apis": sorted(set.intersection(*names)) if names else [],
            "errors": [w["last_error"] for w in workers.values() if w.get("last_error")]}


@app.get("/api/live")
async def live() -> dict:
    return await _live_status(samples=6)
