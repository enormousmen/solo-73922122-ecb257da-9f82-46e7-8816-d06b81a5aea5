"""核心语义测试：登记/改绑、同名跨会话、已受理请求冻结、PREPARE 复用与逐出、重连。"""

import threading

import pytest

from webapp.catalog import get_query
from webapp.pool import (
    MAX_PREPARED_PER_CONNECTION,
    ConnectionBusy,
    PoolError,
)
from webapp.sessions import BindingError


def test_binding_rebind_and_same_name_across_sessions(store):
    a = store.create("a")
    b = store.create("b")
    a.bind("同名", "asset")
    b.bind("同名", "room")
    assert a.snapshot()["bindings"][0]["query_id"] == "asset"
    assert b.snapshot()["bindings"][0]["query_id"] == "room"

    rebind = a.bind("同名", "cabinet")
    assert rebind.revision == 2
    assert len(a.snapshot()["bindings"]) == 1


def test_session_requires_known_name(store):
    s = store.create("s")
    with pytest.raises(BindingError):
        s.accept("不存在", 1, 1)


def test_accepted_plan_is_frozen(store):
    s = store.create("frozen")
    s.bind("q", "asset")
    plan = s.accept("q", 10001, 1)
    s.bind("q", "room")  # 受理后改绑
    assert plan.query.id == "asset"
    assert plan.binding_revision == 1
    assert plan.param == 10001


def test_prepare_once_then_reuse(pool):
    q = get_query("asset")
    first = pool.execute(1, q, 10001)
    second = pool.execute(1, q, 10001)
    assert first["did_prepare"] is True
    assert second["did_prepare"] is False
    assert first["backend_pid"] == second["backend_pid"] == pool.slots[1].pid
    assert first["statement_name"] == q.statement_name


def test_prepared_statement_shared_between_sessions(pool):
    pool.execute(1, get_query("room"), 3)
    # 另一个逻辑会话绑定同一查询定义，物理层应复用同一预备语句
    again = pool.execute(1, get_query("room"), 3)
    assert again["did_prepare"] is False
    assert pool.state()[0]["prepared"] == [get_query("room").statement_name]


def test_lru_eviction_keeps_two(pool):
    q_asset, q_cabinet, q_room = (
        get_query("asset"),
        get_query("cabinet"),
        get_query("room"),
    )
    pool.execute(2, q_asset, 10001)
    pool.execute(2, q_cabinet, 2)
    third = pool.execute(2, q_room, 3)
    assert third["did_prepare"] is True
    assert third["evicted_statements"] == [q_asset.statement_name]
    prepared = pool.state()[1]["prepared"]
    assert len(prepared) == MAX_PREPARED_PER_CONNECTION
    assert q_room.statement_name in prepared
    fourth = pool.execute(2, q_asset, 10001)
    assert fourth["did_prepare"] is True
    assert fourth["evicted_statements"] == [q_cabinet.statement_name]


def test_external_deallocate_triggers_reprepare(pool):
    q = get_query("asset")
    pool.execute(1, q, 10001)
    pool.slots[1].conn.execute("DEALLOCATE ALL")
    again = pool.execute(1, q, 10001)
    assert again["did_prepare"] is True
    assert again["reprepared"] is True
    assert again["row_count"] == 1


def test_reconnect_changes_pid_and_reprepares(pool):
    q = get_query("asset")
    before = pool.execute(1, q, 10001)
    result = pool.reconnect(1)
    assert result["ok"] is True
    assert result["new_pid"] != before["backend_pid"]
    after = pool.execute(1, q, 10001)
    assert after["backend_pid"] == result["new_pid"]
    assert after["did_prepare"] is True  # 新连接上没有预备语句
    assert after["row_count"] == before["row_count"]


def test_reconnect_failure_keeps_old_connection(pool):
    old_pid = pool.slots[2].pid
    with pytest.raises(PoolError) as excinfo:
        pool.reconnect(2, simulate_failure=True)
    assert getattr(excinfo.value, "code", "") == "reconnect_failed"
    assert pool.slots[2].pid == old_pid
    assert pool.state()[1]["connected"] is True
    # 登记在会话层，池级不受影响：连接仍可执行
    res = pool.execute(2, get_query("asset"), 10001)
    assert res["backend_pid"] == old_pid


def test_reconnect_rejected_while_busy(pool):
    slot = pool.slots[1]
    slot.lease.acquire()
    try:
        with pytest.raises(ConnectionBusy):
            pool.reconnect(1)
    finally:
        slot.lease.release()


def test_dead_connection_raises_and_revives(pool):
    pool.slots[2].conn.close()
    with pytest.raises(PoolError) as excinfo:
        pool.execute(2, get_query("asset"), 10001)
    assert getattr(excinfo.value, "code", "") == "connection_dead"
    revived = pool.reconnect(2)
    assert revived["ok"] is True
    assert pool.execute(2, get_query("asset"), 10001)["row_count"] == 1


def test_auto_slot_uses_both_connections(pool):
    seen = set()
    errors = []

    def work():
        try:
            res = pool.execute("auto", get_query("room"), 3)
            seen.add(res["backend_pid"])
        except PoolError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    # 两条连接都在轮换使用，说明 auto 确实在共享池上选路
    assert seen == {pool.slots[1].pid, pool.slots[2].pid}
    assert not any(s["busy"] for s in pool.state())
