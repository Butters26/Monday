// Mercy Control Room — everything drawn here comes from her live trace (/events)
// or from her chat daemon (/say, /poll). Nothing is invented on the page.
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fmt = (n, d = 2) => (typeof n === "number" ? n.toFixed(d) : "–");
const clock = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString() : "");

const OUTCOME_CLASS = {
  HANDLED: "ok", DELIVERED: "ok", HANDLED_EMPTY: "empty",
  NOT_UNDERSTOOD: "warn", REJECTED: "warn", NO_RECEIVER: "warn", NO_ANSWER: "warn",
  CRASHED: "bad",
};
const COLOR = { ok: "#3ee6a0", empty: "#ffcf5c", warn: "#ff9d4d", bad: "#ff4d6d" };

const state = {
  lobes: [], ownThreads: new Set(), nodes: {}, turns: {}, bubbles: {},
  pendingSends: [], traceLive: false, msgs: 0, problems: 0, thoughts: 0,
  recent: [], feedLines: 0,
};

/* ---------------- brain map ---------------- */
const svg = $("map");
const NS = "http://www.w3.org/2000/svg";
const el = (tag, attrs = {}, parent) => {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
};
const pretty = (name) => name.replace(/_/g, " ");

function buildMap(lobes, own) {
  svg.innerHTML = "";
  const defs = el("defs", {}, svg);
  const g = el("radialGradient", { id: "thalGrad" }, defs);
  el("stop", { offset: "0%", "stop-color": "#3ee6d6", "stop-opacity": ".55" }, g);
  el("stop", { offset: "100%", "stop-color": "#151a2a" }, g);
  const spokes = el("g", {}, svg);
  state.zaps = el("g", {}, svg);
  const nodesLayer = el("g", {}, svg);
  state.nodes = {};
  const n = lobes.length, RX = 410, RY = 320;
  lobes.forEach((name, i) => {
    const a = (i / n) * Math.PI * 2 - Math.PI / 2;
    const x = Math.cos(a) * RX, y = Math.sin(a) * RY;
    el("line", { x1: 0, y1: 0, x2: x, y2: y, class: "spoke" }, spokes);
    const node = el("g", { class: "node" + (own.has(name) ? " own" : ""), transform: `translate(${x},${y})` }, nodesLayer);
    const halo = el("circle", { r: 34, class: "halo" }, node);
    el("circle", { r: 34, class: "core" }, node);
    const label = el("text", { y: 6 }, node); label.textContent = pretty(name);
    const count = el("text", { y: 54, class: "count" }, node); count.textContent = "0";
    const title = el("title", {}, node); title.textContent = `${name}${own.has(name) ? " (runs on its own thread)" : ""}`;
    state.nodes[name] = { x, y, node, halo, count, n: 0 };
  });
  const thal = el("g", { class: "node thal" }, nodesLayer);
  el("circle", { r: 46, class: "core" }, thal);
  const t = el("text", { y: 5 }, thal); t.textContent = "thalamus";
  state.nodes.__thal = { x: 0, y: 0 };
}

function flash(name, cls = "hot") {
  const nd = state.nodes[name];
  if (!nd || !nd.node) return;
  nd.node.classList.add(cls);
  clearTimeout(nd.timer);
  nd.timer = setTimeout(() => nd.node.classList.remove(cls), 500);
  nd.halo.animate([{ opacity: 0.9, r: 34 }, { opacity: 0, r: 60 }], { duration: 650, easing: "ease-out" });
}

function bump(name) {
  const nd = state.nodes[name];
  if (!nd || !nd.count) return;
  nd.n += 1;
  nd.count.textContent = nd.n;
}

function zap(from, to, cls) {
  const a = state.nodes[from], b = state.nodes[to];
  if (!a || !b || !state.zaps) return;
  // bend every message through the thalamus (it carries them all)
  const cx = (a.x + b.x) * 0.18, cy = (a.y + b.y) * 0.18;
  const d = `M${a.x},${a.y} Q${cx},${cy} ${b.x},${b.y}`;
  const path = el("path", { d, class: "zap", stroke: COLOR[cls] || COLOR.ok, opacity: 0.85 }, state.zaps);
  const len = path.getTotalLength();
  path.style.strokeDasharray = `${len}`;
  path.animate([{ strokeDashoffset: len }, { strokeDashoffset: 0, offset: 0.55 }, { strokeDashoffset: -len }],
    { duration: 900, easing: "ease-in-out" });
  const dot = el("circle", { r: 4.5, fill: COLOR[cls] || COLOR.ok }, state.zaps);
  const motion = el("animateMotion", { dur: "0.6s", path: d, fill: "freeze" }, dot);
  motion.beginElement?.();
  setTimeout(() => { path.remove(); dot.remove(); }, 950);
}

/* ---------------- chat ---------------- */
const log = $("log");
function addBubble(cls, whoHtml, bodyHtml, after) {
  const div = document.createElement("div");
  div.className = "msg " + cls;
  div.innerHTML = (whoHtml ? `<div class="who">${whoHtml}</div>` : "") + `<div class="body">${bodyHtml}</div>`;
  if (after && after.parentNode) after.after(div); else log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}
const sys = (text) => addBubble("sys", "", esc(text));
const err = (text) => addBubble("err", "", esc(text));

function yourBubble(text, ts) {
  return addBubble("you", `you <span>${clock(ts)}</span>`, esc(text));
}

function herBubble(turnId, ev, anchor) {
  const blank = ev.blank;
  const body = blank
    ? `<i>(said nothing)</i> — ${esc(ev.blank_cause || "no reason recorded")}`
    : esc(ev.reply);
  const div = addBubble("her" + (blank ? " blank" : ""),
    `mercy <span class="ms">${fmt(ev.ms, 0)} ms</span>`,
    body + `<br><button class="why-btn" type="button">why ▸</button><div class="why"></div>`, anchor);
  const btn = div.querySelector(".why-btn"), why = div.querySelector(".why");
  btn.onclick = () => {
    why.classList.toggle("open");
    btn.textContent = why.classList.contains("open") ? "why ▾" : "why ▸";
    if (why.classList.contains("open")) why.innerHTML = explainTurn(turnId);
  };
  return div;
}

function explainTurn(id) {
  const t = state.turns[id];
  if (!t) return "<i>No trace for this turn.</i>";
  const li = [];
  if (t.focus) li.push(`Her attention went to <b>${esc(t.focus.on)}</b> (${fmt(t.focus.score)}) because ${esc(t.focus.because)}.`);
  for (const b of t.bids) li.push(`<b>${esc(b.lobe)}</b> wanted to say <i>${esc(b.impulse)}</i> (strength ${fmt(b.strength)}) because ${esc(b.why)}.`);
  for (const d of t.decided) {
    const others = (d.others || []).map((o) => `${esc(o.from)} “${esc(o.impulse)}” ${fmt(o.score)}`).join(", ");
    li.push(`<span class="yes">Decided:</span> <b>${esc(d.purpose)}</b> — ${esc(d.situation)} (score ${fmt(d.score)})${others ? `; beat ${others}` : ""}.`);
  }
  for (const s of t.steps) li.push(`Step <b>${esc(s.step)}</b>: <span class="${s.status === "done" ? "yes" : "no"}">${esc(s.status)}</span> — ${esc(s.result)}`);
  for (const a of t.attempts) li.push(a.ok
    ? `<span class="yes">✓</span> “${esc(a.sentence)}”`
    : `<span class="no">✗</span> “${esc(a.sentence)}” — ${esc(a.reason)}`);
  if (t.done) li.push(`<span class="yes">Said:</span> “${esc(t.done.sentence)}” — ${esc(t.done.reason)} (after ${t.done.attempts} attempt${t.done.attempts === 1 ? "" : "s"}).`);
  if (t.end && t.end.failures && t.end.failures.length) li.push(`<span class="bad">Failures:</span> ${esc(JSON.stringify(t.end.failures))}`);
  if (t.end && t.end.error) li.push(`<span class="bad">Error:</span> ${esc(t.end.error)}`);
  li.push(`<span class="t">${t.messages} lobe messages in this turn.</span>`);
  return `<ol>${li.map((x) => `<li>${x}</li>`).join("")}</ol>`;
}

function turn(id) {
  return (state.turns[id] ||= { bids: [], decided: [], steps: [], attempts: [], messages: 0 });
}

/* ---------------- side panels ---------------- */
function showFocus(ev) {
  const top = Math.max(...(ev.competing || []).map((c) => c.score), ev.score || 0, 0.0001);
  const bars = (ev.competing || []).map((c) =>
    `<div class="bar"><i style="width:${Math.max(4, (c.score / top) * 100)}%"></i><span>${esc(c.id)} · ${fmt(c.score)}</span></div>`).join("");
  $("attn").className = "attn";
  $("attn").innerHTML = `<div class="on">on <b>${esc(ev.on)}</b></div>${bars}<div class="because">because ${esc(ev.because)}</div>`;
  $("focus-on").textContent = `${ev.focus} · “${ev.on}” · ${fmt(ev.score)}`;
}

function showFeeling(ev) {
  $("feel").className = "feel";
  $("feel").innerHTML = `<div class="big">${esc(ev.why)}</div>
    <div class="because">wants to say “${esc(ev.impulse)}” · strength ${fmt(ev.strength)}</div>
    <div class="bar"><i style="width:${Math.min(100, Math.max(3, (ev.strength || 0) * 100))}%"></i></div>
    <div class="because">${clock(ev.ts)}</div>`;
}

function showDecision(id) {
  const t = state.turns[id];
  if (!t || !t.decided.length) return;
  const rows = [];
  for (const d of t.decided) {
    rows.push(`<div class="row won">▶ ${esc(d.purpose)} <span class="t">(${esc(d.situation)}, ${fmt(d.score)})</span></div>`);
    for (const o of d.others || []) rows.push(`<div class="row lost">  · ${esc(o.from)}: ${esc(o.impulse)} (${fmt(o.score)})</div>`);
  }
  for (const s of t.steps) rows.push(`<div class="row step-${esc(s.status)}">${esc(s.step)}: ${esc(s.status)} — ${esc(s.result)}</div>`);
  $("decide").className = "decide";
  $("decide").innerHTML = rows.join("");
}

function addItem(pane, cls, html, ts) {
  const box = $("pane-" + pane);
  const note = box.querySelector(".empty-note");
  if (note) note.remove();
  const div = document.createElement("div");
  div.className = "item " + cls;
  div.innerHTML = `<div class="t">${clock(ts)}</div>${html}`;
  box.prepend(div);
  while (box.children.length > 300) box.lastChild.remove();
}

function problem(cls, html, ts) {
  state.problems += 1;
  $("st-problems").textContent = state.problems;
  $("tab-problems").textContent = state.problems;
  addItem("problems", cls, html, ts);
}

function feed(ev) {
  const box = $("pane-feed");
  const d = document.createElement("div");
  d.textContent = JSON.stringify(ev);
  d.title = d.textContent;
  box.prepend(d);
  if (box.children.length > 400) box.lastChild.remove();
}

/* ---------------- trace events ---------------- */
function onEvent(ev) {
  const live = ev.ts && Date.now() / 1000 - ev.ts < 6; // animate only what is happening now
  if (ev.kind !== "message" && ev.kind !== "handled") feed(ev);
  switch (ev.kind) {
    case "room_hello": state.traceLive = true; sys(`connected to her live trace`); break;
    case "room_wait": break;
    case "room_error": err(ev.error); break;
    case "boot":
      state.lobes = ev.lobes || [];
      state.ownThreads = new Set(ev.running_on_own || []);
      $("st-lobes").textContent = state.lobes.length;
      buildMap(state.lobes, state.ownThreads);
      sys(`she booted (pid ${ev.pid}) with ${state.lobes.length} lobes`);
      break;
    case "turn_start": {
      const t = turn(ev.turn); t.start = ev;
      $("st-turns").textContent = Object.keys(state.turns).filter((k) => state.turns[k].start).length;
      let b = state.pendingSends.shift();
      if (!b) b = yourBubble(ev.text, ev.ts);
      state.bubbles[ev.turn] = b;
      if (live && b) b.insertAdjacentHTML("afterend", `<div class="msg sys pending" data-turn="${esc(ev.turn)}"><span class="typing"><i></i><i></i><i></i></span></div>`);
      break;
    }
    case "turn_end": {
      const t = turn(ev.turn); t.end = ev;
      const anchor = state.bubbles[ev.turn];
      document.querySelectorAll(`.pending[data-turn="${CSS.escape(ev.turn)}"]`).forEach((n) => n.remove());
      if (!t.rendered) { t.rendered = herBubble(ev.turn, ev, anchor); }
      if (ev.blank) problem("bad", `Blank reply to “${esc(t.start?.text)}” — ${esc(ev.blank_cause)}`, ev.ts);
      if (ev.error) problem("bad", `Turn error: ${esc(ev.error)}`, ev.ts);
      showDecision(ev.turn);
      break;
    }
    case "message": {
      state.msgs += 1; $("st-msgs").textContent = state.msgs;
      if (ev.turn) turn(ev.turn).messages += 1;
      const cls = OUTCOME_CLASS[ev.outcome] || "ok";
      if (live) { zap(ev.from, ev.to, cls); state.recent.push(Date.now()); pulseOrb(); }
      if (cls === "warn" || cls === "bad")
        problem(cls, `<b>${esc(ev.from)}</b> → <b>${esc(ev.to)}</b> [${esc(ev.type)}]: <b>${esc(ev.outcome)}</b>${ev.error ? " — " + esc(ev.error) : ""}`, ev.ts);
      if (cls === "bad" && state.nodes[ev.to]) flash(ev.to, "badnode");
      break;
    }
    case "handled":
      bump(ev.lobe);
      if (live) flash(ev.lobe);
      if (ev.status && ev.status !== "success")
        problem("warn", `<b>${esc(ev.lobe)}</b> handled [${esc(ev.msg_type)}] with status <b>${esc(ev.status)}</b>`, ev.ts);
      break;
    case "attention_focus": if (ev.turn) turn(ev.turn).focus = ev; showFocus(ev); break;
    case "executive_bid":
      if (ev.turn) turn(ev.turn).bids.push(ev);
      if (ev.lobe === "emotion") showFeeling(ev);
      break;
    case "executive_decided": if (ev.turn) turn(ev.turn).decided.push(ev); showDecision(ev.turn); break;
    case "executive_step": if (ev.turn) turn(ev.turn).steps.push(ev); showDecision(ev.turn); break;
    case "reply_attempt": if (ev.turn) turn(ev.turn).attempts.push(ev); break;
    case "reply_done": if (ev.turn) turn(ev.turn).done = ev; break;
    case "thought":
      state.thoughts += 1; $("tab-thoughts").textContent = state.thoughts;
      addItem("thoughts", "thought",
        `About <b>${esc(ev.about)}</b> — started from ${esc(ev.started_from)}` +
        (ev.leads_to ? `<br>→ ${esc(ev.leads_to)}` : "") + (ev.unsure ? `<br><span class="t">unsure: ${esc(ev.unsure)}</span>` : "") +
        (ev.problem ? `<br><span class="t">problem: ${esc(ev.problem)}</span>` : ""), ev.ts);
      break;
    case "uncaught_error": problem("bad", `Uncaught error in <b>${esc(ev.thread)}</b>: ${esc(ev.error || ev.message)}<pre>${esc(ev.traceback || "")}</pre>`, ev.ts); break;
    case "printed_warning": problem("warn", `${esc(ev.thread || "")}: ${esc(ev.line || ev.text || JSON.stringify(ev))}`, ev.ts); break;
    case "announce": if (live) (ev.to || []).forEach((to) => zap(ev.from, to, "ok")); break;
  }
}

function pulseOrb() {
  const o = $("orb");
  o.classList.add("pulse");
  clearTimeout(pulseOrb.t);
  pulseOrb.t = setTimeout(() => o.classList.remove("pulse"), 180);
}

setInterval(() => {
  const now = Date.now();
  state.recent = state.recent.filter((t) => now - t < 5000);
  $("st-rate").textContent = (state.recent.length / 5).toFixed(1);
}, 1000);

function connect() {
  const es = new EventSource("/events");
  es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
  es.onerror = () => { state.traceLive = false; };
}

/* ---------------- talking ---------------- */
$("say").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = $("text"), text = input.value.trim();
  if (!text) return;
  input.value = "";
  const btn = e.target.querySelector("button");
  btn.disabled = true;
  const mine = yourBubble(text, Date.now() / 1000);
  state.pendingSends.push(mine);
  try {
    const r = await fetch("/say", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
    const data = await r.json();
    if (!data.ok) { err(data.error || "Mercy error"); state.pendingSends = state.pendingSends.filter((b) => b !== mine); }
    else {
      // If the trace isn't running, show the daemon's answer directly (marked as not traced).
      setTimeout(() => {
        const traced = Object.values(state.bubbles).includes(mine);
        if (!traced) {
          state.pendingSends = state.pendingSends.filter((b) => b !== mine);
          addBubble("her", "mercy <span class=\"ms\">(no trace for this reply)</span>", esc(data.reply || "(nothing)"), mine);
        }
      }, 2000);
      for (const u of data.unprompted || []) addBubble("her own", "mercy · on her own", esc(u));
    }
  } catch (ex) {
    err("Could not reach the control room server: " + ex);
  } finally {
    btn.disabled = false;
    input.focus();
  }
});

async function pollOwn() {
  try {
    const r = await fetch("/poll");
    const data = await r.json();
    for (const u of data.pending || []) addBubble("her own", "mercy · on her own", esc(u));
  } catch (_) { /* server down: status shows it */ }
}

async function status() {
  try {
    const s = await (await fetch("/status")).json();
    const pill = $("st-daemon");
    pill.textContent = s.alive ? `running · pid ${s.pid}` : "not running";
    pill.className = "pill " + (s.alive ? "up" : "down");
    $("orb").classList.toggle("dead", !s.alive);
  } catch (_) {
    $("st-daemon").textContent = "room offline";
    $("st-daemon").className = "pill down";
  }
}

document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("on", x === b));
  ["problems", "thoughts", "feed"].forEach((p) => $("pane-" + p).classList.toggle("hidden", p !== b.dataset.tab));
}));

connect();
status(); setInterval(status, 5000);
setInterval(pollOwn, 4000);
$("text").focus();
