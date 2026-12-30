"""Postgres của control plane: nguồn sự thật cho API (mọi phiên bản), phiếu yêu cầu, quyền gọi của người dùng,
client, audit, usage.
File YAML trong apis/ là bản Data API đọc; control plane ghi file khi đăng và đối chiếu lại lúc khởi động."""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.export import JOB_SCHEMA

from . import settings as S

pool = AsyncConnectionPool(S.DB_URL, min_size=1, max_size=10, open=False,
                           kwargs={"row_factory": dict_row, "autocommit": True})

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_user (
  sub text PRIMARY KEY, username text NOT NULL, name text, email text,
  roles text[] NOT NULL DEFAULT '{}', first_login timestamptz NOT NULL DEFAULT now(), last_login timestamptz);

-- API. source_*: nguồn khi đăng từ hệ thống khác (SSA: query đã lưu; source_sql = SQL gốc còn giá trị cứng, để SSA biết
-- query đã sửa khác bản API chưa). visible: hiện trong danh mục (phải có tiêu đề + mô tả, catalog.catalog_problem).
CREATE TABLE IF NOT EXISTS api (
  name text PRIMARY KEY, path text NOT NULL, grp text, owner text, summary text,
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','retired')),
  published_version int, created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  health text, health_detail text, health_at timestamptz,
  source_system text, source_ref text, source_url text, source_sql text,
  visible boolean NOT NULL DEFAULT false);
CREATE UNIQUE INDEX IF NOT EXISTS api_path_live ON api(path) WHERE status <> 'retired';
CREATE INDEX IF NOT EXISTS api_source ON api (source_system, source_ref);

CREATE TABLE IF NOT EXISTS api_version (
  api_name text NOT NULL REFERENCES api(name), version int NOT NULL,
  spec jsonb NOT NULL, yaml text NOT NULL,
  state text NOT NULL CHECK (state IN ('draft','published','superseded','failed')),
  source text NOT NULL DEFAULT 'portal',
  author text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  note text, submitted_at timestamptz, reviewer text, reviewed_at timestamptz, review_note text,
  published_at timestamptz, check_result jsonb,
  test_params jsonb NOT NULL DEFAULT '{}'::jsonb,   -- tham số mẫu: chạy thử trước khi đăng và mỗi lần kiểm sức khỏe
  git_commit text,
  PRIMARY KEY (api_name, version));
-- Mỗi API có tối đa MỘT bản đang soạn
CREATE UNIQUE INDEX IF NOT EXISTS api_one_open ON api_version(api_name) WHERE state = 'draft';

CREATE TABLE IF NOT EXISTS audit_log (
  id bigserial PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), actor text NOT NULL, roles text[],
  action text NOT NULL, target_type text, target_id text, detail jsonb, ip text);
CREATE INDEX IF NOT EXISTS audit_ts ON audit_log (ts DESC);
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'audit_log chỉ được ghi thêm'; END $$;
DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- Bảng/view mà SQL của bản đang phục vụ đọc (cấp SELECT cho người được duyệt API đúng các đối tượng này)
CREATE TABLE IF NOT EXISTS api_access (
  api_name text NOT NULL REFERENCES api(name), obj text NOT NULL, kind text NOT NULL,
  granted_by text NOT NULL, granted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (api_name, obj));

CREATE TABLE IF NOT EXISTS usage_event (
  ts timestamptz NOT NULL, request_id text, username text, client_id text, api_name text,
  status int NOT NULL, code text, ms real, ip text, cache text,
  -- ms từng bước: chờ kết nối, StarRocks chạy SQL, nhận dòng, dựng JSON/CSV, gửi cho client (NULL: không có bước đó)
  rows bigint, bytes bigint, wait_ms real, sql_ms real, fetch_ms real, render_ms real, send_ms real);
CREATE INDEX IF NOT EXISTS usage_ts ON usage_event (ts);
CREATE INDEX IF NOT EXISTS usage_api_ts ON usage_event (api_name, ts);
CREATE INDEX IF NOT EXISTS usage_user_ts ON usage_event (username, ts);

-- Phiếu yêu cầu (PYC) người dùng gửi admin: dùng API có sẵn (mỗi API một dòng access_request_item: IP được gọi,
-- tốc độ đề xuất) hoặc xin API mới (new_api: mô tả dữ liệu cần; admin tạo API rồi gắn vào dòng có api_name NULL).
CREATE TABLE IF NOT EXISTS access_request (
  id bigserial PRIMARY KEY, requester text NOT NULL, requester_name text,
  kind text NOT NULL CHECK (kind IN ('access', 'new_api')),
  reason text NOT NULL, new_api jsonb,
  status text NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'approved', 'partial', 'rejected', 'cancelled')),
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  reviewed_by text, reviewed_at timestamptz, review_note text);
CREATE INDEX IF NOT EXISTS access_request_requester ON access_request (requester, created_at DESC);
CREATE INDEX IF NOT EXISTS access_request_pending ON access_request (created_at) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS access_request_item (
  id bigserial PRIMARY KEY, request_id bigint NOT NULL REFERENCES access_request(id) ON DELETE CASCADE,
  api_name text REFERENCES api(name),
  ip_allow text[] NOT NULL, rate_per_min int NOT NULL CHECK (rate_per_min > 0),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
  note text);

-- Quyền gọi API của người dùng (admin duyệt): IP được gọi + tốc độ trên đúng API đó
CREATE TABLE IF NOT EXISTS user_grant (
  username text NOT NULL, api_name text NOT NULL REFERENCES api(name),
  ip_allow text[] NOT NULL, rate_per_min int NOT NULL CHECK (rate_per_min > 0), burst int NOT NULL CHECK (burst > 0),
  request_id bigint REFERENCES access_request(id),
  granted_by text NOT NULL, granted_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (username, api_name));
-- Quyền SELECT do DAPI cấp cho người dùng trên StarRocks (policy Ranger "dapi: <bảng>"): hợp các bảng của API đã cấp
CREATE TABLE IF NOT EXISTS user_access (
  username text NOT NULL, obj text NOT NULL, kind text NOT NULL,
  granted_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (username, obj));

-- Client Keycloak (client_credentials) của người dùng: mỗi người MỘT client hiệu lực, DAPI tạo khi duyệt API đầu
-- tiên, không có hạn. Secret không lưu ở đây (đọc từ Keycloak khi người dùng xem). secret_at: lần đặt secret gần
-- nhất; token cấp trước thời điểm này bị guard từ chối (đổi secret là cắt ngay).
CREATE TABLE IF NOT EXISTS user_client (
  client_id text PRIMARY KEY, username text NOT NULL, kc_id text NOT NULL, label text,
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired', 'revoked')),
  created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz,
  secret_at timestamptz NOT NULL DEFAULT now(),
  revoked_at timestamptz, revoked_by text, last_used_at timestamptz, deleted_kc boolean NOT NULL DEFAULT false);
CREATE INDEX IF NOT EXISTS user_client_user ON user_client (username);
CREATE UNIQUE INDEX IF NOT EXISTS user_client_one_active ON user_client (username) WHERE status = 'active';
"""


async def migrate() -> None:
    async with pool.connection() as c:
        await c.execute("SELECT pg_advisory_lock(424242)")
        try:
            await c.execute(SCHEMA)
            await c.execute(JOB_SCHEMA)
            await _jobs_role(c)
        finally:
            await c.execute("SELECT pg_advisory_unlock(424242)")


async def _jobs_role(c: AsyncConnection) -> None:
    """Role của dapi-api và dapi-export-worker: chỉ đọc/ghi bảng export_job, không thấy quyền, client hay audit."""
    if not S.JOBS_DB_PASSWORD:     # role do người quản trị Postgres tạo sẵn
        return
    role = sql.Identifier(S.JOBS_DB_USER)
    cur = await c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (S.JOBS_DB_USER,))
    verb = "ALTER" if await cur.fetchone() else "CREATE"
    await c.execute(sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(S.JOBS_DB_PASSWORD)))
    await c.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON export_job TO {}").format(role))


def _adapt(args: tuple) -> tuple:
    return tuple(Jsonb(a) if isinstance(a, (dict, list)) and not _is_array(a) else a for a in args)


def _is_array(a: Any) -> bool:
    """list chỉ gồm chuỗi, hoặc chỉ gồm số nguyên -> mảng SQL (text[] / bigint[], dùng với = ANY(%s)); còn lại -> jsonb."""
    return isinstance(a, list) and (all(isinstance(x, str) for x in a)
                                    or all(isinstance(x, int) and not isinstance(x, bool) for x in a))


async def fetch(sql: str, *args: Any, conn: AsyncConnection | None = None) -> list[dict]:
    if conn is not None:
        cur = await conn.execute(sql, _adapt(args))
        return await cur.fetchall() if cur.description else []
    async with pool.connection() as c:
        cur = await c.execute(sql, _adapt(args))
        return await cur.fetchall() if cur.description else []


async def fetchrow(sql: str, *args: Any, conn: AsyncConnection | None = None) -> dict | None:
    rows = await fetch(sql, *args, conn=conn)
    return rows[0] if rows else None


async def execute(sql: str, *args: Any, conn: AsyncConnection | None = None) -> None:
    await fetch(sql, *args, conn=conn)


@asynccontextmanager
async def transaction() -> AsyncIterator[AsyncConnection]:
    async with pool.connection() as c:
        async with c.transaction():
            yield c


jsonb = Jsonb
