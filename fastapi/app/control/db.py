"""Postgres của control plane: nguồn sự thật cho API (mọi phiên bản), hệ thống, credential, audit, usage.
File YAML trong apis/ là bản Data API đọc; control plane ghi file khi đăng và đối chiếu lại lúc khởi động."""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import settings as S

pool = AsyncConnectionPool(S.DB_URL, min_size=1, max_size=10, open=False,
                           kwargs={"row_factory": dict_row, "autocommit": True})

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_user (
  sub text PRIMARY KEY, username text NOT NULL, name text, email text,
  roles text[] NOT NULL DEFAULT '{}', first_login timestamptz NOT NULL DEFAULT now(), last_login timestamptz);

CREATE TABLE IF NOT EXISTS api (
  name text PRIMARY KEY, path text NOT NULL, grp text, owner text, summary text,
  status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','published','retired')),
  published_version int, created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  health text, health_detail text, health_at timestamptz);
CREATE UNIQUE INDEX IF NOT EXISTS api_path_live ON api(path) WHERE status <> 'retired';

CREATE TABLE IF NOT EXISTS api_version (
  api_name text NOT NULL REFERENCES api(name), version int NOT NULL,
  spec jsonb NOT NULL, yaml text NOT NULL,
  state text NOT NULL CHECK (state IN ('draft','in_review','rejected','published','superseded','failed')),
  source text NOT NULL DEFAULT 'portal',
  author text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  note text, submitted_at timestamptz, reviewer text, reviewed_at timestamptz, review_note text,
  published_at timestamptz, check_result jsonb,
  test_params jsonb NOT NULL DEFAULT '{}'::jsonb,   -- tham số mẫu: chạy thử trước khi đăng và mỗi lần kiểm sức khỏe
  PRIMARY KEY (api_name, version));
-- Mỗi API có tối đa MỘT bản đang soạn
CREATE UNIQUE INDEX IF NOT EXISTS api_one_open ON api_version(api_name) WHERE state IN ('draft','in_review','rejected');

CREATE TABLE IF NOT EXISTS system (
  code text PRIMARY KEY, name text NOT NULL, contact text, email text, note text,
  ip_allow text[] NOT NULL DEFAULT '{}',
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
  rate_per_min int NOT NULL CHECK (rate_per_min > 0), burst int NOT NULL CHECK (burst > 0),
  concurrency int NOT NULL CHECK (concurrency > 0), daily_quota int CHECK (daily_quota IS NULL OR daily_quota > 0),
  tokens_not_before timestamptz,
  created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS system_grant (
  system_code text NOT NULL REFERENCES system(code) ON DELETE CASCADE,
  api_name text NOT NULL REFERENCES api(name),
  granted_by text NOT NULL, granted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (system_code, api_name));
-- Hạn mức riêng của hệ thống trên MỘT API (NULL = chỉ áp hạn mức chung của hệ thống). Kiểm thêm, không thay thế.
ALTER TABLE api_version ADD COLUMN IF NOT EXISTS git_commit text;
ALTER TABLE system_grant ADD COLUMN IF NOT EXISTS rate_per_min int CHECK (rate_per_min > 0);
ALTER TABLE system_grant ADD COLUMN IF NOT EXISTS burst int CHECK (burst > 0);
ALTER TABLE system_grant ADD COLUMN IF NOT EXISTS concurrency int CHECK (concurrency > 0);
ALTER TABLE system_grant ADD COLUMN IF NOT EXISTS daily_quota int CHECK (daily_quota > 0);

CREATE TABLE IF NOT EXISTS credential (
  client_id text PRIMARY KEY, system_code text NOT NULL REFERENCES system(code),
  kc_id text NOT NULL, status text NOT NULL CHECK (status IN ('active','expiring','revoked')),
  created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz, revoked_at timestamptz, revoked_by text, last_used_at timestamptz);

CREATE TABLE IF NOT EXISTS audit_log (
  id bigserial PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), actor text NOT NULL, roles text[],
  action text NOT NULL, target_type text, target_id text, detail jsonb, ip text);
CREATE INDEX IF NOT EXISTS audit_ts ON audit_log (ts DESC);
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'audit_log chỉ được ghi thêm'; END $$;
DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- Quyền đọc của role dap_api_<tên> trên StarRocks: đúng các bảng/view có trong SQL bản đang phục vụ
CREATE TABLE IF NOT EXISTS api_access (
  api_name text NOT NULL REFERENCES api(name), obj text NOT NULL, kind text NOT NULL,
  granted_by text NOT NULL, granted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (api_name, obj));
-- Nhóm LDAP chịu trách nhiệm API (không phải cá nhân) + kết quả kiểm định kỳ: nhóm còn đủ quyền đọc không
ALTER TABLE api ADD COLUMN IF NOT EXISTS owner_group text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS owner_access text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS owner_access_detail text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS owner_access_at timestamptz;
-- Nguồn của API khi đăng từ hệ thống khác (SSA: query đã lưu). source_sql = SQL gốc (còn giá trị cứng) lúc đăng,
-- để SSA biết query đã sửa khác bản API chưa.
ALTER TABLE api ADD COLUMN IF NOT EXISTS source_system text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS source_ref text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS source_url text;
ALTER TABLE api ADD COLUMN IF NOT EXISTS source_sql text;
CREATE INDEX IF NOT EXISTS api_source ON api (source_system, source_ref);
-- Mỗi hệ thống gọi = một user StarRocks dap_sys_<mã>: các bảng/view user đó đang được SELECT (hợp các API đã cấp)
CREATE TABLE IF NOT EXISTS system_access (
  system_code text NOT NULL REFERENCES system(code), obj text NOT NULL, kind text NOT NULL,
  granted_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (system_code, obj));

CREATE TABLE IF NOT EXISTS usage_event (
  ts timestamptz NOT NULL, request_id text, system_code text, client_id text, api_name text,
  status int NOT NULL, code text, ms real, ip text, cache text);
CREATE INDEX IF NOT EXISTS usage_ts ON usage_event (ts);
CREATE INDEX IF NOT EXISTS usage_sys_ts ON usage_event (system_code, ts);
CREATE INDEX IF NOT EXISTS usage_api_ts ON usage_event (api_name, ts);
"""


async def migrate() -> None:
    async with pool.connection() as c:
        await c.execute("SELECT pg_advisory_lock(424242)")
        try:
            await c.execute(SCHEMA)
            # bỏ bước duyệt: bản đang chờ duyệt / bị từ chối từ dữ liệu cũ trở về nháp
            await c.execute("UPDATE api_version SET state = 'draft' WHERE state IN ('in_review', 'rejected')")
        finally:
            await c.execute("SELECT pg_advisory_unlock(424242)")


def _adapt(args: tuple) -> tuple:
    return tuple(Jsonb(a) if isinstance(a, (dict, list)) and not _is_text_list(a) else a for a in args)


def _is_text_list(a: Any) -> bool:
    return isinstance(a, list) and all(isinstance(x, str) for x in a)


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
