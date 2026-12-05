/* ICX AV Manager GUI. Plain JS, no build step. */
"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const PRE = /^(\d+)\/(\d+)\/(\d+)$/;
const pkey = p => { const m = PRE.exec(p); return m ? [+m[1], +m[2], +m[3]] : [999, 999, 999]; };
const psort = (a, b) => { const x = pkey(a), y = pkey(b); return x[0]-y[0] || x[1]-y[1] || x[2]-y[2]; };

let S = null;             // last state from the server
let STATIC = {};          // profiles / roles (sent once)
let sel = new Set();      // selected ports
let anchor = null;
let hiVlan = null;        // highlighted VLAN on the panel
let sw = new URLSearchParams(location.search).get("switch") || "";
let tab = location.hash.slice(1) || "ports";
let pollTimer = null;

// ------------------------------------------------------------------ api --
async function api(path, body) {
  const url = `/api/${path}${path.includes("?") ? "&" : "?"}switch=${encodeURIComponent(sw)}`;
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json", "X-Requested-With": "icx-av"}, body: JSON.stringify(body)};
  const r = await fetch(url, opt);
  const j = await r.json().catch(() => ({error: `HTTP ${r.status}`}));
  if (r.status === 401 && j.login) { showLogin(); throw new Error("Please log in"); }
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
function toast(msg, err) {
  const t = $("#toast"); t.textContent = msg; t.className = "toast show" + (err ? " err" : "");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.className = "toast", err ? 6000 : 2500);
}
async function act(a) {
  try { setState(await api("action", a)); } catch (e) { toast(e.message, true); }
}
function setState(st) {
  if (st.profiles) STATIC = {profiles: st.profiles};
  S = st; if (!sw) sw = st.switch.id;
  document.body.classList.remove("nodata"); $("#banner").innerHTML = "";
  render();
  schedulePoll();
}
async function load() {
  try { setState(await api("state")); load.retried = false; }
  catch (e) {
    if (e.message === "Please log in") return;
    if (/isn't configured/.test(e.message) && !load.retried) {   // stale switch id (e.g. the demo was replaced)
      load.retried = true; sw = ""; return refreshMe();
    }
    S = null; document.body.classList.add("nodata");
    $("#nodata").innerHTML = `<h2>No data from this switch yet</h2><p class="muted">${esc(e.message)}</p>`;
    $("#banner").innerHTML = `<div class="b bad">${esc(e.message)}${ME && ME.user && ME.user.role === "admin" ? ` <a class="lnk" href="#settings" data-goto="settings">Check it in Settings</a>` : ""}</div>`;
    fillSwitchSel();
    schedulePoll(15000);
  }
}
function schedulePoll(ms) {
  clearTimeout(pollTimer);
  const busy = S && ((S.job && S.job.state === "running") || S.pending || S.switch.mode === "armed");
  pollTimer = setTimeout(load, ms || (busy ? 1500 : 30000));
}

// -------------------------------------------------------------- helpers --
const W = () => S.working, C = () => S.current;
function membership(m) {
  const out = {};
  for (const p of Object.keys(m.ports)) out[p] = {native: 1, tagged: []};
  for (const [vid, v] of Object.entries(m.vlans)) {
    for (const p of v.untagged) if (out[p] && vid !== "1") out[p].native = +vid;
    for (const p of v.tagged) if (out[p]) out[p].tagged.push(+vid);
  }
  for (const o of Object.values(out)) o.tagged.sort((a, b) => a - b);
  // driver says a tagged-only port is in no untagged VLAN (not VLAN 1)
  for (const [p, o] of Object.entries(out))
    if (o.native === 1 && (m.ports[p].quirks || []).some(q => q.startsWith("not in VLAN 1"))) o.native = 0;
  return out;
}
function portChanged(p, mw, mc) {
  const a = mw[p], b = mc[p];
  if (!b) return true;
  if (a.native !== b.native || a.tagged.join() !== b.tagged.join()) return true;
  const x = W().ports[p], y = C().ports[p];
  return ["name", "poe_priority", "trust_dscp", "eee", "disabled"].some(k => x[k] !== y[k]) || ((x.poe !== false) !== (y.poe !== false));
}
const vcolor = vid => S.colors[String(vid)] || "#8e8e93";
// readable text on a coloured tile: dark ink on light colours, white on dark
function ink(hex) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex || ""); if (!m) return "#fff";
  const [r, g, b] = [m[1], m[2], m[3]].map(x => { const c = parseInt(x, 16) / 255; return c <= .03928 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4; });
  return (0.2126 * r + 0.7152 * g + 0.0722 * b) > 0.42 ? "#1d1d1f" : "#fff";
}
// colour of a port with no VLAN of its own (VLAN 1), from the current theme
const IDLE = () => (getComputedStyle(document.documentElement).getPropertyValue("--port-idle") || "#48484a").trim();
const APPLE_COLORS = ["#0a84ff", "#5e5ce6", "#bf5af2", "#ff375f", "#ff453a", "#ff9f0a", "#ffd60a",
  "#30d158", "#66d4cf", "#40c8e0", "#64d2ff", "#ac8e68", "#8e8e93", "#1d6fd8"];
const vname = vid => (W().vlans[String(vid)] || C().vlans[String(vid)] || {}).name || "";
const vlanIds = () => Object.keys(W().vlans).sort((a, b) => a - b);
const plist = ports => ports.length > 8 ? `${ports.slice(0, 8).join(", ")} +${ports.length - 8}` : ports.join(", ");

// --------------------------------------------------------------- render --
function render() {
  if (!S || !S.current) return;
  renderTop();
  renderPanel(); renderInspector();
  if (tab === "vlans") renderVlans();
  if (tab === "profiles") renderProfiles();
  if (tab === "poe") renderPoe();
  if (tab === "health") renderHealth();
  if (tab === "changes") renderChanges();
  if (tab === "backups") renderBackups();
  if (tab === "status") renderStatus();
}

function renderTop() {
  const s = S.switch;
  if (ME) ME.switches = S.switches;
  $("#swName").textContent = s.name || s.id;
  const src = {ssh: s.host, sim: "Simulated", file: "Offline file"}[s.source] || s.source;
  $("#srcPill").textContent = src;
  const ago = S.read_at ? Math.round((S.now - S.read_at)) : null;
  const down = S.read_error || (S.live && S.live.error);
  $("#readInfo").innerHTML = (S.read_error ? ` · <span class="bad">read failed</span>` : S.live && S.live.error ? ` · <span class="bad">not reachable</span>` : "") +
    (ago !== null ? ` · ${esc(C().model || "")} · read ${ago < 90 ? ago + " s" : Math.round(ago / 60) + " min"} ago` : "");
  $("#swPicker").title = `${s.name}${S.read_error ? "\nLast read failed: " + S.read_error : S.live && S.live.error ? "\nLast status poll failed: " + S.live.error : ""}\n${C().model || ""} ${C().version || ""}\nClick to choose another switch`;
  const n = S.plan ? S.plan.count : 0;
  const pp = $("#pendingPill"); pp.textContent = n ? `${n} CLI line${n === 1 ? "" : "s"} pending` : "No changes"; pp.classList.toggle("has", n > 0);
  const su = S.startup || {};
  $("#unsavedPill").classList.toggle("hidden", su.in_sync !== false || !!S.pending);
  $("#srcDot").className = "dot" + (down ? " bad" : s.source === "sim" ? " sim" : "");
  $("#chgCount").textContent = n || "";
  const mb = $("#modeBadge"); mb.className = "mode " + s.mode;
  mb.textContent = {preview: "Preview only", "push-enabled": "Push enabled · disarmed", armed: "Push armed"}[s.mode];
  mb.title = {preview: "Only 'show' commands are ever sent. Set allow_push = true in config.toml to enable pushing.",
    "push-enabled": "Pushing is allowed but disarmed. Arm it on the Changes tab.", armed: "Pushing is armed."}[s.mode];
  $("#btnUndo").disabled = !S.undo; $("#btnRedo").disabled = !S.redo;
  const b = [];
  if (S.pending) {
    const left = Math.max(0, Math.round(S.pending.deadline - S.now));
    b.push(`<div class="b bad"><b>Push applied and verified. Auto-rollback in ${left} s.</b> Check your Dante devices and network, then <button class="btn ok sm" data-do="confirm">Confirm</button> <button class="btn danger sm" data-do="rollback">Roll back now</button></div>`);
  }
  if (S.job && S.job.state === "running") b.push(`<div class="b info">${esc(S.job.kind === "rollback" ? "Rolling back" : "Pushing")}… ${esc((S.job.log.at(-1) || {}).msg || "")}</div>`);
  if (S.job && S.job.state === "failed") b.push(`<div class="b bad">Last push failed: ${esc(S.job.error || "")}. Details on the Changes tab.</div>`);
  if (S.rebase_note) b.push(`<div class="b warn">${esc(S.rebase_note)} <a class="lnk" href="#" data-dismiss-note>Dismiss</a></div>`);
  if (S.plan && S.plan.blocked) b.push(`<div class="b bad">The working copy has a blocking problem. See the Changes tab.</div>`);
  $("#banner").innerHTML = b.join("");
}

// ---- front panel
function renderPanel() {
  const m = W(), mw = membership(m), mc = membership(C());
  const live = S.live || {}, lp = live.ports || {}, poe = live.poe || {};
  const prot = new Set(S.switch.protected_ports);
  const mods = Object.keys(m.modules || {}).sort(psort);
  // ports not covered by modules (e.g. stack members) get their own groups
  const byMod = {};
  for (const p of Object.keys(m.ports).sort(psort)) {
    const k = p.split("/").slice(0, 2).join("/"); (byMod[k] = byMod[k] || []).push(p);
  }
  const legend = vlanIds().map(vid => `<span class="lv ${hiVlan === vid ? "on" : ""}" data-vlan="${vid}"><i class="sw ${vid === "1" ? "" : "pick"}" ${vid === "1" ? "" : `data-colorpick="${vid}" title="Change the colour of VLAN ${vid}"`} style="background:${vcolor(vid)}"></i>${vid} ${esc(m.vlans[vid].name)}${m.vlans[vid].profile && m.vlans[vid].profile !== "none" && STATIC.profiles[m.vlans[vid].profile] ? ` · <b>${esc(STATIC.profiles[m.vlans[vid].profile].label.replace(/^(Audio|Video): /, ""))}</b>` : ""}</span>`).join("");
  $("#legend").innerHTML = legend + `<span class="hint">Fill = untagged · stripes = tagged · click a dot to change its colour</span>`;
  const tile = (p, sfp) => {
    const a = mw[p], port = m.ports[p], L = lp[p], pw = poe[p];
    const n = p.split("/")[2];
    let cls = "port" + (sfp ? " sfp" : "");
    if (sel.has(p)) cls += " sel";
    if (portChanged(p, mw, mc)) cls += " changed";
    if (port.disabled) cls += " disabled";
    let badge = "";
    if (hiVlan) {
      if (String(a.native) === hiVlan && hiVlan !== "1") badge = "U";
      else if (a.tagged.includes(+hiVlan)) badge = "T";
      else if (hiVlan === "1" && a.native === 1) badge = "U";
      else cls += " dim";
    }
    const led = port.disabled ? "dis" : (L && L.link ? "up" : "");
    const tags = a.tagged.map(v => `<i style="background:${vcolor(v)}"></i>`).join("");
    const title = `${p}${port.name ? " · " + port.name : ""}\nUntagged: ${a.native} ${vname(a.native)}\nTagged: ${a.tagged.join(", ") || "—"}` +
      (L ? `\nLink: ${L.link_text}${L.speed ? " " + L.speed : ""}` : "") + (pw ? `\nPoE: ${(pw.mw / 1000).toFixed(1)} W` : "") +
      (S.live.lldp && S.live.lldp[p] ? `\nLLDP: ${S.live.lldp[p].system}` : "");
    const fill = a.native <= 1 ? IDLE() : vcolor(a.native), fg = ink(fill);
    return `<div class="${cls}${fg === "#fff" ? " ink-light" : ""}" data-port="${p}" title="${esc(title)}" style="background-color:${fill};color:${fg}">
      <span class="num">${n}</span><span class="led ${led}"></span>
      ${badge ? `<span class="badge">${badge}</span>` : ""}
      ${pw && pw.mw > 0 ? `<span class="poe">${(pw.mw / 1000).toFixed(1)}</span>` : ""}
      ${prot.has(p) ? `<span class="lock" title="protected">🔒</span>` : ""}
      <div class="tags">${tags}</div></div>`;
  };
  let html = `<div class="chassis-label"><span>${esc(m.hostname || S.switch.name)}</span><span>${esc(m.model || "")}</span></div><div class="mods">`;
  if (S.switch.layout) {
    for (const g of S.switch.layout) {
      const ports = g.ports.filter(p => m.ports[p]);
      html += `<div class="mod"><span class="mlabel">${esc(g.label)}</span><div class="rows"><div class="row">${ports.map(p => tile(p, !!g.sfp)).join("")}</div></div></div>`;
    }
    $("#frontPanel").innerHTML = html + "</div>";
    return;
  }
  for (const k of Object.keys(byMod).sort(psort)) {
    const ports = byMod[k];
    if (ports.length >= 12) {
      const top = ports.filter((_, i) => i % 2 === 0), bot = ports.filter((_, i) => i % 2 === 1);
      const row = arr => { let r = ""; arr.forEach((p, i) => { if (i && i % 6 === 0) r += `<span class="gap"></span>`; r += tile(p, false); }); return r; };
      html += `<div class="mod"><span class="mlabel">Module ${k}</span><div class="rows"><div class="row">${row(top)}</div><div class="row">${row(bot)}</div></div></div>`;
    } else {
      html += `<div class="mod"><span class="mlabel">Module ${k}</span><div class="rows"><div class="row">${ports.map(p => tile(p, true)).join("")}</div></div></div>`;
    }
  }
  html += "</div>";
  $("#frontPanel").innerHTML = html;
}

// ---- inspector (plain port settings: VLANs, name, admin state)
function renderInspector() {
  const el = $("#inspector");
  const ports = [...sel].filter(p => W().ports[p]).sort(psort);
  if (!ports.length) {
    const h = S.health.filter(f => f.level !== "info").length;
    el.innerHTML = `<h2>No ports selected</h2><p class="muted">Pick ports on the panel to set their VLANs and name. What a VLAN does (multicast, QoS, EEE) comes from its profile on the VLANs tab. PoE is on the PoE tab. Nothing goes to the switch until you review the CLI on the Changes tab${S.switch.mode === "preview" ? ", and in preview mode it never does" : ""}.</p>
      <div class="kv"><div>Ports</div><div>${Object.keys(W().ports).length}</div><div>VLANs</div><div>${vlanIds().length}</div>
      <div>Health</div><div>${h ? `<a href="#health" data-tab-link="health">${h} warning${h > 1 ? "s" : ""}</a>` : "no warnings"}</div></div>`;
    return;
  }
  const m = W(), mw = membership(m), mc = membership(C());
  const same = f => { const vals = ports.map(f); return vals.every(v => JSON.stringify(v) === JSON.stringify(vals[0])) ? vals[0] : undefined; };
  const native = same(p => mw[p].native);
  const vids = vlanIds().filter(v => v !== "1");
  const tagState = v => { const n = ports.filter(p => mw[p].tagged.includes(+v)).length; return n === 0 ? 0 : n === ports.length ? 2 : 1; };
  const tri = (key, labels) => {
    const v = same(p => m.ports[p][key]);
    return `<div class="seg" data-key="${key}">${labels.map(([val, lab]) => `<button data-val='${JSON.stringify(val)}' class="${v === undefined ? "mixed" : v === val ? "on" : ""}">${lab}</button>`).join("")}</div>`;
  };
  const prot = ports.filter(p => S.switch.protected_ports.includes(p));
  const one = ports.length === 1 ? ports[0] : null;
  const L = one && S.live.ports ? S.live.ports[one] : null, PW = one && S.live.poe ? S.live.poe[one] : null, LL = one && S.live.lldp ? S.live.lldp[one] : null;
  const profOf = vid => { const v = m.vlans[String(vid)]; const p = v && STATIC.profiles[v.profile]; return p && v.profile !== "none" ? p.label : ""; };
  el.innerHTML = `
    <h2>${ports.length === 1 ? `Port ${one}` : `${ports.length} ports`}</h2>
    ${ports.length > 1 ? `<div class="muted small">${esc(plist(ports))}</div>` : ""}
    ${prot.length ? `<div class="find block"><div class="grow"><div class="t">Protected: ${esc(prot.join(", "))}</div><div class="d">${prot.includes(S.switch.self_port) ? `${esc(S.switch.self_port)} is the port this app itself reaches the switch through${S.switch.self_ip ? " (" + esc(S.switch.self_ip) + ")" : ""}. ` : ""}Edits to protected ports are blocked at push time.</div></div></div>` : ""}
    <div class="field"><label class="l">Untagged (native) VLAN</label>
      <select id="inNative">${native === undefined ? `<option selected>— mixed —</option>` : ""}${native === 0 ? `<option selected disabled>none (tagged only)</option>` : ""}<option value="1" ${native === 1 ? "selected" : ""}>1 · default (unassigned)</option>
      ${vids.map(v => `<option value="${v}" ${native === +v ? "selected" : ""}>${v} · ${esc(m.vlans[v].name)}${profOf(v) ? " · " + esc(profOf(v)) : ""}</option>`).join("")}</select></div>
    <div class="field"><label class="l">Tagged VLANs</label><div class="chk">${vids.map(v => {
      const st = tagState(v); const isNat = native === +v;
      return `<label style="border-color:${vcolor(v)}${isNat ? ";opacity:.4" : ""}" title="${isNat ? "This is the untagged VLAN" : esc(profOf(v))}"><input type="checkbox" data-tag="${v}" ${st === 2 ? "checked" : ""} ${st === 1 ? 'data-ind="1"' : ""} ${isNat ? "disabled" : ""}>${v} ${esc(m.vlans[v].name)}</label>`; }).join("")}</div></div>
    ${one ? `<div class="field"><label class="l">Port name</label><input type="text" id="inName" value="${esc(m.ports[one].name)}" maxlength="60" style="width:100%"></div>` : ""}
    <div class="field"><label class="l">Admin state</label>${tri("disabled", [[false, "Enabled"], [true, "Shut down"]])}</div>
    <details class="field"><summary class="small muted">Port overrides (normally set by the VLAN's profile)</summary>
      <div class="field"><label class="l">Trust DSCP</label>${tri("trust_dscp", [[false, "Off (802.1p)"], [true, "Trust DSCP"]])}</div>
      <div class="field"><label class="l">Energy Efficient Ethernet</label>${tri("eee", [[false, "Off"], [true, "On"]])}</div>
      <p class="muted small">A profile with these rules re-applies them to its member ports.</p></details>
    ${one ? `<h3>Live</h3><div class="kv">
      <div>Link</div><div>${L ? esc(L.link_text + (L.speed ? " · " + L.speed + " " + L.duplex : "")) : "—"}</div>
      <div>PoE</div><div>${PW ? (PW.mw / 1000).toFixed(1) + " W · priority " + (m.ports[one].poe_priority || 3) : "—"} <a class="lnk" href="#poe" data-tab-link="poe">PoE tab</a></div>
      <div>LLDP</div><div>${LL ? esc(LL.system + (LL.port ? " · " + LL.port : "")) : "—"}</div>
      <div>On switch</div><div>U ${mc[one] ? mc[one].native : "?"}${mc[one] && mc[one].tagged.length ? " · T " + mc[one].tagged.join(",") : ""}</div></div>` : ""}
    <div class="row-actions" style="margin-top:12px"><button class="btn ghost sm" id="clearSel">Clear selection</button></div>`;
  $$('input[data-ind="1"]', el).forEach(i => i.indeterminate = true);
}

function bindInspector() {
  const el = $("#inspector");
  el.addEventListener("click", e => {
    const ports = [...sel].sort(psort);
    const seg = e.target.closest(".seg button");
    if (seg) { const key = seg.parentElement.dataset.key; return act({type: "set_ports", ports, [key]: JSON.parse(seg.dataset.val)}); }
    if (e.target.id === "clearSel") { sel.clear(); renderPanel(); renderInspector(); }
    const tl = e.target.closest("[data-tab-link]"); if (tl) { e.preventDefault(); showTab(tl.dataset.tabLink); }
  });
  el.addEventListener("change", e => {
    const ports = [...sel].sort(psort);
    if (e.target.id === "inNative" && e.target.value !== "— mixed —") act({type: "set_ports", ports, native: +e.target.value});
    if (e.target.dataset.tag) act({type: "set_ports", ports, [e.target.checked ? "add_tagged" : "remove_tagged"]: [+e.target.dataset.tag]});
    if (e.target.id === "inName") act({type: "set_ports", ports, name: e.target.value});
  });
}

function bindPanel() {
  const fp = $("#frontPanel");
  let dragging = false, dragSet = null, startP = null;
  fp.addEventListener("mousedown", e => {
    const t = e.target.closest(".port"); if (!t) return;
    const p = t.dataset.port; e.preventDefault();
    if (e.shiftKey && anchor) {
      const all = Object.keys(W().ports).sort(psort), a = all.indexOf(anchor), b = all.indexOf(p);
      all.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(x => sel.add(x));
    } else if (e.metaKey || e.ctrlKey) {
      sel.has(p) ? sel.delete(p) : sel.add(p); anchor = p;
    } else {
      sel = new Set([p]); anchor = p; dragging = true; startP = p; dragSet = new Set([p]);
    }
    renderPanel(); renderInspector();
  });
  fp.addEventListener("mouseover", e => {
    if (!dragging) return;
    const t = e.target.closest(".port"); if (!t || dragSet.has(t.dataset.port)) return;
    dragSet.add(t.dataset.port); sel.add(t.dataset.port); renderPanel(); renderInspector();
  });
  window.addEventListener("mouseup", () => { dragging = false; });
  // click on empty space (not a port, the inspector, a VLAN chip, a control,
  // the header or a dialog) clears the selection and the VLAN highlight
  document.addEventListener("mousedown", e => {
    if (tab !== "ports" || e.button !== 0 || (!sel.size && !hiVlan)) return;
    if (e.shiftKey || e.metaKey || e.ctrlKey) return;
    if (e.target.closest(".port, #inspector, [data-vlan], .chrome, #modal, .toast, input, select, textarea, button, a, label")) return;
    sel.clear(); hiVlan = null; anchor = null; renderPanel(); renderInspector();
  });
  $("#legend").addEventListener("click", e => {
    if (e.target.closest("[data-colorpick]")) return;   // handled by the colour picker
    const lv = e.target.closest("[data-vlan]"); if (!lv) return;
    if (e.shiftKey || e.metaKey || e.ctrlKey) { // select members
      const v = W().vlans[lv.dataset.vlan]; sel = new Set([...v.untagged, ...v.tagged].filter(p => W().ports[p]));
    }
    hiVlan = hiVlan === lv.dataset.vlan ? null : lv.dataset.vlan; renderPanel(); renderInspector();
  });
}

// ---- VLANs: which VLAN does what
function renderVlans() {
  const m = W(), c = C(), P = STATIC.profiles;
  const mw = membership(m), mc = membership(c);
  const groups = (S.live.mcast || []);
  const rows = vlanIds().map(vid => {
    const v = m.vlans[vid], cv = c.vlans[vid], prof = P[v.profile] || P.none;
    const isQ = prof.igmp && prof.igmp.snooping === "querier";
    const live = groups.filter(g => String(g.vlan) === vid).length;
    const changed = !cv || cv.name !== v.name || JSON.stringify([cv.untagged, cv.tagged, cv.mcast, cv.static_groups]) !== JSON.stringify([v.untagged, v.tagged, v.mcast, v.static_groups]);
    return `<tr data-vlan="${vid}" class="${changed ? "chg" : ""}">
      <td>${vid === "1" ? `<i class="sw" style="background:${vcolor(vid)}"></i>` : `<i class="sw pick" data-colorpick="${vid}" title="Change the colour of VLAN ${vid} (same on every switch)" style="background:${vcolor(vid)}"></i>`}</td>
      <td class="mono">${vid}${!cv ? ' <span class="lvl info">new</span>' : ""}</td>
      <td>${vid !== "1" ? `<input type="text" class="vname" value="${esc(v.name)}" style="width:150px">` : `<span class="muted">${esc(v.name)}</span>`}</td>
      <td><select class="vprof">${Object.values(P).map(p => `<option value="${esc(p.id)}" ${v.profile === p.id ? "selected" : ""} ${p.unsupported || (S.switch.profiles_ok && !S.switch.profiles_ok.includes(p.id)) ? "disabled" : ""}>${esc(p.label)}</option>`).join("")}</select></td>
      <td>${isQ && v.enforce ? `<label class="small"><input type="checkbox" class="vquer" ${v.querier ? "checked" : ""}> candidate</label>` : `<span class="muted small">${esc(v.mcast || (m.globals.mcast ? "global " + m.globals.mcast : "off"))}</span>`}</td>
      <td>${vid === "1" ? "" : `<select class="vdante"><option value="">—</option><option value="primary" ${v.dante_net === "primary" ? "selected" : ""}>Primary</option><option value="secondary" ${v.dante_net === "secondary" ? "selected" : ""}>Secondary</option></select>`}</td>
      <td class="small">${v.untagged.length} U · ${v.tagged.length} T${vid === "1" ? ' <span class="muted">+ unassigned</span>' : ""}</td>
      <td class="small">${v.static_groups.length ? `${v.static_groups.length}${v.static_auto ? " · follow" : ""}` : "—"}${live ? ` · ${live} live` : ""}</td>
      <td><div class="row-actions"><button class="btn sm" data-vdetail="${vid}">Details</button>${vid !== "1" ? `<button class="btn ghost sm" data-vdel="${vid}" title="Delete VLAN">🗑</button>` : ""}</div></td></tr>`;
  }).join("");
  const ports = Object.keys(m.ports).sort(psort), vids = vlanIds();
  const matrix = `<div class="matrix"><table><thead><tr><th>Port</th><th>Name</th>${vids.map(v => `<th title="${esc(m.vlans[v].name)}"><i class="sw" style="background:${vcolor(v)}"></i><br>${v}</th>`).join("")}</tr></thead><tbody>
    ${ports.map(p => `<tr><td class="pn">${p}</td><td class="small">${esc(m.ports[p].name)}</td>${vids.map(v => {
      const st = mw[p].native === +v || (v === "1" && mw[p].native === 1) ? "U" : mw[p].tagged.includes(+v) ? "T" : "";
      const sc = mc[p] ? (mc[p].native === +v || (v === "1" && mc[p].native === 1) ? "U" : mc[p].tagged.includes(+v) ? "T" : "") : "";
      return `<td class="cell ${st} ${st !== sc ? "ch" : ""}" data-p="${p}" data-v="${v}" title="${p} in VLAN ${v}: ${st || "not a member"}">${st || "·"}</td>`;
    }).join("")}</tr>`).join("")}</tbody></table></div>`;
  $("#vlanView").innerHTML = `<div class="card"><h2>VLANs</h2>
    <p class="muted small">Give each VLAN a profile. The profile carries its IGMP, QoS and port rules (edit them in the Profile Manager). Querier "candidate": tick it on every switch that carries the VLAN. The switches elect one querier per VLAN themselves (lowest IP on that VLAN wins), and a candidate takes over on its own if it loses the link to the winner.</p>
    <div style="overflow-x:auto"><table class="vtable"><thead><tr><th></th><th>ID</th><th>Name</th><th>Profile</th><th>IGMP querier</th><th>Dante net</th><th>Members</th><th>Static groups</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>
    <h3>Create VLAN</h3><div class="row-actions"><input type="number" id="newVid" min="2" max="4094" placeholder="VLAN id" style="width:100px"><input type="text" id="newVname" placeholder="Name"><select id="newVprof">${Object.values(P).filter(p => !p.unsupported).map(p => `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("")}</select><button class="btn primary" id="btnAddVlan">Create</button></div></div>
    <div class="card"><h2>Port membership</h2><p class="muted small">Click a cell to cycle · → U (untagged) → T (tagged) → ·. A port has one untagged VLAN; picking a new one moves it. Amber = differs from the switch.</p>${matrix}</div>`;
}
function vlanDetail(vid) {
  const m = W(), v = m.vlans[vid], P = STATIC.profiles, prof = P[v.profile] || P.none;
  const managed = v.enforce && prof.igmp && prof.igmp.snooping !== "unmanaged";
  const live = (S.live.mcast || []).filter(g => String(g.vlan) === String(vid));
  const sgAutoByProfile = v.enforce && ((prof.static || {}).mode || "follow") !== "keep" && v.static_auto;
  modal(`<h2>VLAN ${vid} · ${esc(v.name)}</h2><div class="card vcard" data-vlan="${vid}"><div class="grid">
    <div class="muted">Profile</div><div>${esc(prof.label)}</div>
    <div class="muted">IGMP snooping</div><div>${managed ? `<b>${esc(v.mcast || "off")}</b> <span class="muted small">set by the profile</span>` :
      `<select class="vmcast"><option value="">Follow global (${esc(m.globals.mcast || "off")})</option><option value="passive" ${v.mcast === "passive" ? "selected" : ""}>Passive (snoop, no querier)</option><option value="active" ${v.mcast === "active" ? "selected" : ""}>Active (querier)</option></select>`}</div>
    <div class="muted">IGMP version</div><div><select class="vver" ${managed ? "disabled" : ""}><option value="">Global</option><option value="2" ${v.mcast_version === 2 ? "selected" : ""}>v2</option><option value="3" ${v.mcast_version === 3 ? "selected" : ""}>v3</option></select>
      <label style="margin-left:10px" title="multicast fast-leave-v2: IGMPv2, one host per port, VLAN-wide"><input type="checkbox" class="vfl" ${v.fast_leave ? "checked" : ""} ${managed ? "disabled" : ""}> Fast leave (v2)</label>
      <label style="margin-left:10px" title="multicast tracking: IGMPv3 per-host tracking, safe on trunks"><input type="checkbox" class="vtrk" ${v.tracking ? "checked" : ""} ${managed ? "disabled" : ""}> v3 tracking</label></div>
    <div class="muted">Static groups</div><div>
      ${v.static_groups.map((g, i) => `<div class="sg"><code>${esc(g.group)}</code>${g.count > 1 ? `<span class="muted">×${g.count}</span>` : ""}<span class="small muted">${esc(plist(g.ports))}</span><button class="btn ghost sm" data-sgdel="${i}">✕</button></div>`).join("") || `<span class="muted small">none</span>`}
      <div class="sg"><input type="text" class="sgaddr" placeholder="224.0.1.129" size="13"><input type="number" class="sgcount" value="1" min="1" max="256" style="width:64px" title="count"><button class="btn sm" data-sgadd>Add</button></div>
      ${sgAutoByProfile ? `<div class="small muted">✓ On every member port of this VLAN, updated automatically when ports join or leave (set by the ${esc(prof.label)} profile).</div>` :
        `<label class="small"><input type="checkbox" class="vauto" ${v.static_auto ? "checked" : ""}> Static groups follow VLAN membership (rewritten automatically when ports join or leave)</label>`}</div>
    <div class="muted">Live groups</div><div class="small">${live.length ? live.map(g => `<div><code>${esc(g.group)}</code> ${esc(g.ports.join(", "))}</div>`).join("") : `<span class="muted">${S.switch.source === "ssh" ? "none reported" : "only on a real switch"}</span>`}</div>
  </div></div>`);
}
function bindVlans() {
  const handler = e => {
    const cell = e.target.closest("td.cell");
    if (cell) {
      const cur = cell.textContent.trim();
      const next = cur === "·" ? "U" : cur === "U" ? "T" : "-";
      if (cell.dataset.v === "1" && next === "T") return act({type: "membership", vlan: 1, port: cell.dataset.p, state: "-"});
      return act({type: "membership", vlan: +cell.dataset.v, port: cell.dataset.p, state: next});
    }
    const row = e.target.closest("[data-vlan]"); const vid = row && +row.dataset.vlan;
    if (e.target.dataset.vdetail) return vlanDetail(e.target.dataset.vdetail);
    if (e.target.dataset.vdel) { if (confirm(`Delete VLAN ${e.target.dataset.vdel} from the working copy?`)) act({type: "vlan_delete", vlan: +e.target.dataset.vdel}); return; }
    if (e.target.dataset.sgdel !== undefined && row) {
      const g = W().vlans[vid].static_groups.filter((_, i) => i !== +e.target.dataset.sgdel);
      return act({type: "static_groups", vlan: vid, groups: g}).then(() => vlanDetail(vid));
    }
    if (e.target.dataset.sgadd !== undefined && row) {
      const addr = $(".sgaddr", row).value.trim(), count = +$(".sgcount", row).value || 1;
      const v = W().vlans[vid];
      const ports = v.static_auto ? [...v.untagged, ...v.tagged] : [...sel].filter(p => v.untagged.includes(p) || v.tagged.includes(p));
      if (!ports.length) return toast("Select member ports on the Ports tab first, or tick 'follow VLAN membership'.", true);
      return act({type: "static_groups", vlan: vid, groups: [...v.static_groups, {group: addr, count, ports}]}).then(() => vlanDetail(vid));
    }
    if (e.target.id === "btnAddVlan") {
      const v = +$("#newVid").value; if (!v) return toast("Enter a VLAN id", true);
      return act({type: "vlan_upsert", vlan: v, name: $("#newVname").value || `VLAN${v}`, profile: $("#newVprof").value});
    }
  };
  const change = e => {
    const row = e.target.closest("[data-vlan]"); if (!row) return; const vid = +row.dataset.vlan;
    const c = e.target.classList; const inModal = !!e.target.closest("#modal");
    const after = () => inModal && vlanDetail(vid);
    if (c.contains("vname")) act({type: "vlan_upsert", vlan: vid, name: e.target.value});
    if (c.contains("vprof")) act({type: "vlan_upsert", vlan: vid, profile: e.target.value});
    if (c.contains("vquer")) act({type: "vlan_upsert", vlan: vid, querier: e.target.checked});
    if (c.contains("vdante")) act({type: "vlan_upsert", vlan: vid, dante_net: e.target.value || null});
    if (c.contains("vmcast")) act({type: "vlan_upsert", vlan: vid, mcast: e.target.value || null}).then(after);
    if (c.contains("vver")) act({type: "vlan_upsert", vlan: vid, mcast_version: e.target.value ? +e.target.value : null}).then(after);
    if (c.contains("vfl")) act({type: "vlan_upsert", vlan: vid, fast_leave: e.target.checked}).then(after);
    if (c.contains("vtrk")) act({type: "vlan_upsert", vlan: vid, tracking: e.target.checked}).then(after);
    if (c.contains("vauto")) act({type: "static_groups", vlan: vid, groups: W().vlans[vid].static_groups, static_auto: e.target.checked}).then(after);
  };
  for (const el of [$("#vlanView"), $("#modalBody")]) { el.addEventListener("click", handler); el.addEventListener("change", change); }
}

// ---- Profile Manager
const QNAME = p => `qosp${p}`;
const FLMODES = [["off", "off"], ["tracking", "IGMPv3 tracking (safe on trunks)"], ["v2", "IGMPv2 fast-leave (one host per port)"]];
function flMode(v) { return v === true ? "v2" : (["off", "v2", "tracking"].includes(v) ? v : "off"); }
function FLNAME(v) { const m = flMode(v); return m === "v2" ? " · fast leave (v2)" : m === "tracking" ? " · v3 tracking" : ""; }
function profRules(p) {
  const ig = p.igmp || {};
  const snoop = {unmanaged: "not managed", off: "off", passive: "snooping, passive", querier: "snooping + querier"}[ig.snooping] || "—";
  return `<table class="rules"><tbody>
    <tr><td class="muted">IGMP</td><td>${snoop}${ig.version ? ` · v${ig.version}` : ""}${FLNAME(ig.fast_leave)}</td></tr>
    <tr><td class="muted">Member ports</td><td>${[p.ports.trust_dscp ? "trust DSCP" : "", p.ports.eee_off ? "EEE off" : ""].filter(Boolean).join(" · ") || "no rules"}</td></tr>
    <tr><td class="muted">QoS</td><td>${p.qos.length ? p.qos.map(r => `DSCP ${r.dscp} → ${QNAME(r.priority)}${r.strict ? " <b>strict</b>" : ""}${r.label ? ` <span class="muted">${esc(r.label)}</span>` : ""}`).join("<br>") : "no rules"}</td></tr>
    <tr><td class="muted">Static groups</td><td>${staticDesc(p.static)}</td></tr></tbody></table>`;
}
function staticDesc(st) {
  st = st || {mode: "follow"};
  if (!st.mode || st.mode === "follow") return `each VLAN's own groups, <b>always on every member port</b> <div class="muted small">ports joining or leaving the VLAN are added to / removed from the groups automatically</div>`;
  if (st.mode === "none") return "none: removed, the querier handles joins";
  if (st.mode === "list") return st.groups.map(g => `${esc(g.group)}${g.count > 1 ? ` ×${g.count}` : ""}${g.label ? ` <span class="muted">${esc(g.label)}</span>` : ""}`).join("<br>") + `<div class="muted small">on every member port, follows membership</div>`;
  return `<span class="muted">manual: groups and their ports are edited by hand per VLAN (VLAN → Details)</span>`;
}
function sgRow(g) {
  return `<tr><td><input type="text" class="sgg" value="${esc(g.group || "")}" placeholder="239.255.0.1" style="width:130px"></td>
    <td><input type="number" class="sgc" min="1" max="256" value="${g.count || 1}" style="width:70px"></td>
    <td><input type="text" class="sgl" value="${esc(g.label || "")}" placeholder="e.g. PTP"></td><td><button class="btn ghost sm sgx">✕</button></td></tr>`;
}
function renderProfiles() {
  const m = W(), P = STATIC.profiles, g = m.globals;
  const used = {}; for (const [vid, v] of Object.entries(m.vlans)) if (v.profile && v.profile !== "none") (used[v.profile] = used[v.profile] || []).push(vid);
  const cards = Object.values(P).filter(p => p.id !== "none").map(p => `<div class="card prof ${p.unsupported ? "unsupported" : ""}">
      <div style="display:flex;gap:8px;align-items:center"><h3 style="margin:0;flex:1">${esc(p.label)}</h3>${p.builtin ? '<span class="src">built-in</span>' : '<span class="src scene">custom</span>'}</div>
      <div class="small">${esc(p.about)}</div>
      ${p.unsupported ? `<div class="set"><b>Not available on ICX 7450 / 7150 hardware.</b></div>` : profRules(p)}
      <div class="row-actions">${used[p.id] ? `<span class="small">Used by VLAN ${used[p.id].join(", ")}</span>` : `<span class="small muted">Not used</span>`}<span class="spacer"></span>
        ${p.unsupported ? "" : `<button class="btn sm" data-pclone="${esc(p.id)}">Clone</button>`}
        ${p.builtin ? "" : `<button class="btn sm" data-pedit="${esc(p.id)}">Edit</button><button class="btn sm ghost" data-pdel="${esc(p.id)}">🗑</button>`}</div></div>`).join("");
  const rows = [[56, "CS7"], [46, "EF"], [34, "AF41"], [26, "AF31"], [8, "CS1"], [0, "BE"]];
  const strictFrom = g.qos_mechanism === "strict" ? 0 : g.qos_mechanism === "mixed-sp-wrr" ? 6 : 99;
  const qtable = `<table><thead><tr><th>DSCP</th><th>Label</th><th>Priority / queue</th><th>Scheduling</th></tr></thead><tbody>${rows.map(([d, l]) => {
    const pr = g.dscp_map[String(d)] ?? (d >> 3);
    return `<tr><td>${d}</td><td>${l}</td><td><select data-dscp="${d}" ${g.qos_auto ? "disabled" : ""}>${[0,1,2,3,4,5,6,7].map(x => `<option ${x === +pr ? "selected" : ""}>${x}</option>`).join("")}</select> ${QNAME(pr)}${+pr !== d >> 3 ? ' <span class="lvl info">remapped</span>' : ""}</td><td>${pr >= strictFrom ? "<b>strict</b>" : "WRR"}</td></tr>`;
  }).join("")}</tbody></table>`;
  $("#profileView").innerHTML = `
    <div class="row-actions" style="margin-bottom:12px"><button class="btn primary" id="pNew">New profile</button><span class="muted small">Profiles are shared by every switch. Built-ins can be cloned and the clone edited.</span></div>
    <div class="grid2">${cards}</div>
    <div class="card"><h2>Switch-wide result</h2>
      <p class="muted small">On FastIron the DSCP map and scheduler are global, so the tool merges the QoS rules of every profile in use. If two profiles map the same DSCP, the higher priority wins. Any strict rule below qosp6 switches the scheduler to strict on all queues. On the 7450, priority 6 and 7 multicast share one queue.</p>
      <label><input type="checkbox" id="qosAuto" ${g.qos_auto ? "checked" : ""}> Derive from profiles (recommended)</label>
      <div style="margin:10px 0">Scheduler: <select id="qosMech" ${g.qos_auto ? "disabled" : ""}>${[["weighted", "Weighted round robin (FastIron default)"], ["mixed-sp-wrr", "Mixed: qosp7 + qosp6 strict, rest WRR"], ["strict", "Strict on all queues"]].map(([k, l]) => `<option value="${k}" ${g.qos_mechanism === k ? "selected" : ""}>${l}</option>`).join("")}</select></div>
      ${qtable}
      <h3>IGMP timers (switch-wide)</h3><div class="row-actions" style="align-items:center">
      Snooping default <select id="gMcast"><option value="">Off</option><option value="passive" ${g.mcast === "passive" ? "selected" : ""}>Passive</option><option value="active" ${g.mcast === "active" ? "selected" : ""}>Active</option></select>
      Version <select id="gVer"><option value="">Default</option><option value="2" ${g.mcast_version === 2 ? "selected" : ""}>2</option><option value="3" ${g.mcast_version === 3 ? "selected" : ""}>3</option></select>
      Query interval <input type="number" id="gQi" value="${g.query_interval ?? ""}" placeholder="125" style="width:80px"> s
      Max response <input type="number" id="gMr" value="${g.max_response ?? ""}" placeholder="10" style="width:70px"> s</div>
      <p class="muted small">Audinate: short query interval, long timeout. Profiles with a querier set the query interval to ${esc(String((S.settings && S.settings.query_interval) || 30))} s.</p></div>`;
}
function profileEditor(p) {
  const rows = (p.qos || []).map((r, i) => qosRow(r, i)).join("");
  modal(`<h2>${p.id ? "Edit" : "New"} profile</h2><div id="pedit" data-id="${esc(p.id || "")}">
    <div class="kv" style="grid-template-columns:140px 1fr;gap:8px 10px;font-size:13px">
      <div>Name</div><div><input type="text" id="peLabel" value="${esc(p.label || "")}" style="width:100%"></div>
      <div>Description</div><div><input type="text" id="peAbout" value="${esc(p.about || "")}" style="width:100%"></div>
      <div>IGMP snooping</div><div><select id="peSnoop">${[["unmanaged", "Don't manage"], ["off", "Off"], ["passive", "Snooping, passive"], ["querier", "Snooping + querier"]].map(([k, l]) => `<option value="${k}" ${(p.igmp || {}).snooping === k ? "selected" : ""}>${l}</option>`).join("")}</select>
        version <select id="peVer"><option value="">default</option><option value="2" ${(p.igmp || {}).version === 2 ? "selected" : ""}>2</option><option value="3" ${(p.igmp || {}).version === 3 ? "selected" : ""}>3</option></select>
        fast leave <select id="peFl">${FLMODES.map(([k, l]) => `<option value="${k}" ${flMode((p.igmp || {}).fast_leave) === k ? "selected" : ""}>${l}</option>`).join("")}</select></div>
      <div>Member ports</div><div><label><input type="checkbox" id="peTrust" ${(p.ports || {}).trust_dscp ? "checked" : ""}> trust DSCP</label> <label style="margin-left:12px"><input type="checkbox" id="peEee" ${(p.ports || {}).eee_off ? "checked" : ""}> EEE off</label></div>
    </div>
    <h3>QoS rules</h3><table><thead><tr><th>DSCP</th><th>Priority (queue)</th><th>Strict</th><th>Label</th><th></th></tr></thead><tbody id="peRows">${rows}</tbody></table>
    <button class="btn sm" id="peAdd" style="margin-top:6px">Add rule</button>
    <h3>Static multicast groups</h3>
    <div class="row-actions" style="align-items:center"><select id="peSt">${[["follow", "Each VLAN's own groups, on every member port (recommended)"], ["list", "These groups on every member port"], ["none", "None: remove them, the querier handles joins"], ["keep", "Manual: edit groups and ports by hand (advanced)"]].map(([k, l]) => `<option value="${k}" ${((p.static || {}).mode || "follow") === k ? "selected" : ""}>${l}</option>`).join("")}</select></div>
    <div id="peSgWrap" class="${((p.static || {}).mode) === "list" ? "" : "hidden"}"><table><thead><tr><th>Group</th><th>Count</th><th>Label</th><th></th></tr></thead><tbody id="peSg">${((p.static || {}).groups || []).map(sgRow).join("")}</tbody></table>
    <button class="btn sm" id="peSgAdd" style="margin-top:6px">Add group</button>
    <p class="muted small">Count = consecutive addresses from that group (FastIron <code>count</code>). With the list mode the groups always cover all of the VLAN's member ports, so ports joining or leaving the VLAN never need group edits.</p></div>
    <div class="row-actions" style="margin-top:14px"><button class="btn primary" id="peSave">Save profile</button><span class="muted small">VLANs using this profile pick up the change in the working copy; review it on the Changes tab.</span></div></div>`);
}
function qosRow(r, i) {
  return `<tr><td><input type="number" class="qd" min="0" max="63" value="${r.dscp ?? ""}" style="width:70px"></td>
    <td><select class="qp">${[0,1,2,3,4,5,6,7].map(x => `<option ${x === +r.priority ? "selected" : ""}>${x}</option>`).join("")}</select></td>
    <td><input type="checkbox" class="qs" ${r.strict ? "checked" : ""}></td><td><input type="text" class="ql" value="${esc(r.label || "")}"></td><td><button class="btn ghost sm qx">✕</button></td></tr>`;
}
function bindProfiles() {
  const el = $("#profileView");
  el.addEventListener("change", e => {
    const t = e.target;
    if (t.id === "qosAuto") act({type: "globals", qos_auto: t.checked});
    if (t.id === "qosMech") act({type: "globals", qos_mechanism: t.value});
    if (t.dataset.dscp) act({type: "globals", dscp_map: {...W().globals.dscp_map, [t.dataset.dscp]: +t.value}});
    if (t.id === "gMcast") act({type: "globals", mcast: t.value || null});
    if (t.id === "gVer") act({type: "globals", mcast_version: t.value || null});
    if (t.id === "gQi") act({type: "globals", query_interval: t.value || null});
    if (t.id === "gMr") act({type: "globals", max_response: t.value || null});
  });
  el.addEventListener("click", async e => {
    const t = e.target;
    try {
      if (t.id === "pNew") return profileEditor({label: "", igmp: {snooping: "querier", version: 2}, ports: {trust_dscp: true, eee_off: true}, qos: []});
      if (t.dataset.pclone) return profileEditor((await api("profile-clone", {id: t.dataset.pclone})).profile);
      if (t.dataset.pedit) return profileEditor(STATIC.profiles[t.dataset.pedit]);
      if (t.dataset.pdel) { if (!confirm("Delete this profile?")) return; setState(await api("profile-delete", {id: t.dataset.pdel})); return toast("Deleted"); }
    } catch (err) { toast(err.message, true); }
  });
  $("#modalBody").addEventListener("change", e => { if (e.target.id === "peSt") $("#peSgWrap").classList.toggle("hidden", e.target.value !== "list"); });
  $("#modalBody").addEventListener("click", async e => {
    const t = e.target;
    if (t.id === "peAdd") { $("#peRows").insertAdjacentHTML("beforeend", qosRow({dscp: "", priority: 0, strict: false}, 0)); return; }
    if (t.classList.contains("qx") || t.classList.contains("sgx")) { t.closest("tr").remove(); return; }
    if (t.id === "peSgAdd") { $("#peSg").insertAdjacentHTML("beforeend", sgRow({count: 1})); return; }
    if (t.id === "peSave") {
      const p = {id: $("#pedit").dataset.id, label: $("#peLabel").value, about: $("#peAbout").value,
        igmp: {snooping: $("#peSnoop").value, version: $("#peVer").value ? +$("#peVer").value : null, fast_leave: $("#peFl").value},
        ports: {trust_dscp: $("#peTrust").checked, eee_off: $("#peEee").checked},
        qos: $$("#peRows tr").filter(tr => $(".qd", tr).value !== "").map(tr => ({dscp: +$(".qd", tr).value, priority: +$(".qp", tr).value, strict: $(".qs", tr).checked, label: $(".ql", tr).value})),
        static: {mode: $("#peSt").value, groups: $$("#peSg tr").filter(tr => $(".sgg", tr).value.trim()).map(tr => ({group: $(".sgg", tr).value.trim(), count: +$(".sgc", tr).value || 1, label: $(".sgl", tr).value}))}};
      try { setState(await api("profile-save", p)); $("#modal").classList.add("hidden"); toast("Profile saved"); }
      catch (err) { toast(err.message, true); }
    }
  });
}

// ---- PoE
function renderPoe() {
  const m = W(), c = C(), live = S.live || {}, poe = live.poe || {}, tot = live.poe_total || {};
  const prot = new Set(S.switch.protected_ports);
  const lay = (S.switch || {}).layout, poeSet = lay ? new Set(lay.filter(g => !g.sfp).flatMap(g => g.ports)) : null;
  const ports = Object.keys(m.ports).filter(p => poeSet ? poeSet.has(p) : /^\d+\/1\/\d+$/.test(p)).sort(psort);
  const pr = p => m.ports[p].poe_priority || 3;
  const used = Object.values(poe).reduce((a, x) => a + (x.mw || 0), 0);
  const cap = tot.capacity_mw || ((m.globals || {}).poe_budget_w || 0) * 1000;
  const groups = [1, 2, 3].map(g => {
    const ps = ports.filter(p => pr(p) === g);
    const w = ps.reduce((a, p) => a + ((poe[p] || {}).mw || 0), 0);
    const off = ps.filter(p => m.ports[p].poe === false).length;
    return `<div class="card"><h3 style="margin-top:0">Priority ${g}${g === 1 ? " (highest)" : g === 3 ? " (lowest, default)" : ""}</h3>
      <div class="small">${ps.length} ports · ${(w / 1000).toFixed(1)} W now${off ? ` · ${off} off` : ""}</div>
      <div class="small muted" style="margin:6px 0">${esc(plist(ps)) || "—"}</div>
      <div class="row-actions"><button class="btn sm danger" data-poegrp="${g}" data-on="0" ${ps.length ? "" : "disabled"}>Turn group off</button><button class="btn sm" data-poegrp="${g}" data-on="1" ${ps.length ? "" : "disabled"}>Turn group on</button></div></div>`;
  }).join("");
  const canCycle = S.switch.mode !== "preview";
  const rows = ports.map(p => {
    const port = m.ports[p], L = poe[p], ll = (live.lldp || {})[p];
    const changed = (port.poe !== false) !== (c.ports[p].poe !== false) || port.poe_priority !== c.ports[p].poe_priority;
    return `<tr class="${changed ? "chg" : ""}"><td class="mono">${p}${prot.has(p) ? " 🔒" : ""}</td><td class="small">${esc(port.name)}${ll ? `<div class="muted">${esc(ll.system)}</div>` : ""}</td>
      <td><div class="seg" data-poeport="${p}"><button data-val="true" class="${port.poe !== false ? "on" : ""}">On</button><button data-val="false" class="${port.poe === false ? "on" : ""}">Off</button></div></td>
      <td><select data-poepri="${p}">${[1, 2, 3].map(x => `<option value="${x}" ${pr(p) === x ? "selected" : ""}>${x}</option>`).join("")}</select></td>
      <td class="small">${L ? (L.oper === "Non-PD" ? `<span title="Something is plugged in but it isn't a PoE device, so no power is sent (normal for PCs, NAS, uplinks)">not a PoE device</span>` : L.oper === "On" ? "powering" : esc(L.oper)) : "—"}</td><td class="small">${L && L.mw ? (L.mw / 1000).toFixed(1) + " W" : "—"}</td><td class="small">${L && L.mw ? esc(L.pd) : ""}</td>
      <td><button class="btn sm" data-cycle="${p}" ${!canCycle || prot.has(p) || port.poe === false ? "disabled" : ""} title="${!canCycle ? "Needs allow_push = true" : prot.has(p) ? "Protected port" : "PoE off, wait 5 s, PoE on"}">Power-cycle</button></td></tr>`;
  }).join("");
  $("#poeView").innerHTML = `
    <div class="card"><h2>PoE budget</h2>${cap ? `<div class="bar"><i style="width:${Math.min(100, used / cap * 100).toFixed(1)}%"></i></div>
      <div class="small">${(used / 1000).toFixed(1)} W used of ${(cap / 1000).toFixed(0)} W · ${((cap - used) / 1000).toFixed(1)} W free</div>` : `<p class="muted small">No live PoE data yet${S.switch.source === "file" ? " (offline file)" : ""}.</p>`}
      <p class="muted small">Turning ports or groups on/off edits the working copy, so it goes through Changes like everything else (preview, push, confirm, auto-rollback). Protected ports, including this app's own, are skipped. Power-cycle is immediate: PoE off, 5 s, PoE on, config unchanged.</p></div>
    <div class="grid3">${groups}</div>
    <div class="card"><h2>Ports</h2><div style="overflow-x:auto"><table><thead><tr><th>Port</th><th>Name / LLDP</th><th>PoE</th><th>Priority</th><th>State</th><th>Draw</th><th>Class</th><th></th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
}
function bindPoe() {
  const el = $("#poeView");
  el.addEventListener("click", async e => {
    const t = e.target;
    const seg = t.closest("[data-poeport] button");
    if (seg) return act({type: "set_ports", ports: [seg.parentElement.dataset.poeport], poe: JSON.parse(seg.dataset.val)});
    if (t.dataset.poegrp) return act({type: "poe_group", priority: +t.dataset.poegrp, on: t.dataset.on === "1"}).then(() => toast("Added to the working copy. Review on the Changes tab."));
    if (t.dataset.cycle) {
      if (!confirm(`Power-cycle ${t.dataset.cycle}? The device on it loses power for about 5 seconds.`)) return;
      try { setState(await api("power-cycle", {port: t.dataset.cycle})); toast(`Power-cycling ${t.dataset.cycle}`); } catch (err) { toast(err.message, true); }
    }
  });
  el.addEventListener("change", e => { if (e.target.dataset.poepri) act({type: "set_ports", ports: [e.target.dataset.poepri], poe_priority: +e.target.value}); });
}

// ---- health
function findingsHtml(list, fixable) {
  if (!list.length) return `<p class="muted">Nothing to report.</p>`;
  return list.map((f, i) => `<div class="find ${f.level}"><span class="lvl ${f.level}">${f.level}</span><div class="grow"><div class="t">${esc(f.title)}</div>${f.detail ? `<div class="d">${esc(f.detail)}</div>` : ""}</div>${fixable && f.fix ? `<button class="btn sm" data-fix="${i}">Fix in working copy</button>` : ""}</div>`).join("");
}
function renderHealth() {
  $("#healthView").innerHTML = `<div class="card"><h2>Health of the running config</h2><p class="muted small">Checked against Audinate's Dante network requirements and the port roles set per switch in Settings (router, Wi-Fi AP, uplink). "Fix" only edits the working copy; review it on the Changes tab.</p>${findingsHtml(S.health, true)}</div>${querierHtml()}`;
}
function querierHtml() {
  const q = S.querier || {rows: [], findings: []};
  if (!q.rows.length) return "";
  const ROLE = {querier: `<span class="t-ok">● querier</span>`, standby: `<span class="muted">standby (hears another querier)</span>`,
    passive: `<span class="muted">not a candidate</span>`, unknown: `<span class="muted">no live data yet</span>`};
  const rows = q.rows.map(r => r.switches.map((e, i) => `<tr>
      ${i === 0 ? `<td rowspan="${r.switches.length}"><b>${esc(r.label)}</b></td>` : ""}
      <td>${esc(e.name)}</td>
      <td>${e.candidate ? "yes" : `<span class="muted">no</span>`}</td>
      <td class="mono">${esc(e.addr || "—")}</td>
      <td>${e.expected ? "<b>should win</b>" : e.candidate ? `<span class="muted">backup</span>` : ""}</td>
      <td>${ROLE[e.role] || esc(e.role)}</td>
      <td>${e.version ? "v" + e.version : "—"}</td></tr>`).join("")).join("");
  return `<div class="card"><h2>IGMP querier election (all switches)</h2>
    <p class="muted small">Every switch ticked as a querier candidate takes part; the lowest querier address on the VLAN wins and the others stand by, taking over on their own if they stop hearing it. "Now" is live from <code>show ip multicast vlan</code> on each switch.</p>
    ${q.findings.length ? findingsHtml(q.findings, false) : `<p class="small t-ok">✓ Each VLAN has exactly one querier and it's the expected switch.</p>`}
    <table style="margin-top:10px"><thead><tr><th>VLAN</th><th>Switch</th><th>Candidate</th><th>Querier address</th><th>Expected</th><th>Now</th><th>IGMP</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}
function bindHealth() {
  $("#healthView").addEventListener("click", e => { const b = e.target.closest("[data-fix]"); if (b) act(S.health[+b.dataset.fix].fix).then(() => toast("Added to the working copy")); });
}

// ---- changes
function cliHtml(text) {
  return esc(text).split("\n").map(l => {
    if (l.startsWith("!")) return `<span class="c">${l}</span>`;
    if (/^\s*no /.test(l)) return `<span class="n">${l}</span>`;
    if (/^(vlan|interface|configure|end)/.test(l)) return `<span class="h">${l}</span>`;
    return `<span class="a">${l}</span>`;
  }).join("\n");
}
function renderChanges() {
  const p = S.plan, s = S.switch, job = S.job;
  const pushBox = (() => {
    if (s.mode === "preview") return `<div class="card"><h3>Preview only</h3><p class="muted">This switch has <code>allow_push = false</code>${s.source === "file" ? " (and it's an offline file)" : ""}. The tool only ever sends <code>show</code> commands. Copy the CLI below and paste it yourself, or set <code>allow_push = true</code> in config.toml when you trust it.</p></div>`;
    if (S.pending) return `<div class="card"><h3>Waiting for your confirmation</h3><p>Auto-rollback in ${Math.max(0, Math.round(S.pending.deadline - S.now))} s.</p><div class="row-actions"><button class="btn ok" data-do="confirm">Confirm</button><button class="btn danger" data-do="rollback">Roll back now</button></div></div>`;
    const armed = s.mode === "armed";
    return `<div class="card"><h3>Push</h3><ol class="small muted"><li>Re-reads the running config and stops if it changed since this preview.</li><li>Saves a backup, then sends the lines one by one. If the switch rejects a line it rolls back.</li><li>Re-reads and verifies the result. If it doesn't match it rolls back.</li><li>You get ${s.confirm_seconds} s to confirm, or it rolls back by itself.</li><li>Nothing is written to startup-config until you press Save; a reload always restores the last saved config.</li></ol>
      <div class="row-actions">${armed ? `<button class="btn danger" data-do="apply" ${!p.count || p.blocked ? "disabled" : ""}>Push ${p.count} lines now</button><button class="btn ghost" data-do="disarm">Disarm</button><span class="muted small">Armed for ${Math.max(0, Math.round((s.armed_until - S.now) / 60))} more min</span>` :
      `<button class="btn" data-do="arm" ${!p.count ? "disabled" : ""}>Arm push for 10 min</button>`}
      <button class="btn" data-do="wrmem" title="write memory">Save running → startup</button></div>${startupHtml()}</div>`;
  })();
  const log = job ? `<div class="card"><h3>Last ${esc(job.kind)}: ${esc(job.state)}</h3><div class="joblog">${job.log.map(l => `<div class="${l.ok === false ? "bad" : l.ok ? "good" : ""}">${esc(l.msg)}${l.out ? ` <span class="muted">${esc(l.out)}</span>` : ""}</div>`).join("")}</div></div>` : "";
  $("#changesView").innerHTML = `
    <div class="row-actions" style="margin-bottom:12px"><button class="btn" data-do="undo" ${S.undo ? "" : "disabled"}>↶ Undo</button><button class="btn" data-do="redo" ${S.redo ? "" : "disabled"}>↷ Redo</button><button class="btn" data-do="reset" ${p.count ? "" : "disabled"}>Discard all edits</button><button class="btn" data-do="copy" ${p.count ? "" : "disabled"}>Copy CLI</button><button class="btn" data-do="dl" ${p.count ? "" : "disabled"}>Download .txt</button><button class="btn" data-do="scene">Save working copy as scene…</button></div>
    ${(() => { const known = new Set(S.health.map(f => f.id)); const fresh = p.findings.filter(f => f.level === "block" || !known.has(f.id));
      const fixed = S.health.filter(f => f.level !== "info" && !p.findings.some(x => x.id === f.id));
      return (fresh.length ? `<div class="card"><h3>New problems this change would introduce</h3>${findingsHtml(fresh, false)}</div>` : "") +
        (fixed.length && p.count ? `<div class="card"><h3>This change fixes</h3>${fixed.map(f => `<div class="small">✓ ${esc(f.title)}</div>`).join("")}</div>` : ""); })()}
    <div class="card"><h2>CLI to push (${p.count} lines)</h2>${p.count ? `<pre class="cli">${cliHtml(p.text)}</pre>` : `<p class="muted">The working copy matches the switch. Make changes on the Ports, VLANs or Profiles tabs.</p>`}
      ${p.count ? `<details><summary>Rollback CLI</summary>${(p.rollback_notes || []).map(n => `<p class="small muted">${esc(n)}</p>`).join("")}<pre class="cli">${cliHtml(p.rollback)}</pre></details>` : ""}</div>
    ${pushBox}${log}`;
}
function startupHtml() {
  const su = S.startup || {}, ls = su.last_saved;
  const when = t => new Date(t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  let line;
  if (su.in_sync === true) line = `<span class="good">✓ Startup config matches the running config.</span>`;
  else if (su.in_sync === false) line = `<span style="color:var(--amber)">● The running config has changes not saved to startup. A reload would undo them.</span><details class="small"><summary>What differs</summary><pre class="cli">${esc((su.diff || []).join("\n"))}</pre></details>`;
  else line = `<span class="muted">Startup config not checked${su.error ? `: ${esc(su.error)}` : ""}.</span>`;
  const saved = ls ? ` <span class="muted">Last saved ${when(ls.at)}${ls.by ? ` by ${esc(ls.by)}` : ""}${ls.verified ? ", verified" : ""}.</span>` : "";
  return `<div class="small" style="margin-top:12px">${line}${saved}</div>`;
}
function bindTopActions() {
  document.body.addEventListener("click", async e => {
    const b = e.target.closest("[data-do]"); if (!b) return;
    const d = b.dataset.do;
    try {
      if (d === "undo" || d === "redo" || d === "reset") return act({type: d});
      if (d === "copy") { await navigator.clipboard.writeText(S.plan.text); return toast("CLI copied"); }
      if (d === "dl") return download(`${S.switch.id}-change-${stamp()}.txt`, S.plan.text + "\n" + S.plan.rollback);
      if (d === "arm") return setState(await api("arm", {minutes: 10}));
      if (d === "disarm") return setState(await api("disarm", {}));
      if (d === "apply") { if (!confirm(`Push ${S.plan.count} lines to ${S.switch.name}?`)) return; return setState(await api("apply", {hash: S.plan.hash})); }
      if (d === "confirm") return setState(await api("confirm", {}));
      if (d === "rollback") return setState(await api("rollback", {}));
      if (d === "wrmem") {
        if (!confirm(`Save ${S.switch.name}'s running config to startup-config (write memory)?`)) return;
        modal(`<h2>Saving ${esc(S.switch.name)}…</h2><p class="muted">Running <code>write memory</code>, then reading the startup config back to check it.</p>`);
        const r = await api("write-memory", {});
        if (r.state) setState(r.state);
        const su = r.startup || {}, ok = su.in_sync === true;
        return modal(`<h2>${ok ? "✓ Saved to startup" : su.in_sync === false ? "Saved, but startup still differs" : "Saved (not verified)"}</h2>
          <p>${ok ? `${esc(S.switch.name)}'s startup config now matches its running config. A reload keeps today's changes.` : su.in_sync === false ? "The switch accepted <code>write memory</code>, but reading the startup config back still shows differences:" : `The switch accepted <code>write memory</code>, but the startup config couldn't be read back${su.error ? ` (${esc(su.error)})` : ""}.`}</p>
          ${su.in_sync === false ? `<pre class="cli">${esc((su.diff || []).join("\n"))}</pre>` : ""}
          <p class="small muted" style="margin-top:12px">Switch output</p><pre class="cli">${esc(r.output || "(none)")}</pre>
          <div class="row-actions" style="margin-top:12px"><button class="btn primary" onclick="document.getElementById('modal').classList.add('hidden')">OK</button></div>`);
      }
      if (d === "scene") { const n = prompt("Scene name (e.g. 'Normal', 'Live event')"); if (!n) return; await api("scene", {label: n}); toast("Scene saved under Backups"); if (tab === "backups") renderBackups(); }
    } catch (err) { toast(err.message, true); }
  });
}
const stamp = () => new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
function download(name, text) {
  const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([text], {type: "text/plain"})); a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

// ---- backups
let snapCache = null;
async function renderBackups() {
  const el = $("#backupView");
  el.innerHTML = `<div class="card"><h2>Backups and scenes</h2>
    <p class="muted small">The running config is pulled on a schedule and before and after every push; a copy is kept only when something changed. Scenes are saved working copies you can recall later (like show files). Recall loads into the working copy, so you see the CLI before anything happens.</p>
    <div class="row-actions"><input type="text" id="snapLabel" placeholder="Label (optional)"><button class="btn primary" id="btnSnap">Back up running config now</button><button class="btn" data-do="scene">Save working copy as scene…</button><button class="btn" id="btnImport">Import a config file…</button></div></div>
    <div class="card"><div id="snapList" class="muted">Loading…</div></div>`;
  try { snapCache = (await api("snapshots")).snapshots; } catch (e) { $("#snapList").textContent = e.message; return; }
  $("#snapList").innerHTML = `<table><thead><tr><th>When</th><th>Type</th><th>Label</th><th>Firmware</th><th>Size</th><th></th></tr></thead><tbody>${snapCache.map(s => `<tr>
    <td>${new Date(s.at * 1000).toLocaleString()}</td><td><span class="src ${s.source}">${esc(s.source)}</span>${s.pinned ? " 📌" : ""}</td>
    <td><input type="text" value="${esc(s.label)}" data-label="${esc(s.id)}" placeholder="—" style="width:100%"></td><td class="small">${esc(s.version || "")}</td><td class="small">${(s.size / 1024).toFixed(1)} kB</td>
    <td><div class="row-actions"><button class="btn sm" data-view="${esc(s.id)}">View</button><button class="btn sm" data-diff="${esc(s.id)}">Diff vs now</button><button class="btn sm primary" data-recall="${esc(s.id)}">Recall</button><button class="btn sm" data-dl="${esc(s.id)}">⤓</button><button class="btn sm ghost" data-pin="${esc(s.id)}" title="Pinned backups are never pruned">${s.pinned ? "Unpin" : "Pin"}</button><button class="btn sm ghost" data-del="${esc(s.id)}">🗑</button></div></td></tr>`).join("")}</tbody></table>`;
}
function bindBackups() {
  const el = $("#backupView");
  el.addEventListener("click", async e => {
    const t = e.target;
    try {
      if (t.id === "btnSnap") { await api("snapshot", {label: $("#snapLabel").value}); toast("Backed up"); return renderBackups(); }
      if (t.id === "btnImport") return modal(`<h2>Import a running-config</h2><p class="muted small">Paste the output of <code>show running-config</code>. It's stored as a backup you can view, diff and recall.</p><textarea id="impText" rows="18"></textarea><div class="row-actions" style="margin-top:8px"><input type="text" id="impLabel" placeholder="Label"><button class="btn primary" id="impGo">Import</button></div>`);
      if (t.dataset.view) { const r = await api(`snapshots/${t.dataset.view}`); return modal(`<h2>${esc(t.dataset.view)}</h2><pre class="cli">${cliHtml(r.text)}</pre>`); }
      if (t.dataset.diff) { const r = await api(`diff?a=${encodeURIComponent(t.dataset.diff)}&b=current`); return modal(`<h2>Changes from ${esc(t.dataset.diff)} to the running config</h2><pre class="cli diff">${diffHtml(r.diff) || "No differences."}</pre>`); }
      if (t.dataset.recall) { if (!confirm("Load this backup into the working copy? Your current unpushed edits can be undone with Undo.")) return; setState(await api("recall", {id: t.dataset.recall})); showTab("changes"); return toast("Loaded. Review the CLI below."); }
      if (t.dataset.dl) { const r = await api(`snapshots/${t.dataset.dl}`); return download(`${S.switch.id}-${t.dataset.dl}.cfg`, r.text); }
      if (t.dataset.pin) { const s = snapCache.find(x => x.id === t.dataset.pin); await api("snapshot-update", {id: s.id, pinned: !s.pinned}); return renderBackups(); }
      if (t.dataset.del) { if (!confirm("Delete this backup?")) return; await api("snapshot-delete", {id: t.dataset.del}); return renderBackups(); }
    } catch (err) { toast(err.message, true); }
  });
  el.addEventListener("change", async e => { if (e.target.dataset.label) { await api("snapshot-update", {id: e.target.dataset.label, label: e.target.value}); toast("Label saved"); } });
}
function diffHtml(d) {
  return esc(d).split("\n").map(l => l.startsWith("+++") || l.startsWith("---") || l.startsWith("@@") ? `<span class="hd">${l}</span>` : l.startsWith("+") ? `<span class="add">${l}</span>` : l.startsWith("-") ? `<span class="del">${l}</span>` : l).join("\n");
}

// ---- status
const RAW = ["show version", "show chassis", "show interfaces brief", "show ip multicast vlan", "show ip multicast group", "show inline power", "show lldp neighbors", "show qos-tos", "show vlan brief"];
function renderStatus() {
  const el = $("#statusView");
  const icxSw = !S.switch.driver || S.switch.driver === "icx";
  if (el.dataset.ready === String(S.switch.id)) return icxSw && loadChassis();
  el.dataset.ready = String(S.switch.id);
  el.innerHTML = `${icxSw ? `<div class="card"><h2>Chassis <button class="btn sm ghost" id="chassisRaw" style="float:right">Raw output</button></h2><div id="chassisCard" class="muted small">Reading show chassis…</div></div>` : ""}
    <div class="card"><h2>Command line <span class="muted small" style="font-weight:400">read-only</span></h2><p class="muted small">Runs any single <code>show</code> command on ${esc(S.switch.name || "this switch")}. Anything else is refused. ↑/↓ recalls earlier commands.</p>
    <form id="cliForm" class="cliline"><span class="cliprompt">#</span><input id="cliIn" autocomplete="off" spellcheck="false" placeholder="${icxSw ? "show interfaces ethernet 1/1/9" : "show interface status"}"><button class="btn primary sm" type="submit">Run</button></form>
    <div class="row-actions" style="margin-top:8px">${(S.switch.raw_cmds || RAW).map(c => `<button class="btn sm ghost" data-raw="${esc(c)}">${esc(c)}</button>`).join("")}</div><pre class="cli" id="rawOut" style="margin-top:10px">Type a show command or pick one.</pre></div>
    <div class="card"><h2>Audit log</h2><div id="auditList" class="small muted">Loading…</div></div>`;
  loadAudit();
  if (icxSw) loadChassis();
}
async function loadChassis() {
  const c = S.live && S.live.chassis;
  if (!c) {
    $("#chassisCard").textContent = S.switch.source === "file" ? "A config file has no chassis to read." : "Not read yet. The live poll reads it every cycle.";
    return;
  }
  const dot = ok => `<span class="cdot ${ok ? "ok" : "bad"}"></span>`;
  const warn = c.warn || 70;
  const tcls = t => t >= warn ? "bad" : t >= warn - 10 ? "warn" : "ok";
  const tile = (title, body) => `<div class="ctile"><div class="muted small">${title}</div>${body}</div>`;
  $("#chassisCard").classList.remove("muted", "small");
  $("#chassisCard").innerHTML = `<div class="grid3">
    ${tile("Power supplies", c.psus.length ? c.psus.map(p => `<div>${dot(p.ok)} PSU ${esc(p.id)} <span class="muted small">${esc(p.type)}</span> <b>${esc(p.present ? p.status : "not present")}</b></div>`).join("") : "<div class='muted'>None reported</div>")}
    ${tile("Fans", c.fans.length ? c.fans.map(f => `<div>${dot(f.ok)} Fan ${esc(f.id)} <b>${esc(f.status)}</b> <span class="muted small">${esc(f.speed)}</span></div>`).join("") : "<div class='muted'>None reported</div>")}
    ${tile(`Temperatures${c.warn ? ` <span class="small">(warn ${c.warn}°, shutdown ${c.shutdown}°)</span>` : ""}`, c.temps.length ? c.temps.map(t => `<div>${dot(tcls(t.c) === "ok")} ${esc(t.name)} <b class="t-${tcls(t.c)}">${t.c.toFixed(1)} °C</b></div>`).join("") : "<div class='muted'>None reported</div>")}
  </div><p class="muted small" style="margin-top:8px">Read ${S.live.at ? new Date(S.live.at * 1000).toLocaleTimeString() : ""} with <code>show chassis</code>.</p>`;
}
async function loadAudit() {
  try {
    const a = (await api("audit")).audit;
    $("#auditList").innerHTML = a.length ? `<table><tbody>${a.map(r => `<tr><td>${new Date(r.at * 1000).toLocaleString()}</td><td><b>${esc(r.kind)}</b></td><td class="small">${esc(r.error || r.why || r.label || r.snapshot || (r.lines ? r.lines.length + " lines" : "") || "")}${r.verified === false ? " <b style='color:var(--bad)'>NOT verified</b>" : ""}</td></tr>`).join("")}</tbody></table>` : "Nothing yet.";
  } catch (e) { $("#auditList").textContent = e.message; }
}
function bindStatus() {
  $("#statusView").addEventListener("click", async e => {
    if (e.target.id === "chassisRaw") {
      try { return modal(`<h2>show chassis</h2><pre class="cli">${esc((await api("raw?cmd=" + encodeURIComponent("show chassis"))).text || "(no output)")}</pre>`); }
      catch (err) { return toast(err.message, true); }
    }
    const c = e.target.dataset.raw; if (!c) return;
    $("#cliIn").value = c;
    runCli(c);
  });
  $("#statusView").addEventListener("submit", e => {
    if (e.target.id !== "cliForm") return;
    e.preventDefault();
    const c = $("#cliIn").value.trim(); if (!c) return;
    runCli(c);
  });
  $("#statusView").addEventListener("keydown", e => {
    if (e.target.id !== "cliIn" || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
    if (!CLI_HIST.length) return;
    e.preventDefault();
    CLI_POS = Math.max(0, Math.min(CLI_HIST.length, CLI_POS + (e.key === "ArrowUp" ? -1 : 1)));
    e.target.value = CLI_HIST[CLI_POS] || "";
  });
}
let CLI_HIST = [], CLI_POS = 0;
try { CLI_HIST = JSON.parse(localStorage.getItem("icxav.cli") || "[]"); } catch (e) {}
CLI_POS = CLI_HIST.length;
async function runCli(c) {
  c = c.replace(/\s+/g, " ").trim();
  if (!/^show\s/i.test(c + " ")) { $("#rawOut").textContent = "Only show commands can be run here."; return; }
  CLI_HIST = CLI_HIST.filter(x => x !== c).concat([c]).slice(-50);
  CLI_POS = CLI_HIST.length;
  try { localStorage.setItem("icxav.cli", JSON.stringify(CLI_HIST)); } catch (e) {}
  $("#rawOut").textContent = `${S.switch.name || ""}# ${c}\n…`;
  try { $("#rawOut").textContent = `${S.switch.name || ""}# ${c}\n` + ((await api(`raw?cmd=${encodeURIComponent(c)}`)).text || "(no output)"); }
  catch (err) { $("#rawOut").textContent = err.message; }
}

// ---- modal / tabs
function modal(html) { $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); }
$("#modalClose").onclick = () => $("#modal").classList.add("hidden");
$("#modal").addEventListener("click", async e => {
  if (e.target.id === "modal") $("#modal").classList.add("hidden");
  if (e.target.id === "impGo") {
    try { await api("import", {text: $("#impText").value, label: $("#impLabel").value || "Imported"}); $("#modal").classList.add("hidden"); toast("Imported"); renderBackups(); }
    catch (err) { toast(err.message, true); }
  }
});
function showTab(t) {
  tab = t; history.replaceState(null, "", "#" + t); document.body.dataset.tab = t;
  $$(".tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === t));
  $$(".tab").forEach(s => s.classList.toggle("on", s.id === "tab-" + t));
  if (t === "settings") renderSettings();
  render();
}
$$(".tabs button").forEach(b => b.onclick = () => showTab(b.dataset.tab));
$("#pendingPill").onclick = () => showTab("changes");
$("#unsavedPill").onclick = () => showTab("changes");
$("#btnUndo").onclick = () => act({type: "undo"});
$("#btnRedo").onclick = () => act({type: "redo"});
$("#btnRefresh").onclick = async () => { try { setState(await api("refresh", {})); toast("Read the running config"); } catch (e) { toast(e.message, true); } };
function selectSwitch(id) {
  if (id === sw) return;
  sw = id; sel.clear(); hiVlan = null; history.replaceState(null, "", `?switch=${sw}#${tab}`); $("#statusView").dataset.ready = ""; load();
}

// ---- popover menus (switch picker, account, colour picker)
let menuAnchor = null;
function openMenu(anchor, html, align = "left") {
  const m = $("#menu"); m.innerHTML = html; m.classList.remove("hidden");
  if (menuAnchor && menuAnchor !== anchor) menuAnchor.setAttribute("aria-expanded", "false");
  menuAnchor = anchor; anchor.setAttribute("aria-expanded", "true");
  const r = anchor.getBoundingClientRect(), w = m.offsetWidth, h = m.offsetHeight;
  let x = align === "right" ? r.right - w : r.left;
  x = Math.max(8, Math.min(x, innerWidth - w - 8));
  let y = r.bottom + 6; if (y + h > innerHeight - 8) y = Math.max(8, r.top - h - 6);
  m.style.left = x + "px"; m.style.top = y + "px";
}
function closeMenu() {
  $("#menu").classList.add("hidden");
  if (menuAnchor) menuAnchor.setAttribute("aria-expanded", "false");
  menuAnchor = null;
}
document.addEventListener("mousedown", e => { if (menuAnchor && !e.target.closest("#menu") && !e.target.closest("[aria-expanded=true]")) closeMenu(); }, true);
window.addEventListener("resize", closeMenu);
try { matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (S) renderPanel(); }); } catch (e) {}
window.addEventListener("scroll", e => { if (!e.target.closest || !e.target.closest("#menu")) closeMenu(); }, true);

const dotCls = x => x.source === "sim" ? "sim" : (x.ok ? "" : "bad");
$("#swPicker").onclick = e => {
  if (menuAnchor === e.currentTarget) return closeMenu();
  const list = (S && S.switches) || (ME && ME.switches) || [];
  openMenu(e.currentTarget, `<h6>Switches</h6>${list.map(x => `<button class="mi" data-sw="${esc(x.id)}">
      <span class="chk">${x.id === sw ? "✓" : ""}</span><span class="dot ${dotCls(x)}"></span>
      <span class="grow"><div class="t">${esc(x.name)}</div><div class="small muted">${esc([x.host || (x.source === "sim" ? "Simulated" : ""), x.model, x.ok ? "" : "not reachable"].filter(Boolean).join(" · "))}</div></span>
      ${x.unsaved ? `<span class="tag" title="Running config has changes not saved to startup">unsaved</span>` : ""}</button>`).join("")}
    ${ME && ME.user && ME.user.role === "admin" ? `<div class="sep"></div><button class="mi" data-goto-settings><span class="chk"></span><span class="grow">Manage switches…</span></button>` : ""}`);
};
$("#menu").addEventListener("click", async e => {
  const b = e.target.closest("[data-sw]"); if (b) { closeMenu(); return selectSwitch(b.dataset.sw); }
  if (e.target.closest("[data-goto-settings]")) { closeMenu(); return showTab("settings"); }
  // note: <html> carries data-theme, so the theme buttons use their own attribute
  const th = e.target.closest("button[data-theme-pick]"); if (th) { setTheme(th.dataset.themePick); $$("#menu [data-theme-pick]").forEach(x => x.classList.toggle("on", x === th)); return; }
  if (e.target.closest("[data-logout]")) { await fetch("/api/logout", {method: "POST", headers: {"X-Requested-With": "icx-av"}}); return location.reload(); }
  const c = e.target.closest("[data-setcolor]"); if (c) { closeMenu(); return setVlanColor(c.dataset.vid, c.dataset.setcolor); }
});
$("#menu").addEventListener("change", e => {
  if (e.target.matches("[data-customcolor]")) { const v = e.target.value; closeMenu(); setVlanColor(e.target.dataset.customcolor, v); }
});
$("#menu").addEventListener("keydown", e => {
  if (e.key === "Enter" && e.target.matches("[data-hexcolor]")) { const v = e.target.value.trim(); closeMenu(); setVlanColor(e.target.dataset.hexcolor, v.startsWith("#") ? v : "#" + v); }
});

// ---- appearance
function setTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("icxav.theme", t); } catch (e) {}
  if (S) renderPanel();
}
const curTheme = () => document.documentElement.dataset.theme || "system";
const themeChooser = () => `<div class="themes">${[["system", "Auto"], ["light", "Light"], ["grey", "Grey"], ["dark", "Dark"]].map(([k, l]) =>
  `<button data-theme-pick="${k}" class="${curTheme() === k ? "on" : ""}"><span class="thumb ${k}"><i></i><b></b></span>${l}</button>`).join("")}</div>`;

// ---- VLAN colour picker (colours are per VLAN id and shared by every switch)
document.addEventListener("click", e => {
  const t = e.target.closest("[data-colorpick]"); if (!t) return;
  e.preventDefault(); e.stopPropagation();
  const vid = t.dataset.colorpick, cur = vcolor(vid).toLowerCase();
  const v = W().vlans[vid] || {};
  openMenu(t, `<div class="cpick"><h6 style="margin:2px 0 0">VLAN ${esc(vid)}${v.name ? " · " + esc(v.name) : ""}</h6>
    <div class="grid">${APPLE_COLORS.map(c => `<button data-setcolor="${c}" data-vid="${esc(vid)}" class="${c === cur ? "on" : ""}" style="background:${c}" title="${c}"></button>`).join("")}</div>
    <div class="custom">Custom <input type="color" data-customcolor="${esc(vid)}" value="${cur}"><input type="text" data-hexcolor="${esc(vid)}" value="${cur}" spellcheck="false"></div>
    <p>Same colour on every switch.</p></div>`);
}, true);
async function setVlanColor(vid, color) {
  try { setState(await api("vlan-color", {vlan: vid, color})); toast(`VLAN ${vid} colour saved`); } catch (err) { toast(err.message, true); }
}
document.addEventListener("keydown", e => {
  if (e.target.matches("input,textarea,select")) return;
  if ((e.metaKey || e.ctrlKey) && e.key === "z") { e.preventDefault(); act({type: e.shiftKey ? "redo" : "undo"}); }
  if (e.key === "Escape" && menuAnchor) { closeMenu(); return; }
  if (e.key === "Escape") { sel.clear(); renderPanel(); renderInspector(); $("#modal").classList.add("hidden"); }
});

// ---- login / accounts
let ME = null;
function fillSwitchSel() {
  if (!ME || !ME.switches || !ME.switches.length) return;
  if (!sw) sw = ME.switches[0].id;
  const cur = ME.switches.find(x => x.id === sw) || ME.switches[0];
  $("#swName").textContent = cur ? cur.name : "";
}
function showLogin(setup) {
  $("#login").classList.remove("hidden");
  $("#loginIntro").textContent = setup ? "First start: create the admin account. You can add more accounts in Settings afterwards." : "Log in to manage your switches.";
  $("#lgGo").textContent = setup ? "Create admin account" : "Log in";
  $("#lgPass2Wrap").classList.toggle("hidden", !setup);
  $("#lgPass").autocomplete = setup ? "new-password" : "current-password";
  $("#loginForm").dataset.setup = setup ? "1" : "";
  $("#lgErr").textContent = "";
  setTimeout(() => $("#lgUser").focus(), 50);
}
$("#loginForm").addEventListener("submit", async e => {
  e.preventDefault();
  const setup = !!$("#loginForm").dataset.setup;
  if (setup && $("#lgPass").value !== $("#lgPass2").value) { $("#lgErr").textContent = "The passwords don't match"; return; }
  $("#lgGo").disabled = true;
  try {
    const r = await fetch(`/api/${setup ? "setup" : "login"}`, {method: "POST", headers: {"Content-Type": "application/json", "X-Requested-With": "icx-av"},
      body: JSON.stringify({username: $("#lgUser").value, password: $("#lgPass").value})});
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    $("#lgPass").value = $("#lgPass2").value = "";
    $("#login").classList.add("hidden");
    boot();
  } catch (err) { $("#lgErr").textContent = err.message; }
  finally { $("#lgGo").disabled = false; }
});
function renderUser() {
  const u = ME.user;
  document.body.classList.toggle("viewer", u.role !== "admin");
  const role = u.role === "admin" ? "Admin" : "View only";
  $("#userChip").innerHTML = `<button class="userbtn" id="btnUser" aria-haspopup="menu" aria-expanded="false" title="Account and appearance"><span class="avatar">${esc((u.username || "?").slice(0, 1))}</span><span class="who"><b>${esc(u.username)}</b><span class="role">${role}</span></span></button>`;
  $("#btnUser").onclick = e => {
    if (menuAnchor === e.currentTarget) return closeMenu();
    openMenu(e.currentTarget, `<div class="who"><span class="avatar">${esc((u.username || "?").slice(0, 1))}</span><div><b>${esc(u.username)}</b><div class="small muted">${role}</div></div></div>
      <div class="sep"></div><h6>Appearance</h6>${themeChooser()}
      <div class="sep"></div><button class="mi" data-logout><span class="chk"></span><span class="grow">Log out</span></button>`, "right");
  };
}
async function boot() {
  let me;
  try { me = await (await fetch("/api/me")).json(); } catch (e) { $("#banner").innerHTML = `<div class="b bad">Can't reach the app: ${esc(e.message)}</div>`; return; }
  $("#lgVer").textContent = `Version ${me.version}`;
  if (!me.user) { ME = null; return showLogin(me.setup_needed); }
  ME = me;
  if (sw && !me.switches.some(x => x.id === sw)) sw = "";
  renderUser(); fillSwitchSel();
  showTab(tab);
  load();
}
document.addEventListener("click", e => {
  if (e.target.closest("[data-dismiss-note]")) { e.preventDefault(); return act({type: "dismiss_note"}); }
  const g = e.target.closest("[data-goto]"); if (g) { e.preventDefault(); showTab(g.dataset.goto); }
});

// ---- settings tab
let SET = null;
const fmtT = t => t ? new Date(t * 1000).toLocaleString() : "never";
async function renderSettings() {
  const el = $("#settingsView");
  if (!el.dataset.themeBound) {
    el.dataset.themeBound = 1;
    el.addEventListener("click", e => { const th = e.target.closest("#themeCard [data-theme-pick]"); if (!th) return; setTheme(th.dataset.themePick); $$("#themeCard [data-theme-pick]").forEach(x => x.classList.toggle("on", x === th)); });
  }
  try { SET = await api("settings"); } catch (e) { el.innerHTML = `<div class="card"><p class="st-bad">${esc(e.message)}</p></div>`; return; }
  const admin = SET.me.role === "admin";
  let html = `<div class="card"><h2>Appearance</h2><p class="muted">Applies to this browser. Auto follows your computer's light or dark setting.</p><div id="themeCard" style="max-width:360px">${themeChooser()}</div></div>
    <div class="card"><h2>My account</h2>
    <div class="form2">
      <label>Username<input type="text" id="meUser" value="${esc(SET.me.username)}" autocomplete="username"></label>
      <label>Current password<input type="password" id="meOld" autocomplete="current-password"></label>
      <label>New password<input type="password" id="meNew" autocomplete="new-password" placeholder="at least 8 characters"></label>
      <label>Repeat new password<input type="password" id="meNew2" autocomplete="new-password"></label>
    </div>
    <div class="row-actions" style="margin-top:10px"><button class="btn primary" id="meSave">Save</button>
    <span class="muted small">Changing the password logs out your other sessions. Both changes need your current password.</span></div></div>`;
  if (admin) {
    html += `<div class="card"><h2>Switches</h2>
      ${SET.demo_active ? `<p class="muted small">The simulated demo switch is shown until you add a real switch here.</p>` : ""}
      <p class="muted small">New switches start <b>preview only</b>: the app logs in over SSH and runs only <code>show</code> commands from a fixed list. Turn on "Allow push" per switch once you trust what it reads. Passwords are stored on the Pi in <code>${esc(SET.settings_dir)}/secrets</code> (readable only by the app) and are never shown again.</p>
      <table class="vtable"><thead><tr><th>Switch</th><th>Address</th><th>SSH user</th><th>Status</th><th>Mode</th><th>Host key</th><th></th></tr></thead><tbody>
      ${SET.switch_settings.length ? SET.switch_settings.map(s => `<tr>
        <td><b>${esc(s.name)}</b><div class="muted small">${esc(s.id)}${s.model ? " · " + esc(s.model) : ""}</div></td>
        <td class="mono">${esc(s.host)}${s.port && s.port !== 22 ? ":" + s.port : ""}</td><td>${esc(s.username || "")}</td>
        <td>${s.origin === "config.toml" ? `<span class="muted small">from config.toml</span>` : s.enabled === false ? `<span class="muted">disabled</span>` : s.status === "ok" ? `<span class="st-ok">● connected</span><div class="muted small">${s.read_at ? "last read " + new Date(s.read_at * 1000).toLocaleTimeString() : ""}</div>` : s.status === "reading…" ? `<span class="muted">reading the config…</span>` : `<span class="st-bad small">${esc(s.status)}</span>`}</td>
        <td>${s.allow_push ? `<span class="st-bad">push allowed</span>` : "preview only"}</td>
        <td class="fp">${s.host_key ? esc(s.host_key.type) + "<br>" + esc(s.host_key.sha256) : `<span class="muted">not pinned yet</span>`}</td>
        <td>${s.origin === "config.toml" ? "" : `<div class="row-actions"><button class="btn sm" data-swedit="${esc(s.id)}">Edit</button><button class="btn sm" data-swtest="${esc(s.id)}">Test</button>${s.host_key ? `<button class="btn sm ghost" data-swforget="${esc(s.id)}" title="Use after replacing or resetting the switch">Forget key</button>` : ""}<button class="btn sm ghost" data-swdel="${esc(s.id)}">🗑</button></div>`}</td></tr>`).join("") : `<tr><td colspan="7" class="muted">No switches yet.</td></tr>`}
      </tbody></table>
      <div class="row-actions" style="margin-top:10px"><button class="btn primary" id="swAdd">Add switch</button></div></div>`;
    html += `<div class="card"><h2>Accounts</h2>
      <p class="muted small"><b>Admin</b>: everything, including pushing to switches and Settings. <b>View only</b>: sees every tab, can't change anything.</p>
      <table class="vtable"><thead><tr><th>Username</th><th>Access</th><th>Last login</th><th></th></tr></thead><tbody>
      ${SET.users.map(u => `<tr><td><b>${esc(u.username)}</b>${u.username.toLowerCase() === SET.me.username.toLowerCase() ? ` <span class="muted small">(you)</span>` : ""}</td>
        <td><select data-urole="${esc(u.username)}"><option value="admin" ${u.role === "admin" ? "selected" : ""}>Admin</option><option value="viewer" ${u.role === "viewer" ? "selected" : ""}>View only</option></select></td>
        <td class="small">${fmtT(u.last_login)}</td>
        <td><div class="row-actions"><button class="btn sm" data-upw="${esc(u.username)}">Set password</button>${u.username.toLowerCase() === SET.me.username.toLowerCase() ? "" : `<button class="btn sm ghost" data-udel="${esc(u.username)}">🗑</button>`}</div></td></tr>`).join("")}
      </tbody></table>
      <h3>Add account</h3><div class="row-actions" style="align-items:center">
        <input type="text" id="nuUser" placeholder="Username" autocomplete="off">
        <select id="nuRole"><option value="viewer">View only</option><option value="admin">Admin</option></select>
        <input type="password" id="nuPass" placeholder="Password (8+)" autocomplete="new-password">
        <button class="btn primary" id="nuAdd">Add</button></div></div>`;
  }
  html += `<div class="card"><h2>About</h2><p class="small muted">ICX AV Manager ${esc(SET.version)}. The page is served over plain HTTP on your LAN, so the login cookie isn't marked Secure; don't expose port 8088 to the internet.</p></div>`;
  el.innerHTML = html;
}
function switchForm(s) {
  const n = !s; s = s || {port: 22, allow_push: false, enabled: true, confirm_seconds: 120, poll_seconds: 60, backup_hours: 6};
  const v = k => esc(Array.isArray(s[k]) ? s[k].join(", ") : (s[k] ?? ""));
  modal(`<h2>${n ? "Add switch" : "Edit " + esc(s.name)}</h2>
  <div class="form2" id="swForm" data-new="${n ? 1 : ""}">
    <label>Name<input type="text" name="name" value="${v("name")}" placeholder="ICX7450 core"></label>
    <label>ID${n ? `<input type="text" name="id" placeholder="core" pattern="[a-z0-9_-]+">` : `<input type="text" value="${v("id")}" disabled>`}<span class="hint">Short, lowercase. Used for the backup folder.</span></label>
    <label>Model (optional)<input type="text" name="model" value="${v("model")}" placeholder="ICX7450-48P"></label>
    ${(SET && SET.drivers && SET.drivers.length > 1) ? `<label>Switch type<select name="driver">${SET.drivers.map(d => `<option value="${esc(d.id)}" ${(s.driver || "icx") === d.id ? "selected" : ""}>${esc(d.label)}</option>`).join("")}</select></label>
    <label>Connection<select name="transport" onchange="const f=this.form.port; if(f&&(f.value==='22'||f.value==='23'||!f.value)) f.value=this.value==='telnet'?'23':'22'; const l=f&&f.closest('label'); if(l) l.firstChild.textContent=this.value==='telnet'?'Telnet port':'SSH port';"><option value="ssh" ${(s.transport || "ssh") === "ssh" ? "selected" : ""}>SSH</option><option value="telnet" ${s.transport === "telnet" ? "selected" : ""}>Telnet (unencrypted)</option></select><span class="hint">Telnet only for a switch whose SSH nothing modern accepts, on a trusted management VLAN.</span></label>` : ""}
    <label>IP address / host<input type="text" name="host" value="${v("host")}" placeholder="192.0.2.4"></label>
    <label>${s.transport === "telnet" ? "Telnet port" : "SSH port"}<input type="number" name="port" value="${v("port")}"></label>
    <label>SSH username<input type="text" name="username" value="${v("username")}" autocomplete="off"></label>
    <label>SSH password<input type="password" name="password" autocomplete="new-password" placeholder="${n ? "" : s.has_password ? "unchanged" : "not set"}"></label>
    <label>Enable password (optional)<input type="password" name="enable_password" autocomplete="new-password" placeholder="${s.has_enable ? "unchanged" : "same as SSH / none"}">${s.has_enable ? `<span class="hint"><label class="chk" style="font-size:11px"><input type="checkbox" name="clear_enable"> clear it</label></span>` : ""}</label>
    <label>Protected ports<input type="text" name="protected_ports" value="${v("protected_ports")}" placeholder="1/1/47, 1/1/48"><span class="hint">The management path to the switch (router uplink, the port this server is on). Never edited from here. The app's own port is also found and protected automatically.</span></label>
    <label>Router ports<input type="text" name="router_ports" value="${v("router_ports")}" placeholder="1/1/47, 1/1/48"><span class="hint">Health warns if an AV VLAN reaches them.</span></label>
    <label>Wi-Fi AP ports<input type="text" name="wifi_ports" value="${v("wifi_ports")}" placeholder="1/1/9, 1/1/10"></label>
    <label>Uplink ports (to the other switch)<input type="text" name="uplink_ports" value="${v("uplink_ports")}" placeholder="1/3/1"></label>
    <label>Management VLAN<input type="number" name="mgmt_vlan" value="${v("mgmt_vlan")}" placeholder="10"></label>
    <label>External querier VLANs<input type="text" name="external_querier_vlans" value="${v("external_querier_vlans")}" placeholder="169, 172"><span class="hint">Usually leave empty: with both switches active they elect one querier per VLAN themselves (lowest IP wins) and each takes over alone if the link drops. Only list VLANs that must never have a querier on this switch.</span></label>
    <label>Live status every (s)<input type="number" name="poll_seconds" value="${v("poll_seconds")}"></label>
    <label>Backup every (hours)<input type="number" step="0.5" name="backup_hours" value="${v("backup_hours")}"></label>
    <label>Confirm window after push (s)<input type="number" name="confirm_seconds" value="${v("confirm_seconds")}"></label>
    <label class="chk"><input type="checkbox" name="enabled" ${s.enabled !== false ? "checked" : ""}> Enabled</label>
    <label class="chk"><input type="checkbox" name="allow_push" ${s.allow_push ? "checked" : ""}> Allow push (otherwise preview only)</label>
  </div>
  <div class="warnbox hidden" id="swPushWarn" style="margin-top:10px">With push allowed, an admin can arm and push config changes to this switch. Every push is previewed, backed up, verified and rolled back if not confirmed, and nothing is saved to startup-config until you press Save. Leave it off until you've checked a few reads against the real config.</div>
  <div class="row-actions" style="margin-top:12px"><button class="btn primary" id="swSave">${n ? "Add and test" : "Save and test"}</button><span class="muted small" id="swMsg"></span></div>`);
  const f = $("#swForm");
  f.dataset.id = s.id || "";
  const upd = () => $("#swPushWarn").classList.toggle("hidden", !f.querySelector("[name=allow_push]").checked);
  f.querySelector("[name=allow_push]").onchange = upd; upd();
}
async function saveSwitchForm() {
  const f = $("#swForm"), d = {};
  f.querySelectorAll("[name]").forEach(i => { d[i.name] = i.type === "checkbox" ? i.checked : i.value; });
  if (f.dataset.new) d.new = true; else d.id = f.dataset.id;
  if (!d.password) delete d.password;
  if (!d.enable_password) delete d.enable_password;
  $("#swMsg").textContent = "Saving…";
  try {
    const r = await api("settings/switch-save", d);
    $("#swMsg").textContent = "Saved. Testing the SSH login…";
    const t = await api("settings/switch-test", {id: r.switch.id});
    if (t.ok) {
      $("#modal").classList.add("hidden");
      toast(`Logged in to ${r.switch.name}: ${t.hw || "switch"} ${t.version || ""}`);
      await refreshMe(r.switch.id);
    } else { $("#swMsg").innerHTML = `<span class="st-bad">Saved, but the test failed: ${esc(t.error)}</span>`; await refreshMe(); }
    renderSettings();
  } catch (e) { $("#swMsg").innerHTML = `<span class="st-bad">${esc(e.message)}</span>`; }
}
async function refreshMe(pick) {
  try { const me = await (await fetch("/api/me")).json(); if (me.user) { ME = me; if (pick) sw = pick; if (!me.switches.some(x => x.id === sw)) sw = me.switches[0].id; history.replaceState(null, "", `?switch=${sw}#${tab}`); fillSwitchSel(); $("#statusView").dataset.ready = ""; load(); } } catch (e) { /* ignore */ }
}
function bindSettings() {
  const el = $("#settingsView");
  el.addEventListener("click", async e => {
    const t = e.target;
    try {
      if (t.id === "meSave") {
        const nu = $("#meUser").value.trim(), old = $("#meOld").value, n1 = $("#meNew").value, n2 = $("#meNew2").value;
        if (!old) return toast("Enter your current password", true);
        if (n1 || n2) {
          if (n1 !== n2) return toast("The new passwords don't match", true);
          await api("me/password", {old, new: n1});
        }
        if (nu && nu !== SET.me.username) await api("me/username", {username: nu, password: n1 || old});
        toast("Saved"); const me = await (await fetch("/api/me")).json(); ME = me; renderUser(); return renderSettings();
      }
      if (t.id === "nuAdd") { await api("settings/user-save", {username: $("#nuUser").value, role: $("#nuRole").value, password: $("#nuPass").value}); toast("Account added"); return renderSettings(); }
      if (t.dataset.udel) { if (!confirm(`Delete the account ${t.dataset.udel}?`)) return; await api("settings/user-delete", {username: t.dataset.udel}); return renderSettings(); }
      if (t.dataset.upw) {
        return modal(`<h2>New password for ${esc(t.dataset.upw)}</h2><div class="row-actions"><input type="password" id="upwVal" placeholder="8+ characters" autocomplete="new-password"><button class="btn primary" id="upwGo" data-user="${esc(t.dataset.upw)}">Set</button></div><p class="muted small">Their other sessions are logged out.</p>`);
      }
      if (t.id === "swAdd") return switchForm(null);
      if (t.dataset.swedit) return switchForm(SET.switch_settings.find(s => s.id === t.dataset.swedit));
      if (t.dataset.swtest) {
        t.disabled = true; t.textContent = "Testing…";
        const r = await api("settings/switch-test", {id: t.dataset.swtest});
        r.ok ? toast(`OK: ${r.hw || "ICX"} ${r.version || ""}`) : toast(r.error, true);
        await refreshMe(); return renderSettings();
      }
      if (t.dataset.swforget) { if (!confirm("Forget the pinned SSH host key? The next login trusts whatever key the switch presents. Only do this after replacing or resetting the switch.")) return; await api("settings/switch-forget-key", {id: t.dataset.swforget}); return renderSettings(); }
      if (t.dataset.swdel) { if (!confirm("Remove this switch from the app? Its backups stay on disk.")) return; await api("settings/switch-delete", {id: t.dataset.swdel}); await refreshMe(); return renderSettings(); }
    } catch (err) { toast(err.message, true); }
  });
  el.addEventListener("change", async e => {
    if (!e.target.dataset.urole) return;
    try { await api("settings/user-save", {username: e.target.dataset.urole, role: e.target.value}); toast("Saved"); }
    catch (err) { toast(err.message, true); }
    renderSettings();
  });
  $("#modal").addEventListener("click", async e => {
    if (e.target.id === "swSave") return saveSwitchForm();
    if (e.target.id === "upwGo") {
      try { await api("settings/user-save", {username: e.target.dataset.user, role: SET.users.find(u => u.username === e.target.dataset.user).role, password: $("#upwVal").value}); $("#modal").classList.add("hidden"); toast("Password set"); }
      catch (err) { toast(err.message, true); }
    }
  });
}

bindPanel(); bindInspector(); bindVlans(); bindProfiles(); bindPoe(); bindHealth(); bindBackups(); bindStatus(); bindTopActions(); bindSettings();
boot();


// keep sticky things below the sticky header, whatever its height
(() => { const set = () => document.documentElement.style.setProperty("--chrome-h", ($(".chrome").offsetHeight + 12) + "px");
  addEventListener("resize", set); new ResizeObserver(set).observe($(".chrome")); set(); })();
