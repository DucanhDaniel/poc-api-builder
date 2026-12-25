"""Quyền đọc dữ liệu của API: chạy bằng danh tính ai, đọc được gì, ai chịu trách nhiệm.

  Lúc soạn/đăng  SQL chạy bằng DANH TÍNH NGƯỜI DÙNG: token Keycloak (portal giữ trong phiên, hoặc SSA chuyển sang
                 qua header Authorization) đăng nhập StarRocks như user JWT cùng tên. StarRocks tự cưỡng chế quyền
                 của người đó: không đọc được thì không chạy thử được, không đăng được.
  Lúc phục vụ    Người gọi là NGƯỜI DÙNG. Data API chạy bằng MỘT tài khoản dapi_runner + EXECUTE AS <người dùng>, nên
                 StarRocks/Ranger kiểm đúng quyền của người đó. Admin duyệt phiếu yêu cầu thì DAPI cấp cho người đó
                 SELECT trên các bảng/view trong SQL của API được duyệt (hợp mọi API đã cấp), và cho dapi_runner
                 IMPERSONATE người đó. Bảng của một API chốt lúc đăng, sau khi người đăng chạy thử thành công bằng
                 quyền của mình.
  Định kỳ        Nhóm sở hữu (nhóm LDAP) còn đọc được các bảng đó không: chạy thử LIMIT 0 bằng danh tính chỉ mang
                 quyền của nhóm. Mất quyền thì cảnh báo, yêu cầu chuyển chủ sở hữu; KHÔNG tự cắt API.

Hai cách cưỡng chế (settings.ACCESS_BACKEND):
  native  GRANT/REVOKE của StarRocks. Nhóm = role grp_<nhóm>; dò quyền nhóm: dapi_probe SET ROLE grp_<nhóm>.
  ranger  FE chạy access_control=ranger, mọi quyền là policy Ranger (dịch vụ "starrocks"). User LDAP đăng nhập qua
          security integration dapi_jwt, nhóm lấy từ LDAP (group provider). Quyền DAPI cấp là policy
          "dapi: <catalog>.<db>.<đối tượng>" ghi qua REST: MỘT policy cho mỗi đối tượng, mỗi người dùng một item,
          mức ưu tiên Override (Ranger không cho hai policy cùng resource cùng mức; policy nền của người quản trị dữ
          liệu ở mức Normal); và policy "dapi: impersonate" (resource user = những người đã được cấp, item dapi_runner).
          Dò quyền nhóm: user dapi_probe_<nhóm>, thuộc đúng nhóm đó (group provider file của FE).
EXECUTE AS chỉ nhận user đã có trong StarRocks (user ảo của security integration không được). Môi trường thật mỗi
người đã có tài khoản StarRocks riêng (OIDC với FreeIPA) do nền tảng tạo; PoC: deploy/starrocks/init/05-dapi-identity.sql.
DAPI KHÔNG tạo user: chưa có tài khoản thì không duyệt được (409 NO_DB_ACCOUNT).
"""

import logging
import os
import re
import tempfile
from typing import Optional

import httpx
import mysql.connector

from app import main as core

from . import audit, db
from . import settings as S

log = logging.getLogger("dapi.access")

# Plugin OIDC của Connector/Python chỉ gửi token qua kênh TLS: StarRocks bật TLS ở 9030 (deploy/starrocks/tls-start.sh),
# client kiểm chứng chỉ bằng CA của PoC (STARROCKS_SSL_CA).
_SR = dict(host=core.STARROCKS["host"], port=core.STARROCKS["port"], connection_timeout=5, autocommit=True,
           **core.STARROCKS_TLS)
_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class IdentityError(Exception):
    """Không đăng nhập được StarRocks bằng danh tính người dùng (chưa có user, token hết hạn...)."""


# --------------------------------------------------------------------------- danh tính người dùng


def user_runner(username: str, token: str) -> core.DirectStarRocks:
    """Chạy SQL bằng chính người dùng: user JWT của StarRocks, token ghi ra file tạm 0600 (plugin chỉ đọc token
    từ file) và xóa ngay sau khi đăng nhập."""
    if not core.STARROCKS_TLS:
        raise IdentityError("STARROCKS_SSL_CA is not set; user tokens are never sent to StarRocks over an unencrypted connection")
    if not token:
        raise IdentityError(f"Session for {username} has no access token. Sign in again.")

    def connect():
        fd, path = tempfile.mkstemp(prefix="sr-tok-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(token)
            try:
                return mysql.connector.connect(user=username, auth_plugin="authentication_openid_connect_client",
                                               openid_token_file=path, use_pure=True, **_SR)
            except mysql.connector.Error as e:
                if getattr(e, "errno", None) in (1045, 1251) or "Access denied for user" in str(e):
                    raise IdentityError(
                        f"StarRocks rejected the login for {username}: no matching JWT user, expired token "
                        f"or missing 'starrocks' audience. {str(e)[:200]}") from None
                raise
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    return core.DirectStarRocks(connect, label=username)


def _service(user: str, password: str, role: Optional[str] = None) -> core.DirectStarRocks:
    return core.DirectStarRocks(lambda: mysql.connector.connect(user=user, password=password, use_pure=True, **_SR),
                                role=role, label=user)


# --------------------------------------------------------------------------- nhóm sở hữu


def group_role(group: str) -> str:
    return S.GROUP_ROLE_PREFIX + group.replace("-", "_").replace(".", "_").lower()


def valid_group(group: str) -> bool:
    return bool(_GROUP_RE.match(group or ""))


def ranger_mode() -> bool:
    return S.ACCESS_BACKEND == "ranger"


def probe_user(group: str) -> str:
    """Ranger: user dò quyền của nhóm (data-engineers -> dapi_probe_data_engineers), khớp deploy/starrocks/tls-start.sh."""
    return S.PROBE_USER_PREFIX + group.replace("-", "_").replace(".", "_").lower()


def group_runner(group: str) -> core.DirectStarRocks:
    """Danh tính chỉ mang quyền của nhóm `group`."""
    if ranger_mode():
        return _service(probe_user(group), S.PROBE_PASSWORD)
    return _service(S.PROBE_USER, S.PROBE_PASSWORD, role=group_role(group))


def probe_as_group(spec: dict, group: str) -> Optional[str]:
    """Nhóm `group` còn chạy được SQL của API không (LIMIT 0). None = được; chuỗi = lý do."""
    if not valid_group(group):
        return f"Invalid group name: {group!r}"
    try:
        core.probe_sql(core.build_api(core.ApiSpec.model_validate(spec)), group_runner(group))
        return None
    except core.ApiDefinitionError as e:  # không đủ quyền, nhóm chưa có danh tính dò quyền, SQL lỗi
        return str(e)
    except core.ApiError as e:            # không đăng nhập được bằng user dò quyền của nhóm
        return f"{e.body.code}: {e.body.message}"


_VIEW_CHECK: Optional[bool] = None


def views_enforced() -> bool:
    """StarRocks có kiểm SELECT trên view khi chạy với Ranger không (xem settings.RANGER_VIEW_CHECK)."""
    global _VIEW_CHECK
    if not ranger_mode() or S.RANGER_VIEW_CHECK == "true":
        return True
    if S.RANGER_VIEW_CHECK == "false":
        return False
    if _VIEW_CHECK is None:
        v = _grantor().run("SELECT current_version()", None, 30, prepared=False)[1][0][0]
        v = v.decode() if isinstance(v, (bytes, bytearray)) else str(v)
        m = re.match(r"(\d+)\.(\d+)\.(\d+)", v)
        major, minor, patch = (int(x) for x in m.groups()) if m else (0, 0, 0)
        _VIEW_CHECK = (major, minor) > (4, 1) or (major, minor) == (4, 1) and patch >= 6 or \
            (major, minor) == (4, 0) and patch >= 16
        if not _VIEW_CHECK:
            log.warning("StarRocks %s + Ranger không kiểm quyền SELECT trên view: DAPI từ chối đăng API đọc view", v)
    return _VIEW_CHECK


# --------------------------------------------------------------------------- bảng/view mà API đọc


def _kind(grantor: core.DirectStarRocks, obj: str) -> str:
    """TABLE / VIEW / MATERIALIZED VIEW: StarRocks cấp quyền theo đúng loại đối tượng."""
    catalog, dbname, name = obj.split(".")
    if catalog != "default_catalog":
        return "TABLE"
    # SHOW FULL TABLES, không dùng information_schema: user đăng nhập qua security integration (user "ảo" của JWT)
    # đọc information_schema.tables/views ra RỖNG trên StarRocks 3.5.15 + Ranger, kể cả bảng có quyền.
    like = name.replace("\\", "\\\\").replace("'", "''")
    rows = grantor.run(f"SHOW FULL TABLES FROM `{dbname}` LIKE '{like}'", None, 30, prepared=False)[1]
    dec = lambda v: v.decode() if isinstance(v, (bytes, bytearray)) else str(v)
    t = next((dec(r[1]) for r in rows if dec(r[0]) == name), None)
    if t is None:
        if ranger_mode():   # không đoán: đoán sai view thành bảng thì lọt chốt chặn view (views_enforced)
            raise core.ApiDefinitionError(f"{obj} is not visible to the current identity")
        t = "BASE TABLE"
    return {"VIEW": "VIEW", "MATERIALIZED VIEW": "MATERIALIZED VIEW"}.get(t.upper(), "TABLE")


def _grantor() -> core.DirectStarRocks:
    return _service(S.GRANTOR_USER, S.GRANTOR_PASSWORD)


async def current_objects(name: str) -> dict[str, str]:
    return {r["obj"]: r["kind"] for r in await db.fetch("SELECT obj, kind FROM api_access WHERE api_name = %s", name)}


async def kinds_of(objects: list[str], runner: Optional[core.DirectStarRocks] = None) -> dict[str, str]:
    """runner: danh tính đọc information_schema. Với Ranger, information_schema chỉ hiện đối tượng mà danh tính có
    quyền, nên lúc đăng dùng danh tính người đăng (dapi_grantor không có quyền dữ liệu nào)."""
    g = runner or _grantor()
    return {o: await _run(_kind, g, o) for o in objects}


async def set_api_objects(name: str, objects: dict[str, str], actor: str) -> None:
    """Ghi lại các bảng/view mà bản đang phục vụ của API đọc (chốt lúc đăng, sau khi người đăng chạy thử được)."""
    have = await current_objects(name)
    if set(have) == set(objects):
        return
    async with db.transaction() as c:
        await db.execute("DELETE FROM api_access WHERE api_name = %s AND NOT (obj = ANY(%s))", name, list(objects),
                         conn=c)
        for obj, kind in objects.items():
            await db.execute("INSERT INTO api_access (api_name, obj, kind, granted_by) VALUES (%s, %s, %s, %s) "
                             "ON CONFLICT (api_name, obj) DO NOTHING", name, obj, kind, actor, conn=c)
    await audit.write(actor, "api.objects_set", "api", name, {"from": sorted(have), "to": sorted(objects)})


async def drop_api_objects(name: str) -> None:
    await db.execute("DELETE FROM api_access WHERE api_name = %s", name)


# --------------------------------------------------------------------------- quyền của người dùng gọi API


def _privilege_sql(obj: str, kind: str, grantee: str, revoke: bool) -> list[str]:
    catalog, dbname, name = obj.split(".")
    verb, prep = ("REVOKE", "FROM") if revoke else ("GRANT", "TO")
    stmt = f"{verb} SELECT ON {kind} `{dbname}`.`{name}` {prep} {grantee}"
    return [f"SET CATALOG `{catalog}`", stmt, "SET CATALOG default_catalog"]


def _exec_many(statements: list[str]) -> None:
    """Chạy nhiều câu trên CÙNG một kết nối (SET CATALOG phải cùng phiên với GRANT)."""
    def connect_and_run():
        conn = mysql.connector.connect(user=S.GRANTOR_USER, password=S.GRANTOR_PASSWORD, use_pure=True, **_SR)
        try:
            cur = conn.cursor()
            try:
                for st in statements:
                    cur.execute(st)
            finally:
                cur.close()
        finally:
            conn.close()
    try:
        connect_and_run()
    except mysql.connector.Error as e:
        raise core.map_db_error(e) from e


def _catalogs(objs) -> set[str]:
    return {o.split(".")[0] for o in objs if not o.startswith("default_catalog.")}


def valid_username(username: str) -> bool:
    return bool(core.USERNAME_RE.match(username or ""))


def runner_as(username: str) -> core.DirectStarRocks:
    """Chạy đúng như Data API chạy cho người dùng `username`: dapi_runner + EXECUTE AS (kết nối riêng, không pool)."""
    def connect():
        conn = mysql.connector.connect(user=S.RUNNER_USER, password=core.STARROCKS["password"], use_pure=True, **_SR)
        try:
            core.execute_as(conn, username)
        except Exception:
            conn.close()
            raise
        return conn
    return core.DirectStarRocks(connect, label=f"{S.RUNNER_USER} as {username}")


async def user_desired(username: str) -> dict[str, str]:
    """Quyền người dùng phải có (do DAPI cấp): bảng/view của mọi API đang đăng đã duyệt cho người đó."""
    rows = await db.fetch("SELECT DISTINCT x.obj, x.kind FROM user_grant g JOIN api a ON a.name = g.api_name "
                          "JOIN api_access x ON x.api_name = a.name WHERE g.username = %s "
                          "AND a.status = 'published'", username)
    return {r["obj"]: r["kind"] for r in rows}


def _check_db_account(username: str) -> None:
    """Người dùng phải có tài khoản StarRocks riêng (EXECUTE AS cần user thật). DAPI chỉ kiểm, không tạo."""
    try:
        conn = mysql.connector.connect(user=S.GRANTOR_USER, password=S.GRANTOR_PASSWORD, use_pure=True, **_SR)
    except mysql.connector.Error as e:
        raise core.map_db_error(e) from e
    try:
        cur = conn.cursor()
        try:
            cur.execute(f"SHOW AUTHENTICATION FOR '{username}'@'%'")
            cur.fetchall()
        finally:
            cur.close()
    except mysql.connector.Error as e:
        if "cannot find user" in str(e).lower():
            raise core.ApiError(409, "NO_DB_ACCOUNT", f"{username} has no StarRocks account, so the Data API cannot "
                                                      "run queries as them. Ask the platform team to create it first.") from e
        raise core.map_db_error(e) from e
    finally:
        conn.close()


async def sync_user(username: str, actor: str, extra: Optional[dict[str, str]] = None) -> dict:
    """Đưa quyền DAPI cấp cho `username` về đúng user_desired (+ extra: bảng của bản API sắp lên, cấp TRƯỚC khi
    Data API nạp bản mới để không có khoảnh khắc thiếu quyền). Còn ít nhất một API: người đó phải có tài khoản
    StarRocks + dapi_runner impersonate được; hết API: thu SELECT và impersonate (tài khoản không đụng tới).
    native: GRANT/REVOKE; ranger: policy Ranger."""
    if not valid_username(username):
        raise core.ApiError(400, "INVALID_USER", f"Invalid user name: {username!r}")
    grantee = f"USER '{username}'@'%'"
    runner = f"USER '{S.RUNNER_USER}'@'%'"
    want = {**await user_desired(username), **(extra or {})}
    have = {r["obj"]: r["kind"] for r in await db.fetch("SELECT obj, kind FROM user_access WHERE username = %s",
                                                         username)}
    add = {o: k for o, k in want.items() if o not in have}
    drop = {o: k for o, k in have.items() if o not in want}
    if want:
        await _run(_check_db_account, username)
    stmts: list[str] = []
    if ranger_mode():
        await _ranger_sync_objects(username, want, set(want) | set(have))
        await _ranger_sync_impersonate(username, bool(want))
    else:
        stmts += [f"GRANT USAGE ON CATALOG `{c}` TO {grantee}" for c in _catalogs(add) - _catalogs(have)]
        for o, k in add.items():
            stmts += _privilege_sql(o, k, grantee, revoke=False)
        for o, k in drop.items():
            stmts += _privilege_sql(o, k, grantee, revoke=True)
        stmts += [f"REVOKE USAGE ON CATALOG `{c}` FROM {grantee}" for c in _catalogs(drop) - _catalogs(want)]
        if want:
            stmts.append(f"GRANT IMPERSONATE ON USER '{username}'@'%' TO {runner}")
        elif have:
            stmts.append(f"REVOKE IMPERSONATE ON USER '{username}'@'%' FROM {runner}")
        if stmts:
            await _run(_exec_many, stmts)
    async with db.transaction() as c:
        if drop:
            await db.execute("DELETE FROM user_access WHERE username = %s AND obj = ANY(%s)", username, list(drop),
                             conn=c)
        for o, k in add.items():
            await db.execute("INSERT INTO user_access (username, obj, kind) VALUES (%s, %s, %s) "
                             "ON CONFLICT DO NOTHING", username, o, k, conn=c)
    if add or drop:
        await audit.write(actor, "user.db_access_synced", "user", username,
                          {"granted": sorted(add), "revoked": sorted(drop), "impersonate": bool(want)})
    return {"user": username, "granted": sorted(add), "revoked": sorted(drop)}


async def users_of(name: str) -> list[str]:
    return [r["username"] for r in await db.fetch(
        "SELECT username FROM user_grant WHERE api_name = %s ORDER BY username", name)]


async def sync_users(usernames, actor: str, extra: Optional[dict[str, str]] = None) -> None:
    for u in usernames:
        await sync_user(u, actor, extra)


# --------------------------------------------------------------------------- policy Ranger (ACCESS_BACKEND=ranger)


def policy_name(obj: str) -> str:
    return f"dapi: {obj}"


IMPERSONATE_POLICY = "dapi: impersonate API callers"


async def _ranger_sync_objects(username: str, want: dict[str, str], touched: set[str]) -> None:
    """Dựng lại policy "dapi: <obj>" của từng đối tượng bị ảnh hưởng: item cho mọi người dùng đang giữ đối tượng đó
    (người khác theo user_access, `username` theo want). Policy không còn ai thì xóa. So với bản đang có trên Ranger,
    khác mới ghi: chạy lại nhiều lần được, và sửa tay trên Ranger bị đưa về đúng."""
    from . import ranger as R

    if not touched:
        return
    rows = await db.fetch("SELECT username, obj, kind FROM user_access WHERE obj = ANY(%s) AND username <> %s",
                          list(touched), username)
    holders: dict[str, set[str]] = {o: set() for o in touched}
    kinds = {r["obj"]: r["kind"] for r in rows}
    for r in rows:
        holders[r["obj"]].add(r["username"])
    for o, k in want.items():
        holders[o].add(username)
        kinds[o] = k
    kinds.update({r["obj"]: r["kind"] for r in await db.fetch(
        "SELECT obj, kind FROM user_access WHERE username = %s AND obj = ANY(%s)", username, list(touched))
        if r["obj"] not in kinds})
    # API (đang đăng, đã cấp) của từng người đọc đối tượng: để mô tả + nhãn policy dễ đọc trên Ranger / SSA
    apis = await db.fetch("SELECT g.username, x.obj, g.api_name FROM user_grant g JOIN api a ON a.name = g.api_name "
                          "AND a.status = 'published' JOIN api_access x ON x.api_name = a.name WHERE x.obj = ANY(%s)",
                          list(touched))
    via: dict[tuple[str, str], set[str]] = {}
    for r in apis:
        via.setdefault((r["username"], r["obj"]), set()).add(r["api_name"])
    try:
        async with R.client() as c:
            for u in sorted({u for h in holders.values() for u in h}):
                await R.ensure_user(c, u, f"SSA user {u} (Data API caller)")
            for obj in sorted(touched):
                have = await R.get_policy(c, policy_name(obj))
                users = sorted(holders[obj])
                if not users:
                    if have:
                        await R.delete_policy(c, have["id"])
                    continue
                body = _policy_body(obj, kinds.get(obj, "TABLE"), users, via)
                if have is None or not R.same_policy(have, body) or have.get("policyPriority") != 1:
                    await R.upsert_policy(c, body)
    except (R.RangerError, httpx.HTTPError) as e:
        raise core.ApiError(502, "RANGER_UNAVAILABLE", f"Could not write Ranger policy: {str(e)[:300]}") from e


def _policy_body(obj: str, kind: str, users: list[str], via: dict[tuple[str, str], set[str]]) -> dict:
    from . import ranger as R

    catalog, dbname, name = obj.split(".")
    res_kind = R.RESOURCE_OF_KIND.get(kind, "table")
    resources = {"catalog": {"values": [catalog]}, "database": {"values": [dbname]}, res_kind: {"values": [name]}}
    if res_kind == "table":   # StarRocks + Ranger kiểm quyền theo từng cột được quét
        resources["column"] = {"values": ["*"]}
    parts, labels = [], {R.LABEL}
    for u in users:
        a = sorted(via.get((u, obj), set()))
        parts.append(u + (f" via {', '.join(a)}" if a else ""))
        labels.update(f"dapi-api:{x}" for x in a)
    return {
        "service": R.SERVICE, "name": policy_name(obj), "policyPriority": 1, "isEnabled": True, "isAuditEnabled": True,
        "description": (f"Data API Platform: users approved to call APIs that read {obj}. " + "; ".join(parts) +
                        ". Managed by DAPI from approved access requests in SSA. Do not edit manually.")[:1000],
        "policyLabels": sorted(labels),
        "resources": resources,
        "policyItems": [{"users": [u], "accesses": [{"type": "select", "isAllowed": True}]} for u in users],
    }


async def _ranger_sync_impersonate(username: str, keep: bool) -> None:
    """Policy "dapi: impersonate API callers": dapi_runner được EXECUTE AS đúng những người còn ít nhất một API."""
    from . import ranger as R

    users = {r["username"] for r in await db.fetch("SELECT DISTINCT username FROM user_access WHERE username <> %s",
                                                   username)}
    if keep:
        users.add(username)
    try:
        async with R.client() as c:
            have = await R.get_policy(c, IMPERSONATE_POLICY)
            if not users:
                if have:
                    await R.delete_policy(c, have["id"])
                return
            await R.ensure_user(c, S.RUNNER_USER, "DAPI Data API runner: EXECUTE AS approved API callers")
            body = {"service": R.SERVICE, "name": IMPERSONATE_POLICY, "isEnabled": True, "isAuditEnabled": True,
                    "description": "Data API Platform: the Data API account runs each API call as the calling user "
                                   "(EXECUTE AS). Users are added when an access request is approved in SSA. "
                                   "Managed by DAPI. Do not edit manually.",
                    "policyLabels": [R.LABEL], "resources": {"user": {"values": sorted(users)}},
                    "policyItems": [{"users": [S.RUNNER_USER],
                                     "accesses": [{"type": "impersonate", "isAllowed": True}]}]}
            if have is None or not R.same_policy(have, body):
                await R.upsert_policy(c, body)
    except (R.RangerError, httpx.HTTPError) as e:
        raise core.ApiError(502, "RANGER_UNAVAILABLE", f"Could not write Ranger policy: {str(e)[:300]}") from e


async def _run(fn, *args):
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(fn, *args)
