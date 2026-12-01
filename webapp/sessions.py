"""逻辑会话与查询登记。

逻辑会话只保存“名字 → 查询定义”的绑定，不持有物理连接，
因此重连物理连接（甚至换 PID）不会影响会话登记。
每次执行请求先在锁内解析绑定并冻结成执行计划（snapshot），
随后才去借连接；期间的改绑不会影响已受理请求。
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .catalog import QueryDef, get_query


class SessionError(Exception):
    status = 400
    code = "session_error"

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail


class SessionNotFound(SessionError):
    status = 404
    code = "session_not_found"


class BindingError(SessionError):
    status = 400
    code = "binding_error"


def _now() -> str:
    return datetime.now(UTC).astimezone().strftime("%H:%M:%S")


@dataclass
class Binding:
    name: str
    query_id: str
    revision: int
    bound_at: str

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "query_id": self.query_id,
            "revision": self.revision,
            "bound_at": self.bound_at,
        }


@dataclass
class ExecutionPlan:
    """已受理请求的冻结视图。"""

    session_id: str
    name: str
    query: QueryDef
    param: int
    slot: int | str
    binding_revision: int
    accepted_at: str


@dataclass
class LogicalSession:
    id: str
    created_at: str = field(default_factory=_now)
    bindings: dict[str, Binding] = field(default_factory=dict)
    revision: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    accepted_count: int = 0

    def bind(self, name: str, query_id: str) -> Binding:
        name = (name or "").strip()
        if not name:
            raise BindingError("查询名不能为空")
        if len(name) > 64:
            raise BindingError("查询名最长 64 个字符")
        query = get_query(query_id)
        if query is None:
            raise BindingError(f"未知的预置查询: {query_id}")
        with self.lock:
            self.revision += 1
            binding = Binding(
                name=name,
                query_id=query_id,
                revision=self.revision,
                bound_at=_now(),
            )
            self.bindings[name] = binding
            return binding

    def unbind(self, name: str) -> bool:
        with self.lock:
            return self.bindings.pop(name, None) is not None

    def accept(self, name: str, param: int, slot: int | str) -> ExecutionPlan:
        name = (name or "").strip()
        with self.lock:
            binding = self.bindings.get(name)
            if binding is None:
                raise BindingError(f"当前会话没有登记名为“{name}”的查询")
            query = get_query(binding.query_id)
            if query is None:  # 理论不可达：绑定创建时已校验
                raise BindingError(
                    f"登记“{name}”指向的查询已不存在: {binding.query_id}"
                )
            self.accepted_count += 1
            return ExecutionPlan(
                session_id=self.id,
                name=name,
                query=query,
                param=param,
                slot=slot,
                binding_revision=binding.revision,
                accepted_at=_now(),
            )

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "id": self.id,
                "created_at": self.created_at,
                "revision": self.revision,
                "accepted_count": self.accepted_count,
                "bindings": [b.as_dict() for b in self.bindings.values()],
            }


class SessionStore:
    def __init__(self):
        self._sessions: dict[str, LogicalSession] = {}
        self._lock = threading.Lock()

    def create(self, sid: str | None = None) -> LogicalSession:
        sid = sid or secrets.token_hex(8)
        if len(sid) > 64:
            raise SessionError("会话标识过长")
        with self._lock:
            if sid in self._sessions:
                raise SessionError(f"会话已存在: {sid}")
            session = LogicalSession(id=sid)
            self._sessions[sid] = session
            return session

    def get(self, sid: str) -> LogicalSession:
        with self._lock:
            session = self._sessions.get(sid)
        if session is None:
            raise SessionNotFound(f"会话不存在: {sid}")
        return session

    def all(self) -> list[dict]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [s.snapshot() for s in sessions]

    def delete(self, sid: str) -> bool:
        with self._lock:
            return self._sessions.pop(sid, None) is not None

    def count(self) -> int:
        with self._lock:
            return len(self._sessions)
