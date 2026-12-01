"""HTTP 层测试：整数参数校验、404、重连、会话隔离。"""

import threading

from fakes import FakeFactory, ProbeThenDropConn


def _session(client, sid):
    resp = client.post("/api/sessions", json={"id": sid})
    assert resp.status_code == 201
    return sid


def _bind(client, sid, name, query_id):
    resp = client.post(
        f"/api/sessions/{sid}/bindings", json={"name": name, "query_id": query_id}
    )
    assert resp.status_code == 200
    return resp.get_json()


def _exec(client, sid, name, param, slot):
    return client.post(
        f"/api/sessions/{sid}/execute",
        json={"name": name, "param": param, "slot": slot},
    )


def test_index_and_state(client):
    assert client.get("/").status_code == 200
    state = client.get("/api/state").get_json()
    assert len(state["slots"]) == 2
    assert state["max_prepared_per_connection"] == 2
    assert {q["id"] for q in state["queries"]} == {"asset", "cabinet", "room"}


def test_param_must_be_integer(client):
    sid = _session(client, "param-check")
    _bind(client, sid, "资产", "asset")
    for bad in ["", "1.5", "0x10", "abc", None, True, "1e3"]:
        resp = _exec(client, sid, "资产", bad, 1)
        assert resp.status_code == 400, bad
    ok = _exec(client, sid, "资产", "10001", 1)
    assert ok.status_code == 200
    assert ok.get_json()["param"] == 10001


def test_bad_slot(client):
    sid = _session(client, "slot-check")
    _bind(client, sid, "资产", "asset")
    assert _exec(client, sid, "资产", "10001", 3).status_code == 400
    assert _exec(client, sid, "资产", "10001", "x").status_code == 400


def test_unknown_session_and_name(client):
    resp = client.get("/api/sessions/nope")
    assert resp.status_code == 404
    sid = _session(client, "name-check")
    assert _exec(client, sid, "未登记", "1", 1).status_code == 400


def test_duplicate_session_id_rejected(client):
    _session(client, "dup")
    resp = client.post("/api/sessions", json={"id": "dup"})
    assert resp.status_code == 400


def test_bind_rebind_and_isolate_across_sessions(client):
    s1 = _session(client, "iso-1")
    s2 = _session(client, "iso-2")
    _bind(client, s1, "同名", "asset")
    _bind(client, s2, "同名", "cabinet")
    r1 = _exec(client, s1, "同名", "10001", 1).get_json()
    r2 = _exec(client, s2, "同名", "2", 1).get_json()
    assert r1["query_id"] == "asset" and r1["row_count"] == 1
    assert r2["query_id"] == "cabinet" and r2["row_count"] == 4

    rebound = _bind(client, s1, "同名", "room")
    assert rebound["binding"]["revision"] == 2
    r3 = _exec(client, s1, "同名", "3", 1).get_json()
    assert r3["query_id"] == "room" and r3["binding_revision"] == 2


def test_execute_result_shape(client):
    sid = _session(client, "shape")
    _bind(client, sid, "资产", "asset")
    body = _exec(client, sid, "资产", "10001", 1).get_json()
    for key in (
        "slot",
        "backend_pid",
        "did_prepare",
        "rows",
        "columns",
        "row_count",
        "elapsed_ms",
    ):
        assert key in body
    assert body["rows"] == [[10001, 1, 1, "在用"]]
    second = _exec(client, sid, "资产", "10001", 1).get_json()
    assert second["did_prepare"] is False


def test_reconnect_flow(client):
    sid = _session(client, "reconnect")
    _bind(client, sid, "机房", "room")
    before = _exec(client, sid, "机房", "3", 1).get_json()
    failed = client.post(
        "/api/connections/1/reconnect", json={"simulate_failure": True}
    )
    assert failed.status_code == 502
    assert failed.get_json()["error"]["code"] == "reconnect_failed"
    retried = client.post("/api/connections/1/reconnect", json={})
    assert retried.status_code == 200
    new_pid = retried.get_json()["reconnect"]["new_pid"]
    after = _exec(client, sid, "机房", "3", 1).get_json()
    assert after["backend_pid"] == new_pid != before["backend_pid"]
    assert after["row_count"] == before["row_count"]
    assert after["did_prepare"] is True


def test_unbind_and_delete_session(client):
    sid = _session(client, "lifecycle")
    _bind(client, sid, "资产", "asset")
    assert client.delete(f"/api/sessions/{sid}/bindings/资产").status_code == 200
    assert _exec(client, sid, "资产", "10001", 1).status_code == 400
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert client.get(f"/api/sessions/{sid}").status_code == 404


def test_page_exposes_drill_controls(client):
    html = client.get("/").get_data(as_text=True)
    for element_id in (
        'id="create-session"',
        'id="switch-session"',
        'id="bind-form"',
        'id="exec-form"',
        'data-action="reconnect"',
        'data-action="reconnect-fail"',
        'id="result-body"',
    ):
        assert element_id in html
    assert "预置查询" in html


def test_reconnect_rejected_when_slot_busy(client, app):
    pool = app.extensions["pool"]
    slot = pool.slots[2]
    slot.lease.acquire()
    try:
        resp = client.post("/api/connections/2/reconnect", json={})
    finally:
        slot.lease.release()
    assert resp.status_code == 409
    assert resp.get_json()["error"]["code"] == "connection_busy"


def test_reconnect_unknown_slot(client):
    assert client.post("/api/connections/9/reconnect", json={}).status_code == 404


def test_json_keeps_chinese_readable(client):
    """中文不应被转义成 \\uXXXX，便于值班员直接读接口返回。"""
    raw = client.get("/api/state").get_data(as_text=True)
    assert "按资产号查设备" in raw
    assert "\\u6309" not in raw


def test_reconnect_candidate_drop_returns_502_not_500(client, app):
    """候选连接初次探测后掉线：接口给可重试的 502，旧槽位台账仍可查。"""
    pool = app.extensions["pool"]
    sid = _session(client, "drop-after-probe")
    _bind(client, sid, "资产", "asset")
    before = _exec(client, sid, "资产", "10001", 1).get_json()
    old_pid = before["backend_pid"]

    pool._connect_fn = FakeFactory([ProbeThenDropConn(9999)])
    resp = client.post("/api/connections/1/reconnect", json={})
    assert resp.status_code == 502  # 不再是 500 内部错误
    body = resp.get_json()
    assert body["ok"] is False
    assert body["error"]["code"] == "reconnect_failed"
    assert "可重试" in body["error"]["message"] + body["error"].get("detail", "")

    # 原槽位仍连通、仍是原 PID，台账查询继续可用
    slot1 = client.get("/api/state").get_json()["slots"][0]
    assert slot1["connected"] is True
    assert slot1["pid"] == old_pid
    again = _exec(client, sid, "资产", "10001", 1)
    assert again.status_code == 200
    assert again.get_json()["backend_pid"] == old_pid
    # 另一槽位完全不受影响
    other = _exec(client, sid, "资产", "10001", 2)
    assert other.status_code == 200


def test_retry_succeeds_after_drop_and_new_cache_is_empty(client, app):
    """掉线后重试成功：新 PID 生效，预备语句重新创建，会话登记不变。"""
    pool = app.extensions["pool"]
    sid = _session(client, "retry-after-drop")
    # 重连后槽位换成 FakeConn，其 EXECUTE 固定回资产查询的那一行
    _bind(client, sid, "资产", "asset")
    before = _exec(client, sid, "资产", "10001", 1).get_json()

    from fakes import FakeConn

    pool._connect_fn = FakeFactory([ProbeThenDropConn(8888), FakeConn(7777)])
    failed = client.post("/api/connections/1/reconnect", json={})
    assert failed.status_code == 502
    ok = client.post("/api/connections/1/reconnect", json={})
    assert ok.status_code == 200
    new_pid = ok.get_json()["reconnect"]["new_pid"]

    # 会话登记未受影响，无需重新绑定即可查询；新连接从空缓存开始
    after = _exec(client, sid, "资产", "10001", 1)
    payload = after.get_json()
    assert after.status_code == 200
    assert payload["backend_pid"] == new_pid != before["backend_pid"]
    assert payload["did_prepare"] is True
    assert payload["row_count"] == before["row_count"]


def test_state_and_healthz_available_during_reconnect_wait(client, app):
    """候选连接等待数据库应答时，状态与健康检查仍可返回，另一槽位照常查询。"""
    pool = app.extensions["pool"]
    from fakes import FakeConn

    gate = threading.Event()
    stuck = FakeConn(5555)
    stuck.block_on_probe = gate
    pool._connect_fn = FakeFactory([stuck])

    done = threading.Event()
    box = {}

    def do_reconnect():
        resp = client.post("/api/connections/1/reconnect", json={})
        box["status"] = resp.status_code
        box["body"] = resp.get_json()
        done.set()

    t = threading.Thread(target=do_reconnect)
    t.start()
    assert stuck.probe_entered.wait(2.0)

    # 重连在途：状态接口与健康检查都能立即返回
    state = client.get("/api/state")
    assert state.status_code == 200
    slots = state.get_json()["slots"]
    assert slots[0]["busy"] is True
    assert slots[1]["connected"] is True

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.get_json()["ok"] is True

    sid = _session(client, "during-reconnect")
    _bind(client, sid, "资产", "asset")
    other = _exec(client, sid, "资产", "10001", 2)
    assert other.status_code == 200

    gate.set()
    assert done.wait(2.0)
    assert box["status"] == 200
    assert box["body"]["reconnect"]["new_pid"] == 5555
    t.join()
