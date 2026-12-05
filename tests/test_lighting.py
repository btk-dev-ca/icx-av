"""Lighting profiles: sACN (E1.31) and Art-Net."""
from avswitch import icx, plan, catalog
from tests.test_core import load, roundtrip, CTX, SW


def _vlan(des, vid, name, prof, ports):
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": vid, "name": name, "profile": prof}, CTX)
    plan.apply_action(des, {"type": "set_ports", "ports": ports, "native": vid}, CTX)


def test_builtin_lighting_profiles():
    s, a = catalog.get("sacn"), catalog.get("artnet")
    assert s["igmp"]["snooping"] == "querier" and s["igmp"]["version"] == 2 and not s["qos"]
    assert a["igmp"]["snooping"] == "passive" and not a["qos"]
    assert s["ports"]["eee_off"] and a["ports"]["eee_off"]
    assert not s["ports"]["trust_dscp"] and not a["ports"]["trust_dscp"]


def test_sacn_vlan_is_querier_v2_and_leaves_qos_alone():
    cur = load()
    des = icx.clone(cur)
    _vlan(des, 300, "LX-sACN", "sacn", ["1/1/20", "1/1/21"])
    v = des["vlans"]["300"]
    assert v["mcast"] == "active" and v["mcast_version"] == 2 and not v["fast_leave"]
    assert des["globals"]["qos_mechanism"] == cur["globals"]["qos_mechanism"]
    assert des["globals"]["dscp_map"] == cur["globals"]["dscp_map"]
    roundtrip(cur, des)


def test_artnet_vlan_is_passive_and_has_no_querier_warning():
    cur = load()
    des = icx.clone(cur)
    _vlan(des, 301, "LX-ArtNet", "artnet", ["1/1/20", "1/1/21"])
    assert des["vlans"]["301"]["mcast"] == "passive"
    ids = {f["id"] for f in plan.lint(des, SW)}
    assert "querier-301" not in ids
    roundtrip(cur, des)


def test_lighting_alone_does_not_trigger_dante_qos_warnings():
    m = load()
    for v in m["vlans"].values():
        v["name"] = ""
        v["dante_net"] = None
        v["profile"] = None
    m["globals"]["qos_mechanism"] = "weighted"
    _vlan(m, 300, "LX", "sacn", ["1/1/20"])
    ids = {f["id"] for f in plan.lint(m, SW)}
    assert "qos-wrr" not in ids


def test_lighting_health_checks():
    m = load()
    _vlan(m, 300, "LX", "sacn", ["1/1/20"])
    plan.apply_action(m, {"type": "set_ports", "ports": ["1/1/9"], "add_tagged": [300]}, CTX)
    m["vlans"]["300"]["mcast"] = "passive"
    m["ports"]["1/1/20"]["eee"] = True
    f = {x["id"]: x for x in plan.lint(m, {**SW, "wifi_ports": ["1/1/9"]})}
    assert "ETC" in f["querier-300"]["detail"]
    assert "jitter" in f["eee-300"]["detail"]
    assert "wifi-300" in f and "Lighting" in f["wifi-300"]["detail"]


def test_sacn_on_a_dante_vlan_is_flagged():
    m = load()
    plan.apply_action(m, {"type": "vlan_upsert", "vlan": 169, "profile": "sacn"}, CTX)
    m["vlans"]["169"]["dante_net"] = "primary"
    assert any(f["id"] == "sacn-dante-169" for f in plan.lint(m, SW))
