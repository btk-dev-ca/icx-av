"""A fake ICX SSH server for tests: real SSH, FastIron-style prompts, echo,
'--More--' paging until skip-page-display, enable mode, CRLF line endings,
backed by the simulator. Also handy for trying the tool by hand:

    python -m tests.fake_icx_ssh sample/icx7450-demo.cfg 2222
"""
import socket
import sys
import threading

import paramiko

from avswitch import icx
from avswitch.sim import SimSwitch

HOST_KEY = paramiko.RSAKey.generate(2048)


class _Server(paramiko.ServerInterface):
    def __init__(self, user, pw):
        self.user, self.pw = user, pw
        self.event = threading.Event()

    def check_auth_password(self, username, password):
        ok = username == self.user and password == self.pw
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *a):
        return True

    def check_channel_shell_request(self, channel):
        self.event.set()
        return True


class FakeICX:
    def __init__(self, model, user="avmgr", pw="secret", reject=None):
        self.sw = SimSwitch(model)
        self.user, self.pw = user, pw
        self.reject = reject or set()   # commands to reject with an error
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.commands = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(c,), daemon=True).start()

    def _session(self, conn):
        t = paramiko.Transport(conn)
        t.add_server_key(HOST_KEY)
        srv = _Server(self.user, self.pw)
        try:
            t.start_server(server=srv)
        except Exception:
            return
        ch = t.accept(20)
        if ch is None:
            return
        srv.event.wait(10)
        enabled, paging = False, True
        sw = self.sw
        sw.ctx = ("exec", None)

        def prompt():
            p = sw.prompt()
            return p[:-1] + ">" if not enabled and p.endswith("#") and sw.ctx[0] == "exec" else p

        ch.send("\r\nSSH@ICX7450-Core>\r\n".replace("SSH@ICX7450-Core>", "Welcome to the fake ICX") + "\r\n" + prompt() + " ")
        buf = ""
        while True:
            try:
                data = ch.recv(4096)
            except Exception:
                break
            if not data:
                break
            buf += data.decode()
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.rstrip("\r")
                self.commands.append(line)
                ch.send(line + "\r\n")  # echo
                out = ""
                if line.strip() == "enable":
                    enabled = True
                elif line.strip() == "skip-page-display":
                    paging = False
                elif not enabled and line.strip() not in ("",):
                    out = "Invalid input -> " + line
                elif line.strip() in self.reject:
                    out = "Error - " + line.strip() + " failed"
                else:
                    out = sw.run(line)
                if out:
                    lines = out.replace("\n", "\r\n").split("\r\n")
                    if paging and len(lines) > 20:
                        ch.send("\r\n".join(lines[:20]) + "\r\n--More--, next page: Space, next line: Return key, quit: Control-c")
                        ch.recv(10)
                        ch.send("\r" + " " * 60 + "\r" + "\r\n".join(lines[20:]) + "\r\n")
                    else:
                        ch.send("\r\n".join(lines) + "\r\n")
                ch.send(prompt() + " ")
        try:
            t.close()
        except Exception:
            pass

    def close(self):
        self.sock.close()


if __name__ == "__main__":
    with open(sys.argv[1]) as f:
        m = icx.parse_running_config(f.read())
    srv = FakeICX(m)
    print(f"fake ICX on 127.0.0.1:{srv.port} user avmgr / secret")
    threading.Event().wait()
