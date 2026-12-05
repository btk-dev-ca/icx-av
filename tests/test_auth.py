"""Login, roles and switches added from Settings, through the real HTTP server."""
import http.cookiejar
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from avswitch import icx, settings
from avswitch.server import App, make_handler

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEMO = os.path.join(ROOT, "config.demo.toml")
SAMPLE = os.path.join(ROOT, "sample", "icx7450-demo.cfg")


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def req(self, path, body=None, xrw=True):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.base + "/api/" + path, data=data)
        if body is not None:
            r.add_header("Content-Type", "application/json")
            if xrw:
                r.add_header("X-Requested-With", "icx-av")
        try:
            with self.op.open(r, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("ICXAV_DATA", str(tmp_path / "demo"))
    app = App(DEMO, settings_dir=str(tmp_path / "home"), demo=True)
    app.start_background()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_password_hashing():
    h = settings.hash_pw("correct horse")
    assert settings.check_pw("correct horse", h) and not settings.check_pw("nope", h)
    assert "correct horse" not in h


def test_setup_login_roles(server, tmp_path):
    app, base = server
    c = Client(base)
    assert c.req("state")[0] == 401
    code, me = c.req("me")
    assert me["setup_needed"] is True and me["user"] is None
    assert c.req("setup", {"username": "admin1", "password": "short"})[0] == 400
    code, r = c.req("setup", {"username": "admin1", "password": "long enough pw"})
    assert code == 200 and r["user"]["role"] == "admin"
    # setup only works once
    assert Client(base).req("setup", {"username": "evil", "password": "long enough pw"})[0] in (400, 401)
    assert c.req("state")[0] == 200
    # passwords and hashes never leave the server
    code, st = c.req("settings")
    assert "hash" not in json.dumps(st)
    stored = json.load(open(tmp_path / "home" / "users.json"))
    assert stored[0]["hash"].startswith("pbkdf2_sha256$")
    # a view-only account can read but not change anything
    assert c.req("settings/user-save", {"username": "viewer1", "role": "viewer", "password": "viewer pass 1"})[0] == 200
    v = Client(base)
    assert v.req("login", {"username": "viewer1", "password": "viewer pass 1"})[0] == 200
    assert v.req("state")[0] == 200
    code, r = v.req("action", {"type": "set_ports", "ports": ["1/1/30"], "native": 169})
    assert code == 403
    assert v.req("settings/user-save", {"username": "x", "role": "admin", "password": "aaaaaaaa"})[0] == 403
    assert v.req("me/password", {"old": "viewer pass 1", "new": "viewer pass 2"})[0] == 200
    # can't remove the last admin
    assert c.req("settings/user-save", {"username": "admin1", "role": "viewer"})[0] == 400
    assert c.req("settings/user-delete", {"username": "admin1"})[0] == 400
    # missing CSRF header is refused
    assert c.req("action", {"type": "undo"}, xrw=False)[0] == 403
    # logout ends the session
    assert c.req("logout", {})[0] == 200
    assert c.req("state")[0] == 401


def test_login_throttle(server):
    app, base = server
    c = Client(base)
    c.req("setup", {"username": "admin", "password": "long enough pw"})
    x = Client(base)
    codes = [x.req("login", {"username": "admin", "password": f"bad{i}"})[0] for i in range(6)]
    assert all(cd == 401 for cd in codes)
    code, r = x.req("login", {"username": "admin", "password": "long enough pw"})
    assert code == 401 and "Too many" in r["error"]


def test_password_change_logs_out_other_sessions(server):
    app, base = server
    a = Client(base)
    a.req("setup", {"username": "admin", "password": "long enough pw"})
    b = Client(base)
    b.req("login", {"username": "admin", "password": "long enough pw"})
    assert a.req("me/password", {"old": "wrong", "new": "new password 1"})[0] == 400
    assert a.req("me/password", {"old": "long enough pw", "new": "new password 1"})[0] == 200
    assert a.req("state")[0] == 200
    assert b.req("state")[0] == 401


paramiko = pytest.importorskip("paramiko")


def test_add_real_switch_from_settings(server, tmp_path):
    from tests.fake_icx_ssh import FakeICX
    with open(SAMPLE) as f:
        m = icx.parse_running_config(f.read())
    m["hostname"] = "ICX7450-48P Router"
    fake = FakeICX(m)
    try:
        app, base = server
        c = Client(base)
        c.req("setup", {"username": "admin", "password": "long enough pw"})
        assert [s["demo"] for s in c.req("me")[1]["switches"]] == [True]
        bad = {"new": True, "id": "core", "name": "ICX7450 core", "host": "127.0.0.1", "port": fake.port,
               "username": "avmgr"}
        assert c.req("settings/switch-save", bad)[0] == 400          # no password
        code, r = c.req("settings/switch-save", dict(bad, password="secret", protected_ports="1/1/47, 1/1/48"))
        assert code == 200, r
        rec = r["switch"]
        assert rec["allow_push"] is False and rec["protected_ports"] == ["1/1/47", "1/1/48"]
        assert "secret" not in json.dumps(r)
        sec = tmp_path / "home" / "secrets" / "core-password"
        assert sec.read_text() == "secret" and (sec.stat().st_mode & 0o777) == 0o600
        # the demo switch disappears once a real one exists
        sws = c.req("me")[1]["switches"]
        assert [s["id"] for s in sws] == ["core"] and sws[0]["demo"] is False
        code, t = c.req("settings/switch-test", {"id": "core"})
        assert t["ok"] and t["host_key"]["sha256"].startswith("SHA256:")
        for _ in range(100):
            code, st = c.req("state?switch=core")
            if code == 200:
                break
            time.sleep(0.1)
        assert code == 200 and st["switch"]["mode"] == "preview" and st["switch"]["source"] == "ssh"
        # preview: nothing but show commands reached the switch
        assert all(x.startswith(("show", "enable", "skip-page", "terminal")) or not x for x in fake.commands)
        # pinned key shows in Settings; wrong password is reported cleanly
        code, sv = c.req("settings")
        core = next(s for s in sv["switch_settings"] if s["id"] == "core")
        assert core["host_key"]["sha256"] == t["host_key"]["sha256"] and core["has_password"]
        c.req("settings/switch-save", {"id": "core", "password": "wrong"})
        code, t2 = c.req("settings/switch-test", {"id": "core"})
        assert not t2["ok"] and "login failed" in t2["error"]
        # deleting it brings the demo back and removes the secret
        assert c.req("settings/switch-delete", {"id": "core"})[0] == 200
        assert not sec.exists()
        assert [s["demo"] for s in c.req("me")[1]["switches"]] == [True]
    finally:
        fake.close()


def test_vlan_colours_shared_and_stable(tmp_path, monkeypatch):
    monkeypatch.setenv("ICXAV_DATA", str(tmp_path / "demo"))
    app = App(DEMO, settings_dir=str(tmp_path / "home"), demo=True)
    a = app.vlan_colors(["1", "10", "169", "172"])
    b = app.vlan_colors(["1", "20", "169", "10"])          # another switch, other VLANs
    assert a["169"] == b["169"] and a["10"] == b["10"]
    assert b["20"] not in (a["10"], a["169"], a["172"])     # new id takes an unused colour
    app.set_vlan_color(169, "#123456")
    app2 = App(DEMO, settings_dir=str(tmp_path / "home"), demo=True)   # survives a restart
    assert app2.vlan_colors(["169"])["169"] == "#123456"
    with pytest.raises(ValueError):
        app.set_vlan_color(10, "red")
