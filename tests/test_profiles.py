import time

import pytest

from avswitch import catalog, icx, plan
from tests.test_core import load, make_service, roundtrip, CTX


@pytest.fixture(autouse=True)
def fresh_profiles(tmp_path):
    catalog.load_custom(str(tmp_path))
    yield
    catalog.load_custom(str(tmp_path / "none"))


def test_normalise_rejects_bad_rules():
    with pytest.raises(ValueError):
        catalog.normalise({"label": ""})
    with pytest.raises(ValueError):
        catalog.normalise({"label": "x", "qos": [{"dscp": 64, "priority": 1}]})
    with pytest.raises(ValueError):
        catalog.normalise({"label": "x", "qos": [{"dscp": 46, "priority": 6}, {"dscp": 46, "priority": 5}]})
    with pytest.raises(ValueError):
        catalog.normalise({"label": "x", "igmp": {"snooping": "loud"}})
    p = catalog.normalise({"label": "My Dante\x07", "qos": [{"dscp": 46, "priority": 6, "strict": 1}]})
    assert p["id"] == "c_my_dante" and p["label"] == "My Dante" and p["qos"][0]["strict"] is True


def test_profile_crud_persists(tmp_path):
    p = catalog.clone("dante")
    assert p["label"].endswith("(copy)")
    p["label"] = "Dante home"
    saved = catalog.save_custom(p)
    assert catalog.get(saved["id"])["builtin"] is False
    catalog.load_custom(str(tmp_path))            # reload from disk
    assert catalog.get(saved["id"])["label"] == "Dante home"
    # a custom profile can't shadow a built-in
    assert catalog.save_custom({"id": "dante", "label": "evil"})["id"] == "c_dante"
    assert catalog.get("dante")["builtin"] is True
    with pytest.raises(ValueError):
        catalog.delete_custom("dante")
    catalog.delete_custom(saved["id"])
    assert catalog.get(saved["id"]) is None


def test_custom_profile_assign_and_reconform(tmp_path):
    s = make_service(tmp_path)
    p = catalog.save_custom({"label": "Studio", "igmp": {"snooping": "querier", "version": 2},
                             "ports": {"trust_dscp": True, "eee_off": True},
                             "qos": [{"dscp": 46, "priority": 6, "strict": True}]})
    s.action({"type": "vlan_upsert", "vlan": 500, "name": "studio", "profile": p["id"]})
    s.action({"type": "set_ports", "ports": ["1/1/20"], "native": 500})
    v = s.working["vlans"]["500"]
    assert v["profile"] == p["id"] and v["mcast"] == "active"
    assert s.working["ports"]["1/1/20"]["trust_dscp"] is True
    # editing the profile and re-conforming carries the change into the working copy
    p["igmp"]["snooping"] = "passive"
    catalog.save_custom(p)
    s.action({"type": "reconform"})
    assert s.working["vlans"]["500"]["mcast"] == "passive"
    roundtrip(s.current, s.working)


def test_poe_group_skips_protected():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/2", "1/1/3", "1/1/47"], "poe_priority": 2}, CTX)
    plan.apply_action(des, {"type": "poe_group", "priority": 2, "on": False},
                      {**CTX, "protected": ["1/1/47"]})
    assert des["ports"]["1/1/2"]["poe"] is False and des["ports"]["1/1/3"]["poe"] is False
    assert des["ports"]["1/1/47"]["poe"] is not False
    roundtrip(cur, des)
    with pytest.raises(plan.EditError):
        plan.apply_action(des, {"type": "poe_group", "priority": 1, "on": False}, CTX)


def test_power_cycle(tmp_path):
    s = make_service(tmp_path, allow_push=False)
    with pytest.raises(Exception):
        s.power_cycle("1/1/2")                     # preview mode refuses
    s = make_service(tmp_path)
    with pytest.raises(Exception):
        s.power_cycle("1/1/47")                    # protected
    s.power_cycle("1/1/2", seconds=2)
    for _ in range(300):
        if s.job["state"] != "running":
            break
        time.sleep(0.02)
    assert s.job["state"] == "done", s.job
    assert s.current["ports"]["1/1/2"]["poe"] is not False
    log = s.source.sim.log if hasattr(s.source, "sim") else []
    if log:
        assert "no inline power" in log and "inline power" in log


def test_parse_chassis():
    from avswitch import status
    txt = """The stack unit 1 chassis info:

Power supply 1 (AC - PoE) present, status ok
Power supply 2 not present

Fan 1 ok, speed (auto): [[1]]<->2
Fan 2 failed

Fan controlled temperature: 41.5 deg-C
Fan speed switching temperature thresholds:
                Speed 1: NM<----->65       deg-C
MAC 1 Temperature Readings:
        Current temperature : 44.0 deg-C
Stack unit 1 Temperature Readings:
        Current temperature : 33.5 deg-C
        Warning level.......: 70.0 deg-C, shutdown level: 80.0 deg-C
"""
    c = status.parse_chassis(txt)
    assert [(p["id"], p["present"], p["ok"]) for p in c["psus"]] == [("1", True, True), ("2", False, False)]
    assert [(f["id"], f["ok"]) for f in c["fans"]] == [("1", True), ("2", False)]
    assert [t["name"] for t in c["temps"]] == ["Chassis (fan-control sensor)", "MAC 1", "Stack unit 1"]
    assert c["warn"] == 70.0 and c["shutdown"] == 80.0


def test_profile_static_groups_follow_members(tmp_path):
    s = make_service(tmp_path)
    p = catalog.clone("dante")
    p.update(label="Dante + static", static={"mode": "list", "groups": [
        {"group": "224.0.1.129", "count": 1, "label": "PTP"}, {"group": "239.255.0.1", "count": 4}]})
    p = catalog.save_custom(p)
    s.action({"type": "vlan_upsert", "vlan": 169, "profile": p["id"]})
    v = s.working["vlans"]["169"]
    members = sorted(icx.vlan_members(v), key=icx.port_key)
    assert [g["group"] for g in v["static_groups"]] == ["224.0.1.129", "239.255.0.1"]
    assert all(sorted(g["ports"], key=icx.port_key) == members for g in v["static_groups"])
    s.action({"type": "set_ports", "ports": ["1/1/20"], "native": 169})
    assert all("1/1/20" in g["ports"] for g in s.working["vlans"]["169"]["static_groups"])
    roundtrip(s.current, s.working)
    # "none" clears them
    p["static"] = {"mode": "none", "groups": []}
    catalog.save_custom(p)
    s.action({"type": "reconform"})
    assert s.working["vlans"]["169"]["static_groups"] == []
    roundtrip(s.current, s.working)
    with pytest.raises(ValueError):
        catalog.normalise({"label": "x", "static": {"mode": "list", "groups": [{"group": "10.0.0.1"}]}})


def test_builtin_dante_static_groups_follow_by_default(tmp_path):
    """Apply Dante to a VLAN that has hand-made static groups: they follow membership with no extra tick."""
    s = make_service(tmp_path)
    s.action({"type": "vlan_upsert", "vlan": 169, "profile": "dante"})
    v = s.working["vlans"]["169"]
    assert v["static_auto"] is True
    groups = [g["group"] for g in v["static_groups"]]
    assert "224.0.1.129" in groups                          # the VLAN's own groups are kept
    members = sorted(icx.vlan_members(v), key=icx.port_key)
    assert all(sorted(g["ports"], key=icx.port_key) == members for g in v["static_groups"])
    s.action({"type": "set_ports", "ports": ["1/1/20"], "native": 169})   # new Dante access port
    assert all("1/1/20" in g["ports"] for g in s.working["vlans"]["169"]["static_groups"])
    s.action({"type": "set_ports", "ports": ["1/1/20"], "native": 1})     # and it leaves again
    assert all("1/1/20" not in g["ports"] for g in s.working["vlans"]["169"]["static_groups"])
    roundtrip(s.current, s.working)
    # manual mode leaves the tick to the user
    p = catalog.clone("dante")
    p.update(label="Dante manual", static={"mode": "keep", "groups": []})
    p = catalog.save_custom(p)
    s.action({"type": "vlan_upsert", "vlan": 169, "profile": p["id"]})
    s.action({"type": "static_groups", "vlan": 169, "groups": s.working["vlans"]["169"]["static_groups"],
              "static_auto": False})
    assert s.working["vlans"]["169"]["static_auto"] is False
    roundtrip(s.current, s.working)
