"""SSHSource against a fake ICX speaking real SSH with FastIron-style prompts."""
import os

import pytest

paramiko = pytest.importorskip("paramiko")

from avswitch import icx, plan
from avswitch.transport import SSHSource, PushDisabled
from tests.fake_icx_ssh import FakeICX

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "sample", "icx7450-demo.cfg")


@pytest.fixture
def fake():
    with open(SAMPLE) as f:
        m = icx.parse_running_config(f.read())
    m["hostname"] = "ICX7450-48P Router"   # real prompts contain a space
    srv = FakeICX(m)
    yield srv
    srv.close()


def src(fake, tmp_path, **kw):
    pwf = tmp_path / "pw"
    pwf.write_text("secret\n")
    cfg = {"id": "t", "host": "127.0.0.1", "port": fake.port, "username": "avmgr",
           "password_file": str(pwf), **kw}
    return SSHSource(cfg, str(tmp_path))


def test_read_running_config(fake, tmp_path):
    s = src(fake, tmp_path)
    text = s.show("show running-config")
    m = icx.parse_running_config(text)
    assert icx.switch_view(m) == icx.switch_view(fake.sw.m)
    assert "enable" in fake.commands and "skip-page-display" in fake.commands
    # host key pinned on first use
    assert (tmp_path / "known_hosts").exists()
    s.close()


def test_read_only_guard(fake, tmp_path):
    s = src(fake, tmp_path)
    with pytest.raises(PermissionError):
        s.show("reload")
    with pytest.raises(PushDisabled):
        s.configure(["vlan 5"])
    assert "reload" not in fake.commands and "vlan 5" not in fake.commands


def test_push_over_ssh(fake, tmp_path):
    s = src(fake, tmp_path, allow_push=True)
    cur = icx.parse_running_config(s.show("show running-config"))
    des = icx.clone(cur)
    from avswitch import catalog
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]},
                      {"settings": {}})
    res = s.configure(plan.flatten(plan.generate(cur, des)))
    assert all(r["ok"] for r in res)
    after = icx.parse_running_config(s.show("show running-config"))
    assert icx.switch_view(after) == icx.switch_view(des)


def test_rejected_line_detected(fake, tmp_path):
    fake.reject.add("trust dscp")
    s = src(fake, tmp_path, allow_push=True)
    res = s.configure(["interface ethernet 1/1/30", " trust dscp", " exit", "vlan 169", " tagged ethe 1/1/30"])
    assert not res[-1]["ok"] and len(res) == 2
    assert "tagged ethe 1/1/30" not in [c.strip() for c in fake.commands]


def test_service_detects_own_port(fake, tmp_path):
    from avswitch.service import SwitchService
    fake.sw.arp = [("192.0.2.1", "4c5e.0c11.2233", "1/1/47"), ("127.0.0.1", "d83a.dd12.3456", "1/1/5")]
    pwf = tmp_path / "pw"
    pwf.write_text("secret")
    cfg = {"id": "core", "source": "ssh", "host": "127.0.0.1", "port": fake.port, "username": "avmgr",
           "password_file": str(pwf), "protected_ports": ["1/1/47"]}
    s = SwitchService(cfg, {"vlans": {}}, str(tmp_path))
    s.refresh()
    assert s.self_port == "1/1/5" and s.self_ip == "127.0.0.1"
    s.action({"type": "set_ports", "ports": ["1/1/5"], "native": 169})
    assert s.build_plan()["blocked"]
