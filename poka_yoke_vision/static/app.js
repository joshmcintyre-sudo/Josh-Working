/* Shared by every station screen: server calls, messages, dialogs, live picture, "why it failed" lists. */
"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const onEnter = (id, fn) => $(id).addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); fn(); } });

/* ---------- messages: stay up until read ---------- */
let toastEl = null, toastTimer = null;
function clearToast() { toastEl?.remove(); toastEl = null; clearTimeout(toastTimer); }
function toast(msg, good) {
  clearToast();
  toastEl = document.createElement("div"); toastEl.className = "toast" + (good ? " good" : ""); toastEl.setAttribute("role", good ? "status" : "alert");
  const t = document.createElement("div"); t.textContent = msg;
  const b = document.createElement("button"); b.textContent = "OK"; b.onclick = clearToast;
  toastEl.append(t, b); document.body.append(toastEl);
  if (good) toastTimer = setTimeout(clearToast, 6000);
}
const fail = e => { if (e) toast(e.message || String(e)); };

/* ---------- dialog: ask({title, text, fields:[{id,label,value,type,placeholder,required}], ok}) -> values or null ---------- */
function ask({title, text = "", fields = [], ok = "OK", cancel = "Cancel", html = ""}) {
  return new Promise(done => {
    const d = document.createElement("dialog"), before = document.activeElement;
    d.innerHTML = `<form method="dialog"><h3>${esc(title)}</h3>${text ? `<p>${esc(text)}</p>` : ""}${html}` + fields.map(f => `<label>${esc(f.label)}
      <input name="${esc(f.id)}" type="${esc(f.type || "text")}" value="${esc(f.value || "")}" placeholder="${esc(f.placeholder || "")}" autocomplete="off" ${f.required ? "required" : ""}></label>`).join("") +
      `<div class="row">${cancel ? `<button type="button" class="ghost" value="no">${esc(cancel)}</button>` : ""}<button class="solid" value="yes">${esc(ok)}</button></div></form>`;
    document.body.append(d);
    let out = null;
    const form = d.querySelector("form");
    form.onsubmit = () => { out = Object.fromEntries(new FormData(form)); };
    d.querySelector("[value=no]")?.addEventListener("click", () => d.close());
    d.onclose = () => { d.remove(); before?.focus?.(); done(out); };
    d.showModal(); (d.querySelector("input") || d.querySelector("[value=yes]")).focus();
  });
}
const sure = (title, text, ok) => ask({title, text, ok}).then(r => r !== null);

/* ---------- server calls: every failure comes back as a sentence that says why ---------- */
async function api(path, body, method) {
  const opts = body !== undefined || method ? {method: method || "POST"} : {};
  if (body instanceof FormData) opts.body = body;
  else if (body !== undefined) { opts.headers = {"Content-Type": "application/json"}; opts.body = JSON.stringify(body || {}); }
  let r;
  try { r = await fetch(path, opts); }
  catch (e) { throw new Error("The station program isn't answering. Open Poka-Yoke Station from the desktop icon, then try again."); }
  let j = {}; try { j = await r.json(); } catch (e) { /* not JSON */ }
  if (r.status === 401 && j.need === "pin") {
    if (await signIn()) return api(path, body, method);
    throw new Error("Not changed: this needs the engineer PIN.");
  }
  if (!r.ok) { const e = new Error(j.error || `The station answered ${r.status} ${r.statusText}`); e.status = r.status; e.code = j.code; throw e; }
  return j;
}
async function signIn() {
  for (let note = "Teaching and setup are for engineers. It stays open for 30 minutes."; ;) {
    const v = await ask({title: "Engineer sign-in", text: note, ok: "Sign in",
      fields: [{id: "name", label: "Your name or initials", required: true, value: localStorage.getItem("py_eng") || ""}, {id: "pin", label: "PIN", type: "password", required: true}]});
    if (!v) return false;
    try { await api("/api/engineer", v); localStorage.setItem("py_eng", v.name); return true; } catch (e) { note = e.message; }
  }
}

/* ---------- live picture: asks for the next one only when it is ready ---------- */
function livePicture(img, onState) {
  let run = true, seq = "", url = "", quiet = Date.now();
  (async () => {
    while (run) {
      let wait = 120;
      try {
        const r = await fetch("/api/frame.jpg?after=" + seq, {cache: "no-store"});
        if (r.status === 200) {
          seq = r.headers.get("X-Seq"); const next = URL.createObjectURL(await r.blob());
          if (!run) { URL.revokeObjectURL(next); break; }
          img.src = next; if (url) URL.revokeObjectURL(url); url = next; quiet = Date.now(); onState?.(true);
        } else if (Date.now() - quiet > 4000) onState?.(false);
      } catch (e) { onState?.(false); wait = 1000; }
      await new Promise(f => setTimeout(f, wait));
    }
  })();
  return () => { run = false; };
}

/* ---------- why it isn't a pass ---------- */
const SOFT = ["LIGHTING", "CAMERA", "GLARE", "HIDDEN", "NOT_CHECKED"];
function whyList(reasons) {
  return (reasons || []).map(r => `<li class="${SOFT.includes(r.code) ? "soft" : ""}"><div class="what">${esc(r.what)}</div>` +
    (r.why ? `<div class="because">${esc(r.why)}</div>` : "") + (r.do ? `<div class="todo">${esc(r.do)}</div>` : "") + `</li>`).join("");
}
const when = t => { if (!t) return ""; const d = new Date(t); return isNaN(d) ? t : d.toLocaleString("en-NZ", {day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false}); };

/* a box or 4 corners drawn over a picture on a canvas */
function canvasPoint(cv, e) { const r = cv.getBoundingClientRect(); return [(e.clientX - r.left) * cv.width / r.width, (e.clientY - r.top) * cv.height / r.height]; }
function drawCorners(g, pts, live) {
  const k = g.canvas.width / 1280;
  g.lineWidth = 4 * k; g.strokeStyle = "#876044"; g.beginPath(); pts.forEach((p, i) => i ? g.lineTo(p[0], p[1]) : g.moveTo(p[0], p[1])); g.closePath(); g.stroke();
  if (live) pts.forEach(p => { g.beginPath(); g.arc(p[0], p[1], 14 * k, 0, 7); g.fillStyle = "#FFFFFF"; g.fill(); g.lineWidth = 4 * k; g.stroke(); });
}
function nearCorner(cv, pts, p) { const k = cv.width / cv.getBoundingClientRect().width * 34; let best = -1, d0 = k; pts.forEach((q, i) => { const d = Math.hypot(q[0] - p[0], q[1] - p[1]); if (d < d0) { d0 = d; best = i; } }); return best; }

/* ---------- header: how many things need fixing ---------- */
async function headerHealth() {
  const a = $("navSetup"); if (!a) return;
  try { const h = await (await fetch("/api/health")).json(), n = h.checks.filter(c => c.ok === false).length; a.textContent = n ? `Setup (${n} to fix)` : "Setup"; }
  catch (e) { /* the page's own calls report this */ }
}
if ($("navSetup")) { headerHealth(); setInterval(headerHealth, 60000); }
