"""核心语义测试：登记/改绑、同名跨会话、已受理请求冻结、PREPARE 复用与逐出、重连。"""

import threading

import pytest
from fakes import (
    ConnectErrorFactory,
    FakeConn,
    FakeFactory,
    ProbeThenDropConn,
)

from webapp.catalog import get_query
from webapp.pool import (
    MAX_PREPARED_PER_CONNECTION,
    ConnectionBusy,
    ConnectionPool,
    PhysicalSlot,
    PoolError,
    ReconnectFailed,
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


# --------------------------------------------------------------------------
# 重连健壮性（确定性假连接，不依赖数据库）
# --------------------------------------------------------------------------
def _fake_pool():
    """两条槽位都装假连接的池，绕过真实建连。"""
    p = ConnectionPool.__new__(ConnectionPool)
    p.dsn = "fake://db"
    p._connect_fn = lambda: None
    p.slots = {
        1: PhysicalSlot(slot=1, dsn=p.dsn),
        2: PhysicalSlot(slot=2, dsn=p.dsn),
    }
    for slot, pid in ((p.slots[1], 101), (p.slots[2], 202)):
        conn = FakeConn(pid)
        p._attach(slot, conn, pid)
    return p


def test_candidate_dropping_after_first_probe_keeps_slot_intact():
    """候选连接初次探测通过后掉线：返回可重试错误，旧连接/PID/预备语句不变。"""
    pool = _fake_pool()
    slot = pool.slots[1]
    old_conn = slot.conn
    old_pid = slot.pid
    # 先在旧连接上准备两条语句（含 asset 的真实语句名），失败后必须原样保留
    asset_name = get_query("asset").statement_name
    slot.prepared["ps_other"] = 1.0
    slot.prepared[asset_name] = 2.0
    candidate = ProbeThenDropConn(999)
    pool._connect_fn = FakeFactory([candidate])

    with pytest.raises(ReconnectFailed) as excinfo:
        pool.reconnect(1)
    assert excinfo.value.status == 502
    assert "可重试" in str(excinfo.value)

    # 候选连接已被释放，旧连接原封不动
    assert candidate.closed is True
    assert slot.conn is old_conn
    assert slot.pid == old_pid
    snap = pool.state()[0]
    assert snap["connected"] is True
    assert snap["generation"] == 1  # 失败的重连不产生新代次
    assert set(snap["prepared"]) == {"ps_other", asset_name}
    assert snap["last_reconnect"]["ok"] is False
    # 原本健康的连接继续用原 PID 与已有预备语句查询
    res = pool.execute(1, get_query("asset"), 10001)
    assert res["backend_pid"] == old_pid
    assert res["did_prepare"] is False


def test_candidate_dropping_then_retry_succeeds_with_empty_cache():
    """掉线后重试：第二次重连成功，新连接从空缓存开始并取得新 PID。"""
    pool = _fake_pool()
    pool.slots[1].prepared["ps_a"] = 1.0
    dead_candidate = ProbeThenDropConn(998)
    new_conn = FakeConn(303)
    pool._connect_fn = FakeFactory([dead_candidate, new_conn])

    with pytest.raises(ReconnectFailed):
        pool.reconnect(1)
    result = pool.reconnect(1)
    assert result["ok"] is True
    assert result["new_pid"] == 303
    slot = pool.slots[1]
    assert slot.conn is new_conn
    assert slot.pid == 303
    assert slot.generation == 2
    assert pool.state()[0]["prepared"] == []  # 新连接空缓存
    res = pool.execute(1, get_query("asset"), 10001)
    assert res["backend_pid"] == 303
    assert res["did_prepare"] is True


def test_connect_error_releases_nothing_and_old_connection_stays():
    """建连阶段即收到断线错误：提示可重试，槽位台账查询不受影响。"""
    pool = _fake_pool()
    old_pid = pool.slots[2].pid
    factory = ConnectErrorFactory()
    pool._connect_fn = factory

    with pytest.raises(ReconnectFailed) as excinfo:
        pool.reconnect(2)
    assert "可重试" in str(excinfo.value)
    assert factory.calls == 1
    assert pool.slots[2].pid == old_pid
    res = pool.execute(2, get_query("asset"), 10001)
    assert res["backend_pid"] == old_pid


def test_reconnect_snapshot_identity_is_atomic():
    """切换瞬间刷新状态：连通/PID/代次/预备语句必须同属一条物理连接。"""
    pool = _fake_pool()
    slot = pool.slots[1]
    old_pid = slot.pid
    slot.prepared["ps_a"] = 1.0
    slot.prepared["ps_b"] = 2.0
    candidate = FakeConn(404)
    pool._connect_fn = FakeFactory([candidate])

    violations = []

    def poll_snapshots():
        deadline = threading.Event()
        deadline.wait(0.05)
        for _ in range(2000):
            snap = pool.state()[0]
            # 旧连接：代次 1 + 两条预备语句 + 旧 PID
            # 新连接：代次 2 + 空预备语句 + 新 PID，二者不得混搭
            if snap["generation"] == 1:
                if not (
                    snap["connected"]
                    and snap["pid"] == old_pid
                    and set(snap["prepared"]) == {"ps_a", "ps_b"}
                ):
                    violations.append(("old-mismatch", snap))
            elif snap["generation"] == 2:
                if not (
                    snap["connected"] and snap["pid"] == 404 and snap["prepared"] == []
                ):
                    violations.append(("new-mismatch", snap))
            else:
                violations.append(("unknown-generation", snap))

    t = threading.Thread(target=poll_snapshots)
    t.start()
    pool.reconnect(1)
    t.join()
    assert violations == []


def test_state_and_other_slot_available_while_candidate_waits():
    """候选连接阻塞等待数据库应答时：状态/健康快照可返回，另一槽位照常查询。"""
    pool = _fake_pool()
    gate = threading.Event()
    stuck = FakeConn(505)
    stuck.block_on_probe = gate
    pool._connect_fn = FakeFactory([stuck])

    result_box = {}

    def do_reconnect():
        try:
            result_box["result"] = pool.reconnect(1)
        except Exception as exc:  # noqa: BLE001 - 由主线程断言
            result_box["error"] = exc

    t = threading.Thread(target=do_reconnect)
    t.start()
    assert stuck.probe_entered.wait(2.0)

    # 重连线程只持有槽位 1 的租约：全局状态随时可读
    snaps = pool.state()
    assert len(snaps) == 2
    assert snaps[0]["busy"] is True
    assert snaps[1]["busy"] is False and snaps[1]["connected"] is True
    # 另一槽位查询照常完成
    other = pool.execute(2, get_query("asset"), 10001)
    assert other["backend_pid"] == pool.slots[2].pid

    gate.set()
    t.join(timeout=2.0)
    assert "error" not in result_box
    assert result_box["result"]["new_pid"] == 505


def test_reconnect_while_busy_keeps_busy_hint_and_lets_query_finish():
    """重连遇到已借出槽位：沿用占用提示，已借出的查询可以完成。"""
    pool = _fake_pool()
    slot = pool.slots[1]
    slot.lease.acquire()
    try:
        with pytest.raises(ConnectionBusy) as excinfo:
            pool.reconnect(1)
        assert "正在使用中" in str(excinfo.value)
        assert slot.pid == 101  # 槽位未被动过
    finally:
        slot.lease.release()
    # 归还后重连可正常进行
    pool._connect_fn = FakeFactory([FakeConn(707)])
    assert pool.reconnect(1)["new_pid"] == 707


# --------------------------------------------------------------------------
# 真实数据库上的并发一致性
# --------------------------------------------------------------------------
def test_snapshot_consistency_under_concurrent_refresh(pool):
    """真实连接上并发刷新状态，任何一帧快照都不能出现新旧身份混搭。"""
    q = get_query("asset")
    pool.execute(1, q, 10001)
    pool.execute(1, get_query("room"), 3)
    old_pid = pool.slots[1].pid
    old_prepared = set(pool.state()[0]["prepared"])
    assert old_prepared

    violations = []
    stop = threading.Event()

    def refresh():
        while not stop.is_set():
            snap = pool.state()[0]
            if snap["generation"] == 1:
                if snap["pid"] != old_pid or set(snap["prepared"]) != old_prepared:
                    violations.append(("old", snap))
            else:
                if snap["pid"] == old_pid or snap["prepared"]:
                    violations.append(("new", snap))

    threads = [threading.Thread(target=refresh) for _ in range(4)]
    for t in threads:
        t.start()
    result = pool.reconnect(1)
    stop.set()
    for t in threads:
        t.join()
    assert violations == []
    assert result["new_pid"] != old_pid
    snap = pool.state()[0]
    assert snap["pid"] == result["new_pid"] and snap["prepared"] == []
