/* LCC inbox UI — vanilla JS, no build step.
   Three views: Inbox (triage), Task (timeline), Fleet (resources + learning). */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// ---------------------------------------------------------------- view switching
$$(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    $$(".view").forEach((v) => v.classList.remove("active"));
    $(`#view-${btn.dataset.view}`).classList.add("active");
    if (btn.dataset.view === "fleet") refreshFleet();
    if (btn.dataset.view === "inbox") refreshInbox();
    if (btn.dataset.view === "chat") refreshChat();
  });
});

// ---------------------------------------------------------------- inbox
async function refreshInbox() {
  try {
    const res = await fetch("/api/inbox");
    const data = await res.json();
    renderTasks(data.tasks || []);
    renderApprovals(data.approvals || []);
    renderEvents(data.events || []);
    renderRecs(data.recommendations || []);
    $("#tasks-count").textContent = (data.tasks || []).length;
    $("#approvals-count").textContent = (data.approvals || []).length;
    $("#events-count").textContent = (data.events || []).length;
    $("#recs-count").textContent = (data.recommendations || []).length;
  } catch (err) {
    console.error("inbox refresh failed:", err);
  }
}

function statusClass(status) {
  if (["complete"].includes(status)) return "ok";
  if (["running", "pending", "queued"].includes(status)) return "busy";
  return "bad"; // failed / blocked
}

function renderTasks(tasks) {
  const ul = $("#task-list");
  ul.innerHTML = "";
  for (const t of tasks) {
    const li = document.createElement("li");
    li.className = "card";
    li.innerHTML = `
      <div class="card-head">
        <span class="badge ${statusClass(t.status)}">${t.status}</span>
        <code>${t.id}</code>
        <span class="muted">${t.source || "human"}</span>
      </div>
      <div class="card-body">${escapeHtml(t.goal)}</div>
      <div class="card-foot muted">${t.repo_path} · ${t.task_type || "?"} · ${t.updated_at || ""}</div>`;
    li.addEventListener("click", () => openTask(t.id));
    ul.appendChild(li);
  }
}

function renderApprovals(approvals) {
  const ul = $("#approval-list");
  ul.innerHTML = "";
  for (const a of approvals) {
    const li = document.createElement("li");
    li.className = "card";
    li.innerHTML = `
      <div class="card-head"><span class="badge busy">${a.kind}</span><code>#${a.id}</code></div>
      <div class="card-body">${escapeHtml(a.detail)}</div>
      <div class="card-foot">
        <button data-decide="approved" data-id="${a.id}">Approve</button>
        <button data-decide="rejected" data-id="${a.id}">Reject</button>
      </div>`;
    ul.appendChild(li);
  }
  ul.querySelectorAll("button[data-decide]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      await fetch(`/api/approvals/${btn.dataset.id}/decide`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: btn.dataset.decide }),
      });
      refreshInbox();
    });
  });
}

function renderEvents(events) {
  const ul = $("#event-list");
  ul.innerHTML = "";
  for (const ev of events) {
    const li = document.createElement("li");
    li.className = "card";
    li.innerHTML = `
      <div class="card-head"><span class="badge">${escapeHtml(ev.kind)}</span><code>#${ev.id}</code></div>
      <div class="card-body muted">${escapeHtml(ev.repo_path || "—")}</div>
      <div class="card-foot muted">${ev.created_at}</div>`;
    ul.appendChild(li);
  }
}

function renderRecs(recs) {
  const ul = $("#rec-list");
  ul.innerHTML = "";
  for (const r of recs) {
    const li = document.createElement("li");
    li.className = "card";
    li.innerHTML = `
      <div class="card-head"><span class="badge busy">${escapeHtml(r.kind)}</span><code>#${r.id}</code></div>
      <div class="card-body">${escapeHtml(r.detail)}</div>`;
    ul.appendChild(li);
  }
}

// ---------------------------------------------------------------- task view
async function openTask(taskId) {
  $("#task-id-input").value = taskId;
  await loadTask();
  $$(".tab").forEach((b) => b.classList.remove("active"));
  document.querySelector('[data-view="task"]').classList.add("active");
  $$(".view").forEach((v) => v.classList.remove("active"));
  $("#view-task").classList.add("active");
}

$("#task-load").addEventListener("click", loadTask);
$("#task-id-input").addEventListener("keydown", (e) => { if (e.key === "Enter") loadTask(); });

async function loadTask() {
  const id = $("#task-id-input").value.trim();
  if (!id) return;
  try {
    const res = await fetch(`/api/tasks/${encodeURIComponent(id)}`);
    if (!res.ok) { $("#task-status").textContent = "not found"; $("#timeline").innerHTML = ""; return; }
    const t = await res.json();
    $("#task-status").textContent = t.status;
    $("#task-status").className = `pill ${statusClass(t.status)}`;
    $("#task-meta").innerHTML = `
      <div><b>goal:</b> ${escapeHtml(t.goal)}</div>
      <div><b>repo:</b> ${escapeHtml(t.repo_path)}</div>
      <div><b>type:</b> ${escapeHtml(t.task_type || "?")} · <b>source:</b> ${escapeHtml(t.source || "human")}</div>
      <div><b>stages:</b> ${(t.stages || []).map((s) => `${escapeHtml(s.stage)}(${s.status})`).join(" → ") || "—"}</div>`;
    renderTimeline(t.transcript || []);
  } catch (err) {
    $("#task-status").textContent = "error";
  }
}

function renderTimeline(entries) {
  const ul = $("#timeline");
  ul.innerHTML = "";
  for (const e of entries) {
    const li = document.createElement("li");
    li.className = `tl-item tl-${e.type}`;
    li.innerHTML = `
      <span class="tl-type">${escapeHtml(e.type)}</span>
      <span class="tl-time muted">${e.timestamp || ""}</span>
      <div class="tl-content">${escapeHtml(e.content || "")}</div>`;
    ul.appendChild(li);
  }
  li_scroll_bottom();
}

function li_scroll_bottom() {
  const el = $("#timeline");
  if (el) el.scrollTop = el.scrollHeight;
}

// ---------------------------------------------------------------- fleet
async function refreshFleet() {
  try {
    const res = await fetch("/api/fleet");
    const f = await res.json();
    // memory gauge
    const g = $("#memory-gauge");
    if (f.memory && f.memory.free_gb !== undefined) {
      const pct = Math.max(0, Math.min(100, 100 - (f.memory.free_gb / 32) * 100));
      g.innerHTML = `
        <div class="bar"><div class="fill ${pct > 75 ? "bad" : pct > 50 ? "busy" : "ok"}" style="width:${pct}%"></div></div>
        <div class="muted">free: ${f.memory.free_gb} GB · swap: ${f.memory.swap_used_mb} MB · ceiling: ${f.memory.ceiling_gb} GB</div>`;
    } else {
      g.innerHTML = `<div class="muted">${escapeHtml(JSON.stringify(f.memory || {}))}</div>`;
    }
    $("#usage-today").innerHTML = f.usage_today
      ? `<div>tokens: ${f.usage_today.tokens} · wall clock: ${Math.round(f.usage_today.wall_clock_seconds)}s</div>`
      : "<div class='muted'>—</div>";
    const rates = f.role_rates || {};
    $("#role-rates").innerHTML = Object.keys(rates).length
      ? Object.entries(rates).map(([role, r]) => `<div>${escapeHtml(role)}: mean ${Number(r.mean_score).toFixed(2)} (n=${r.samples})</div>`).join("")
      : "<div class='muted'>no outcomes yet</div>";
    $("#tiers").innerHTML = (await (await fetch("/api/tiers")).json()).map((t) => `<div>${escapeHtml(t.path)}: <b>${escapeHtml(t.tier)}</b></div>`).join("") || "<div class='muted'>none registered</div>";
    const lessonsUl = $("#lessons");
    lessonsUl.innerHTML = "";
    for (const l of f.lessons || []) {
      const li = document.createElement("li");
      li.className = "card";
      li.innerHTML = `<div class="card-head"><span class="badge">${escapeHtml(l.task_type)}</span><span class="muted">conf ${Number(l.confidence).toFixed(2)}</span></div><div class="card-body">${escapeHtml(l.lesson)}</div>`;
      lessonsUl.appendChild(li);
    }
    // LM Studio status pill
    const pill = $("#lmstatus");
    if (f.lmstudio && f.lmstudio.reachable) {
      pill.textContent = `LM Studio ✓ (${f.lmstudio.models_count} models)`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "LM Studio ✗";
      pill.className = "pill bad";
    }
  } catch (err) {
    console.error("fleet refresh failed:", err);
  }
}

// ---------------------------------------------------------------- intake form
$("#intake-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const out = $("#intake-result");
  out.textContent = "submitting…";
  try {
    const res = await fetch("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        goal: $("#intake-goal").value,
        repo_path: $("#intake-repo").value,
        constraints: $("#intake-constraints").value,
      }),
    });
    const data = await res.json();
    if (!res.ok) { out.textContent = `blocked: ${data.detail || res.status}`; out.className = "result bad"; return; }
    out.textContent = `task ${data.id} created`; out.className = "result ok";
    $("#intake-goal").value = ""; $("#intake-constraints").value = "";
    refreshInbox();
  } catch (err) {
    out.textContent = `error: ${err}`; out.className = "result bad";
  }
});

// ---------------------------------------------------------------- live SSE stream
function connectStream() {
  try {
    const es = new EventSource("/api/tasks/stream");
    es.addEventListener("transcript", (ev) => {
      const data = JSON.parse(ev.data);
      // live-append to timeline if the current task view is showing this task
      if ($("#task-id-input").value.trim() === data.task_id) {
        const ul = $("#timeline");
        const li = document.createElement("li");
        li.className = `tl-item tl-${data.entry.type}`;
        li.innerHTML = `<span class="tl-type">${escapeHtml(data.entry.type)}</span><span class="tl-time muted">${data.entry.timestamp || ""}</span><div class="tl-content">${escapeHtml(data.entry.content || "")}</div>`;
        ul.appendChild(li);
        li_scroll_bottom();
      }
    });
    es.onerror = () => { es.close(); setTimeout(connectStream, 5000); };
  } catch (err) { /* SSE unavailable — polling fallback below */ }
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------------------------------------------------------------- global chat (G1)
let currentChannelId = null;

async function refreshChat() {
  await Promise.all([refreshChatChannels(), refreshChatModels()]);
}

async function refreshChatChannels() {
  try {
    const res = await fetch("/api/channels");
    const channels = await res.json();
    const ul = $("#chat-channel-list");
    ul.innerHTML = "";
    for (const ch of channels) {
      const li = document.createElement("li");
      li.className = "chat-channel" + (ch.id === currentChannelId ? " active" : "");
      li.textContent = `# ${ch.name}${ch.kind === "global" ? "" : " (" + ch.kind + ")"}`;
      li.addEventListener("click", () => selectChannel(ch.id));
      ul.appendChild(li);
    }
    if (!currentChannelId && channels.length) {
      const global = channels.find((c) => c.kind === "global") || channels[0];
      selectChannel(global.id);
      return;
    }
    if (currentChannelId) loadChatTranscript();
  } catch (err) { console.error("chat channels failed:", err); }
}

function selectChannel(channelId) {
  currentChannelId = channelId;
  $$("#chat-channel-list li").forEach((li) => li.classList.remove("active"));
  loadChatTranscript();
  fetch("/api/channels").then((r) => r.json()).then((channels) => {
    const i = channels.findIndex((c) => c.id === channelId);
    const lis = $("#chat-channel-list").children;
    if (lis[i]) lis[i].classList.add("active");
    const title = $("#chat-channel-title");
    const ch = channels.find((c) => c.id === channelId);
    if (ch) title.textContent = `# ${ch.name}`;
  });
}

async function loadChatTranscript() {
  if (!currentChannelId) return;
  try {
    const res = await fetch(`/api/channels/${currentChannelId}/messages`);
    const messages = await res.json();
    const box = $("#chat-transcript");
    box.innerHTML = "";
    for (const m of messages) {
      const row = document.createElement("div");
      row.className = `chat-msg chat-msg-${m.kind}`;
      const author = document.createElement("div");
      author.className = "chat-msg-author";
      author.textContent = m.author + (m.kind === "model" && m.token_count ? ` · ${m.token_count} tok` : "");
      const body = document.createElement("div");
      body.className = "chat-msg-body";
      body.textContent = m.body;
      row.appendChild(author);
      row.appendChild(body);
      box.appendChild(row);
    }
    box.scrollTop = box.scrollHeight;
  } catch (err) { console.error("transcript load failed:", err); }
}

$("#chat-form")?.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const input = $("#chat-input");
  const body = input.value.trim();
  if (!body || !currentChannelId) return;
  const sendBtn = $("#chat-send");
  const status = $("#chat-status");
  sendBtn.disabled = true;
  status.textContent = "waiting for the model…";
  try {
    const res = await fetch(`/api/channels/${currentChannelId}/messages`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body }),
    });
    const data = await res.json();
    if (!res.ok) {
      status.textContent = `blocked: ${data.detail || res.status}`;
      status.className = "bad";
    } else {
      status.textContent = data.error ? `responder failed: ${data.error}` : `replied in ${data.latency_ms} ms (${data.tokens || 0} tok)`;
      status.className = data.error ? "bad" : "ok";
    }
    input.value = "";
    await loadChatTranscript();
  } catch (err) {
    status.textContent = `error: ${err}`;
    status.className = "bad";
  } finally {
    sendBtn.disabled = false;
  }
});

async function refreshChatModels() {
  try {
    const res = await fetch("/api/models");
    const data = await res.json();
    const box = $("#chat-models");
    const mem = $("#chat-memory");
    const loaded = data.loaded || [];
    box.innerHTML = (data.models || []).map((m) =>
      `<div class="chat-model ${m.loaded ? "loaded" : ""}"><code>${escapeHtml(m.key)}</code>${m.loaded ? " ● loaded" : ""}</div>`
    ).join("") || `<div class="muted">${escapeHtml(data.error || "no models reported")}</div>`;
    const memory = data.memory || {};
    mem.innerHTML = memory.free_gb !== undefined
      ? `free: ${memory.free_gb} GB · swap: ${memory.swap_used_mb} MB · ceiling: ${memory.ceiling_gb} GB`
      : `<span class="muted">${escapeHtml(memory.error || "memory unavailable")}</span>`;
  } catch (err) {
    $("#chat-models").innerHTML = `<div class="muted">models unavailable: ${escapeHtml(String(err))}</div>`;
    $("#chat-memory").innerHTML = "";
  }
}

// ---------------------------------------------------------------- boot
refreshInbox();
refreshFleet();
connectStream();
setInterval(refreshInbox, 5000);
setInterval(refreshFleet, 10000);