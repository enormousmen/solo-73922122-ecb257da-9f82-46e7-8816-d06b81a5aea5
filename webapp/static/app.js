"use strict";

const state = {
  sessionId: null,
  session: null,
  slots: [],
};
let knownSessionIds = [];

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
  let payload = null;
  try {
    payload = await resp.json();
  } catch (_e) {
    payload = { ok: false, error: { message: `HTTP ${resp.status}` } };
  }
  if (!resp.ok || !payload.ok) {
    const err = new Error(payload?.error?.message || `HTTP ${resp.status}`);
    err.detail = payload?.error?.detail || "";
    err.code = payload?.error?.code || "";
    throw err;
  }
  return payload;
}

function showError(text, detail) {
  const box = $("#error-box");
  box.classList.remove("hidden");
  box.textContent = detail ? `${text}\n${detail}` : text;
}

function clearError() {
  $("#error-box").classList.add("hidden");
  $("#error-box").textContent = "";
}

function queryLabel(queryId) {
  const q = window.QUERIES.find((item) => item.id === queryId);
  return q ? q.label : queryId;
}


function renderSlots() {
  const allConnected = state.slots.every((s) => s.connected);
  const badge = $("#conn-badge");
  badge.textContent = allConnected ? "物理连接就绪" : "有物理连接断开";
  badge.className = `badge ${allConnected ? "ok" : "bad"}`;

  for (const slot of state.slots) {
    const card = document.querySelector(`.slot[data-slot="${slot.slot}"]`);
    if (!card) continue;
    card.classList.toggle("busy", slot.busy);
    card.classList.toggle("dead", !slot.connected);
    $('[data-role="state"]', card).textContent = !slot.connected
      ? "断开"
      : slot.busy
        ? "使用中"
        : "空闲";
    $('[data-role="pid"]', card).textContent = slot.pid ?? "—";
    const prepared = slot.prepared.length
      ? `<span class="prepared-chips">${slot.prepared
          .map((name) => `<span class="chip">${name}</span>`)
          .join("")}</span>`
      : "（无）";
    $('[data-role="prepared"]', card).innerHTML = `${prepared} <span class="hint">${slot.prepared_count}/${slot.max_prepared}</span>`;
    const rc = slot.last_reconnect;
    $('[data-role="reconnect"]', card).textContent = rc
      ? `${rc.ok ? "成功" : "失败"}：${rc.message}（${rc.old_pid} → ${rc.new_pid ?? "—"}）`
      : "—";
    const btn = $('[data-action="reconnect"]', card);
    btn.disabled = slot.busy;
    $$('[data-action="reconnect-fail"]', card).forEach((b) => {
      b.disabled = slot.busy;
    });
  }
}

function renderSession() {
  const body = $("#session-body");
  const empty = $("#session-empty");
  if (!state.session) {
    body.classList.add("hidden");
    empty.classList.remove("hidden");
    return;
  }
  body.classList.remove("hidden");
  empty.classList.add("hidden");
  $("#session-label").textContent = state.session.id;
  $("#session-revision").textContent = String(state.session.revision);
  $("#session-accepted").textContent = String(state.session.accepted_count);

  const names = state.session.bindings.map((b) => b.name);
  $("#name-list").innerHTML = names.map((n) => `<option value="${escapeHtml(n)}"></option>`).join("");
  // 切换会话时保留输入框内容，便于直接点击“切回已有会话”
  $("#session-id").value = state.session.id;
  $("#session-list").innerHTML = knownSessionIds
    .map((id) => `<option value="${escapeHtml(id)}"></option>`)
    .join("");

  const rows = $("#binding-rows");
  if (!state.session.bindings.length) {
    rows.innerHTML = `<tr><td colspan="5" class="empty">还没有登记</td></tr>`;
  } else {
    rows.innerHTML = state.session.bindings
      .map(
        (b) => `<tr>
          <td>${escapeHtml(b.name)}</td>
          <td>${escapeHtml(queryLabel(b.query_id))}</td>
          <td>v${b.revision}</td>
          <td>${escapeHtml(b.bound_at)}</td>
          <td><button class="btn ghost danger" data-unbind="${escapeHtml(b.name)}">解绑</button></td>
        </tr>`
      )
      .join("");
    $$("[data-unbind]", rows).forEach((btn) => {
      btn.addEventListener("click", () => unbind(btn.dataset.unbind));
    });
  }
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

function renderResult(payload) {
  $("#result-empty").classList.add("hidden");
  $("#result-body").classList.remove("hidden");

  const slotTag = $('[data-role="slot"]', $("#result-body"));
  slotTag.textContent = `物理连接 #${payload.slot}`;
  slotTag.className = "tag ok";
  $('[data-role="pid"]', $("#result-body")).textContent = `后端 PID ${payload.backend_pid}`;
  const prep = $('[data-role="prepare"]', $("#result-body"));
  if (payload.did_prepare) {
    prep.textContent = payload.reprepared ? "本次执行了 PREPARE（缓存失效后重建）" : "本次执行了 PREPARE";
    prep.className = "tag warn";
  } else {
    prep.textContent = "复用已有 PREPARE";
    prep.className = "tag ok";
  }
  $('[data-role="elapsed"]', $("#result-body")).textContent = `${payload.elapsed_ms} ms`;
  $('[data-role="revision"]', $("#result-body")).textContent =
    `${payload.name} · 绑定 v${payload.binding_revision}`;

  const note = $("#result-note");
  const notes = [];
  if (payload.evicted_statements?.length) {
    notes.push(`为容纳本条预备语句，已 DEALLOCATE：${payload.evicted_statements.join(", ")}`);
  }
  if (payload.reprepared) notes.push("缓存与实际不一致，已自动重建预备语句。");
  if (notes.length) {
    note.classList.remove("hidden");
    note.textContent = notes.join(" ");
  } else {
    note.classList.add("hidden");
  }

  const thead = $("#result-table thead");
  const tbody = $("#result-table tbody");
  thead.innerHTML = `<tr>${payload.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr>`;
  if (!payload.rows.length) {
    tbody.innerHTML = `<tr><td colspan="${payload.columns.length || 1}" class="empty">没有匹配记录</td></tr>`;
  } else {
    tbody.innerHTML = payload.rows
      .map((row) => `<tr>${row.map((cell) => `<td>${escapeHtml(cell)}</td>`).join("")}</tr>`)
      .join("");
  }
}

async function refreshState() {
  try {
    const payload = await api("GET", "/api/state");
    state.slots = payload.slots;
    knownSessionIds = payload.sessions.map((s) => s.id);
    renderSlots();
    $("#session-list").innerHTML = knownSessionIds
      .map((id) => `<option value="${escapeHtml(id)}"></option>`)
      .join("");
    if (!state.sessionId) return;
    const session = payload.sessions.find((s) => s.id === state.sessionId);
    if (session) {
      state.session = session;
      renderSession();
    }
  } catch (err) {
    showError("刷新状态失败", err.detail || err.message);
  }
}

async function loadSession() {
  if (!state.sessionId) return;
  const payload = await api("GET", `/api/sessions/${encodeURIComponent(state.sessionId)}`);
  state.session = payload.session;
  renderSession();
}

function setBusy(button, busy) {
  if (!button) return;
  if (busy) {
    button.dataset.wasDisabled = button.disabled ? "1" : "0";
    button.disabled = true;
  } else if (button.dataset.wasDisabled !== "1") {
    button.disabled = false;
  }
}

async function createSession(ev) {
  ev.preventDefault();
  clearError();
  const input = $("#session-id");
  const body = input.value.trim() ? { id: input.value.trim() } : {};
  const btn = $("#create-session");
  setBusy(btn, true);
  try {
    const payload = await api("POST", "/api/sessions", body);
    state.sessionId = payload.session.id;
    state.session = payload.session;
    input.value = payload.session.id;
    renderSession();
    await refreshState();
  } catch (err) {
    showError("开启会话失败", err.detail || err.message);
  } finally {
    setBusy(btn, false);
  }
}

async function switchSession(ev) {
  ev.preventDefault();
  clearError();
  const sid = $("#session-id").value.trim();
  if (!sid) {
    showError("请先填写要切回的会话标识");
    return;
  }
  const btn = $("#switch-session");
  setBusy(btn, true);
  try {
    const payload = await api("GET", `/api/sessions/${encodeURIComponent(sid)}`);
    state.sessionId = sid;
    state.session = payload.session;
    renderSession();
    await refreshState();
  } catch (err) {
    showError("切回会话失败", err.detail || err.message);
  } finally {
    setBusy(btn, false);
  }
}

async function closeSession() {
  if (!state.sessionId) return;
  const btn = $("#close-session");
  setBusy(btn, true);
  try {
    await api("DELETE", `/api/sessions/${encodeURIComponent(state.sessionId)}`);
  } catch (err) {
    showError("结束会话失败", err.detail || err.message);
    return;
  } finally {
    setBusy(btn, false);
  }
  state.sessionId = null;
  state.session = null;
  $("#session-id").value = "";
  renderSession();
  await refreshState();
}

async function bindQuery(ev) {
  ev.preventDefault();
  clearError();
  const name = $("#bind-name").value.trim();
  const queryId = $("#bind-query").value;
  const btn = $("#bind-form button[type=submit]");
  setBusy(btn, true);
  try {
    const payload = await api(
      "POST",
      `/api/sessions/${encodeURIComponent(state.sessionId)}/bindings`,
      { name, query_id: queryId }
    );
    state.session = payload.session;
    renderSession();
    $("#exec-name").value = name;
    await refreshState();
  } catch (err) {
    showError("登记失败", err.detail || err.message);
  } finally {
    setBusy(btn, false);
  }
}

async function unbind(name) {
  clearError();
  try {
    const payload = await api(
      "DELETE",
      `/api/sessions/${encodeURIComponent(state.sessionId)}/bindings/${encodeURIComponent(name)}`
    );
    state.session = payload.session;
    renderSession();
    await refreshState();
  } catch (err) {
    showError("解绑失败", err.detail || err.message);
  }
}

async function execute(ev) {
  ev.preventDefault();
  clearError();
  const name = $("#exec-name").value.trim();
  const param = $("#exec-param").value.trim();
  const slot = $("#exec-slot").value;
  const btn = $("#exec-form button[type=submit]");
  setBusy(btn, true);
  try {
    const payload = await api(
      "POST",
      `/api/sessions/${encodeURIComponent(state.sessionId)}/execute`,
      { name, param, slot }
    );
    renderResult(payload);
    await refreshState();
  } catch (err) {
    showError("执行失败", [err.message, err.detail].filter(Boolean).join("\n"));
    await refreshState();
  } finally {
    setBusy(btn, false);
  }
}

async function reconnect(slot, simulate) {
  clearError();
  const label = simulate ? "模拟重连" : "重连";
  const card = document.querySelector(`.slot[data-slot="${slot}"]`);
  const buttons = card ? $$(".slot-actions .btn", card) : [];
  const local = state.slots.find((s) => s.slot === slot);
  if (local?.busy || buttons.some((b) => b.disabled)) return; // 已在执行或正在使用中
  buttons.forEach((b) => setBusy(b, true));
  if (local) local.busy = true;
  renderSlots();
  try {
    const payload = await api(
      "POST",
      `/api/connections/${slot}/reconnect`,
      simulate ? { simulate_failure: true } : {}
    );
    state.slots = payload.slots;
    renderSlots();
    if (state.sessionId) await loadSession();
  } catch (err) {
    showError(`${label}失败`, [err.message, err.detail].filter(Boolean).join("\n"));
    await refreshState();
  } finally {
    buttons.forEach((b) => setBusy(b, false));
  }
}

let initialized = false;

function init() {
  if (initialized) return; // 防止重复绑定（脚本被加载两次或事件重复触发）
  initialized = true;
  $("#create-session").addEventListener("click", createSession);
  $("#switch-session").addEventListener("click", switchSession);
  $("#close-session").addEventListener("click", closeSession);
  $("#bind-form").addEventListener("submit", bindQuery);
  $("#exec-form").addEventListener("submit", execute);
  $("#refresh-all").addEventListener("click", refreshState);
  $$('[data-action="reconnect"]').forEach((btn) => {
    btn.addEventListener("click", () => reconnect(Number(btn.dataset.slot), false));
  });
  $$('[data-action="reconnect-fail"]').forEach((btn) => {
    btn.addEventListener("click", () => reconnect(Number(btn.dataset.slot), true));
  });
  refreshState();
  setInterval(refreshState, 4000);
}

document.addEventListener("DOMContentLoaded", init);
