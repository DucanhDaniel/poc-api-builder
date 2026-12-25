"""Worker xuất file (disposition=export): deployment riêng, không nhận request HTTP.

  python -m app.export_worker

Mỗi worker chạy tối đa EXPORT_WORKER_CONCURRENCY job cùng lúc; tổng số job chạy cùng lúc của cả cụm = số bản worker ×
con số đó, chọn theo sức StarRocks (bench/RESULTS.md, E6), không theo CPU của worker: worker chỉ chờ SQL.
Khe rảnh lấy job theo chia lượt giữa người dùng (export.next_job): người có ít job đang chạy nhất trước.

Một job (xem app/export.py):
  1. kết nối dapi_runner + EXECUTE AS <người gọi>:  CREATE TABLE dapi_tmp.`<user>@<api>@<job>` AS <SQL của API>
  2. kết nối dapi_exporter:  COUNT(*), INSERT INTO FILES(s3://...) SELECT * FROM bảng tạm, rồi DROP (kể cả khi lỗi)
  3. liệt kê file trên S3 -> job SUCCEEDED; lỗi StarRocks -> FAILED với cùng mã lỗi như khi gọi API (map_db_error).
Hủy: mỗi giây xem cờ hủy của các job đang chạy; có cờ thì KILL QUERY câu đang chạy, bằng đúng tài khoản đang chạy câu
đó (dapi_runner + EXECUTE AS người gọi, hoặc dapi_exporter: tài khoản tự kill được câu của chính nó, không cần quyền
OPERATE), lặp lại tới khi job dừng; xóa bảng tạm + file ghi dở -> CANCELLED.
Việc nền: job đã lấy khỏi hàng đợi mà worker không còn báo sống (worker chết giữa chừng) -> FAILED WORKER_LOST; bảng
tạm sót lại quá EXPORT_TMP_MAX_AGE_SEC -> DROP.
"""

import os
import signal

# Bắt SIGTERM ngay từ đầu, trước các import nặng (~4 s): trong container, process là PID 1 và PID 1 BỎ QUA tín hiệu
# chưa có handler -> pod bị xóa lúc đang khởi động sẽ treo tới hết terminationGracePeriodSeconds rồi bị SIGKILL.
_early_stop = False


def _on_early_stop(signum, frame) -> None:  # noqa: ANN001
    global _early_stop
    _early_stop = True


signal.signal(signal.SIGTERM, _on_early_stop)
signal.signal(signal.SIGINT, _on_early_stop)

os.environ.setdefault("API_STARTUP_LOAD", "false")   # không nạp YAML: job mang sẵn SQL đã dựng

import asyncio  # noqa: E402
import concurrent.futures  # noqa: E402
import logging  # noqa: E402
import socket  # noqa: E402
import time  # noqa: E402

import mysql.connector  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402

from app import export as xp  # noqa: E402
from app import main as core  # noqa: E402

log = logging.getLogger("data_api.export_worker")
logging.getLogger("httpx").setLevel(logging.WARNING)   # mỗi lần liệt kê file trên S3 một dòng: thừa

EXPORTER_LOGIN = {"user": os.getenv("EXPORT_STARROCKS_USER", "dapi_exporter"),
                  "password": os.getenv("DAPI_EXPORTER_PASSWORD", "")}
CONCURRENCY = int(os.getenv("EXPORT_WORKER_CONCURRENCY", "4"))
HEARTBEAT_SEC = 10
STALE_SEC = int(os.getenv("EXPORT_STALE_SEC", "60"))
SWEEP_SEC = int(os.getenv("EXPORT_SWEEP_SEC", "600"))
TMP_MAX_AGE_SEC = int(os.getenv("EXPORT_TMP_MAX_AGE_SEC", "3600"))
DRAIN_SEC = int(os.getenv("EXPORT_DRAIN_SEC", "300"))   # SIGTERM: chờ job đang chạy xong tối đa chừng này giây
WORKER = f"{socket.gethostname()}:{os.getpid()}"
CANCEL_POLL_SEC = 1.0
# Job đang chạy trong worker này: id -> {user, kind ("runner" | "exporter"), cid (connection id đang chạy câu),
# cancelled, by}. Thread chạy job ghi kind/cid trước mỗi câu; vòng theo dõi hủy đọc để KILL QUERY.
RUNNING: dict[str, dict] = {}


class Cancelled(Exception):
    pass


def _connect(login: dict | None = None):
    return mysql.connector.connect(autocommit=True, connection_timeout=10, **{**core.STARROCKS, **(login or {})})


def _run(conn, sql: str | bytes) -> list[tuple]:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return cur.fetchall() if cur.description else []
    finally:
        cur.close()


def _table(job: dict) -> str:
    return f"{xp.TMP_DB}.`{xp.tmp_table(job)}`"


def _drop(job: dict, conn=None) -> None:
    own = conn is None
    try:
        conn = conn or _connect(EXPORTER_LOGIN)
        _run(conn, f"DROP TABLE IF EXISTS {_table(job)} FORCE")
    except Exception as e:  # noqa: BLE001  bảng sót lại: vòng dọn xóa sau
        log.warning("Không xóa được bảng tạm của job %s: %s", job["id"], e)
    finally:
        if own and conn is not None:
            conn.close()


_TEXT_TYPES = ("char", "string", "json", "binary", "array", "map", "struct")
_FLOAT_TYPES = {4: "FLOAT", 5: "DOUBLE"}    # mã kiểu cột của giao thức MySQL (cursor.description)


def _ident(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def _ctas_select(cur, body: bytes, charset: str) -> tuple[bytes, dict[str, str]]:
    """CTAS của StarRocks đổi mọi cột FLOAT/DOUBLE (kể cả trong ARRAY/STRUCT) thành DECIMAL(38,9): mất chữ số
    (1e-10 -> 0) và giá trị ngoài khoảng thành NULL không báo lỗi (bench/RESULTS.md mục 9). Dò kiểu bằng LIMIT 0,
    cột số thực cất trong bảng tạm dưới dạng chữ, exporter đổi lại đúng kiểu khi ghi file. Chữ <-> FLOAT/DOUBLE
    không lệch giá trị nào (đã đo 2 triệu số + giá trị biên). Đừng qua DOUBLE rồi mới về FLOAT: optimizer bỏ phép
    đổi FLOAT->DOUBLE, chữ của FLT_MAX đọc thành DOUBLE lớn hơn FLT_MAX, về FLOAT thành NULL.
    Không có cột số thực: CTAS câu gốc, không bọc."""
    cur.execute(b"SELECT * FROM (\n" + body + b"\n) _dapi_q LIMIT 0")
    cur.fetchall()
    floats = {d[0]: _FLOAT_TYPES[d[1]] for d in cur.description if d[1] in _FLOAT_TYPES}
    if not floats:
        return body, {}
    cols = [f"CAST({_ident(d[0])} AS STRING) AS {_ident(d[0])}" if d[0] in floats
            else _ident(d[0]) for d in cur.description]
    return ("SELECT " + ", ".join(cols)).encode(charset) + b" FROM (\n" + body + b"\n) _dapi_q", floats


def _select_list(conn, table: str, fmt: str, floats: dict[str, str]) -> str:
    """Danh sách cột cho INSERT INTO FILES.

    parquet: như bảng tạm, trừ cột số thực đổi lại về FLOAT/DOUBLE và LARGEINT ghi thành chữ (bộ ghi parquet của
    StarRocks không nhận LARGEINT; số tới 39 chữ số, quá DECIMAL(38)).
    csv (RFC 4180): StarRocks ghi CSV không bao trường (bỏ qua csv.enclose khi xuất) và ghi NULL là \\N, chuỗi có dấu
    phẩy/xuống dòng làm vỡ file. Nên tự dựng: kiểu chữ bọc "..." (dấu " nhân đôi), NULL thành rỗng ("" là chuỗi
    rỗng, phân biệt với NULL), kiểu khác giữ nguyên dạng chữ."""
    out = []
    for name, typ, *_ in _run(conn, f"DESC {table}"):
        c = _ident(name)
        if fmt != "csv":
            if name in floats:
                out.append(f"CAST({c} AS {floats[name]}) AS {c}")
            elif str(typ).lower().startswith("largeint"):
                out.append(f"CAST({c} AS STRING) AS {c}")
            else:
                out.append(c)
            continue
        if name in floats:
            expr = c   # đã là chữ của số
        elif any(t in str(typ).lower() for t in _TEXT_TYPES):
            expr = f"""concat('"', replace(CAST({c} AS STRING), '"', '""'), '"')"""
        else:
            expr = f"CAST({c} AS STRING)"
        out.append(f"IFNULL({expr}, '') AS {c}")
    return ", ".join(out)


def _check(state: dict) -> None:
    if state["cancelled"]:
        raise Cancelled()


def run_sync(job: dict, state: dict) -> tuple[int, dict]:
    """Chạy trong thread. Trả (số dòng, thời gian từng bước ms). Lỗi StarRocks: mysql.connector.Error / ApiError;
    bị hủy: Cancelled (hoặc lỗi "killed" của StarRocks, nơi gọi xét state["cancelled"])."""
    timing: dict[str, float] = {}
    table = _table(job)
    t0 = time.perf_counter()
    exporter = None
    try:
        _check(state)
        c1 = _connect()   # dapi_runner (STARROCKS_USER) -> EXECUTE AS người gọi
        try:
            if core.IMPERSONATE:
                core.execute_as(c1, job["user"])
            state.update(kind="runner", cid=c1.connection_id)
            _run(c1, f"SET query_timeout = {int(job['timeout_sec'])}")
            cur = c1.cursor()
            try:
                body = core.inline_params(job["sql"], core._sql_values(c1, cur, xp.decode_args(job["args"])),
                                          c1.python_charset)
                select, floats = _ctas_select(cur, body, c1.python_charset)
                head = f'CREATE TABLE {table} PROPERTIES ("replication_num" = "{int(xp.TMP_REPLICATION)}") AS\n'
                _check(state)
                cur.execute(head.encode(c1.python_charset) + select)
            finally:
                cur.close()
        finally:
            state.update(kind=None, cid=None)
            c1.close()
        t1 = time.perf_counter()
        timing["ctas_ms"] = round((t1 - t0) * 1000)

        _check(state)
        exporter = _connect(EXPORTER_LOGIN)
        state.update(kind="exporter", cid=exporter.connection_id)
        _run(exporter, f"SET query_timeout = {int(job['timeout_sec'])}")
        rows = int(_run(exporter, f"SELECT COUNT(*) FROM {table}")[0][0])
        cols = _select_list(exporter, table, job["format"], floats)
        _check(state)
        _run(exporter, f"INSERT INTO FILES({xp.files_props(job)}) SELECT {cols} FROM {table}")
        timing["export_ms"] = round((time.perf_counter() - t1) * 1000)
        return rows, timing
    finally:
        state.update(kind=None, cid=None)
        # Bị hủy: kết nối exporter có thể vừa nhận KILL QUERY, xóa bằng kết nối mới
        _drop(job, None if state["cancelled"] else exporter)
        if exporter is not None:
            exporter.close()


def _kill(job: dict, kind: str, cid: int) -> None:
    """KILL QUERY câu đang chạy trên kết nối cid, bằng đúng tài khoản của kết nối đó."""
    conn = None
    try:
        if kind == "runner":
            conn = _connect()
            if core.IMPERSONATE:
                core.execute_as(conn, job["user"])
        else:
            conn = _connect(EXPORTER_LOGIN)
        _run(conn, f"KILL QUERY {int(cid)}")
    except Exception as e:  # noqa: BLE001  câu vừa xong / kết nối đã đóng: lần sau thử lại nếu job còn chạy
        log.info("KILL QUERY %s (%s) của job %s: %s", cid, kind, job["id"], e)
    finally:
        if conn is not None:
            conn.close()


async def cancel_watch_forever() -> None:
    """Mỗi giây: job đang chạy ở worker này có cờ hủy -> KILL QUERY câu đang chạy. Lặp tới khi job dừng (câu kế tiếp
    có thể bắt đầu ngay sau lần kill trước: thread cũng xem cờ trước mỗi câu)."""
    r = xp.redis()
    while True:
        try:
            ids = list(RUNNING)
            if ids:
                flags = await r.mget([xp.K_CANCEL.format(i) for i in ids])
                for job_id, by in zip(ids, flags):
                    st = RUNNING.get(job_id)
                    if by is None or st is None:
                        continue
                    if not st["cancelled"]:
                        log.info("Job %s: %s yêu cầu hủy", job_id, by)
                    st.update(cancelled=True, by=by)
                    kind, cid = st.get("kind"), st.get("cid")
                    if kind and cid:
                        await asyncio.to_thread(_kill, st["job"], kind, cid)
        except Exception:  # noqa: BLE001
            log.exception("Lỗi khi xem cờ hủy")
        await asyncio.sleep(CANCEL_POLL_SEC)


def _error_of(e: BaseException) -> dict:
    if isinstance(e, core.ApiError):
        return e.body.model_dump(exclude_none=True)
    if isinstance(e, mysql.connector.Error):
        return core.map_db_error(e).body.model_dump(exclude_none=True)
    log.exception("Job xuất file lỗi bất ngờ", exc_info=e)
    return {"code": "EXPORT_FAILED", "message": "Export failed"}


async def _heartbeat(job_id: str) -> None:
    r = xp.redis()
    while True:
        try:
            await r.zadd(xp.K_RUNNING, {job_id: time.time()})
        except aioredis.RedisError as e:
            log.warning("Không ghi được nhịp sống của job %s: %s", job_id, e)
        await asyncio.sleep(HEARTBEAT_SEC)


async def _finish(job: dict) -> None:
    await xp.finish(job)


async def handle(job_id: str) -> None:
    r = xp.redis()
    job = await xp.get(job_id)
    if not job or job["status"] != xp.PENDING:
        await r.zrem(xp.K_RUNNING, job_id)
        return
    by = await r.get(xp.K_CANCEL.format(job_id))
    if by is not None:   # hủy đúng lúc worker vừa lấy job khỏi hàng đợi
        xp.mark_cancelled(job, by)
        await _finish(job)
        return
    job.update(status=xp.RUNNING, started_at=xp.now_iso(), worker=WORKER)
    job["timing"]["queue_ms"] = round((time.time() - (job.get("created_ts") or _epoch(job["created_at"]))) * 1000)
    await xp.save(job)
    state = RUNNING[job_id] = {"job": job, "kind": None, "cid": None, "cancelled": False, "by": None}
    hb = asyncio.create_task(_heartbeat(job_id))
    t0 = time.perf_counter()
    try:
        rows, timing = await asyncio.to_thread(run_sync, job, state)
        files = await xp.list_objects(xp.prefix(job))
        job.update(status=xp.SUCCEEDED, rows=rows, files=files, bytes=sum(f["size"] for f in files))
        job["timing"].update(timing)
        log.info("Job %s (%s, %s) xong: %d dòng, %d file, %d byte, %.1f s", job_id, job["api"], job["user"], rows,
                 len(files), job["bytes"], time.perf_counter() - t0)
    except Exception as e:  # noqa: BLE001
        if state["cancelled"]:
            xp.mark_cancelled(job, state["by"])
            try:
                n = await xp.delete_objects(xp.prefix(job))   # file INSERT INTO FILES đã ghi dở
                if n:
                    log.info("Job %s: xóa %d file ghi dở", job_id, n)
            except Exception as e2:  # noqa: BLE001  file sót: luật vòng đời của bucket xóa sau 1 ngày
                log.warning("Job %s: không xóa được file ghi dở: %s", job_id, e2)
            log.info("Job %s (%s, %s) đã hủy sau %.1f s", job_id, job["api"], job["user"], time.perf_counter() - t0)
        else:
            job.update(status=xp.FAILED, error=_error_of(e))
            log.warning("Job %s (%s, %s) lỗi: %s", job_id, job["api"], job["user"], job["error"]["code"])
    finally:
        hb.cancel()
        RUNNING.pop(job_id, None)
        job["timing"]["run_ms"] = round((time.perf_counter() - t0) * 1000)
        try:
            await _finish(job)
        except aioredis.RedisError as e:
            log.error("Không ghi được kết quả job %s: %s", job_id, e)


def _epoch(iso: str) -> float:
    import datetime as dt
    return dt.datetime.fromisoformat(iso).timestamp()


async def slot(n: int, stop: asyncio.Event) -> None:
    """Khe chạy job: lấy job theo chia lượt; không có thì chờ token đánh thức (job mới) tối đa 2 giây rồi hỏi lại.
    Có lệnh dừng (SIGTERM) thì thôi lấy job mới; job đang chạy vẫn chạy tới xong."""
    r = xp.redis()
    while not stop.is_set():
        try:
            job_id = await xp.next_job()
            if job_id is None:
                await r.brpop([xp.K_WAKE], timeout=2)
                continue
        except aioredis.RedisError as e:
            log.warning("Slot %d: Redis lỗi (%s), thử lại", n, e)
            await asyncio.sleep(2)
            continue
        await handle(job_id)


async def recover_forever() -> None:
    """Job đã lấy khỏi hàng đợi mà không worker nào báo sống quá STALE_SEC: worker đã chết giữa chừng (kể cả ngay sau
    khi lấy, job còn PENDING) -> FAILED, dọn bảng tạm."""
    r = xp.redis()
    while True:
        try:
            for job_id in await r.zrangebyscore(xp.K_RUNNING, 0, time.time() - STALE_SEC):
                job = await xp.get(job_id)
                await r.zrem(xp.K_RUNNING, job_id)
                if not job or job["status"] not in (xp.PENDING, xp.RUNNING):
                    continue
                await asyncio.to_thread(_drop, job)
                job.update(status=xp.FAILED, error={"code": "WORKER_LOST", "message": "The export worker stopped "
                                                    "while running this job", "hint": "Run the export again"})
                await _finish(job)
                log.warning("Job %s: worker %s mất tích, đánh dấu FAILED", job_id, job.get("worker"))
        except Exception:  # noqa: BLE001
            log.exception("Lỗi khi dọn job mồ côi")
        await asyncio.sleep(30)


def sweep_sync() -> int:
    """Bảng tạm cũ hơn TMP_MAX_AGE_SEC (job lỗi giữa chừng mà không xóa được) -> DROP."""
    conn = _connect(EXPORTER_LOGIN)
    try:
        rows = _run(conn, f"SELECT TABLE_NAME FROM information_schema.tables WHERE TABLE_SCHEMA = '{xp.TMP_DB}' "
                          f"AND CREATE_TIME < NOW() - INTERVAL {int(TMP_MAX_AGE_SEC)} SECOND")
        for (name,) in rows:
            name = name.decode() if isinstance(name, (bytes, bytearray)) else name
            _run(conn, f"DROP TABLE IF EXISTS {xp.TMP_DB}.`{name.replace('`', '``')}` FORCE")
        return len(rows)
    finally:
        conn.close()


async def sweep_forever() -> None:
    while True:
        try:
            n = await asyncio.to_thread(sweep_sync)
            if n:
                log.info("Đã xóa %d bảng tạm sót lại trong %s", n, xp.TMP_DB)
        except Exception as e:  # noqa: BLE001
            log.warning("Không dọn được %s: %s", xp.TMP_DB, e)
        await asyncio.sleep(SWEEP_SEC)


async def main() -> None:
    if not EXPORTER_LOGIN["password"] and EXPORTER_LOGIN["user"] != "root":
        raise SystemExit("Thiếu DAPI_EXPORTER_PASSWORD")
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY + 4))
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:   # Windows
            pass
    if _early_stop:                   # SIGTERM tới trong lúc import
        stop.set()
    slots = [asyncio.create_task(slot(i, stop)) for i in range(CONCURRENCY)]
    # Vòng theo dõi hủy + nhịp sống của từng job vẫn chạy trong lúc chờ job dở chạy xong
    tasks = [asyncio.create_task(recover_forever()), asyncio.create_task(sweep_forever()),
             asyncio.create_task(cancel_watch_forever())]
    log.info("Worker %s: %d slot, StarRocks %s:%s, chạy SQL bằng %s%s, ghi file bằng %s, S3 %s (StarRocks ghi qua %s)",
             WORKER, CONCURRENCY, core.STARROCKS["host"], core.STARROCKS["port"], core.STARROCKS["user"],
             " + EXECUTE AS người gọi" if core.IMPERSONATE else "", EXPORTER_LOGIN["user"], xp.S3_ENDPOINT,
             xp.S3_ENDPOINT_FOR_STARROCKS)
    await stop.wait()
    # Tắt êm (k8s scale xuống, cập nhật bản mới): không lấy job mới, chờ job đang chạy xong tối đa DRAIN_SEC.
    # terminationGracePeriodSeconds của pod phải lớn hơn DRAIN_SEC. Quá hạn mà job chưa xong thì bỏ: job đó
    # thành FAILED WORKER_LOST sau STALE_SEC (recover_forever của worker khác), bảng tạm được dọn sau.
    busy = [j for j in RUNNING]
    log.info("Worker %s nhận lệnh dừng: thôi lấy job mới, chờ %d job đang chạy (tối đa %d s)%s", WORKER, len(busy),
             DRAIN_SEC, f": {', '.join(busy)}" if busy else "")
    _, pending = await asyncio.wait(slots, timeout=DRAIN_SEC)
    if pending:
        log.warning("Worker %s: hết %d s chờ, bỏ %d job: %s", WORKER, DRAIN_SEC, len(RUNNING), ", ".join(RUNNING))
    else:
        log.info("Worker %s: không còn job đang chạy, dừng", WORKER)
    for t in [*pending, *tasks]:
        t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
