"""Per-switch state: current config, working copy, snapshots, push and rollback."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import threading
import time
import traceback

from . import icx, plan, sim, status, transport
from . import drivers
from .transport import make_source, PushDisabled, friendly_error

ACTOR = threading.local()   # who is making this request (set by the HTTP layer)


def _spawn(fn, *args):
    """Thread that keeps the requesting user for the audit log."""
    who = getattr(ACTOR, "user", None)

    def run():
        ACTOR.user = who
        fn(*args)
    t = threading.Thread(target=run, daemon=True)
    return t


INTENT_KEYS = ("profile", "enforce", "querier", "static_auto", "dante_net")


def _now():
    return time.time()


def _ts(t=None):
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(t or _now()))


def _atomic_write(path, data, mode="w"):
    tmp = path + ".tmp"
    with open(tmp, mode) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


SETTLE_SECONDS = 4


class SwitchService:
    def __init__(self, cfg, global_cfg, data_root):
        self.cfg = cfg
        self.gcfg = global_cfg
        self.id = cfg["id"]
        self.dir = os.path.join(data_root, self.id)
        os.makedirs(os.path.join(self.dir, "snapshots"), exist_ok=True)
        self.drv = drivers.get(cfg.get("driver"))
        self.source = make_source(cfg, self.dir, self.drv)
        self.lock = threading.RLock()
        self.current = None
        self.current_text = ""
        self.read_at = None
        self.read_error = None
        self.working = None
        self.undo, self.redo = [], []
        self.live = {"ports": {}, "poe": {}, "poe_total": {}, "lldp": {}, "at": None, "error": None}
        self.armed_until = 0
        self.pending = self._load_json("pending.json", None)
        self.job = None
        self.self_port = cfg.get("sim_self_port")
        self.self_ip = None
        self.intent = self._load_json("intent.json", {"vlans": {}, "globals": {}})
        self.settings = {
            "query_interval": cfg.get("igmp_query_interval", 30),
            "igmp_version": cfg.get("igmp_version", 2),
            "external_querier_vlans": cfg.get("external_querier_vlans", []),
        }
        w = self._load_json("working.json", None)
        if w:
            self.working = w.get("model")
            self.working_base = w.get("base")
            for mdl in (self.working,):     # 0.3.2 and older kept FastIron's quotes in names
                for v in ((mdl or {}).get("vlans") or {}).values():
                    v["name"] = icx.unquote_name(v.get("name") or "")
        else:
            self.working_base = None

    def conform_settings(self):
        return {**self.settings, "uplink_ports": list(self.cfg.get("uplink_ports", []))}

    # ------------------------------------------------------------ storage --
    def _p(self, name):
        return os.path.join(self.dir, name)

    def _load_json(self, name, default):
        try:
            with open(self._p(name)) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def _save_json(self, name, obj):
        _atomic_write(self._p(name), json.dumps(obj, indent=1))

    def audit(self, kind, **kw):
        rec = {"at": _now(), "kind": kind, **kw}
        if getattr(ACTOR, "user", None) and "by" not in rec:
            rec["by"] = ACTOR.user
        with open(self._p("audit.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")

    def audit_log(self, limit=200):
        try:
            with open(self._p("audit.jsonl")) as f:
                lines = f.readlines()[-limit:]
        except FileNotFoundError:
            return []
        out = []
        for ln in reversed(lines):
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
        return out

    # ------------------------------------------------------------- intent --
    def merge_intent(self, m):
        for vid, v in m["vlans"].items():
            it = self.intent["vlans"].get(vid)
            if it:
                for k in INTENT_KEYS:
                    if k in it:
                        v[k] = it[k]
            else:
                nm = (v["name"] or "").lower()
                if "dante" in nm:
                    v["dante_net"] = "secondary" if ("sec" in nm or vid == str(
                        self.gcfg.get("vlans", {}).get("dante_secondary", -1))) else "primary"
        if "qos_auto" in self.intent.get("globals", {}):
            m["globals"]["qos_auto"] = self.intent["globals"]["qos_auto"]
        return m

    def save_intent_from(self, m):
        self.intent = {"vlans": {vid: {k: v.get(k) for k in INTENT_KEYS}
                                 for vid, v in m["vlans"].items()},
                       "globals": {"qos_auto": m["globals"].get("qos_auto", True)}}
        self._save_json("intent.json", self.intent)

    # ---------------------------------------------------------- snapshots --
    def _index(self):
        return self._load_json("snapshots/index.json", [])

    def _save_index(self, idx):
        self._save_json("snapshots/index.json", idx)

    def snapshot(self, text, source, label="", intent=None):
        h = hashlib.sha256(_strip_volatile(text).encode()).hexdigest()[:16]
        idx = self._index()
        if source == "auto" and idx:
            last = next((s for s in reversed(idx) if s["source"] != "scene"), None)
            if last and last["hash"] == h:
                return last
        sid = f"{_ts()}-{source}"
        n = 1
        while any(s["id"] == sid for s in idx):
            n += 1
            sid = f"{_ts()}-{source}-{n}"
        _atomic_write(self._p(f"snapshots/{sid}.cfg"), text)
        meta = {"id": sid, "at": _now(), "source": source, "label": label[:80], "hash": h,
                "size": len(text), "version": (re.search(r"^ver (\S+)", text, re.M) or [None, ""])[1],
                "intent": intent if intent is not None else self.intent, "pinned": source in ("manual", "scene")}
        idx.append(meta)
        # retention: drop the oldest unpinned automatic snapshots
        keep = int(self.cfg.get("keep_snapshots", 300))
        auto = [s for s in idx if not s.get("pinned")]
        while len(auto) > keep:
            old = auto.pop(0)
            idx.remove(old)
            try:
                os.remove(self._p(f"snapshots/{old['id']}.cfg"))
            except FileNotFoundError:
                pass
        self._save_index(idx)
        return meta

    def snapshot_text(self, sid):
        if not re.match(r"^[\w\-]+$", sid):
            raise ValueError("bad id")
        with open(self._p(f"snapshots/{sid}.cfg")) as f:
            return f.read()

    def snapshot_meta(self, sid):
        return next((s for s in self._index() if s["id"] == sid), None)

    def snapshots(self):
        return list(reversed(self._index()))

    def snapshot_update(self, sid, label=None, pinned=None):
        idx = self._index()
        for s in idx:
            if s["id"] == sid:
                if label is not None:
                    s["label"] = label[:80]
                if pinned is not None:
                    s["pinned"] = bool(pinned)
        self._save_index(idx)

    def snapshot_delete(self, sid):
        idx = [s for s in self._index() if s["id"] != sid]
        self._save_index(idx)
        try:
            os.remove(self._p(f"snapshots/{sid}.cfg"))
        except FileNotFoundError:
            pass

    def snapshot_diff(self, a, b):
        ta = self.current_text if a == "current" else self.snapshot_text(a)
        tb = self.current_text if b == "current" else self.snapshot_text(b)
        return "".join(difflib.unified_diff(
            _strip_volatile(ta).splitlines(True), _strip_volatile(tb).splitlines(True),
            fromfile=a, tofile=b, n=2))

    def recall(self, sid):
        """Load a snapshot or scene into the working copy (preview only)."""
        with self.lock:
            text = self.snapshot_text(sid)
            meta = self.snapshot_meta(sid) or {}
            m = self.drv.parse(text, self.current.get("model", ""))
            # ports/modules must match the live switch
            m["modules"] = self.current["modules"]
            for p in self.current["ports"]:
                m["ports"].setdefault(p, icx.new_port())
            for p in list(m["ports"]):
                if p not in self.current["ports"]:
                    del m["ports"][p]
            for v in m["vlans"].values():
                v["untagged"] = [p for p in v["untagged"] if p in m["ports"] or p.startswith("lag")]
                v["tagged"] = [p for p in v["tagged"] if p in m["ports"] or p.startswith("lag")]
            saved_intent = self.intent
            if meta.get("intent"):
                self.intent = meta["intent"]
            self.merge_intent(m)
            self.intent = saved_intent
            # keep things the snapshot can't know (hostname, VE, extras)
            m["hostname"] = self.current["hostname"]
            m["version"] = self.current["version"]
            self._push_undo()
            self.working = m
            self._save_working()
            self.audit("recall", snapshot=sid)

    def save_scene(self, name):
        text = self.drv.render(self.working)
        meta = self.snapshot(text, "scene", label=name, intent={
            "vlans": {vid: {k: v.get(k) for k in INTENT_KEYS} for vid, v in self.working["vlans"].items()},
            "globals": {"qos_auto": self.working["globals"].get("qos_auto", True)}})
        self.audit("scene", label=name, snapshot=meta["id"])
        return meta

    # -------------------------------------------------------------- reads --
    def refresh(self, reason="refresh"):
        with self.lock:
            try:
                text = self.drv.read_config(self.source)
                m = self.drv.parse(text, self.cfg.get("model", ""))
                self.merge_intent(m)
                old = self.current
                self.current, self.current_text = m, text
                self.read_at, self.read_error = _now(), None
                self.snapshot(text, "auto")
                self._rebase(old)
                self.detect_self_port()
                if self.startup is None:
                    self.startup = {}
                self.check_startup()
            except Exception as e:  # keep serving the last good read
                self.read_error = friendly_error(e, self.cfg.get("host"))
                if self.current is None:
                    raise
            return self.current

    def _rebase(self, old_current):
        """If the switch changed underneath an edited working copy, replay the
        user's pending edits on top of the new config instead of silently
        reverting someone else's change."""
        if self.working is None:
            self.working = icx.clone(self.current)
            self.working_base = plan.plan_hash(self.current, self.current)
            self._save_working()
            return
        base = self.working_base
        now_base = plan.plan_hash(self.current, self.current)
        if base == now_base:
            return
        ref = old_current or self.current
        edits = plan.flatten(self.drv.generate(ref, self.working))
        new_w, errs = self.drv.apply_lines(self.current, edits)
        for vid, v in new_w["vlans"].items():
            src = self.working["vlans"].get(vid)
            if src:
                for k in INTENT_KEYS:
                    v[k] = src.get(k, v.get(k))
        new_w["globals"]["qos_auto"] = self.working["globals"].get("qos_auto", True)
        if errs:
            self.audit("rebase-failed", errors=[e[0] for e in errs])
            self.working = icx.clone(self.current)
            self.rebase_note = ("The switch config changed outside this tool and your pending "
                                "edits no longer applied cleanly, so the working copy was reset.")
        else:
            self.working = new_w
            self.rebase_note = ("The switch config changed outside this tool. Your pending "
                                "edits were replayed on top of it.") if edits else None
        self.working_base = now_base
        self._save_working()

    rebase_note = None
    startup = None

    def poll_live(self):
        if self.source.kind not in ("ssh", "sim"):
            return
        live = {"ports": {}, "poe": {}, "poe_total": {}, "lldp": {}, "mcast": [], "at": _now(), "error": None}
        try:
            live.update(self.drv.poll_live(self.source))
        except Exception as e:
            live["error"] = f"{type(e).__name__}: {e}"
        self.live = live

    def raw(self, cmd):
        return self.source.show(cmd)

    def detect_self_port(self):
        """Find the switch port this app's own traffic arrives on and protect
        it automatically. If we come in through the router (another subnet),
        the router uplink is the path and it is protected in config."""
        if self.source.kind != "ssh" or not self.drv.finds_self_port:
            return
        ip = self.source.local_ip
        try:
            arp = self.source.show("show arp")
            port, mac = status.find_self_port(arp, "", ip)
            if not port and mac:
                port, _ = status.find_self_port(arp, self.source.show(f"show mac-address {mac}"), ip)
            if port and port != self.self_port:
                self.audit("self-port", port=port, ip=ip)
            self.self_port, self.self_ip = port or self.self_port, ip
        except Exception as e:
            self.self_ip = ip
            self.read_error = self.read_error or f"Couldn't find this app's own port: {e}"

    def sw_cfg(self):
        c = dict(self.cfg)
        c["auto_protected"] = [self.self_port] if self.self_port else []
        return c

    # -------------------------------------------------------------- edits --
    def _ctx(self):
        prot = list(self.cfg.get("protected_ports", [])) + ([self.self_port] if self.self_port else [])
        return {"settings": self.conform_settings(), "protected": prot}

    def _push_undo(self):
        self.undo.append(icx.clone(self.working))
        self.undo = self.undo[-60:]
        self.redo.clear()

    def _save_working(self):
        self._save_json("working.json", {"model": self.working, "base": self.working_base})

    def action(self, act):
        with self.lock:
            if self.job and self.job.get("state") == "running":
                raise plan.EditError("A push is running")
            t = act.get("type")
            if t == "dismiss_note":
                self.rebase_note = None
                return
            if t == "undo":
                if self.undo:
                    self.redo.append(self.working)
                    self.working = self.undo.pop()
            elif t == "redo":
                if self.redo:
                    self.undo.append(self.working)
                    self.working = self.redo.pop()
            elif t == "reconform":  # a profile changed: re-apply it to the working copy
                trial = icx.clone(self.working)
                plan.conform(trial, self.conform_settings())
                if self.drv.view(trial) != self.drv.view(self.working):
                    self._push_undo()
                    self.working = trial
            elif t == "reset":
                self.rebase_note = None
                self._push_undo()
                self.working = icx.clone(self.current)
            else:
                if t == "vlan_upsert" and act.get("profile") and hasattr(self.drv, "profile_ok"):
                    from . import catalog
                    if not self.drv.profile_ok(catalog.get(act["profile"])):
                        raise plan.EditError(f"{self.drv.label} can't do that profile (it has no AV QoS, "
                                             "querier or EEE control). Use Data or Not managed.")
                trial = icx.clone(self.working)
                plan.apply_action(trial, act, self._ctx())
                self._push_undo()
                self.working = trial
            self.save_intent_from(self.working)
            self.merge_intent(self.current)
            self._save_working()

    # -------------------------------------------------------------- state --
    def build_plan(self):
        return plan.build(self.current, self.working, self.sw_cfg(), self.drv)

    def mode(self):
        if not self.source.can_push or not self.cfg.get("allow_push"):
            return "preview"
        return "armed" if self.armed_until > _now() else "push-enabled"

    def arm(self, minutes=10):
        if self.mode() == "preview":
            raise PushDisabled("Push is disabled in config.toml (allow_push = false)")
        self.armed_until = _now() + 60 * max(1, min(60, int(minutes)))
        self.audit("arm", minutes=minutes)

    def disarm(self):
        self.armed_until = 0

    # --------------------------------------------------------------- push --
    def start_apply(self, plan_hash):
        with self.lock:
            if self.mode() != "armed":
                raise PushDisabled("Arm push first (it disarms itself after 10 minutes)")
            if self.pending:
                raise PushDisabled("Confirm or roll back the previous push first")
            if self.job and self.job.get("state") == "running":
                raise PushDisabled("A push is already running")
            b = self.build_plan()
            if b["hash"] != plan_hash:
                raise PushDisabled("The plan changed since you previewed it. Review it again.")
            if b["blocked"]:
                raise PushDisabled("The plan has blocking findings")
            if not b["count"]:
                raise PushDisabled("Nothing to push")
            self.job = {"state": "running", "log": [], "started": _now(), "kind": "apply"}
            th = _spawn(self._apply_job, icx.clone(self.working))
            th.start()

    def _log(self, msg, **kw):
        self.job["log"].append({"t": _now(), "msg": msg, **kw})

    def _apply_job(self, desired):
        try:
            self._log("Reading the running config to check nothing changed since the preview")
            prev = icx.clone(self.current)
            fresh_text = self.drv.read_config(self.source)
            fresh = self.drv.parse(fresh_text, self.cfg.get("model", ""))
            if self.drv.view(fresh) != self.drv.view(prev):
                self.refresh("drift")
                raise RuntimeError("The switch config changed since the preview. Nothing was pushed; review the new plan.")
            pre = self.snapshot(fresh_text, "pre-push")
            self._log(f"Backup taken: {pre['id']}")
            lines = plan.flatten(self.drv.generate(fresh, desired))
            self._log(f"Pushing {len(lines)} lines")
            res = self.source.configure(lines, on_line=lambda r: self._log(
                r["line"], ok=r["ok"], out=r["output"][:300]))
            failed = next((r for r in res if not r["ok"]), None)
            after_text = self.drv.read_config(self.source)
            after = self.drv.parse(after_text, self.cfg.get("model", ""))
            if not failed and self.drv.view(after) != self.drv.view(desired):
                # some settings (PoE) settle a moment after the CLI returns: read once more
                time.sleep(SETTLE_SECONDS)
                after_text = self.drv.read_config(self.source)
                after = self.drv.parse(after_text, self.cfg.get("model", ""))
            if failed:
                self._log(f"The switch rejected a line: {failed['line']}", ok=False)
                self._rollback_to(after, fresh, "line rejected")
                raise RuntimeError(f"Rejected: '{failed['line']}': {failed['output'][:200]}. Rolled back.")
            if self.drv.view(after) != self.drv.view(desired):
                diff = _view_diff(self.drv.view(after), self.drv.view(desired))
                self._log("Verify failed: " + "; ".join(diff[:8]), ok=False)
                self._rollback_to(after, fresh, "verify failed")
                raise RuntimeError("The switch accepted the lines but the result didn't match the plan. Rolled back.")
            post = self.snapshot(after_text, "post-push")
            secs = int(self.cfg.get("confirm_seconds", 120))
            with self.lock:
                self.current, self.current_text = self.merge_intent(after), after_text
                self.read_at = _now()
                self.working = icx.clone(desired)
                self.working_base = plan.plan_hash(self.current, self.current)
                self._save_working()
                self.pending = {"pre": pre["id"], "post": post["id"], "deadline": _now() + secs,
                                "lines": len(lines)}
                self._save_json("pending.json", self.pending)
            self.audit("push", lines=lines, pre=pre["id"], post=post["id"])
            self._log(f"Verified. Confirm within {secs} s or it rolls back automatically.")
            self.job["state"] = "done"
        except Exception as e:
            self._log(str(e), ok=False)
            self.audit("push-failed", error=str(e), trace=traceback.format_exc()[-1500:])
            self.job["state"] = "failed"
            self.job["error"] = str(e)
        finally:
            self.armed_until = 0

    def _rollback_to(self, actual, target, why):
        lines = plan.flatten(self.drv.generate(actual, target))
        self._log(f"Rolling back ({why}): {len(lines)} lines")
        if lines:
            self.source.configure(lines, stop_on_error=False, on_line=lambda r: self._log(
                "↩ " + r["line"], ok=r["ok"], out=r["output"][:300]))
        want = self.drv.view(target)
        for attempt in range(2):
            if attempt:
                time.sleep(SETTLE_SECONDS)   # PoE and similar settle a moment later
            text = self.drv.read_config(self.source)
            back = self.drv.parse(text, self.cfg.get("model", ""))
            back_view = self.drv.view(back)
            for vid, v in want["vlans"].items():      # an unnamed VLAN can't be un-named again
                if not v["name"] and vid in back_view["vlans"]:
                    v["name"] = back_view["vlans"][vid]["name"]
            ok = back_view == want
            if ok:
                break
        if ok:
            self._log("Rollback verified", ok=True)
        else:
            diff = _view_diff(self.drv.view(back), want)
            self._log("Rollback did NOT fully verify: " + "; ".join(diff[:8]) + ". Check the switch; "
                      "nothing was saved, so a reload restores the startup config.", ok=False)
        self.audit("rollback", why=why, verified=ok, lines=lines)
        with self.lock:
            self.current, self.current_text = self.merge_intent(back), text
            self.read_at = _now()
        return ok

    def confirm(self):
        with self.lock:
            if not self.pending:
                return
            self.audit("confirm", pre=self.pending["pre"])
            self.pending = None
            self.rebase_note = None
            try:
                os.remove(self._p("pending.json"))
            except FileNotFoundError:
                pass

    def rollback_pending(self, why="manual rollback"):
        with self.lock:
            if not self.pending:
                return False
            pre_text = self.snapshot_text(self.pending["pre"])
            target = self.drv.parse(pre_text, self.cfg.get("model", ""))
            self.job = {"state": "running", "log": [], "started": _now(), "kind": "rollback"}
            try:
                text = self.drv.read_config(self.source)
                actual = self.drv.parse(text, self.cfg.get("model", ""))
                ok = self._rollback_to(actual, target, why)
                self.job["state"] = "done" if ok else "failed"
            except Exception as e:
                self._log(str(e), ok=False)
                self.job["state"] = "failed"
                self.job["error"] = str(e)
                return False
            self.pending = None
            try:
                os.remove(self._p("pending.json"))
            except FileNotFoundError:
                pass
            self.working = icx.clone(self.current)
            self.working_base = plan.plan_hash(self.current, self.current)
            self._save_working()
            return True

    def tick(self):
        """Called every few seconds by the server's background thread."""
        if self.pending and _now() > self.pending["deadline"]:
            self.rollback_pending("not confirmed in time")

    def power_cycle(self, port, seconds=5):
        """Operational PoE bounce: no inline power, wait, inline power. Leaves the
        config as it was. Needs allow_push; refused on protected ports."""
        if self.mode() == "preview":
            raise PushDisabled("Power-cycling sends config commands, so it needs allow_push = true")
        if port in self._ctx()["protected"]:
            raise PushDisabled(f"{port} is protected")
        if port not in (self.current or {}).get("ports", {}):
            raise ValueError("Unknown port")
        if self.current["ports"][port]["poe"] is False:
            raise ValueError(f"PoE is off on {port} in the config; turn it on instead")
        if self.pending or (self.job and self.job.get("state") == "running"):
            raise PushDisabled("Wait for the current push to finish")
        self.job = {"state": "running", "log": [], "started": _now(), "kind": "power-cycle"}

        def run():
            try:
                self._log(f"PoE off on {port}")
                r = self.source.configure(self.drv.poe_lines(port, False))
                if not all(x["ok"] for x in r):
                    raise RuntimeError(r[-1]["output"])
                time.sleep(max(2, min(30, int(seconds))))
                self._log(f"PoE on on {port}")
                r = self.source.configure(self.drv.poe_lines(port, True),
                                          stop_on_error=False)
                if not all(x["ok"] for x in r):
                    raise RuntimeError("Couldn't turn PoE back on: " + r[-1]["output"])
                self.refresh("power-cycle")
                ok = self.current["ports"][port]["poe"] is not False
                self._log("Done" if ok else "PoE is still off in the config!", ok=ok)
                self.audit("power-cycle", port=port, verified=ok)
                self.job["state"] = "done" if ok else "failed"
            except Exception as e:
                self._log(str(e), ok=False)
                self.audit("power-cycle-failed", port=port, error=str(e))
                self.job["state"] = "failed"
                self.job["error"] = str(e)
        _spawn(run).start()

    def write_memory(self):
        if self.pending:
            raise PushDisabled("Confirm the last push before saving it to startup-config")
        out = self.source.write_memory()
        ok_text = bool(re.search(self.drv.write_ok, out or "", re.I)) and not transport.is_error(out)
        self.refresh("after write memory")
        st = self.check_startup()
        self.startup["last_saved"] = {"at": _now(), "by": getattr(ACTOR, "user", None), "switch_said_ok": ok_text,
                                      "verified": st.get("in_sync") is True}
        self.audit("write-memory", output=(out or "")[:300], verified=st.get("in_sync") is True)
        return {"output": out, "startup": self.startup}

    def check_startup(self):
        """Compare startup-config (`show configuration`) with the running
        config, on the fields this tool manages. Never raises."""
        if self.source.kind not in ("ssh", "sim") or self.current is None:
            return self.startup
        try:
            text = self.drv.read_startup(self.source)
            if transport.is_error(text) or "vlan" not in text:
                raise RuntimeError("unexpected output from show configuration")
            sm = self.drv.parse(text, self.cfg.get("model", ""))
            # 'odd' notes come from extra show output the startup file doesn't have
            diff = [d for d in _view_diff(self.drv.view(self.current), self.drv.view(sm))
                    if "/odd" not in str(d)]
            nice = []
            for d in diff:
                path, _, rest = d.partition(": ")
                a, _, b = rest.partition(" != ")
                nice.append(f"{path.strip('/')}: running {a}, startup {b}")
            self.startup.update({"in_sync": not diff, "diff": nice[:12], "checked_at": _now(), "error": None})
        except Exception as e:
            self.startup.update({"in_sync": None, "diff": [], "checked_at": _now(), "error": str(e)[:200]})
        return self.startup


def _strip_volatile(text):
    lines = [l for l in text.replace("\r", "").split("\n")
             if not l.startswith("Current configuration") and not l.startswith("!Running configuration")]
    return "\n".join(lines)


def _view_diff(a, b, path=""):
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if a.get(k) != b.get(k):
                out.extend(_view_diff(a.get(k), b.get(k), f"{path}/{k}"))
    elif a != b:
        out.append(f"{path}: {a!r} != {b!r}")
    return out
