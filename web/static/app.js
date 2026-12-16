/* LCC inbox UI — vanilla JS, no build step.
   Four views: Inbox (triage), Task (timeline), Fleet (resources + learning), Chat (G1/G2/G3 group chat). */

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

// ---------------------------------------------------------------- global chat (G1/G2/G3)
let currentChannelId = null;
let currentChannel = null;
let replyToId = null;   // G3 reply threading: the parent_message_id for the next send

function chatStatus(text, cls) {
  const el = $("#chat-status");
  if (el) { el.textContent = text; el.className = cls || "muted"; }
}

function updateReplyBar() {
  const bar = $("#chat-reply-bar");
  if (!bar) return;
  if (replyToId) {
    $("#chat-reply-to").textContent = replyToId;
    bar.classList.remove("hidden");
  } else {
    bar.classList.add("hidden");
  }
}

async function refreshChat() {
  await Promise.all([refreshChatChannels(), refreshChatModels(), refreshParticipants()]);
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
      const label = document.createElement("span");
      label.className = "chat-channel-label";
      label.textContent = `# ${ch.name}${ch.kind === "global" ? "" : " (" + ch.kind + ")"}`;
      label.title = ch.kind === "thread" ? `thread of #${channels.find((c) => c.id === ch.parent_channel_id)?.name || "?"}` : `responder: ${ch.default_responder}`;
      li.appendChild(label);
      if (ch.kind !== "global") {
        const del = document.createElement("button");
        del.className = "chat-channel-delete";
        del.textContent = "✕";
        del.title = "delete channel";
        del.addEventListener("click", async (ev) => {
          ev.stopPropagation();
          if (!confirm(`delete # ${ch.name}?`)) return;
          const r = await fetch(`/api/channels/${ch.id}`, { method: "DELETE" });
          if (!r.ok) {
            const d = await r.json().catch(() => ({}));
            chatStatus(`delete failed: ${d.detail || r.status}`, "bad");
            return;
          }
          if (currentChannelId === ch.id) { currentChannelId = null; currentChannel = null; }
          await refreshChatChannels();
        });
        li.appendChild(del);
      }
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
  replyToId = null;
  updateReplyBar();
  $$("#chat-channel-list li").forEach((li) => li.classList.remove("active"));
  loadChatTranscript();
  fetch("/api/channels").then((r) => r.json()).then((channels) => {
    const i = channels.findIndex((c) => c.id === channelId);
    const lis = $("#chat-channel-list").children;
    if (lis[i]) lis[i].classList.add("active");
    const ch = channels.find((c) => c.id === channelId);
    currentChannel = ch || null;
    const title = $("#chat-channel-title");
    if (ch) {
      title.textContent = `# ${ch.name}`;
      const bits = [ch.kind];
      if ((ch.members || []).length) bits.push(`${ch.members.length} members`);
      bits.push(`responder: ${ch.default_responder}`);
      title.title = bits.join(" · ");
    }
    const mergeBtn = $("#chat-merge-back");
    if (mergeBtn) mergeBtn.classList.toggle("hidden", !(ch && ch.kind === "thread"));
  });
}

async function loadChatTranscript() {
  if (!currentChannelId) return;
  try {
    const res = await fetch(`/api/channels/${currentChannelId}/messages`);
    const messages = await res.json();
    const box = $("#chat-transcript");
    box.innerHTML = "";
    const byId = new Map(messages.map((m) => [m.id, m]));
    // G3 reply threading: visual indent follows the parent_message_id chain, capped at
    // 4 levels — deeper structure is by *channel* (fork), not by CSS (pivot plan §2.7).
    const depthOf = (m) => {
      let d = 0;
      let cur = m;
      const seen = new Set();
      while (cur && cur.parent_message_id && !seen.has(cur.id)) {
        seen.add(cur.id);
        cur = byId.get(cur.parent_message_id);
        d += 1;
        if (d >= 4) break;
      }
      return d;
    };
    for (const m of messages) {
      const row = document.createElement("div");
      row.className = `chat-msg chat-msg-${m.kind}`;
      const depth = depthOf(m);
      if (depth) {
        // user messages sit right-aligned, so indent them from the right edge instead
        if (m.kind === "user") row.style.marginRight = `${Math.min(depth, 4) * 18}px`;
        else row.style.marginLeft = `${Math.min(depth, 4) * 18}px`;
      }
      const author = document.createElement("div");
      author.className = "chat-msg-author";
      // Per-message metadata footer (G2): tokens, latency, model, routing path for model replies.
      const meta = m.meta || {};
      const bits = [];
      if (m.kind === "model") {
        if (m.token_count) bits.push(`${m.token_count} tok`);
        if (meta.latency_ms) bits.push(`${meta.latency_ms} ms`);
        if (meta.model_key) bits.push(meta.model_key);
        if (meta.via) bits.push(meta.via + (meta.hop ? ` hop ${meta.hop}` : ""));
      } else if (m.kind === "triage_decision" || m.kind === "budget_block" || m.kind === "error") {
        if (meta.latency_ms) bits.push(`${meta.latency_ms} ms`);
      }
      author.textContent = m.author + (bits.length ? ` · ${bits.join(" · ")}` : "");
      const body = document.createElement("div");
      body.className = "chat-msg-body";
      body.textContent = m.body;
      row.appendChild(author);
      row.appendChild(body);
      // G3 message actions: reply (threading) and fork-thread (channel escape hatch).
      const actions = document.createElement("div");
      actions.className = "chat-msg-actions";
      const replyBtn = document.createElement("button");
      replyBtn.type = "button";
      replyBtn.textContent = "reply";
      replyBtn.addEventListener("click", () => { replyToId = m.id; updateReplyBar(); });
      const forkBtn = document.createElement("button");
      forkBtn.type = "button";
      forkBtn.textContent = "fork thread";
      forkBtn.title = "spawn a child thread channel seeded with this message";
      forkBtn.addEventListener("click", async () => {
        try {
          const r = await fetch(`/api/channels/${currentChannelId}/fork`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ seed_message_id: m.id }),
          });
          if (!r.ok) { const d = await r.json().catch(() => ({})); chatStatus(`fork failed: ${d.detail || r.status}`, "bad"); return; }
          const ch = await r.json();
          await refreshChatChannels();
          selectChannel(ch.id);
        } catch (err) { chatStatus(`fork failed: ${err}`, "bad"); }
      });
      actions.appendChild(replyBtn);
      actions.appendChild(forkBtn);
      row.appendChild(actions);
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
      body: JSON.stringify({ body, parent_id: replyToId }),
    });
    const data = await res.json();
    if (!res.ok) {
      status.textContent = `blocked: ${data.detail || res.status}`;
      status.className = "bad";
    } else {
      const replies = (data.replies || []).length;
      const errs = (data.errors || []).length;
      const blocked = (data.blocked || []).length;
      const parts = [data.mode === "none" ? "recorded (channel responder: none)" : `${data.mode || "?"}: ${replies} repl${replies === 1 ? "y" : "ies"}`];
      if (data.triage_decision) {
        const d = data.triage_decision.meta || {};
        parts.push(`triage → ${d.decision}${d.to ? ` ${d.to}` : ""}`);
      }
      if (blocked) parts.push(`${blocked} blocked`);
      if (errs) parts.push(`${errs} error${errs === 1 ? "" : "s"}`);
      if (!errs && !blocked) parts.push(`${data.latency_ms || 0} ms · ${data.tokens || 0} tok`);
      else parts.push(String((data.errors || [])[0]?.body || "").slice(0, 160));
      status.textContent = parts.join(" · ");
      status.className = (errs || blocked) ? "bad" : "ok";
    }
    input.value = "";
    replyToId = null;
    updateReplyBar();
    await loadChatTranscript();
  } catch (err) {
    status.textContent = `error: ${err}`;
    status.className = "bad";
  } finally {
    sendBtn.disabled = false;
  }
});

// ---------------------------------------------------------------- G3: channel creation, merge-back, reply cancel
$("#chat-channel-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("#chat-new-channel-name").value.trim();
  const kind = $("#chat-new-channel-kind").value;
  const members = $("#chat-new-channel-members").value.split(",").map((s) => s.trim()).filter(Boolean);
  if (!name) return;
  try {
    const r = await fetch("/api/channels", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, kind, members }),
    });
    if (!r.ok) { const d = await r.json().catch(() => ({})); chatStatus(`channel create failed: ${d.detail || r.status}`, "bad"); return; }
    const ch = await r.json();
    $("#chat-new-channel-name").value = "";
    $("#chat-new-channel-members").value = "";
    await refreshChatChannels();
    selectChannel(ch.id);
  } catch (err) { chatStatus(`channel create failed: ${err}`, "bad"); }
});

$("#chat-merge-back")?.addEventListener("click", async () => {
  if (!currentChannelId || !currentChannel || currentChannel.kind !== "thread") return;
  const summary = prompt("merge-back summary to post in the parent channel:");
  if (!summary || !summary.trim()) return;
  try {
    const r = await fetch(`/api/channels/${currentChannelId}/merge`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body: summary }),
    });
    if (!r.ok) { const d = await r.json().catch(() => ({})); chatStatus(`merge failed: ${d.detail || r.status}`, "bad"); return; }
    chatStatus("merged back to parent channel", "ok");
    await loadChatTranscript();
  } catch (err) { chatStatus(`merge failed: ${err}`, "bad"); }
});

$("#chat-reply-cancel")?.addEventListener("click", () => { replyToId = null; updateReplyBar(); });

// ---------------------------------------------------------------- @-mention autocomplete (G2)
let participantNames = [];
let mentionMatches = [];
let mentionIndex = 0;

async function refreshParticipants() {
  try {
    const res = await fetch("/api/participants");
    participantNames = (await res.json()).map((p) => p.name);
  } catch (err) { participantNames = []; }
}

function hideMentionPopup() {
  const popup = $("#chat-mention-popup");
  if (!popup) return;
  popup.classList.add("hidden");
  popup.innerHTML = "";
  mentionMatches = [];
  mentionIndex = 0;
}

function updateMentionPopup() {
  const input = $("#chat-input");
  const popup = $("#chat-mention-popup");
  if (!input || !popup) return;
  const caret = input.selectionStart == null ? input.value.length : input.selectionStart;
  const upto = input.value.slice(0, caret);
  const m = upto.match(/@([A-Za-z0-9._\-]*)$/);
  if (!m || !participantNames.length) return hideMentionPopup();
  const query = m[1].toLowerCase();
  mentionMatches = participantNames.filter((n) => n.toLowerCase().startsWith(query));
  if (!mentionMatches.length) return hideMentionPopup();
  if (mentionIndex >= mentionMatches.length) mentionIndex = 0;
  popup.innerHTML = "";
  mentionMatches.forEach((name, i) => {
    const opt = document.createElement("div");
    opt.className = "mention-option" + (i === mentionIndex ? " active" : "");
    const nameEl = document.createElement("span");
    nameEl.className = "mention-name";
    nameEl.textContent = `@${name}`;
    opt.appendChild(nameEl);
    opt.addEventListener("mousedown", (ev) => { ev.preventDefault(); completeMention(name); });
    popup.appendChild(opt);
  });
  popup.classList.remove("hidden");
}

function completeMention(name) {
  const input = $("#chat-input");
  if (!input) return;
  const caret = input.selectionStart == null ? input.value.length : input.selectionStart;
  const start = input.value.slice(0, caret).lastIndexOf("@");
  if (start < 0) return;
  input.value = input.value.slice(0, start) + `@${name} ` + input.value.slice(caret);
  const pos = start + name.length + 2;
  input.focus();
  input.setSelectionRange(pos, pos);
  hideMentionPopup();
}

$("#chat-input")?.addEventListener("input", updateMentionPopup);
$("#chat-input")?.addEventListener("keydown", (ev) => {
  const popup = $("#chat-mention-popup");
  const open = popup && !popup.classList.contains("hidden") && mentionMatches.length > 0;
  if (!open) return;
  if (ev.key === "Tab" || ev.key === "Enter") {
    ev.preventDefault();
    completeMention(mentionMatches[mentionIndex]);
  } else if (ev.key === "ArrowDown") {
    ev.preventDefault();
    mentionIndex = (mentionIndex + 1) % mentionMatches.length;
    updateMentionPopup();
  } else if (ev.key === "ArrowUp") {
    ev.preventDefault();
    mentionIndex = (mentionIndex - 1 + mentionMatches.length) % mentionMatches.length;
    updateMentionPopup();
  } else if (ev.key === "Escape") {
    hideMentionPopup();
  }
});
$("#chat-input")?.addEventListener("blur", () => setTimeout(hideMentionPopup, 120));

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