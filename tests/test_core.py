import copy
import json
import os
import random
import time

import pytest

from avswitch import icx, plan, sim, catalog
from avswitch.service import SwitchService

HERE = os.path.dirname(__file__)
SAMPLE = os.path.join(HERE, "..", "sample", "icx7450-demo.cfg")
CTX = {"settings": {"query_interval": 30, "igmp_version": 2}}
SW = {"protected_ports": ["1/1/47", "1/1/48"], "mgmt_vlan": 10, "router_ports": ["1/1/47", "1/1/48"]}


def load():
    with open(SAMPLE) as f:
        return icx.parse_running_config(f.read())


def roundtrip(cur, des):
    """Forward plan reaches `des`, rollback returns to `cur`, both error-free."""
    fwd = plan.flatten(plan.generate(cur, des))
    after, errs = sim.apply_lines(cur, fwd)
    assert not errs, errs
    assert icx.switch_view(after) == icx.switch_view(des)
    back, errs = sim.apply_lines(after, plan.flatten(plan.generate(des, cur)))
    assert not errs, errs
    assert icx.switch_view(back) == icx.switch_view(cur)
    return fwd


# ---------------------------------------------------------------- parser --

def test_parse_sample():
    m = load()
    assert m["model"] == "ICX7450-48P"
    assert m["modules"] == {"1/1": 48, "1/2": 4, "1/3": 4, "1/4": 4}
    assert len(m["ports"]) == 60
    v = m["vlans"]["169"]
    assert v["untagged"] == ["1/1/33", "1/1/34", "1/1/35", "1/1/36", "1/1/40"]
    assert "1/3/1" in v["tagged"]
    assert v["mcast"] == "passive"
    assert v["static_groups"][0] == {"group": "224.0.1.129", "count": 4,
                                     "ports": ["1/1/33", "1/1/34", "1/1/35", "1/1/36", "1/1/40", "1/3/1"]}
    assert m["ports"]["1/1/33"]["eee"] and m["ports"]["1/1/35"]["trust_dscp"]
    assert m["ports"]["1/1/47"]["name"] == "Router uplink 1"
    assert m["globals"]["dscp_map"] == {"46": 6}
    assert m["vlans"]["10"]["ve"] == 10
    assert icx.native_vlan(m, "1/1/45") == 1


def test_render_parse_roundtrip():
    m = load()
    assert icx.switch_view(icx.parse_running_config(icx.render_running_config(m))) == icx.switch_view(m)


def test_port_list_variants():
    toks = "ethe 1/1/9 to 1/1/12 ethernet 1/3/1 lag 2 1/1/1 to 1/1/2".split()
    assert icx.parse_port_list(toks) == ["1/1/9", "1/1/10", "1/1/11", "1/1/12", "1/3/1", "lag2", "1/1/1", "1/1/2"]
    assert icx.render_port_list(["1/1/3", "1/1/1", "1/1/2", "1/2/1", "1/1/5"]) == "ethe 1/1/1 to 1/1/3 ethe 1/1/5 ethe 1/2/1"


def test_parse_crlf_and_unknown_blocks():
    text = ("ver 09.0.10aT213\r\n!\r\nvlan 20 name Lab by port\r\n untagged ethe 1/1/1\r\n spanning-tree 802-1w\r\n!\r\n"
            "router ospf\r\n area 0\r\n!\r\ninterface ethernet 1/1/1\r\n port-name Test box\r\n inline power priority 2\r\n"
            " speed-duplex 1000-full\r\n!\r\nend\r\n")
    m = icx.parse_running_config(text, "ICX7150-12P")
    assert m["modules"]["1/1"] == 12
    assert m["vlans"]["20"]["untagged"] == ["1/1/1"]
    assert m["vlans"]["20"]["extra"] == ["spanning-tree 802-1w"]
    p = m["ports"]["1/1/1"]
    assert p["name"] == "Test box" and p["poe_priority"] == 2 and p["extra"] == ["speed-duplex 1000-full"]


# --------------------------------------------------------------- planner --

def test_trunk_example_cli():
    """a Home+Dante trunk for the AirPlay bridge."""
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]}, CTX)
    fwd = roundtrip(cur, des)
    assert fwd == ["vlan 169", " tagged ethe 1/1/30", " exit"]


def test_static_groups_follow_membership():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "static_auto": True}, CTX)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]}, CTX)
    for sg in des["vlans"]["169"]["static_groups"]:
        assert "1/1/30" in sg["ports"] and "1/1/9" in sg["ports"]
    roundtrip(cur, des)
    # and removing the port drops it from the groups again
    des2 = icx.clone(des)
    plan.apply_action(des2, {"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": []}, CTX)
    assert all("1/1/30" not in sg["ports"] for sg in des2["vlans"]["169"]["static_groups"])
    roundtrip(des, des2)


def test_dante_profile_enforces_everything():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "dante"}, CTX)
    v = des["vlans"]["169"]
    assert v["mcast"] == "active" and v["mcast_version"] is None   # Dante: v2 or v3 both fine, switch setting kept
    for p in icx.vlan_members(v):
        assert des["ports"][p]["trust_dscp"] and not des["ports"][p]["eee"]
    g = des["globals"]
    assert g["qos_mechanism"] == "mixed-sp-wrr" and g["dscp_map"] == {"46": 6}
    assert g["query_interval"] == 30
    roundtrip(cur, des)
    # a new port joining the VLAN gets the same treatment automatically
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/25"], "native": 169}, CTX)
    assert des["ports"]["1/1/25"]["trust_dscp"]


def test_qsys_plus_dante_goes_strict():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "dante"}, CTX)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300, "name": "QLAN", "profile": "qsys"}, CTX)
    g = des["globals"]
    assert g["qos_mechanism"] == "strict"
    assert g["dscp_map"]["46"] == 6 and g["dscp_map"]["34"] == 5 and g["dscp_map"]["26"] == 4
    assert int(g["dscp_map"].get("56", 7)) == 7
    roundtrip(cur, des)


def test_external_querier_is_passive():
    cur = load()
    des = icx.clone(cur)
    ctx = {"settings": {**CTX["settings"], "external_querier_vlans": [169]}}
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "dante"}, ctx)
    assert des["vlans"]["169"]["mcast"] == "passive"


def test_avb_refused():
    des = load()
    with pytest.raises(plan.EditError):
        plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "profile": "avb"}, CTX)


def test_move_untagged_between_vlans_orders_removal_first():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/13", "1/1/14"], "native": 172}, CTX)
    fwd = roundtrip(cur, des)
    assert fwd.index(" no untagged ethe 1/1/13 to 1/1/14") < fwd.index(" untagged ethe 1/1/13 to 1/1/14")


def test_protected_ports_block():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/47"], "remove_tagged": [169, 10]}, CTX)
    b = plan.build(cur, des, SW)
    assert b["blocked"]


def test_create_and_delete_vlan():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 400, "name": "NDI", "profile": "ndi"}, CTX)
    plan.apply_action(des, {"type": "membership", "vlan": 400, "port": "1/1/20", "state": "U"}, CTX)
    plan.apply_action(des, {"type": "membership", "vlan": 400, "port": "1/3/1", "state": "T"}, CTX)
    roundtrip(cur, des)
    des2 = icx.clone(des)
    plan.apply_action(des2, {"type": "vlan_delete", "vlan": 400}, CTX)
    roundtrip(des, des2)


def test_random_edits_always_roundtrip():
    """Fuzz: any sequence of GUI edits produces CLI that the simulator accepts,
    reaches the target exactly, and rolls back exactly."""
    rnd = random.Random(7)
    base = load()
    ports = [p for p in base["ports"] if p not in ("1/1/47", "1/1/48")]
    for _ in range(int(os.environ.get("FUZZ", 150))):
        des = icx.clone(base)
        for _ in range(rnd.randint(1, 8)):
            vids = [int(v) for v in des["vlans"]]
            k = rnd.random()
            try:
                if k < 0.3:
                    nat = rnd.choice([1] + vids)
                    plan.apply_action(des, {"type": "set_ports", "ports": rnd.sample(ports, rnd.randint(1, 6)),
                                            "native": nat,
                                            "tagged": [v for v in rnd.sample(vids, rnd.randint(0, min(3, len(vids))))
                                                       if v not in (1, nat)]}, CTX)
                elif k < 0.5:
                    plan.apply_action(des, {"type": "membership", "vlan": rnd.choice(vids),
                                            "port": rnd.choice(ports), "state": rnd.choice("UT-")}, CTX)
                elif k < 0.6:
                    plan.apply_action(des, {"type": "vlan_upsert", "vlan": rnd.choice([169, 172, 500, 501]),
                                            "profile": rnd.choice(["dante", "dante_video", "qsys", "data", "none", "aes67"]),
                                            "static_auto": rnd.random() < 0.5}, CTX)
                elif k < 0.75:
                    plan.apply_action(des, {"type": "set_ports", "ports": rnd.sample(ports, 3),
                                            "poe": rnd.choice([True, False]), "eee": rnd.random() < 0.3,
                                            "disabled": rnd.random() < 0.1, "poe_priority": rnd.choice([None, 1, 3])}, CTX)
                elif k < 0.85:
                    v = rnd.choice([x for x in vids if x not in (1, 10)])
                    plan.apply_action(des, {"type": "vlan_delete", "vlan": v}, CTX)
                else:
                    plan.apply_action(des, {"type": "set_ports", "ports": [rnd.choice(ports)],
                                            "name": rnd.choice(["Pi 400", "", "AirPlay bridge"])}, CTX)
            except plan.EditError:
                pass
        roundtrip(base, des)


# -------------------------------------------------------------- service --

def make_service(tmp_path, **over):
    cfg = {"id": "core", "source": "sim", "file": SAMPLE, "allow_push": True, "confirm_seconds": 60,
           "protected_ports": ["1/1/47", "1/1/48"], "mgmt_vlan": 10, **over}
    s = SwitchService(cfg, {"vlans": {}}, str(tmp_path))
    s.refresh()
    return s


def wait_job(s):
    for _ in range(200):
        if s.job and s.job["state"] != "running":
            return s.job
        time.sleep(0.02)
    raise AssertionError("job stuck")


def test_preview_mode_never_pushes(tmp_path):
    s = make_service(tmp_path, allow_push=False)
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    assert s.mode() == "preview"
    with pytest.raises(PermissionError):
        s.arm()
    with pytest.raises(PermissionError):
        s.source.configure(["vlan 5"])
    with pytest.raises(PermissionError):
        s.source.show("configure terminal")


def test_push_confirm_and_auto_rollback(tmp_path):
    s = make_service(tmp_path)
    before = icx.switch_view(s.current)
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    s.arm()
    s.start_apply(s.build_plan()["hash"])
    job = wait_job(s)
    assert job["state"] == "done", job
    assert s.pending
    assert "1/1/30" in s.source.sw.m["vlans"]["169"]["tagged"]
    # not confirmed: deadline passes -> automatic rollback
    s.pending["deadline"] = time.time() - 1
    s.tick()
    assert s.pending is None
    assert icx.switch_view(icx.parse_running_config(s.source.show("show running-config"))) == before


def test_push_rejected_line_rolls_back(tmp_path):
    s = make_service(tmp_path)
    before = icx.switch_view(s.current)
    s.action({"type": "vlan_upsert", "vlan": 169, "profile": "dante"})
    real = s.source.sw.run

    def flaky(line):  # the switch refuses one command half way through
        if line.strip() == "trust dscp" and s.source.sw.ctx == ("if", "1/1/36"):
            return "Error - trust dscp failed"
        return real(line)
    s.source.sw.run = flaky
    s.arm()
    s.start_apply(s.build_plan()["hash"])
    job = wait_job(s)
    assert job["state"] == "failed"
    assert any(l["msg"] == "Rollback verified" for l in job["log"]), job["log"]
    s.source.sw.run = real
    assert icx.switch_view(icx.parse_running_config(s.source.show("show running-config"))) == before
    assert not s.pending


def test_drift_aborts_push(tmp_path):
    s = make_service(tmp_path)
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    # someone changes the switch from the CLI after the preview
    s.source.configure(["vlan 172", " tagged ethe 1/1/31", " exit"])
    s.arm()
    s.start_apply(s.build_plan()["hash"])
    job = wait_job(s)
    assert job["state"] == "failed" and "changed since the preview" in job["error"]
    assert "1/1/30" not in s.source.sw.m["vlans"]["169"]["tagged"]
    # the user's edit survived the rebase and the external change is kept
    assert "1/1/30" in s.working["vlans"]["169"]["tagged"]
    assert "1/1/31" in s.working["vlans"]["172"]["tagged"]


def test_stale_plan_hash_refused(tmp_path):
    s = make_service(tmp_path)
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    h = s.build_plan()["hash"]
    s.action({"type": "set_ports", "ports": ["1/1/31"], "native": 10, "tagged": [169]})
    s.arm()
    with pytest.raises(PermissionError):
        s.start_apply(h)


def test_snapshots_dedupe_recall_and_scene(tmp_path):
    s = make_service(tmp_path)
    n = len(s.snapshots())
    s.refresh()
    assert len(s.snapshots()) == n            # unchanged config: no new snapshot
    first = s.snapshots()[-1]["id"]
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    s.arm()
    s.start_apply(s.build_plan()["hash"])
    wait_job(s)
    s.confirm()
    # recall the original config: plan must be exactly the undo of the push
    s.recall(first)
    b = s.build_plan()
    assert "no tagged ethe 1/1/30" in b["text"]
    scene = s.save_scene("Studio session")
    assert scene["source"] == "scene" and scene["pinned"]
    assert "1/1/30" not in s.snapshot_text(scene["id"]).split("vlan 169")[1].split("!")[0]
    assert s.snapshot_diff(first, "current")


def test_lint_finds_typical_issues():
    m = load()
    ids = {f["id"] for f in plan.lint(m, {"router_ports": ["1/1/47", "1/1/48"], "wifi_ports": ["1/1/9"]})}
    assert "querier-169" in ids and "eee-169" in ids and "trust-169" in ids
    assert "qos-wrr" in ids and "wifi-169" in ids
    assert any(i.startswith("sg-stale-169") for i in ids)


def test_find_self_port_parsing():
    from avswitch import status
    arp = """Total number of ARP entries: 3
 No.   IP Address      MAC Address      Type     Age   Port     Status
 1     192.0.2.1       4c5e.0c11.2233   Dynamic  0     1/1/47   Valid
 2     192.0.2.9       d83a.dd12.3456   Dynamic  2     1/1/5    Valid
 3     192.0.2.5       a4fc.7711.0001   Dynamic  1     1/4/2    Valid"""
    assert status.find_self_port(arp, "", "192.0.2.9") == ("1/1/5", "d83a.dd12.3456")
    assert status.find_self_port(arp, "", "192.0.2.99") == (None, None)
    arp2 = " 1     192.0.2.9       d83a.dd12.3456   Dynamic  2     ve 10    Valid"
    mac = "MAC-Address     Port           Type      Index  VLAN\nd83a.dd12.3456  1/1/5          Dynamic   1234   10"
    assert status.find_self_port(arp2, mac, "192.0.2.9")[0] == "1/1/5"


def test_own_port_is_protected():
    cur = load()
    sw = dict(SW, auto_protected=["1/1/5"])
    for act in ({"type": "set_ports", "ports": ["1/1/5"], "native": 169},
                {"type": "set_ports", "ports": ["1/1/5"], "poe": False},
                {"type": "set_ports", "ports": ["1/1/5"], "disabled": True}):
        des = icx.clone(cur)
        plan.apply_action(des, act, CTX)
        b = plan.build(cur, des, sw)
        assert b["blocked"] and any("own connection" in f["title"] for f in b["findings"])
    des = icx.clone(cur)  # renaming it is fine
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/5"], "name": "Pi 5"}, CTX)
    assert not plan.build(cur, des, sw)["blocked"]


REAL_7150 = """ver 08.0.95
!
vlan 1 name DEFAULT-VLAN by port
 spanning-tree
!
vlan 21 name "Tenant 1" by port
 tagged ethe 1/3/2
 spanning-tree
!
vlan 169 by port
 tagged ethe 1/3/2
 untagged ethe 1/1/1 ethe 1/1/3 ethe 1/1/5 to 1/1/10
 multicast active
 multicast version 3
 multicast querier-address 169.254.1.11
 multicast static-group 224.0.1.129 count 4 ethe 1/1/1 ethe 1/1/3 ethe 1/1/5 to 1/1/10 ethe 1/3/2
!
end
"""


def test_vlan_names_quoted_and_unnamed():
    from avswitch import icx as _icx
    cur = _icx.parse_running_config(REAL_7150)
    assert cur["vlans"]["21"]["name"] == "Tenant 1"          # quotes are FastIron's, not the name's
    assert cur["vlans"]["169"]["name"] == ""
    # nothing changed -> no CLI at all (the unnamed VLAN isn't given a name)
    assert plan.flatten(plan.generate(cur, copy.deepcopy(cur))) == []
    des = copy.deepcopy(cur)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 169, "name": "Dante Pri"}, CTX)
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 21, "name": "Tenant one"}, CTX)
    lines = plan.flatten(plan.generate(cur, des))
    assert 'vlan 169 name "Dante Pri" by port' in lines and 'vlan 21 name "Tenant one" by port' in lines
    rb = plan.flatten(plan.generate(des, cur))
    assert not any("VLAN169" in ln for ln in rb)                # never invents a name
    assert 'vlan 21 name "Tenant 1" by port' in rb
    assert plan.build(cur, des, {})["rollback_notes"] and "169" in plan.build(cur, des, {})["rollback_notes"][0]
    # new VLAN without a name is created the way FastIron prints it
    plan.apply_action(des, {"type": "vlan_upsert", "vlan": 300}, CTX)
    assert "vlan 300 by port" in plan.flatten(plan.generate(cur, des))
    after, errs = sim.apply_lines(cur, plan.flatten(plan.generate(cur, des)))
    assert not errs and icx.switch_view(after) == icx.switch_view(des)
    # everything except naming the unnamed VLAN rolls back exactly
    des2 = copy.deepcopy(des)
    des2["vlans"]["169"]["name"] = "Dante Pri"
    cur2 = copy.deepcopy(cur)
    cur2["vlans"]["169"]["name"] = "Dante Pri"
    roundtrip(cur2, des2)


def test_poe_off_on_prioritised_port_verifies(tmp_path):
    # FastIron drops `inline power priority N` with `no inline power`; that must verify
    s = make_service(tmp_path)
    p = next(k for k, v in s.current["ports"].items() if k.startswith("1/1/") and k not in ("1/1/47", "1/1/48"))
    s.action({"type": "set_ports", "ports": [p], "poe_priority": 2})
    s.arm(); s.start_apply(s.build_plan()["hash"]); assert wait_job(s)["state"] == "done"; s.confirm()
    s.action({"type": "set_ports", "ports": [p], "poe": False})
    s.arm(); s.start_apply(s.build_plan()["hash"])
    job = wait_job(s)
    assert job["state"] == "done", job["log"]
    assert s.source.sw.m["ports"][p]["poe"] is False
    # manual rollback puts PoE and the priority back, and verifies
    s.rollback_pending()
    job = wait_job(s)
    assert any("Rollback verified" in l["msg"] for l in job["log"]), job["log"]
    assert s.source.sw.m["ports"][p]["poe_priority"] == 2


def test_startup_sync_tracking(tmp_path):
    s = make_service(tmp_path)
    assert s.startup["in_sync"] is True
    s.action({"type": "set_ports", "ports": ["1/1/30"], "native": 10, "tagged": [169]})
    s.arm(); s.start_apply(s.build_plan()["hash"]); assert wait_job(s)["state"] == "done"; s.confirm()
    s.refresh()
    assert s.startup["in_sync"] is False and s.startup["diff"]
    r = s.write_memory()
    assert r["startup"]["in_sync"] is True
    assert r["startup"]["last_saved"]["verified"] is True
