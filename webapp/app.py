"""Flask 应用：设备台账预备语句演练页。

路由分组：
  /                     演练页（HTML）
  /api/state             全局状态（两条物理连接 + 逻辑会话数量）
  /api/sessions          新建/列出逻辑会话
  /api/sessions/<sid>    会话详情
  /api/sessions/<sid>/bindings        登记/改绑查询名
  /api/sessions/<sid>/bindings/<name> 解绑（DELETE）
  /api/sessions/<sid>/execute         执行（请求受理时冻结绑定）
  /api/connections/<n>/reconnect      重连空闲物理连接
"""

from __future__ import annotations

import logging
import os

from flask import Flask, jsonify, render_template, request

from .catalog import QUERIES
from .pool import ConnectionPool, PoolError
from .sessions import SessionError, SessionStore

log = logging.getLogger("ledger")


def _int_param(raw) -> int:
    if isinstance(raw, bool):
        raise TypeError("参数必须是整数")
    if isinstance(raw, int):
        return raw
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ValueError("请填写整数参数")
    text = str(raw).strip()
    # 只接受十进制整数，拒绝 1.5 / 1e3 / 0x10 之类的写法
    text = text.removeprefix("+")
    if not text.lstrip("-").isdigit():
        raise ValueError(f"参数必须是整数，收到: {raw!r}")
    return int(text)


def _parse_slot(raw) -> int | str:
    if raw in (None, "", "auto"):
        return "auto"
    if isinstance(raw, bool):
        raise TypeError("物理连接编号必须是 1 或 2")
    try:
        slot = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("物理连接编号必须是 1 或 2") from exc
    if slot not in (1, 2):
        raise ValueError("物理连接编号必须是 1 或 2")
    return slot


def _error(exc: Exception, status: int = 400, code: str = "bad_request"):
    payload = {"ok": False, "error": {"code": code, "message": str(exc)}}
    if getattr(exc, "detail", None):
        payload["error"]["detail"] = exc.detail
    return jsonify(payload), status


def create_app(dsn: str | None = None, pool: ConnectionPool | None = None) -> Flask:
    app = Flask(__name__)
    # Flask 3 起 JSON_AS_ASCII 配置已失效，改用 provider 的 ensure_ascii
    app.json.ensure_ascii = False

    dsn = dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("缺少 DATABASE_URL 环境变量")
    if pool is None:
        pool = ConnectionPool(dsn)
    store = SessionStore()

    app.extensions["pool"] = pool
    app.extensions["store"] = store

    @app.get("/")
    def index():
        return render_template(
            "dou.html",
            queries=[q.as_dict() for q in QUERIES.values()],
            max_prepared=2,
        )

    @app.get("/healthz")
    def healthz():
        slots = pool.state()
        connected = all(s["connected"] for s in slots)
        return jsonify({"ok": connected, "slots": slots}), 200 if connected else 503

    @app.get("/api/state")
    def api_state():
        return jsonify(
            {
                "ok": True,
                "slots": pool.state(),
                "session_count": store.count(),
                "sessions": store.all(),
                "queries": [q.as_dict() for q in QUERIES.values()],
                "max_prepared_per_connection": 2,
            }
        )

    @app.post("/api/sessions")
    def api_create_session():
        body = request.get_json(silent=True) or {}
        sid = body.get("id")
        try:
            session = store.create(sid if isinstance(sid, str) else None)
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        return jsonify({"ok": True, "session": session.snapshot()}), 201

    @app.get("/api/sessions/<sid>")
    def api_get_session(sid: str):
        try:
            session = store.get(sid)
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        return jsonify({"ok": True, "session": session.snapshot()})

    @app.delete("/api/sessions/<sid>")
    def api_delete_session(sid: str):
        if not store.delete(sid):
            return _error(SessionError(f"会话不存在: {sid}"), 404, "not_found")
        return jsonify({"ok": True})

    @app.post("/api/sessions/<sid>/bindings")
    def api_bind(sid: str):
        try:
            session = store.get(sid)
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        body = request.get_json(silent=True) or {}
        try:
            binding = session.bind(
                str(body.get("name", "")), str(body.get("query_id", ""))
            )
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        return jsonify(
            {"ok": True, "binding": binding.as_dict(), "session": session.snapshot()}
        )

    @app.delete("/api/sessions/<sid>/bindings/<name>")
    def api_unbind(sid: str, name: str):
        try:
            session = store.get(sid)
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        if not session.unbind(name):
            return _error(
                SessionError(f"当前会话没有登记名为“{name}”的查询"),
                404,
                "binding_not_found",
            )
        return jsonify({"ok": True, "session": session.snapshot()})

    @app.post("/api/sessions/<sid>/execute")
    def api_execute(sid: str):
        try:
            session = store.get(sid)
        except SessionError as exc:
            return _error(exc, exc.status, exc.code)
        body = request.get_json(silent=True) or {}
        try:
            param = _int_param(body.get("param"))
            slot = _parse_slot(body.get("slot"))
            plan = session.accept(str(body.get("name", "")), param, slot)
        except (SessionError, ValueError, TypeError) as exc:
            return _error(exc, 400, "bad_request")
        try:
            result = pool.execute(plan.slot, plan.query, plan.param)
        except PoolError as exc:
            return _error(exc, exc.status, exc.code)
        result.update(
            {
                "ok": True,
                "session_id": session.id,
                "name": plan.name,
                "binding_revision": plan.binding_revision,
                "accepted_at": plan.accepted_at,
            }
        )
        return jsonify(result)

    @app.post("/api/connections/<int:slot>/reconnect")
    def api_reconnect(slot: int):
        body = request.get_json(silent=True) or {}
        simulate = bool(body.get("simulate_failure"))
        try:
            result = pool.reconnect(slot, simulate_failure=simulate)
        except PoolError as exc:
            return _error(exc, exc.status, exc.code)
        return jsonify({"ok": True, "reconnect": result, "slots": pool.state()})

    @app.errorhandler(404)
    def not_found(_exc):
        if request.path.startswith("/api/"):
            return _error(Exception("接口不存在"), 404, "not_found")
        return jsonify({"ok": False, "error": "not found"}), 404

    @app.errorhandler(500)
    def internal(_exc):
        return _error(Exception("服务器内部错误"), 500, "internal_error")

    return app
