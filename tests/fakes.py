"""重连场景的确定性测试桩：不依赖真实数据库即可模拟候选连接掉线。

仅用于测试，模拟 pool 实际用到的 psycopg 连接接口子集：
- execute("SELECT pg_backend_pid()") 探测；
- PREPARE / EXECUTE / DEALLOCATE；
- transaction() 上下文、close()、closed 属性。
"""

from __future__ import annotations

import contextlib
import threading

import psycopg
from psycopg import sql


class _Column:
    def __init__(self, name: str):
        self.name = name


class _Result:
    def __init__(self, rows=None, description=None):
        self._rows = rows or []
        self.description = description

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


def _sql_kind(statement) -> tuple[str, str]:
    """把 psycopg.sql 的 Composed/纯字符串归并成 (关键字, 全文本)。"""
    if isinstance(statement, sql.Composed):
        text = "".join(_render(piece) for piece in statement)
    else:
        text = str(statement)
    # 归一化文本可能带 "SQL('...')" 包装，取第一个实际 SQL 关键字
    head = text.lstrip()
    if head.startswith("SQL("):
        head = head.split("'", 2)[1].lstrip()
    return head.split(" ", 1)[0].upper(), text


def _render(piece) -> str:
    # Composed 的元素可能仍是 Composed，递归解开
    while isinstance(piece, sql.Composed):
        piece = piece._obj
    if isinstance(piece, sql.Identifier):
        return '"' + str(piece._obj[0]) + '"'
    if isinstance(piece, sql.Literal):
        return str(piece._obj)
    if isinstance(piece, sql.SQL):
        return piece._obj
    return str(piece)


class FakeConn:
    """可记录 PREPARE/DEALLOCATE 的假连接。"""

    def __init__(self, pid: int, *, closed: bool = False):
        self._pid = pid
        self.closed = closed
        self.prepared: set[str] = set()
        # 设置后，探测会阻塞在该 Event 上，用于模拟“等待数据库应答”。
        self.block_on_probe: threading.Event | None = None
        # 进入探测的次数与信号，便于测试线程同步。
        self.probe_count = 0
        self.probe_entered = threading.Event()
        self.close_count = 0

    def execute(self, statement, params=None):
        kind, text = _sql_kind(statement)
        if "pg_backend_pid" in text:
            self.probe_entered.set()
            if self.block_on_probe is not None:
                self.block_on_probe.wait(5.0)
            self.probe_count += 1
            return _Result([(self._pid,)])
        if kind == "PREPARE":
            name = text.split('PREPARE "', 1)[1].split('"', 1)[0]
            self.prepared.add(name)
            return _Result()
        if kind == "DEALLOCATE":
            name = text.split('DEALLOCATE "', 1)[1].split('"', 1)[0]
            self.prepared.discard(name)
            return _Result()
        if kind == "EXECUTE":
            return _Result(
                rows=[[10001, 1, 1, "在用"]],
                description=[
                    _Column(n) for n in ("asset_no", "cabinet_no", "room_no", "status")
                ],
            )
        return _Result()

    def transaction(self):
        return contextlib.nullcontext()

    def close(self):
        self.close_count += 1
        self.closed = True


class ProbeThenDropConn(FakeConn):
    """初次探测成功、之后再探测即报断线的候选连接。

    复现“候选连接通过初次探测后掉线”：reconnect 的第二次确认探测会收到
    OperationalError（与真实 PostgreSQL 意外断连时 psycopg 的报错同族）。
    """

    def __init__(self, pid: int):
        super().__init__(pid)
        self._drop = psycopg.OperationalError(
            "server closed the connection unexpectedly"
        )

    def execute(self, statement, params=None):
        if "pg_backend_pid" in str(statement):
            self.probe_entered.set()
            self.probe_count += 1
            if self.probe_count >= 2:
                self.closed = True
                raise self._drop
            return _Result([(self._pid,)])
        raise self._drop


class ConnectErrorFactory:
    """建连阶段直接抛断线错误的工厂。"""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise psycopg.OperationalError("connection refused (simulated)")


class FakeFactory:
    """按预置队列返回连接的工厂。"""

    def __init__(self, conns):
        self._conns = list(conns)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self._conns.pop(0)
