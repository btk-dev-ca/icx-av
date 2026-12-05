"""0.5.0: fast-leave modes, new AV profiles, switch-wide Health warnings."""
from avswitch import icx, plan, catalog
from tests.test_core import load, roundtrip, CTX, SW


def test_video_dante_uses_v3_tracking_and_roundtrips():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "dante_video"}, CTX)
    v = des["vlans"]["169"]
    assert v["tracking"] and not v["fast_leave"]
    fwd = roundtrip(cur, des)
    assert " multicast tracking" in fwd
    assert icx.parse_running_config(icx.render_running_config(des))["vlans"]["169"]["tracking"]


def test_fast_leave_v2_skipped_on_querier_vlan_with_trunk():
    cur = load()
    des = icx.clone(cur)
    # VLAN 169 in the sample has a tagged uplink (1/3/1)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "avoip"}, CTX)
    assert des["vlans"]["169"]["mcast"] == "active" and not des["vlans"]["169"]["fast_leave"]
    assert any(f["id"] == "fl-skip-169" for f in plan.lint(des, SW))
    # a VLAN of endpoints only gets it
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300, "name": "AVOIP", "profile": "avoip"}, CTX)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/20", "1/1/21"], "native": 300}, CTX)
    assert des["vlans"]["300"]["fast_leave"]
    roundtrip(cur, des)
    # a configured uplink in the VLAN also blocks it
    ctx = {"settings": {**CTX["settings"], "uplink_ports": ["1/1/21"]}}
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300, "profile": "avoip"}, ctx)
    assert not des["vlans"]["300"]["fast_leave"]


def test_fast_leave_v2_kept_on_non_querier():
    cur = load()
    des = icx.clone(cur)
    ctx = {"settings": {**CTX["settings"], "external_querier_vlans": [169]}}
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "nvx"}, ctx)
    assert des["vlans"]["169"]["mcast"] == "passive" and des["vlans"]["169"]["fast_leave"]


def test_qsys_audinate_with_dante_stays_mixed():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "dante"}, CTX)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300, "name": "QSYS", "profile": "qsys_audinate"}, CTX)
    g = des["globals"]
    assert g["qos_mechanism"] == "mixed-sp-wrr"
    assert g["dscp_map"]["46"] == 6 and int(g["dscp_map"].get("56", 7)) == 7 and g["dscp_map"].get("26", 3) == 4
    roundtrip(cur, des)


def test_st2110_goes_strict_and_maps_cs6():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300, "name": "2110", "profile": "st2110"}, CTX)
    g = des["globals"]
    assert g["qos_mechanism"] == "strict" and g["dscp_map"]["34"] == 5 and int(g["dscp_map"].get("48", 6)) == 7
    assert des["vlans"]["300"]["mcast_version"] == 3
    roundtrip(cur, des)


def test_global_flag_warnings():
    m = load()
    plan.apply_action(m, {"type": "vlan_upsert", "vlan": 300, "name": "NDI", "profile": "ndi"}, CTX)
    ids = {f["id"] for f in plan.lint(m, SW)}
    assert "flood-unreg" not in ids and "jumbo" not in ids
    m["extra"] += ["ip multicast flood-unregistered", "jumbo"]
    ids = {f["id"] for f in plan.lint(m, SW)}
    assert {"flood-unreg", "jumbo"} <= ids


def test_legacy_bool_fast_leave_profiles():
    assert catalog.fast_leave_mode(True) == "v2"
    assert catalog.fast_leave_mode(False) == "off"
    p = catalog.normalise({"label": "Old", "igmp": {"snooping": "querier", "fast_leave": True}})
    assert p["igmp"]["fast_leave"] == "v2"
    p = catalog.normalise({"label": "New", "igmp": {"snooping": "querier", "fast_leave": "tracking"}})
    assert p["igmp"]["fast_leave"] == "tracking"


def test_all_builtins_normalise():
    for p in catalog.BUILTIN:
        q = catalog.normalise(p, custom=False)
        assert q["qos"] == sorted(p["qos"], key=lambda r: -r["priority"]) or not p["qos"]
