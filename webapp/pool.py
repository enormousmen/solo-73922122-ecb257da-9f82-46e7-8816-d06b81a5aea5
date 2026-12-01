"""两条共享物理连接 + 事务池式借还 + 连接级 PREPARE 缓存。

设计要点：
- 只有两条物理连接（slot 1/2），每次请求借一条、用完即还；
  逻辑会话不占用连接，因此换连接后会话登记仍然有效。
- PREPARE 的语句对象挂在物理连接上；每条连接最多保留
  MAX_PREPARED_PER_CONNECTION 条，超出时按 LRU 逐出并 DEALLOCATE。
- 预备语句名由查询定义哈希而来，不同逻辑会话绑定同一查询时
  在同一条物理连接上共享同一条预备语句。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import psycopg
from psycopg import sql

log = logging.getLogger("ledger.pool")

MAX_PREPARED_PER_CONNECTION = 2
LEASE_TIMEOUT = 3.0
CONNECT_TIMEOUT = 5.0


def _now() -> str:
    return datetime.now(UTC).astimezone().strftime("%H:%M:%S")


class PoolError(Exception):
    status = 500
    code = "pool_error"

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail


class ConnectionBusy(PoolError):
    status = 409
    code = "connection_busy"


class SlotUnknown(PoolError):
    status = 404
    code = "slot_unknown"


class ReconnectFailed(PoolError):
    status = 502
    code = "reconnect_failed"


class ConnectionDead(PoolError):
    status = 503
    code = "connection_dead"


class SqlExecutionError(PoolError):
    status = 400
    code = "sql_error"


@dataclass
class PhysicalSlot:
    slot: int
    dsn: str
    conn: psycopg.Connection | None = None
    pid: int | None = None
    generation: int = 0
    lease: threading.Lock = field(default_factory=threading.Lock)
    cache_lock: threading.Lock = field(default_factory=threading.Lock)
    prepared: OrderedDict[str, float] = field(default_factory=OrderedDict)
    connected_at: str | None = None
    last_reconnect: dict | None = None
    last_error: str | None = None

    def snapshot(self) -> dict:
        with self.cache_lock:
            prepared = list(self.prepared.keys())
        busy = self.lease.locked()
        return {
            "slot": self.slot,
            "connected": self.conn is not None and not bool(self.conn.closed),
            "pid": self.pid,
            "busy": busy,
            "generation": self.generation,
            "prepared": prepared,
            "prepared_count": len(prepared),
            "max_prepared": MAX_PREPARED_PER_CONNECTION,
            "connected_at": self.connected_at,
            "last_reconnect": self.last_reconnect,
            "last_error": self.last_error,
        }


def _safe_close(conn: psycopg.Connection, slot: int) -> None:
    """关闭连接仅用于释放资源，失败时记日志而不是吞掉。"""
    try:
        conn.close()
    except Exception:
        log.warning("slot %d: closing connection failed", slot, exc_info=True)


class ConnectionPool:
    def __init__(
        self, dsn: str, *, connect_fn: Callable[[], psycopg.Connection] | None = None
    ):
        self.dsn = dsn
        self._connect_fn = connect_fn or self._default_connect
        self.slots = {
            1: PhysicalSlot(slot=1, dsn=dsn),
            2: PhysicalSlot(slot=2, dsn=dsn),
        }
        self._connect_all()

    # ---- connection lifecycle -------------------------------------------------
    def _default_connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self.dsn,
            autocommit=True,
            prepare_threshold=None,
            connect_timeout=CONNECT_TIMEOUT,
            application_name=f"ledger-drill-{threading.get_ident()}",
        )

    def _attach(self, slot: PhysicalSlot, conn: psycopg.Connection) -> None:
        pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
        slot.conn = conn
        slot.pid = pid
        slot.generation += 1
        slot.connected_at = _now()
        slot.last_error = None
        with slot.cache_lock:
            slot.prepared.clear()

    def _connect_all(self) -> None:
        for slot in self.slots.values():
            for attempt in range(1, 31):
                try:
                    conn = self._connect_fn()
                    self._attach(slot, conn)
                    log.info("slot %d connected, backend pid=%s", slot.slot, slot.pid)
                    break
                except psycopg.Error as exc:
                    slot.last_error = f"{type(exc).__name__}: {exc}"
                    log.warning(
                        "slot %d connect attempt %d failed: %s", slot.slot, attempt, exc
                    )
                    time.sleep(1.0)
            else:
                raise PoolError(
                    "数据库连接失败，请检查数据库是否就绪", detail=slot.last_error
                )

    def _slot(self, slot: int) -> PhysicalSlot:
        if slot not in self.slots:
            raise SlotUnknown(f"不存在的物理连接编号: {slot}")
        return self.slots[slot]

    def _acquire(self, slot: int | str, timeout: float = LEASE_TIMEOUT) -> PhysicalSlot:
        """借出一条物理连接；slot 为 1/2/'auto'。"""
        deadline = time.monotonic() + timeout
        if slot in ("auto", None):
            # 优先挑空闲连接；都忙则轮询等待。
            while True:
                for candidate in self.slots.values():
                    if candidate.lease.acquire(blocking=False):
                        return candidate
                if time.monotonic() >= deadline:
                    raise ConnectionBusy(
                        "两条物理连接都在使用中，请稍后重试或换一条连接"
                    )
                time.sleep(0.05)
        target = self._slot(int(slot))
        remaining = max(0.0, deadline - time.monotonic())
        if not target.lease.acquire(timeout=remaining):
            raise ConnectionBusy(
                f"物理连接 #{target.slot} 正被其他请求占用，请稍后重试或换一条连接"
            )
        return target

    def _release(self, slot: PhysicalSlot) -> None:
        if slot.lease.locked():
            slot.lease.release()

    # ---- query execution -----------------------------------------------------
    def execute(self, slot: int | str, query, param: int) -> dict:
        started = time.monotonic()
        pslot = self._acquire(slot)
        try:
            return self._execute_on(pslot, query, param, started)
        finally:
            self._release(pslot)

    def _execute_on(
        self, pslot: PhysicalSlot, query, param: int, started: float
    ) -> dict:
        conn = pslot.conn
        if conn is None or conn.closed:
            pslot.last_error = "连接已断开"
            raise ConnectionDead(
                f"物理连接 #{pslot.slot} 已断开，请先在页面重连该空闲连接"
            )
        try:
            pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            pslot.last_error = f"{type(exc).__name__}: {exc}"
            raise ConnectionDead(
                f"物理连接 #{pslot.slot} 不可用，请先在页面重连该空闲连接"
            ) from exc

        statement_name = query.statement_name
        did_prepare = False
        evicted: list[str] = []
        reprepared = False

        try:
            did_prepare, evicted = self._ensure_prepared(pslot, query)
        except psycopg.Error as exc:
            pslot.last_error = f"PREPARE 失败: {exc}"
            raise SqlExecutionError("预备语句创建失败", detail=str(exc)) from exc

        try:
            with conn.transaction():
                cur = conn.execute(
                    sql.SQL("EXECUTE {} ({})").format(
                        sql.Identifier(statement_name), sql.Literal(param)
                    )
                )
                columns = [d.name for d in cur.description] if cur.description else []
                rows = cur.fetchall()
        except psycopg.errors.InvalidSqlStatementName:
            # 缓存与实际不一致（例如连接被外部重置过）：失效后重建一次。
            self._forget(pslot, statement_name)
            try:
                self._ensure_prepared(pslot, query)
                reprepared = True
                did_prepare = True
                with conn.transaction():
                    cur = conn.execute(
                        sql.SQL("EXECUTE {} ({})").format(
                            sql.Identifier(statement_name), sql.Literal(param)
                        )
                    )
                    columns = (
                        [d.name for d in cur.description] if cur.description else []
                    )
                    rows = cur.fetchall()
            except psycopg.Error as exc2:
                pslot.last_error = f"EXECUTE 失败: {exc2}"
                raise SqlExecutionError("查询执行失败", detail=str(exc2)) from exc2
        except psycopg.Error as exc:
            pslot.last_error = f"EXECUTE 失败: {exc}"
            raise SqlExecutionError("查询执行失败", detail=str(exc)) from exc

        elapsed_ms = round((time.monotonic() - started) * 1000, 2)
        log.info(
            "slot %d pid=%s query=%s param=%s prepare=%s evicted=%s rows=%d",
            pslot.slot,
            pid,
            query.id,
            param,
            did_prepare,
            evicted,
            len(rows),
        )
        return {
            "slot": pslot.slot,
            "backend_pid": pid,
            "did_prepare": did_prepare,
            "reprepared": reprepared,
            "statement_name": statement_name,
            "evicted_statements": evicted,
            "columns": columns,
            "rows": [list(r) for r in rows],
            "row_count": len(rows),
            "elapsed_ms": elapsed_ms,
            "query_id": query.id,
            "query_label": query.label,
            "param": param,
        }

    def _ensure_prepared(self, pslot: PhysicalSlot, query) -> tuple[bool, list[str]]:
        name = query.statement_name
        evicted: list[str] = []
        with pslot.cache_lock:
            hit = name in pslot.prepared
            if hit:
                pslot.prepared.move_to_end(name)
        if hit:
            return False, evicted

        # 未命中：必要时先按 LRU 逐出，再 PREPARE。
        victim = None
        with pslot.cache_lock:
            if name in pslot.prepared:  # 并发下被别人刚建好
                pslot.prepared.move_to_end(name)
                return False, evicted
            if len(pslot.prepared) >= MAX_PREPARED_PER_CONNECTION:
                victim = next(iter(pslot.prepared))
        if victim is not None:
            try:
                pslot.conn.execute(
                    sql.SQL("DEALLOCATE {}").format(sql.Identifier(victim))
                )
            except psycopg.Error as exc:
                log.warning("DEALLOCATE %s failed: %s", victim, exc)
            finally:
                with pslot.cache_lock:
                    pslot.prepared.pop(victim, None)
            evicted.append(victim)

        pslot.conn.execute(
            sql.SQL("PREPARE {} (int) AS {}").format(
                sql.Identifier(name), sql.SQL(query.sql)
            )
        )
        with pslot.cache_lock:
            pslot.prepared[name] = time.monotonic()
            pslot.prepared.move_to_end(name)
        return True, evicted

    def _forget(self, pslot: PhysicalSlot, name: str) -> None:
        with pslot.cache_lock:
            pslot.prepared.pop(name, None)

    # ---- reconnect -----------------------------------------------------------
    def reconnect(self, slot: int, *, simulate_failure: bool = False) -> dict:
        pslot = self._slot(slot)
        if not pslot.lease.acquire(blocking=False):
            raise ConnectionBusy(f"物理连接 #{slot} 正在使用中，只能重连空闲连接")
        try:
            old_pid = pslot.pid
            old_conn = pslot.conn
            candidate = None
            try:
                if simulate_failure:
                    raise PoolError(
                        "演练：模拟重连失败",
                        detail="未建立新连接，旧连接与登记保持不变",
                    )
                candidate = self._connect_fn()
                candidate.execute("SELECT pg_backend_pid()").fetchone()
            except PoolError:
                if candidate is not None:
                    _safe_close(candidate, pslot.slot)
                result = {
                    "ok": False,
                    "slot": slot,
                    "old_pid": old_pid,
                    "new_pid": None,
                    "message": "重连失败（演练注入）",
                    "detail": "旧连接保持可用，逻辑会话登记未受影响，可直接重试",
                }
                pslot.last_reconnect = result
                raise ReconnectFailed(result["message"], detail=result["detail"])
            except Exception as exc:
                if candidate is not None:
                    _safe_close(candidate, pslot.slot)
                pslot.last_error = f"{type(exc).__name__}: {exc}"
                result = {
                    "ok": False,
                    "slot": slot,
                    "old_pid": old_pid,
                    "new_pid": None,
                    "message": "重连失败",
                    "detail": f"{type(exc).__name__}: {exc}。旧连接保持可用，登记未受影响，可重试",
                }
                pslot.last_reconnect = result
                raise ReconnectFailed(
                    result["message"], detail=result["detail"]
                ) from exc

            # 成功后才切换：旧连接关闭，缓存清零（新物理连接的预备语句为空）。
            if old_conn is not None:
                _safe_close(old_conn, pslot.slot)
            self._attach(pslot, candidate)
            result = {
                "ok": True,
                "slot": slot,
                "old_pid": old_pid,
                "new_pid": pslot.pid,
                "message": f"重连成功：PID {old_pid} → {pslot.pid}",
                "detail": "原逻辑会话仍可查询；本条连接的预备语句需重新创建",
            }
            pslot.last_reconnect = result
            log.info("slot %d reconnected %s -> %s", slot, old_pid, pslot.pid)
            return result
        finally:
            self._release(pslot)

    # ---- introspection -------------------------------------------------------
    def state(self) -> list[dict]:
        return [self.slots[1].snapshot(), self.slots[2].snapshot()]
