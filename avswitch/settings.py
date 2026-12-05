"""Accounts, login sessions and switches managed from the Settings tab.

Everything lives in the settings directory (the Docker volume, /data):
  users.json      accounts: username, role (admin | viewer), PBKDF2 password hash
  sessions.json   login sessions, stored as SHA-256 of the cookie token
  switches.json   switches added in Settings (no secrets)
  secrets/<id>-password, secrets/<id>-enable   SSH / enable passwords, mode 600
Passwords are never returned by the API.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

ROLES = ("admin", "viewer")
PBKDF2_ITER = 240_000
SESSION_IDLE = 7 * 24 * 3600     # sliding: a week without use logs you out
SESSION_MAX = 30 * 24 * 3600     # hard cap
USER_RE = re.compile(r"^[a-zA-Z0-9._-]{1,32}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
PORT_RE = re.compile(r"^\d+/\d+/\d+$")

SWITCH_FIELDS = {
    # name: (type, default)
    "id": (str, ""), "name": (str, ""), "model": (str, ""), "host": (str, ""), "port": (int, 22),
    "username": (str, ""), "enabled": (bool, True), "allow_push": (bool, False),
    "confirm_seconds": (int, 120), "protected_ports": (list, []), "router_ports": (list, []),
    "wifi_ports": (list, []), "uplink_ports": (list, []), "mgmt_vlan": (int, None),
    "external_querier_vlans": (list, []), "poll_seconds": (int, 60), "backup_hours": (float, 6),
    "driver": (str, "icx"), "transport": (str, "ssh"),
}


class AuthError(Exception):
    pass


def hash_pw(pw, salt=None, it=PBKDF2_ITER):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2_sha256${it}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_pw(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        assert algo == "pbkdf2_sha256"
        cand = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(cand, base64.b64decode(dk))
    except Exception:
        return False


_DUMMY = hash_pw("not-a-password")


def _atomic_json(path, obj, mode=0o600):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _ports(v):
    if isinstance(v, str):
        v = re.split(r"[\s,]+", v.strip())
    out = []
    for p in v or []:
        p = str(p).strip()
        if not p:
            continue
        if not PORT_RE.match(p):
            raise ValueError(f"'{p}' isn't a port like 1/1/47")
        out.append(p)
    return out


def _ints(v):
    if isinstance(v, str):
        v = re.split(r"[\s,]+", v.strip())
    out = []
    for x in v or []:
        if str(x).strip():
            n = int(x)
            if not 1 <= n <= 4094:
                raise ValueError("VLAN ids are 1-4094")
            out.append(n)
    return out


class Store:
    def __init__(self, root):
        self.root = root
        self.secrets = os.path.join(root, "secrets")
        os.makedirs(self.secrets, exist_ok=True)
        try:
            os.chmod(self.secrets, 0o700)
        except OSError:
            pass
        self.lock = threading.RLock()
        self.users = _load(self._p("users.json"), [])
        self.sessions = _load(self._p("sessions.json"), {})
        self.switches = _load(self._p("switches.json"), [])
        self.fails = {}    # ip -> [count, last_fail, locked_until]
        self._last_session_save = 0

    def _p(self, n):
        return os.path.join(self.root, n)

    # ------------------------------------------------------------- users --
    def setup_needed(self):
        return not self.users

    def _find(self, username):
        for u in self.users:
            if u["username"].lower() == str(username).lower():
                return u
        return None

    def find_check(self, username, pw):
        u = self._find(username)
        return bool(u and check_pw(pw or "", u["hash"]))

    def list_users(self):
        return [{"username": u["username"], "role": u["role"], "created": u.get("created"),
                 "last_login": u.get("last_login")} for u in self.users]

    def _check_new_pw(self, pw):
        if not isinstance(pw, str) or len(pw) < 8:
            raise ValueError("Passwords need at least 8 characters")
        if len(pw) > 256:
            raise ValueError("Password too long")

    def setup(self, username, pw):
        with self.lock:
            if self.users:
                raise AuthError("Setup is already done")
            return self.save_user(username, "admin", pw, actor=None)

    def save_user(self, username, role, pw=None, actor=None):
        with self.lock:
            if not USER_RE.match(str(username or "")):
                raise ValueError("Usernames are 1-32 letters, digits, dot, dash or underscore")
            if role not in ROLES:
                raise ValueError("Role must be admin or viewer")
            u = self._find(username)
            if u is None:
                self._check_new_pw(pw)
                u = {"username": username, "role": role, "hash": hash_pw(pw), "created": time.time()}
                self.users.append(u)
            else:
                if u["role"] == "admin" and role != "admin" and self._admins() == 1:
                    raise ValueError("Keep at least one admin")
                u["role"] = role
                if pw:
                    self._check_new_pw(pw)
                    u["hash"] = hash_pw(pw)
                    self._drop_sessions(u["username"], keep=None)
                # role change applies to the user's open sessions immediately (looked up per request)
            _atomic_json(self._p("users.json"), self.users)
            return {"username": u["username"], "role": u["role"]}

    def _admins(self):
        return sum(1 for u in self.users if u["role"] == "admin")

    def delete_user(self, username, actor):
        with self.lock:
            u = self._find(username)
            if not u:
                raise ValueError("No such account")
            if actor and u["username"].lower() == actor.lower():
                raise ValueError("You can't delete the account you're logged in with")
            if u["role"] == "admin" and self._admins() == 1:
                raise ValueError("Keep at least one admin")
            self.users.remove(u)
            self._drop_sessions(u["username"], keep=None)
            _atomic_json(self._p("users.json"), self.users)

    def change_own_password(self, username, old, new, keep_token):
        with self.lock:
            u = self._find(username)
            if not u or not check_pw(old or "", u["hash"]):
                raise AuthError("Current password is wrong")
            self._check_new_pw(new)
            u["hash"] = hash_pw(new)
            _atomic_json(self._p("users.json"), self.users)
            self._drop_sessions(u["username"], keep=keep_token)

    def rename_self(self, old_name, new_name):
        with self.lock:
            if not USER_RE.match(str(new_name or "")):
                raise ValueError("Usernames are 1-32 letters, digits, dot, dash or underscore")
            other = self._find(new_name)
            u = self._find(old_name)
            if other and other is not u:
                raise ValueError("That username is taken")
            u["username"] = new_name
            for s in self.sessions.values():
                if s["user"].lower() == old_name.lower():
                    s["user"] = new_name
            _atomic_json(self._p("users.json"), self.users)
            self._save_sessions(force=True)

    # ---------------------------------------------------------- sessions --
    def login(self, username, pw, ip):
        with self.lock:
            now = time.time()
            f = self.fails.get(ip)
            if f and f[2] > now:
                raise AuthError(f"Too many attempts. Try again in {int(f[2] - now) + 1} s")
            u = self._find(username)
            ok = check_pw(pw or "", u["hash"] if u else _DUMMY) and u is not None
            if not ok:
                f = self.fails.setdefault(ip, [0, 0, 0])
                if now - f[1] > 900:
                    f[0] = 0
                f[0] += 1
                f[1] = now
                if f[0] >= 5:
                    f[2] = now + min(300, 15 * 2 ** (f[0] - 5))
                raise AuthError("Wrong username or password")
            self.fails.pop(ip, None)
            token = secrets.token_urlsafe(32)
            self.sessions[self._th(token)] = {"user": u["username"], "created": now, "seen": now, "ip": ip}
            u["last_login"] = now
            _atomic_json(self._p("users.json"), self.users)
            self._save_sessions(force=True)
            return token, {"username": u["username"], "role": u["role"]}

    @staticmethod
    def _th(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def session_user(self, token):
        if not token:
            return None
        with self.lock:
            k = self._th(token)
            s = self.sessions.get(k)
            now = time.time()
            if not s:
                return None
            if now - s["seen"] > SESSION_IDLE or now - s["created"] > SESSION_MAX:
                del self.sessions[k]
                self._save_sessions(force=True)
                return None
            u = self._find(s["user"])
            if not u:
                del self.sessions[k]
                return None
            s["seen"] = now
            self._save_sessions()
            return {"username": u["username"], "role": u["role"]}

    def logout(self, token):
        with self.lock:
            self.sessions.pop(self._th(token or ""), None)
            self._save_sessions(force=True)

    def _drop_sessions(self, username, keep):
        keep_h = self._th(keep) if keep else None
        for k in [k for k, s in self.sessions.items()
                  if s["user"].lower() == username.lower() and k != keep_h]:
            del self.sessions[k]
        self._save_sessions(force=True)

    def _save_sessions(self, force=False):
        now = time.time()
        if force or now - self._last_session_save > 60:
            self._last_session_save = now
            _atomic_json(self._p("sessions.json"), self.sessions)

    # ---------------------------------------------------------- switches --
    def secret_path(self, sid, kind="password"):
        return os.path.join(self.secrets, f"{sid}-{kind}")

    def has_secret(self, sid, kind="password"):
        return os.path.isfile(self.secret_path(sid, kind))

    def _write_secret(self, sid, kind, value):
        p = self.secret_path(sid, kind)
        if value is None:
            return
        if value == "":
            if os.path.exists(p):
                os.remove(p)
            return
        fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
        os.replace(p + ".tmp", p)

    def switch_cfgs(self):
        """Switches as SwitchService configs (ssh source, password files)."""
        out = []
        for s in self.switches:
            if not s.get("enabled", True):
                continue
            c = {k: v for k, v in s.items() if v is not None}
            c["source"] = "telnet" if s.get("transport") == "telnet" else "ssh"
            if self.has_secret(s["id"]):
                c["password_file"] = self.secret_path(s["id"])
            if self.has_secret(s["id"], "enable"):
                c["enable_password_file"] = self.secret_path(s["id"], "enable")
            out.append(c)
        return out

    def public_switches(self):
        return [dict(s, has_password=self.has_secret(s["id"]),
                     has_enable=self.has_secret(s["id"], "enable")) for s in self.switches]

    def save_switch(self, d, reserved_ids=()):
        with self.lock:
            sid = str(d.get("id") or "").strip().lower()
            if not sid:
                sid = re.sub(r"[^a-z0-9]+", "-", str(d.get("name") or "").lower()).strip("-")[:24] or "switch"
            if not ID_RE.match(sid):
                raise ValueError("Switch id: lowercase letters, digits, - or _, up to 24")
            existing = next((s for s in self.switches if s["id"] == sid), None)
            if d.get("new") and existing:
                raise ValueError(f"There is already a switch with id '{sid}'")
            if sid in reserved_ids:
                raise ValueError(f"'{sid}' is defined in config.toml; edit it there")
            rec = dict(existing or {})
            for k, (typ, default) in SWITCH_FIELDS.items():
                if k == "id":
                    continue
                if k in d:
                    v = d[k]
                    if k in ("protected_ports", "router_ports", "wifi_ports", "uplink_ports"):
                        v = _ports(v)
                    elif k == "external_querier_vlans":
                        v = _ints(v)
                    elif typ is bool:
                        v = bool(v)
                    elif typ is int:
                        v = int(v) if str(v).strip() not in ("", "None") else default
                    elif typ is float:
                        v = float(v) if str(v).strip() not in ("", "None") else default
                    else:
                        v = re.sub(r"[\x00-\x1f]", "", str(v)).strip()[:80]
                    rec[k] = v
                elif k not in rec:
                    rec[k] = default
            rec["id"] = sid
            from . import drivers
            if rec.get("driver") not in {x["id"] for x in drivers.available()}:
                raise ValueError("Unknown switch type")
            if rec.get("transport") not in ("ssh", "telnet"):
                raise ValueError("Connection must be ssh or telnet")
            if rec["transport"] == "telnet" and "port" not in d and not existing:
                rec["port"] = 23
            if not rec["host"] or not re.match(r"^[A-Za-z0-9.\-:]+$", rec["host"]):
                raise ValueError("Host must be an IP address or host name")
            if not rec["username"]:
                raise ValueError("SSH username is required")
            if not 1 <= int(rec["port"]) <= 65535:
                raise ValueError("SSH port 1-65535")
            if rec["mgmt_vlan"] is not None and not 1 <= int(rec["mgmt_vlan"]) <= 4094:
                raise ValueError("Management VLAN 1-4094")
            rec["confirm_seconds"] = max(30, min(900, int(rec["confirm_seconds"])))
            rec["poll_seconds"] = max(15, min(3600, int(rec["poll_seconds"])))
            rec["name"] = rec["name"] or sid
            if not existing and not d.get("password"):
                raise ValueError("Set the SSH password")
            self._write_secret(sid, "password", d.get("password") or None)
            if d.get("clear_enable"):
                self._write_secret(sid, "enable", "")
            else:
                self._write_secret(sid, "enable", d.get("enable_password") or None)
            if existing:
                self.switches[self.switches.index(existing)] = rec
            else:
                self.switches.append(rec)
            _atomic_json(self._p("switches.json"), self.switches)
            return rec

    def delete_switch(self, sid):
        with self.lock:
            before = len(self.switches)
            self.switches = [s for s in self.switches if s["id"] != sid]
            if len(self.switches) == before:
                raise ValueError("No such switch")
            for kind in ("password", "enable"):
                self._write_secret(sid, kind, "")
            _atomic_json(self._p("switches.json"), self.switches)
