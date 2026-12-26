"use strict";
const API = (window.QUEEN_API || "").replace(/\/$/, "");
const $ = id => document.getElementById(id);
const log = $("log"), input = $("input"), send = $("send"), errorBox = $("error"), auth = $("auth");

// сховище може бути недоступним (приватне вікно) — тоді працюємо лише в пам'яті
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} },
};
let code = store.get("queen.code") || "";
let history = [];
try {
  const saved = JSON.parse(store.get("queen.history") || "[]");
  if (Array.isArray(saved) && saved.length % 2 === 0) history = saved;
} catch {}
let abort = null;

function save() { store.set("queen.history", JSON.stringify(history.slice(-40))); }
function showError(text) { errorBox.textContent = text || ""; errorBox.hidden = !text; }

// Markdown: блоки ```, `код`, **жирний**. Лише через textContent, тому HTML з відповіді не виконується.
function render(el, text) {
  el.textContent = "";
  text.split("```").forEach((part, i) => {
    if (i % 2) {
      const pre = document.createElement("pre"), c = document.createElement("code");
      c.textContent = part.replace(/^[\w+#-]*\n/, "");
      pre.append(c); el.append(pre);
      return;
    }
    for (const token of part.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/)) {
      let tag = null, body = token;
      if (/^`.+`$/.test(token)) { tag = "code"; body = token.slice(1, -1); }
      else if (/^\*\*.+\*\*$/.test(token)) { tag = "strong"; body = token.slice(2, -2); }
      if (!tag) { el.append(body); continue; }
      const n = document.createElement(tag); n.textContent = body; el.append(n);
    }
  });
}
function copyButton(el, text) {
  if (!navigator.clipboard) return;
  const b = document.createElement("button");
  b.type = "button"; b.className = "copy"; b.textContent = "Копіювати";
  b.onclick = () => navigator.clipboard.writeText(text).then(() => b.textContent = "Скопійовано ✓", () => {});
  el.append(b);
}
function bubble(role, text) {
  $("empty").hidden = true;
  const el = document.createElement("div");
  el.className = "msg " + role;
  if (role === "user") el.textContent = text; else render(el, text);
  log.append(el);
  log.scrollTop = log.scrollHeight;
  return el;
}
function redraw() {
  log.querySelectorAll(".msg").forEach(e => e.remove());
  $("empty").hidden = history.length > 0;
  for (const m of history) { const el = bubble(m.role, m.content); if (m.role === "assistant") copyButton(el, m.content); }
}
function note(el, text) {
  const s = document.createElement("span"); s.className = "note"; s.textContent = text; el.append(s);
}

async function health() {
  const s = $("status");
  try {
    const r = await fetch(API + "/api/health", { cache: "no-store", signal: AbortSignal.timeout(8000) });
    const j = await r.json();
    s.textContent = j.status === "ok" ? "● онлайн" : j.status === "loading" ? "● модель завантажується" : "● офлайн";
    s.className = "status " + (j.status === "ok" ? "ok" : "bad");
  } catch {
    s.textContent = "● сервер недоступний"; s.className = "status bad";
  }
}

async function ask(question) {
  showError("");
  abort = new AbortController();
  send.textContent = "Стоп";
  const userEl = bubble("user", question), el = bubble("assistant", "");
  el.classList.add("dots");
  let answer = "", finish = null, problem = "", frame = 0;
  const paint = () => {
    frame = 0;
    const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
    el.classList.remove("dots"); render(el, answer);
    if (stick) log.scrollTop = log.scrollHeight;
  };
  try {
    const r = await fetch(API + "/api/chat", {
      method: "POST", signal: abort.signal,
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + code },
      body: JSON.stringify({ messages: [...history.slice(-10), { role: "user", content: question }] }),
    });
    if (!r.ok) {
      if (r.status === 401) { code = ""; auth.showModal(); }
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || `Сервер недоступний (HTTP ${r.status}).`);
    }
    const reader = r.body.getReader(), decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const events = buffer.split("\n\n");
      buffer = events.pop();
      for (const e of events) {
        if (!e.startsWith("data: ")) continue;
        const d = JSON.parse(e.slice(6));
        if (d.error) throw new Error(d.error);
        if (d.t) { answer += d.t; frame ||= requestAnimationFrame(paint); }
        if (d.done) finish = d.finish;
      }
    }
    if (!finish) throw new Error("З'єднання обірвалося. Спробуйте ще раз.");
  } catch (e) {
    if (e.name !== "AbortError") problem = e instanceof TypeError ? "Сервер недоступний. Перевірте з'єднання." : e.message;
  }
  cancelAnimationFrame(frame);
  send.textContent = "Надіслати";
  const stopped = abort.signal.aborted;
  abort = null;
  if (answer) {
    history.push({ role: "user", content: question }, { role: "assistant", content: answer });
    save(); paint(); copyButton(el, answer);
    if (finish === "length") note(el, "Відповідь досягла межі довжини. Напишіть «продовжуй».");
    if (stopped || problem) note(el, "Відповідь неповна.");
  } else {
    userEl.remove(); el.remove();
    $("empty").hidden = history.length > 0;
    if (!input.value) input.value = question;   // щоб не набирати вдруге
  }
  showError(problem);
}

$("form").onsubmit = e => {
  e.preventDefault();
  if (abort) return abort.abort();
  const q = input.value.trim();
  if (!q) return;
  if (!code) return auth.showModal();
  input.value = ""; input.style.height = "";
  ask(q);
};
input.onkeydown = e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && matchMedia("(pointer:fine)").matches) {
    e.preventDefault();
    if (!abort) $("form").requestSubmit();
  }
};
input.oninput = () => { input.style.height = "auto"; input.style.height = input.scrollHeight + 2 + "px"; };
$("clear").onclick = () => {
  if (abort) return showError("Спершу зупиніть відповідь.");
  history = []; save(); redraw(); showError("");
};
auth.onclose = () => { const v = $("code").value.trim(); if (v) { code = v; store.set("queen.code", v); } $("code").value = ""; };

redraw();
health();
setInterval(health, 30000);
if (!code) auth.showModal();
