"""Cross-switch IGMP querier check, fed with real 7450/7150 config and show output."""
import types

from avswitch import icx, status
from avswitch.server import App

CFG = """vlan 169 by port
 tagged ethe 1/3/{up}
 untagged ethe 1/1/{acc}
 multicast active
 multicast version 3
 multicast querier-address 169.254.1.{q}
!
ip multicast active
!
interface ve 169
 ip address 169.254.1.{q} 255.255.0.0
!
end
"""
STANDBY = "VL169: cfg V3, vlan cfg active, 5 grp, 6 (SG) cache, (dy-1, st-0) rtr ports\n"
QUERIER = "VL169: cfg V3, vlan cfg active, 5 grp, 6 (SG) cache, no rtr port\n"


def sw(id_, name, q, live):
    m = icx.parse_running_config(CFG.format(up=2, acc=1, q=q))
    return types.SimpleNamespace(id=id_, cfg={"name": name}, current=m,
                                 live={"mcast_vlans": status.parse_mcast_vlans(live)})


def report(*sws):
    fake = types.SimpleNamespace(switches={s.id: s for s in sws}, _querier_addr=App._querier_addr)
    return App.querier_report(fake)


def test_expected_election():
    r = report(sw("1", "7450", 1, QUERIER), sw("2", "7150", 11, STANDBY))
    row = r["rows"][0]
    assert row["expected"] == "1" and [e["role"] for e in row["switches"]] == ["querier", "standby"]
    assert r["findings"] == []


def test_link_down_both_query():
    r = report(sw("1", "7450", 1, QUERIER), sw("2", "7150", 11, QUERIER))
    assert any("both acting as querier" in f["title"] for f in r["findings"])


def test_wrong_switch_wins():
    r = report(sw("1", "7450", 1, STANDBY), sw("2", "7150", 11, QUERIER))
    assert any("expected 7450" in f["title"] for f in r["findings"])


def test_ve_address_fallback():
    m = icx.parse_running_config(CFG.format(up=2, acc=1, q=7).replace(" multicast querier-address 169.254.1.7\n", ""))
    assert App._querier_addr(m, "169") == "169.254.1.7"


def test_parse_groups_fastiron09():
    text = ("VL169 : 5 groups, 31 group-port\n      group            p-port   ST   QR   life mode source\n"
            "1     239.255.255.255  e1/1/1   no   yes  80   EX   0\n"
            "4     224.0.1.132      e1/3/2   yes  no   80   EX   0\n")
    g = status.parse_mcast_groups(text)
    assert g[0] == {"vlan": 169, "group": "239.255.255.255", "ports": ["1/1/1"], "static": [], "dynamic": ["1/1/1"]}
    assert g[1]["static"] == ["1/3/2"]
