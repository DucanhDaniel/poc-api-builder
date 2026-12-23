"""Nơi lưu bộ YAML Data API đang phục vụ. Control plane là nơi duy nhất ghi; Data API chỉ đọc.

  dir  ghi thẳng file vào API_DIR (Data API mount cùng thư mục), bản trước mỗi lần đổi chép sang HISTORY_DIR.
  git  mỗi thay đổi là MỘT commit (tác giả = người thao tác, committer = tài khoản máy của DAPI); git-sync kéo
       nhánh về volume chung cho Data API đọc. Viết theo REST API của Gitea. Bản thử Gitea đã gỡ khỏi stack
       (16/12/2026, prod không có Gitea): khi nối Git server của prod (vd. GitLab) thì thêm lớp cùng giao diện
       list/write/file_url/commit_url.

Postgres vẫn là sổ gốc của mọi phiên bản (kể cả bản nháp, bản lỗi). Kho này chỉ giữ bản đang chạy.
"""

import base64
import datetime as dt
import logging
import os
from typing import Optional

from . import settings as S
from .rt import http

log = logging.getLogger("dapi.store")


class StoreError(Exception):
    pass


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _write_atomic(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")  # không khớp *.y*ml nên Data API không đọc phải file ghi dở
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class DirStore:
    kind = "dir"

    async def list(self) -> dict[str, str]:
        d = S.API_DIR
        return {f.name: f.read_text(encoding="utf-8") for f in sorted(d.glob("*.y*ml"))} if d.exists() else {}

    def _backup(self, fname: str, action: str) -> None:
        src = S.API_DIR / fname
        if not src.exists():
            return
        dst = S.HISTORY_DIR / f"{src.stem}.{_now():%Y%m%dT%H%M%SZ}.{action}{src.suffix}"
        try:
            _write_atomic(dst, src.read_text(encoding="utf-8"))
        except OSError as e:  # lịch sử nằm cả trong DB, mất bản sao file không chặn việc đăng
            log.warning("Không ghi được bản sao %s: %s", dst, e)

    async def write(self, fname: str, text: Optional[str], message: str, author: tuple[str, str],
                    action: str = "change") -> Optional[str]:
        self._backup(fname, action)
        target = S.API_DIR / fname
        if text is None:
            target.unlink(missing_ok=True)
        else:
            _write_atomic(target, text)
        return None

    def file_url(self, fname: str) -> Optional[str]:
        return None

    def commit_url(self, sha: str) -> Optional[str]:
        return None


class GitStore:
    """Gitea: repo S.GIT_REPO ("owner/name"), nhánh S.GIT_BRANCH. Đọc/ghi qua /api/v1/repos/.../contents."""
    kind = "git"

    def _url(self, path: str = "") -> str:
        return f"{S.GIT_URL}/api/v1/repos/{S.GIT_REPO}/contents{('/' + path) if path else ''}"

    async def _req(self, method: str, url: str, **kw):
        try:
            r = await http.request(method, url, auth=(S.GIT_USER, S.GIT_PASSWORD), timeout=15, **kw)
        except Exception as e:  # noqa: BLE001 - mạng/DNS: báo rõ là kho Git, không phải Data API
            raise StoreError(f"Git server unreachable: {e}") from None
        return r

    async def list(self) -> dict[str, str]:
        r = await self._req("GET", self._url(), params={"ref": S.GIT_BRANCH})
        if r.status_code == 404:   # repo rỗng (chưa có commit nào)
            return {}
        if r.status_code != 200:
            raise StoreError(f"Listing {S.GIT_REPO} failed: HTTP {r.status_code}")
        out = {}
        for e in r.json():
            if e.get("type") == "file" and e["name"].endswith((".yaml", ".yml")):
                raw = await self._req("GET", f"{S.GIT_URL}/api/v1/repos/{S.GIT_REPO}/raw/{e['path']}",
                                      params={"ref": S.GIT_BRANCH})
                if raw.status_code != 200:
                    raise StoreError(f"Reading {e['path']} failed: HTTP {raw.status_code}")
                out[e["name"]] = raw.text
        return dict(sorted(out.items()))

    async def _sha(self, fname: str) -> Optional[str]:
        r = await self._req("GET", self._url(fname), params={"ref": S.GIT_BRANCH})
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise StoreError(f"Reading {fname} failed: HTTP {r.status_code}")
        return r.json()["sha"]

    async def write(self, fname: str, text: Optional[str], message: str, author: tuple[str, str],
                    action: str = "change") -> Optional[str]:
        """Một commit: tạo/sửa (text) hoặc xoá (None) file. Trả mã commit; không đổi gì thì None."""
        sha = await self._sha(fname)
        who = {"name": author[0], "email": author[1]}
        body = {"message": message, "branch": S.GIT_BRANCH, "author": who,
                "committer": {"name": "DAPI control plane", "email": S.GIT_COMMITTER_EMAIL}}
        if text is None:
            if sha is None:
                return None
            r = await self._req("DELETE", self._url(fname), json={**body, "sha": sha})
        else:
            payload = {**body, "content": base64.b64encode(text.encode("utf-8")).decode()}
            r = await self._req("PUT" if sha else "POST", self._url(fname), json={**payload, "sha": sha} if sha else payload)
        if r.status_code not in (200, 201):
            raise StoreError(f"Committing {fname} failed: HTTP {r.status_code} {r.text[:200]}")
        return (r.json().get("commit") or {}).get("sha")

    def file_url(self, fname: str) -> Optional[str]:
        return f"{S.GIT_PUBLIC_URL}/{S.GIT_REPO}/commits/branch/{S.GIT_BRANCH}/{fname}" if S.GIT_PUBLIC_URL else None

    def commit_url(self, sha: str) -> Optional[str]:
        return f"{S.GIT_PUBLIC_URL}/{S.GIT_REPO}/commit/{sha}" if S.GIT_PUBLIC_URL and sha else None


store = GitStore() if S.API_STORE == "git" else DirStore()
