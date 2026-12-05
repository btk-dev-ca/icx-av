"""HTTP API + static GUI. Standard library only (paramiko only for SSH)."""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
import threading
import time
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

from . import icx, plan, __version__
from . import catalog, drivers
from .catalog import VLAN_PALETTE
from .service import SwitchService
from . import service as service_mod
from . import settings as settings_mod
from .settings import AuthError
from .transport import PushDisabled, test_connection, pinned_host_key, forget_host_key

STATIC = os.path.join(os.path.dirname(__file__), "static")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


class App:
    def __init__(self, cfg_path, settings_dir=None, demo=False):
        with open(cfg_path, "rb") as f:
            self.cfg = tomllib.load(f)
        base = os.path.dirname(os.path.abspath(cfg_path))
        srv = self.cfg.setdefault("server", {})
        self.data = os.environ.get("ICXAV_DATA") or os.path.abspath(
            os.path.join(base, srv.get("data_dir", "data")))
        os.makedirs(self.data, exist_ok=True)
        # accounts + switches added in Settings live here (the Docker volume)
        self.home = settings_dir or self.data
        os.makedirs(self.home, exist_ok=True)
        self.store = settings_mod.Store(self.home)
        catalog.load_custom(self.home)
        self.demo = demo
        self.file_switches = []
        for sw in self.cfg.get("switch", []):
            if sw.get("file") and not os.path.isabs(sw["file"]):
                sw["file"] = os.path.join(base, sw["file"])
            self.file_switches.append(sw)
        self.switches = {}
        self.lock = threading.RLock()
        self.started = False
        self.reload_switches()

    def reload_switches(self):
        """(Re)build the switch services from config.toml + Settings. Switches
        whose settings didn't change keep their state; the demo switch only
        appears while no real switch is configured."""
        with self.lock:
            real = ([] if self.demo else list(self.file_switches)) + self.store.switch_cfgs()
            if real:
                wanted, root, demo = real, (self.home if self.demo else self.data), False
            else:
                wanted, root, demo = self.file_switches, self.data, True
            new = {}
            for c in wanted:
                old = self.switches.get(c["id"])
                if old and old._cfg_orig == c and old._root == root:
                    new[c["id"]] = old
                    continue
                svc = SwitchService(dict(c), self.cfg, root)
                svc._cfg_orig, svc._root, svc.is_demo = c, root, demo
                new[c["id"]] = svc
                if self.started:
                    threading.Thread(target=self._first_read, args=(svc,), daemon=True).start()
            for k, old in self.switches.items():
                if new.get(k) is not old:
                    try:
                        old.source.close()
                    except Exception:
                        pass
            self.switches = new

    # VLAN colours are shared by all switches and kept across restarts, so a VLAN
    # id has one colour everywhere. New ids take the least-used palette colour.
    def vlan_colors(self, vids):
        with self.lock:
            if not hasattr(self, "_colors"):
                try:
                    with open(os.path.join(self.home, "vlan_colors.json")) as f:
                        self._colors = json.load(f)
                except (FileNotFoundError, json.JSONDecodeError):
                    self._colors = {}
            changed = False
            for vid in sorted((str(v) for v in vids), key=int):
                if vid == "1" or vid in self._colors:
                    continue
                used = list(self._colors.values())
                self._colors[vid] = min(VLAN_PALETTE, key=lambda c: (used.count(c), VLAN_PALETTE.index(c)))
                changed = True
            if changed:
                settings_mod._atomic_json(os.path.join(self.home, "vlan_colors.json"), self._colors, 0o644)
            out = {v: self._colors[v] for v in (str(x) for x in vids) if v in self._colors}
            out["1"] = "#9aa3ad"
            return out

    def set_vlan_color(self, vid, color):
        import re as _re
        if not _re.match(r"^#[0-9a-fA-F]{6}$", str(color or "")):
            raise ValueError("Colour must look like #2f7de1")
        vid = str(int(vid))
        if vid == "1":
            raise ValueError("VLAN 1 stays grey")
        with self.lock:
            self.vlan_colors([vid])
            self._colors[vid] = color.lower()
            settings_mod._atomic_json(os.path.join(self.home, "vlan_colors.json"), self._colors, 0o644)

    def _first_read(self, s):
        try:
            s.refresh("startup")
            s.poll_live()
        except Exception as e:
            print(f"[{s.id}] first read failed: {e}", file=sys.stderr)

    def start_background(self):
        self.started = True
        for s in list(self.switches.values()):
            threading.Thread(target=self._first_read, args=(s,), daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        last_live, last_backup = {}, {}
        while True:
            now = time.time()
            for s in list(self.switches.values()):
                try:
                    s.tick()
                    if s.current is None:
                        if now - last_backup.get(s.id, 0) > 60:
                            last_backup[s.id] = now
                            s.refresh("retry")
                        continue
                    if now - last_live.get(s.id, 0) > int(s.cfg.get("poll_seconds", 60)):
                        last_live[s.id] = now
                        s.poll_live()
                    hrs = float(s.cfg.get("backup_hours", 6))
                    if hrs and now - last_backup.get(s.id, now) > hrs * 3600:
                        last_backup[s.id] = now
                        s.refresh("scheduled")
                    last_backup.setdefault(s.id, now)
                except Exception:
                    traceback.print_exc()
            time.sleep(3)

    # ------------------------------------------------- querier election --
    @staticmethod
    def _querier_addr(m, vid):
        """Source address this switch would query from on `vid`: an explicit
        'multicast querier-address', else the VLAN's VE address, else None."""
        v = m["vlans"].get(vid) or {}
        for ln in v.get("extra") or []:
            mm = re.match(r"\s*multicast querier-address\s+(\d+\.\d+\.\d+\.\d+)", ln)
            if mm:
                return mm.group(1)
        want = str(v.get("ve") or vid)
        cur = None
        for ln in m.get("extra") or []:
            if not ln.startswith(" "):
                mm = re.match(r"interface ve (\d+)\s*$", ln.strip())
                cur = mm.group(1) if mm else None
                continue
            mm = re.match(r"\s*ip address (\d+\.\d+\.\d+\.\d+)", ln)
            if mm and cur == want:
                return mm.group(1)
        return None

    def querier_report(self):
        """Cross-switch IGMP querier check for VLANs with snooping set per VLAN:
        config (who are the candidates, who should win: lowest address) against
        what each switch reports live in 'show ip multicast vlan'."""
        sws = [s for s in self.switches.values() if s.current]
        vids = set()
        for s in sws:
            for vid, v in s.current["vlans"].items():
                if vid != "1" and (v.get("mcast") or (v.get("enforce") and v.get("profile") not in (None, "none"))):
                    vids.add(vid)
        rows, finds = [], []

        def ipkey(a):
            return tuple(int(x) for x in a.split("."))
        for vid in sorted(vids, key=int):
            ent = []
            for s in sws:
                v = s.current["vlans"].get(vid)
                if not v:
                    continue
                g = s.current["globals"].get("mcast")
                cand = v.get("mcast") == "active" or (v.get("mcast") is None and g == "active")
                lv = ((s.live or {}).get("mcast_vlans") or {}).get(vid)
                if lv is None:
                    role = "unknown"
                elif lv.get("mode") == "active":
                    role = "standby" if lv.get("rtr_dynamic") else "querier"
                elif lv.get("mode") == "passive":
                    role = "passive"
                else:
                    role = "unknown"
                ent.append({"switch": s.id, "name": s.cfg.get("name", s.id), "candidate": cand,
                            "addr": self._querier_addr(s.current, vid), "role": role,
                            "version": (lv or {}).get("version") or v.get("mcast_version")})
            if not ent:
                continue
            name = next((s.current["vlans"][vid]["name"] for s in sws if vid in s.current["vlans"]
                         and s.current["vlans"][vid]["name"]), "")
            label = f"VLAN {vid}" + (f" ({name})" if name else "")
            cands = [e for e in ent if e["candidate"]]
            known = [e for e in cands if e["addr"]]
            expect = min(known, key=lambda e: ipkey(e["addr"]))["switch"] if known else None
            for e in ent:
                e["expected"] = e["switch"] == expect
            rows.append({"vlan": vid, "label": label, "switches": ent, "expected": expect})
            live_q = [e for e in ent if e["role"] == "querier"]
            seen = all(e["role"] != "unknown" for e in ent)
            if not cands:
                finds.append(("warn", f"No querier candidate on {label}",
                              "No switch is set to query on this VLAN. Unless a router queries it, "
                              "group memberships age out and multicast stops or floods."))
            if len({e["addr"] for e in known}) < len(known):
                finds.append(("warn", f"Two switches use the same querier address on {label}",
                              "The election can't pick a clear winner. Give each switch its own address."))
            if len(live_q) > 1:
                finds.append(("warn", f"{label}: {' and '.join(e['name'] for e in live_q)} are both acting as querier",
                              "They can't hear each other's queries on this VLAN: the link between them is "
                              "down, or the VLAN isn't carried on it. Each side still works on its own."))
            elif len(live_q) == 1 and expect and live_q[0]["switch"] != expect and seen:
                exp = next(e for e in ent if e["switch"] == expect)
                finds.append(("warn", f"{label}: {live_q[0]['name']} is querier, expected {exp['name']}",
                              f"{exp['name']} has the lowest querier address ({exp['addr']}) but is "
                              f"{'standing by' if exp['role'] == 'standby' else exp['role']}."))
            elif not live_q and seen and cands and all(e["role"] in ("standby", "passive") for e in ent):
                finds.append(("info", f"{label}: none of these switches is querier",
                              "They all hear a querier elsewhere (for example a router). Fine if that's intended."))
            vers = {e["version"] for e in ent if e["version"]}
            if len(vers) > 1:
                finds.append(("info", f"{label}: IGMP versions differ between switches ({', '.join('v' + str(x) for x in sorted(vers))})",
                              "A v2 querier makes v3 hosts fall back, which works, but keep them the same."))
        return {"rows": rows, "findings": [{"level": a, "title": b, "detail": c} for a, b, c in finds]}

    # ------------------------------------------------------------------ API --
    def state(self, s, full=True):
        b = s.build_plan() if s.current else None
        vl = sorted((s.working or s.current or {"vlans": {}})["vlans"], key=int)
        colors = self.vlan_colors(vl)
        out = {
            "version": __version__,
            "switch": {"id": s.id, "name": s.cfg.get("name", s.id), "source": s.source.kind,
                       "host": s.cfg.get("host", ""), "mode": s.mode(),
                       "armed_until": s.armed_until, "protected_ports": list(s.cfg.get("protected_ports", [])) + ([s.self_port] if s.self_port else []),
                       "self_port": s.self_port, "self_ip": s.self_ip,
                       "router_ports": s.cfg.get("router_ports", []),
                       "uplink_ports": s.cfg.get("uplink_ports", []),
                       "mgmt_vlan": s.cfg.get("mgmt_vlan"), "confirm_seconds": s.cfg.get("confirm_seconds", 120),
                       **{k: v for k, v in next((x for x in self.switch_list() if x["id"] == s.id), {}).items()
                          if k in ("driver", "driver_label", "wire", "layout", "raw_cmds", "profiles_ok")}},
            "switches": self.switch_list(),
            "read_at": s.read_at, "read_error": s.read_error, "rebase_note": s.rebase_note, "startup": s.startup,
            "current": s.current, "working": s.working, "colors": colors,
            "plan": b, "health": plan.lint(s.current, s.cfg) if s.current else [],
            "live": s.live, "pending": s.pending, "job": s.job,
            "undo": len(s.undo), "redo": len(s.redo), "now": time.time(),
        }
        out["settings"] = {"query_interval": s.settings.get("query_interval")}
        out["profiles"] = catalog.all_profiles()
        try:
            out["querier"] = self.querier_report()
        except Exception:
            traceback.print_exc()
            out["querier"] = {"rows": [], "findings": []}
        return out

    # ------------------------------------------------------- settings API --
    def switch_list(self):
        return [{"id": k, "name": v.cfg.get("name", k), "demo": getattr(v, "is_demo", False),
                 "ok": v.current is not None and not (v.live or {}).get("error"),
                 "error": v.read_error or (v.live or {}).get("error"),
                 "host": v.cfg.get("host", ""), "source": v.source.kind,
                 "model": (v.current or {}).get("model", "") or v.cfg.get("model", ""),
                 "unsaved": bool(v.startup and v.startup.get("in_sync") is False),
                 "driver": v.drv.id, "driver_label": v.drv.label,
                 "wire": getattr(v.source, "wire", v.source.kind),
                 "layout": v.drv.layout(v.current) if v.current else None,
                 "raw_cmds": getattr(v.drv, "raw_cmds", None),
                 "profiles_ok": ([p for p in catalog.all_profiles() if v.drv.profile_ok(catalog.get(p))]
                                 if hasattr(v.drv, "profile_ok") else None)}
                for k, v in self.switches.items()]

    def settings_view(self, user):
        out = {"version": __version__, "me": user, "switches": self.switch_list(),
               "drivers": drivers.available()}
        if user["role"] != "admin":
            return out
        sws = []
        for rec in self.store.public_switches():
            svc = self.switches.get(rec["id"])
            d = os.path.join(svc._root if svc else self.data, rec["id"])
            sws.append(dict(rec, origin="settings", host_key=pinned_host_key(d, rec["host"], rec.get("port", 22)),
                            status=("ok" if svc and svc.current else (svc.read_error if svc else "disabled")) or "reading…",
                            read_at=svc.read_at if svc else None))
        if not self.demo:
            for c in self.file_switches:
                sws.append({"id": c["id"], "name": c.get("name", c["id"]), "host": c.get("host", ""),
                            "username": c.get("username", ""), "origin": "config.toml",
                            "allow_push": bool(c.get("allow_push")), "source": c.get("source", "ssh")})
        out.update(users=self.store.list_users(), switch_settings=sws, demo_active=any(
            getattr(v, "is_demo", False) for v in self.switches.values()), settings_dir=self.home)
        return out

    def handle_settings(self, method, r, body, user, token):
        """/api/me/... and /api/settings/...; returns None if not a settings route."""
        admin = user["role"] == "admin"
        if r == "me/password" and method == "POST":
            self.store.change_own_password(user["username"], body.get("old"), body.get("new"), token)
            return 200, {"ok": True}
        if r == "me/username" and method == "POST":
            if not self.store.find_check(user["username"], body.get("password")):
                raise AuthError("Password is wrong")
            self.store.rename_self(user["username"], str(body.get("username", "")).strip())
            return 200, {"ok": True}
        if r == "settings" and method == "GET":
            return 200, self.settings_view(user)
        if not r.startswith("settings/"):
            return None
        if not admin:
            return 403, {"error": "View-only accounts can't change settings"}
        a = r.split("/", 1)[1]
        if a == "user-save":
            u = self.store.save_user(str(body.get("username", "")).strip(), body.get("role"),
                                     body.get("password") or None, actor=user["username"])
            return 200, {"user": u, **self.settings_view(user)}
        if a == "user-delete":
            self.store.delete_user(body.get("username"), user["username"])
            return 200, self.settings_view(user)
        if a == "switch-save":
            reserved = [] if self.demo else [c["id"] for c in self.file_switches]
            rec = self.store.save_switch(body, reserved_ids=reserved)
            self.reload_switches()
            self._audit_all("switch-saved", switch=rec["id"], host=rec["host"], by=user["username"])
            return 200, {"switch": rec, **self.settings_view(user)}
        if a == "switch-delete":
            self.store.delete_switch(body.get("id"))
            self.reload_switches()
            return 200, self.settings_view(user)
        if a == "switch-test":
            sid = body.get("id")
            rec = next((c for c in self.store.switch_cfgs() if c["id"] == sid), None)
            if not rec:
                rec = next((dict(c, source="ssh", password_file=self.store.secret_path(sid))
                            for c in self.store.switches if c["id"] == sid), None)
            if not rec:
                raise ValueError("Save the switch first")
            d = os.path.join(self.home if self.demo else self.data, sid)
            os.makedirs(d, exist_ok=True)
            res = test_connection(rec, d)
            if res.get("ok"):
                svc = self.switches.get(sid)
                if svc and svc.current is None:
                    threading.Thread(target=self._first_read, args=(svc,), daemon=True).start()
            return 200, res
        if a == "switch-forget-key":
            sid = body.get("id")
            svc = self.switches.get(sid)
            if svc:
                svc.source.close()
            forget_host_key(os.path.join(self.home if self.demo else self.data, sid))
            return 200, self.settings_view(user)
        return 404, {"error": "not found"}

    def _audit_all(self, kind, **kw):
        sid = kw.get("switch")
        svc = self.switches.get(sid)
        if svc:
            svc.audit(kind, **kw)

    def handle(self, method, path, q, body, user=None, token=None):
        parts = [p for p in path.split("/") if p][1:]  # drop 'api'
        r = "/".join(parts)
        if user is not None:
            res = self.handle_settings(method, r, body, user, token)
            if res is not None:
                return res
        sid = q.get("switch", [None])[0] or next(iter(self.switches))
        s = self.switches.get(sid)
        if not s:
            return 404, {"error": "That switch isn't configured (any more)"}
        service_mod.ACTOR.user = user["username"] if user else None
        if s.current is None and parts[:1] not in (["refresh"],):
            if time.time() - getattr(s, "_last_try", 0) > 20:
                s._last_try = time.time()
                try:
                    s.refresh("on-demand")
                except Exception as e:
                    s.read_error = s.read_error or str(e)
            if s.current is None:
                return 503, {"error": f"Can't read {s.cfg.get('name', s.id)}: {s.read_error or 'no answer yet'}",
                             "switch_down": True}
        r = parts[0] if parts else ""
        if method == "GET":
            if r == "state":
                return 200, self.state(s)
            if r == "snapshots" and len(parts) == 1:
                return 200, {"snapshots": s.snapshots()}
            if r == "snapshots" and len(parts) == 2:
                return 200, {"text": s.snapshot_text(parts[1]), "meta": s.snapshot_meta(parts[1])}
            if r == "diff":
                return 200, {"diff": s.snapshot_diff(q["a"][0], q.get("b", ["current"])[0])}
            if r == "audit":
                return 200, {"audit": s.audit_log()}
            if r == "running":
                return 200, {"text": s.current_text}
            if r == "raw":
                return 200, {"text": s.raw(q["cmd"][0])}
            return 404, {"error": "not found"}
        # POST
        if r == "action":
            s.action(body)
            return 200, self.state(s, full=False)
        if r == "refresh":
            s.refresh("manual")
            s.poll_live()
            return 200, self.state(s, full=False)
        if r == "snapshot":
            meta = s.snapshot(s.current_text, "manual", body.get("label", ""))
            return 200, {"snapshot": meta}
        if r == "scene":
            return 200, {"snapshot": s.save_scene(body.get("label") or "Scene")}
        if r == "recall":
            s.recall(body["id"])
            return 200, self.state(s, full=False)
        if r == "snapshot-update":
            s.snapshot_update(body["id"], body.get("label"), body.get("pinned"))
            return 200, {"ok": True}
        if r == "snapshot-delete":
            s.snapshot_delete(body["id"])
            return 200, {"ok": True}
        if r == "import":
            text = body.get("text", "")
            if "vlan" not in text:
                return 400, {"error": "That doesn't look like an ICX running-config"}
            meta = s.snapshot(text, "import", body.get("label", "Imported"))
            return 200, {"snapshot": meta}
        if r == "arm":
            s.arm(body.get("minutes", 10))
            return 200, self.state(s, full=False)
        if r == "disarm":
            s.disarm()
            return 200, self.state(s, full=False)
        if r == "apply":
            s.start_apply(body.get("hash", ""))
            return 200, self.state(s, full=False)
        if r == "confirm":
            s.confirm()
            return 200, self.state(s, full=False)
        if r == "rollback":
            s.rollback_pending("manual rollback")
            return 200, self.state(s, full=False)
        if r == "profile-save":
            p = catalog.save_custom(body)
            for sw_ in self.switches.values():
                if sw_.working:
                    sw_.action({"type": "reconform"})
            return 200, {"profile": p, **self.state(s, full=False)}
        if r == "profile-delete":
            pid = body.get("id")
            for sw_ in self.switches.values():
                for vid, v in ((sw_.working or {}).get("vlans") or {}).items():
                    if v.get("profile") == pid:
                        raise ValueError(f"VLAN {vid} on {sw_.id} uses this profile")
            catalog.delete_custom(pid)
            return 200, self.state(s, full=False)
        if r == "profile-clone":
            return 200, {"profile": catalog.clone(body.get("id"))}
        if r == "vlan-color":
            self.set_vlan_color(body.get("vlan"), body.get("color"))
            return 200, self.state(s, full=False)
        if r == "power-cycle":
            s.power_cycle(body["port"], body.get("seconds", 5))
            return 200, self.state(s, full=False)
        if r == "write-memory":
            r = s.write_memory()
            return 200, {**r, "state": self.state(s, full=False)}
        return 404, {"error": "not found"}


COOKIE = "icxav_session"
PUBLIC_POST = ("login", "setup", "logout")
VIEWER_POST = ("logout", "me/password", "me/username")


def make_handler(app):
    store = app.store

    class H(BaseHTTPRequestHandler):
        server_version = "icx-av"

        def log_message(self, fmt, *a):
            if os.environ.get("ICXAV_ACCESS_LOG"):
                super().log_message(fmt, *a)

        def _token(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return None

        def _ip(self):
            return self.client_address[0]

        def _cookie(self, token, max_age):
            return (f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}")

        def _send(self, code, obj=None, raw=None, ctype="application/json", headers=()):
            data = raw if raw is not None else json.dumps(obj).encode()
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _api(self, method):
            u = urlparse(self.path)
            body = {}
            if method == "POST":
                if self.headers.get("X-Requested-With") != "icx-av":
                    return self._send(403, {"error": "missing X-Requested-With"})
                n = int(self.headers.get("Content-Length") or 0)
                if n > 5_000_000:
                    return self._send(413, {"error": "too large"})
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "bad json"})
            r = u.path[len("/api/"):].strip("/")
            token = self._token()
            try:
                if r == "me" and method == "GET":
                    user = store.session_user(token)
                    return self._send(200, {"user": user, "setup_needed": store.setup_needed(),
                                            "version": __version__,
                                            "switches": app.switch_list() if user else []})
                if method == "POST" and r in PUBLIC_POST:
                    if r == "logout":
                        store.logout(token)
                        return self._send(200, {"ok": True}, headers=[("Set-Cookie", self._cookie("", 0))])
                    if r == "setup":
                        store.setup(str(body.get("username", "")).strip(), body.get("password"))
                    tok, user = store.login(str(body.get("username", "")).strip(), body.get("password"), self._ip())
                    return self._send(200, {"user": user}, headers=[
                        ("Set-Cookie", self._cookie(tok, settings_mod.SESSION_MAX))])
                user = store.session_user(token)
                if not user:
                    return self._send(401, {"error": "Please log in", "login": True})
                if method == "POST" and user["role"] != "admin" and r not in VIEWER_POST:
                    return self._send(403, {"error": "This account is view-only"})
                code, obj = app.handle(method, u.path, parse_qs(u.query), body, user=user, token=token)
            except AuthError as e:
                code, obj = 401 if r in ("login", "setup") else 400, {"error": str(e)}
            except (plan.EditError, PushDisabled, PermissionError, ValueError, KeyError) as e:
                code, obj = 400, {"error": str(e)}
            except Exception as e:
                traceback.print_exc()
                code, obj = 500, {"error": f"{type(e).__name__}: {e}"}
            finally:
                service_mod.ACTOR.user = None
            self._send(code, obj)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path.startswith("/api/"):
                return self._api("GET")
            name = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
            full = os.path.realpath(os.path.join(STATIC, name))
            if not full.startswith(os.path.realpath(STATIC)) or not os.path.isfile(full):
                return self._send(404, {"error": "not found"})
            with open(full, "rb") as f:
                self._send(200, raw=f.read(), ctype=TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))

        def do_POST(self):
            if self.path.startswith("/api/"):
                return self._api("POST")
            self._send(404, {"error": "not found"})

    return H


def main():
    ap = argparse.ArgumentParser(description="ICX AV Manager")
    ap.add_argument("-c", "--config", default=os.environ.get("ICXAV_CONFIG", "config.toml"))
    a = ap.parse_args()
    settings_dir, demo = None, False
    if not os.path.exists(a.config):
        # No config file: accounts and switches come from the Settings tab and are
        # kept next to where config.toml would be (the /data volume). Until a real
        # switch is added, a simulated demo switch is shown.
        settings_dir = os.environ.get("ICXAV_SETTINGS") or os.path.dirname(os.path.abspath(a.config))
        demo = True
        cfgp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.demo.toml")
        print(f"{a.config} not found: switches and accounts are managed in Settings "
              f"(stored in {settings_dir}).", flush=True)
        if os.environ.get("ICXAV_DEMO_DATA"):
            os.environ["ICXAV_DATA"] = os.environ["ICXAV_DEMO_DATA"]
        a.config = cfgp
    app = App(a.config, settings_dir=settings_dir, demo=demo)
    app.start_background()
    srv = app.cfg.get("server", {})
    host = os.environ.get("ICXAV_LISTEN") or srv.get("listen", "0.0.0.0")
    port = int(os.environ.get("ICXAV_PORT") or srv.get("port", 8088))
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    print(f"ICX AV Manager {__version__} on http://{host}:{port}", flush=True)
    if app.store.setup_needed():
        print("No accounts yet: open the page to create the first admin.", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
