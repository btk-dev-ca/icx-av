"""Connections to a switch.

Three sources share one interface:
  * SSHSource   - a real ICX over SSH (paramiko, interactive shell)
  * SimSource   - the FastIron simulator, persisted to disk (demo / testing)
  * FileSource  - a saved running-config; read-only, can never push

Read-only is enforced here, not only in the UI: `show()` refuses anything that
is not a whitelisted show command, and `configure()` raises unless the switch
has allow_push = true in config.toml.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from . import icx
from .sim import SimSwitch

READ_ONLY = (
    "show running-config", "show version", "show interfaces brief",
    "show inline power", "show lldp neighbors", "show ip multicast",
    "show vlan", "show media", "show qos", "show qos-tos", "show statistics", "show chassis",
    "show interfaces ethernet", "show reload", "show arp", "show mac-address",
)

ERROR_PATTERNS = re.compile(
    r"(Invalid input|^\s*Error|Incomplete command|Ambiguous input|not allowed|"
    r"failed|Unrecognized command|Cannot|not supported)", re.I | re.M)

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BS = re.compile(r"[^\x08\n]\x08")


def tty_clean(text):
    """What a terminal would show: ANSI codes dropped, backspaces applied, and on
    each line only the text after the last carriage return that isn't blank
    (pagers erase themselves with '\\r    \\r', which used to glue the next
    config line onto the previous one)."""
    t = ANSI.sub("", text)
    while "\x08" in t:
        t2 = BS.sub("", t)
        if t2 == t:
            t = t.replace("\x08", "")
            break
        t = t2
    out = []
    for ln in t.split("\n"):
        if "\r" in ln:
            segs = [x for x in ln.split("\r") if x.strip()]
            ln = segs[-1] if segs else ""
        out.append(ln)
    return "\n".join(out)


PROMPT = re.compile(r"(?:^|\n)([^\n]{1,80}?)(\([a-z0-9\-]+\))?([>#])\s?$")


class PushDisabled(PermissionError):
    pass


class SwitchError(RuntimeError):
    pass


def is_read_only(cmd):
    """Any single-line `show ...` command. Fixed commands the app itself uses
    are listed in READ_ONLY; the Status tab's command line may send any other
    show command, but never a second line or anything that isn't `show`."""
    if not isinstance(cmd, str) or len(cmd) > 200:
        return False
    if any(ch in cmd for ch in "\r\n\t\x00;") or any(ord(ch) < 32 or ord(ch) == 127 for ch in cmd):
        return False
    c = " ".join(cmd.split())
    if any(c == r or c.startswith(r + " ") for r in READ_ONLY):
        return True
    return c.lower().startswith("show ")


def is_error(output):
    return bool(ERROR_PATTERNS.search(output or ""))


class BaseSource:
    kind = "base"
    can_push = False
    local_ip = None
    host_key = None

    def __init__(self, cfg, data_dir, drv=None):
        from . import drivers
        self.cfg = cfg
        self.data_dir = data_dir
        self.drv = drv or drivers.get(cfg.get("driver"))
        self.lock = threading.Lock()

    def show(self, cmd):
        if not is_read_only(cmd):
            raise PermissionError(f"'{cmd}' is not on the read-only list")
        return self._show(cmd)

    def configure(self, lines, on_line=None, stop_on_error=True):
        if not (self.can_push and self.cfg.get("allow_push")):
            raise PushDisabled("Push is disabled for this switch (allow_push = false)")
        return self._configure(lines, on_line, stop_on_error)

    def write_memory(self):
        if not (self.can_push and self.cfg.get("allow_push")):
            raise PushDisabled("Push is disabled for this switch")
        return self._write_memory()

    def close(self):
        pass


class FileSource(BaseSource):
    kind = "file"

    def __init__(self, cfg, data_dir, drv=None):
        super().__init__(cfg, data_dir, drv)
        self.path = cfg["file"]

    def _show(self, cmd):
        if cmd.startswith("show running-config"):
            with open(self.path, encoding="utf-8", errors="replace") as f:
                return f.read()
        return ""


class SimSource(BaseSource):
    """Behaves like a switch: push, verify and rollback all work against it.
    State persists in <data>/sim-<id>.json so restarts don't reset it."""
    kind = "sim"
    can_push = True

    def __init__(self, cfg, data_dir, drv=None):
        super().__init__(cfg, data_dir, drv)
        self.state_path = os.path.join(data_dir, f"sim-{cfg['id']}.json")
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                model = json.load(f)
        else:
            with open(cfg["file"], encoding="utf-8") as f:
                model = self.drv.parse(f.read(), cfg.get("model", ""))
        self.sw = self.drv.sim_switch(model)

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.sw.m, f)
        os.replace(tmp, self.state_path)

    def _show(self, cmd):
        if cmd.startswith("show running-config"):
            return self.sw.run("show running-config")
        if cmd.startswith("show interfaces brief") and self.drv.id == "icx":
            return _fake_int_brief(self.sw.m)
        return self.sw.run(cmd)

    def _configure(self, lines, on_line, stop_on_error):
        results = []
        self.sw.run(self.drv.configure_cmd)
        try:
            for ln in lines:
                out = self.sw.run(ln)
                ok = not is_error(out)
                results.append({"line": ln, "output": out, "ok": ok})
                if on_line:
                    on_line(results[-1])
                if not ok and stop_on_error:
                    break
        finally:
            self.sw.run("end")
            self._save()
        return results

    def _write_memory(self):
        return self.sw.run(self.drv.write_cmd)


def _fake_int_brief(m):
    out = ["Port       Link    State   Dupl Speed Trunk Tag Pvid Pri MAC             Name"]
    mem = icx.port_membership(m)
    for i, p in enumerate(icx.sort_ports(m["ports"])):
        port = m["ports"][p]
        up = (not port["disabled"]) and (hash(p) % 3 != 0 or port["name"])
        out.append(f"{p:<10} {'Up' if up else ('Disable' if port['disabled'] else 'Down'):<7} "
                   f"{'Forward' if up else 'None':<7} {'Full' if up else 'None':<4} "
                   f"{('10G' if not p.startswith('1/1/') else '1G') if up else 'None':<5} "
                   f"None  {'Yes' if mem[p]['tagged'] else 'No':<3} {mem[p]['native']:<4} 0   "
                   f"cc4e.2400.{i:04x}  {port['name']}")
    return "\n".join(out) + "\n"


class SSHSource(BaseSource):
    kind = "ssh"
    can_push = True

    def __init__(self, cfg, data_dir, drv=None):
        super().__init__(cfg, data_dir, drv)
        self.client = None
        self.chan = None
        self.last_used = 0

    # ---- connection
    def _connect(self):
        import paramiko  # imported lazily so file/sim mode needs no deps
        if self.chan and not self.chan.closed and time.time() - self.last_used < 240:
            return
        self.close()
        c = paramiko.SSHClient()
        kh = os.path.join(self.data_dir, "known_hosts")
        if os.path.exists(kh):
            c.load_host_keys(kh)
        # Trust on first use, then pin: a changed host key is refused.
        c.set_missing_host_key_policy(_TofuPolicy(kh))
        pw = self._password()
        c.connect(self.cfg["host"], port=int(self.cfg.get("port", 22)),
                  username=self.cfg["username"], password=pw,
                  key_filename=self.cfg.get("key_file") or None,
                  look_for_keys=False, allow_agent=False, timeout=10,
                  banner_timeout=15, auth_timeout=15)
        self.client = c
        try:
            self.host_key = key_info(c.get_transport().get_remote_server_key())
        except Exception:
            self.host_key = None
        try:  # the address the switch sees us as, used to find our own port
            self.local_ip = c.get_transport().sock.getsockname()[0]
        except Exception:
            self.local_ip = None
        self.chan = c.invoke_shell(width=511, height=1000)
        self.chan.settimeout(30)
        self._after_login()

    def _after_login(self):
        pw = self._password()
        self._read_until_prompt(timeout=15)
        out = self._cmd("enable", timeout=10) if self._last_prompt.endswith(">") else ""
        if "assword" in out:
            epw = None
            if self.cfg.get("enable_password_file"):
                with open(self.cfg["enable_password_file"]) as f:
                    epw = f.read().strip()
            self._send(epw or pw or "")
            self._read_until_prompt(timeout=10)
        if self.drv.paging_cmd:
            self._cmd(self.drv.paging_cmd, timeout=10)

    def _password(self):
        if self.cfg.get("password_file"):
            with open(self.cfg["password_file"]) as f:
                return f.read().strip()
        if self.cfg.get("password_env"):
            return os.environ.get(self.cfg["password_env"])
        return None

    def close(self):
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass
        self.client = None
        self.chan = None

    def _send(self, s):
        self.chan.send(s + "\n")
        self.last_used = time.time()

    def _recv(self):
        if self.chan.recv_ready():
            return self.chan.recv(65535).decode("utf-8", "replace")
        return None

    def _send_raw(self, s):
        self.chan.send(s)

    _last_prompt = ""

    def _drain(self):
        """Throw away anything the switch sent that no command asked for (an extra
        prompt from a stray Enter would otherwise answer the NEXT command, which
        then gets the previous command's output)."""
        quiet_until = time.time() + 0.15
        while time.time() < quiet_until:
            d = self._recv()
            if d:
                quiet_until = time.time() + 0.15
            else:
                time.sleep(0.03)

    def _read_until_prompt(self, timeout=30, echo=None):
        buf = ""
        end = time.time() + timeout
        echo_by = time.time() + 3       # switches that don't echo: give up waiting for it
        echo = (echo or "").strip()[:20]
        while time.time() < end:
            data = self._recv()
            if data or (buf and time.time() >= echo_by):
                buf += data or ""
                clean = tty_clean(buf)
                tail = clean[-200:]
                pg = next((p for p in self.drv.pagers if p in tail), None)
                if pg:
                    # drop the pager text so it doesn't end up in the output
                    buf = tty_clean(buf)
                    k = buf.rfind(pg)
                    buf = buf[:k] + buf[k + len(pg):]
                    self._send_raw(" ")
                    continue
                if echo and echo not in clean and time.time() < echo_by:
                    continue                # still the tail of something older
                mm = PROMPT.search(clean)
                if mm and clean.rstrip().endswith(mm.group(3)):
                    self._last_prompt = clean.rstrip().split("\n")[-1]
                    return clean
                if clean.rstrip().endswith("(enter 'y' or 'n'):") or clean.rstrip().endswith("[y/n]"):
                    return clean
                if not data:
                    time.sleep(0.05)
            else:
                time.sleep(0.05)
        raise SwitchError("Timed out waiting for the switch prompt")

    def _cmd(self, cmd, timeout=30):
        self._drain()
        self._send(cmd)
        out = self._read_until_prompt(timeout, echo=cmd)
        if cmd.strip() and cmd.strip()[:20] in out:   # cut anything before our echo
            out = out[out.find(cmd.strip()[:20]):]
        lines = out.split("\n")
        # drop the echo and the trailing prompt
        if lines and cmd.strip() in lines[0]:
            lines = lines[1:]
        if lines and PROMPT.search(lines[-1] or ""):
            lines = lines[:-1]
        return "\n".join(lines)

    def _show(self, cmd):
        with self.lock:
            try:
                self._connect()
                return self._cmd(cmd, timeout=60)
            except Exception:
                self.close()
                raise

    def _configure(self, lines, on_line, stop_on_error):
        results = []
        with self.lock:
            self._connect()
            out = self._cmd(self.drv.configure_cmd)
            if is_error(out):
                raise SwitchError(out)
            try:
                for ln in lines:
                    out = self._cmd(ln, timeout=30)
                    ok = not is_error(out)
                    results.append({"line": ln, "output": out.strip(), "ok": ok})
                    if on_line:
                        on_line(results[-1])
                    if not ok and stop_on_error:
                        break
            finally:
                try:
                    self._cmd("end")
                except Exception:
                    self.close()
        return results

    def _write_memory(self):
        with self.lock:
            self._connect()
            return self._cmd(self.drv.write_cmd, timeout=60)


class TelnetSource(SSHSource):
    """Plain telnet, for switches whose SSH only offers algorithms nothing modern
    accepts. Unencrypted: use only on a trusted management VLAN. Options are
    refused (no echo/terminal negotiation), which every switch CLI tolerates."""
    kind = "ssh"          # behaves like SSH for everything above the wire
    wire = "telnet"
    IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240

    def __init__(self, cfg, data_dir, drv=None):
        super().__init__(cfg, data_dir, drv)
        self.sock = None
        self._pending = b""
        self._pending = b""

    def _connect(self):
        import socket
        if self.sock and time.time() - self.last_used < 240:
            return
        self.close()
        s = socket.create_connection((self.cfg["host"], int(self.cfg.get("port", 23))), timeout=10)
        s.settimeout(0.2)
        self.sock = s
        self.chan = True
        try:
            self.local_ip = s.getsockname()[0]
        except Exception:
            self.local_ip = None
        self.host_key = None
        user_p, pass_p = self.drv.login_prompts or ("sername:", "assword:")
        self._expect(user_p, 15)
        self._send(self.cfg["username"])
        self._expect(pass_p, 10)
        self._send(self._password() or "")
        self._after_login()

    def _expect(self, text, timeout):
        buf, end = "", time.time() + timeout
        while time.time() < end:
            d = self._recv()
            if d:
                buf += d
                if text in buf:
                    return buf
            else:
                time.sleep(0.05)
        raise SwitchError(f"Timed out waiting for '{text}' from the switch")

    def _strip_iac(self, data):
        out, i, reply = bytearray(), 0, bytearray()
        data = self._pending + data
        self._pending = b""
        while i < len(data):
            b = data[i]
            if b != self.IAC:
                out.append(b)
                i += 1
                continue
            if i + 1 >= len(data):
                self._pending = data[i:]
                break
            cmd = data[i + 1]
            if cmd == self.IAC:
                out.append(self.IAC)
                i += 2
            elif cmd in (self.DO, self.DONT, self.WILL, self.WONT):
                if i + 2 >= len(data):
                    self._pending = data[i:]
                    break
                opt = data[i + 2]
                if cmd == self.DO:
                    reply += bytes([self.IAC, self.WONT, opt])
                elif cmd == self.WILL:  # let the switch echo and suppress go-ahead, like a normal client
                    reply += bytes([self.IAC, self.DO if opt in (1, 3) else self.DONT, opt])
                i += 3
            elif cmd == self.SB:
                k = data.find(bytes([self.IAC, self.SE]), i)
                if k < 0:
                    self._pending = data[i:]
                    break
                i = k + 2
            else:
                i += 2
        if reply:
            self.sock.sendall(bytes(reply))
        return out.decode("utf-8", "replace")

    def _recv(self):
        import socket
        try:
            data = self.sock.recv(65535)
        except socket.timeout:
            return None
        if not data:
            raise SwitchError("The switch closed the telnet session")
        return self._strip_iac(data) or None

    def _send(self, s):
        self.sock.sendall((s + "\r\n").encode())   # some switches take CR LF as two Enters; _drain + echo wait cope
        self.last_used = time.time()

    def _send_raw(self, s):
        self.sock.sendall(s.encode())

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.sock = None
        self.chan = None


def key_info(key):
    import base64
    import hashlib
    fp = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
    return {"type": key.get_name(), "sha256": "SHA256:" + fp}


def pinned_host_key(data_dir, host, port=22):
    """The host key pinned for this switch (trust on first use), or None."""
    path = os.path.join(data_dir, "known_hosts")
    if not os.path.exists(path):
        return None
    try:
        import paramiko
        hk = paramiko.HostKeys(path)
    except Exception:
        return None
    name = host if int(port) == 22 else f"[{host}]:{port}"
    keys = hk.lookup(name)
    if not keys:
        return None
    k = next(iter(keys.values()))
    return key_info(k)


def forget_host_key(data_dir):
    path = os.path.join(data_dir, "known_hosts")
    if os.path.exists(path):
        os.remove(path)


def friendly_error(e, host=""):
    """Turn SSH/socket exceptions into something a person can act on."""
    name = type(e).__name__
    msg = str(e)
    if name == "AuthenticationException":
        return "SSH login failed: wrong username or password"
    if name == "BadHostKeyException":
        return ("The switch's SSH host key changed since it was pinned. If you replaced or reset "
                "the switch, press Forget key in Settings and test again.")
    if name == "NoValidConnectionsError" or isinstance(e, ConnectionRefusedError):
        return f"{host or 'The switch'} refused the SSH connection (is SSH enabled, right port?)"
    if isinstance(e, (TimeoutError,)) or name in ("timeout", "socket.timeout") or "timed out" in msg:
        return f"No answer from {host or 'the switch'} (timeout): wrong IP, or not reachable from here"
    if isinstance(e, OSError) and getattr(e, "strerror", None):
        return f"Can't reach {host or 'the switch'}: {e.strerror}"
    if name == "SSHException":
        return f"SSH error: {msg}"
    return f"{name}: {msg}"


def test_connection(cfg, data_dir):
    """Log in, run 'show version' only, log out. Pins the host key on first use."""
    src = make_source(dict(cfg, allow_push=False), data_dir)
    try:
        info = src.drv.test_info(src)
        return {"ok": True, "version": info.get("version"), "hw": info.get("hw"), "host_key": src.host_key,
                "local_ip": src.local_ip}
    except Exception as e:
        return {"ok": False, "error": friendly_error(e, cfg.get("host"))}
    finally:
        src.close()


class _TofuPolicy:
    def __init__(self, path):
        self.path = path

    def missing_host_key(self, client, hostname, key):
        client.get_host_keys().add(hostname, key.get_name(), key)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        client.save_host_keys(self.path)


def make_source(cfg, data_dir, drv=None):
    kind = cfg.get("source", "ssh")
    if kind == "ssh":
        return SSHSource(cfg, data_dir, drv)
    if kind == "telnet":
        return TelnetSource(cfg, data_dir, drv)
    if kind == "sim":
        return SimSource(cfg, data_dir, drv)
    if kind == "file":
        return FileSource(cfg, data_dir, drv)
    raise ValueError(f"Unknown source {kind}")
