"""A port that leaves a VLAN and comes back (untagged -> tagged) keeps its static groups.

Real FastIron 09.0.10 (7150, 2026-12-07): 'no untagged ethe 1/1/10' printed
'Warning! multicast static-group ethe 1/1/10 are not in VL169, removed', the plan
didn't re-add it, verify failed and the push rolled back."""
from avswitch import icx, plan, sim
from tests.test_core import load, roundtrip, CTX


def test_untagged_to_tagged_trunk_keeps_static_groups():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/33"], "native": 1,
                            "tagged": [10, 169]}, CTX)
    v = des["vlans"]["169"]
    assert "1/1/33" in v["tagged"] and "1/1/33" not in v["untagged"]
    assert all("1/1/33" in sg["ports"] for sg in v["static_groups"])
    fwd = roundtrip(cur, des)
    i_no = fwd.index(" no untagged ethe 1/1/33")
    removes = [i for i, ln in enumerate(fwd) if ln.startswith(" no multicast static-group")]
    adds = [i for i, ln in enumerate(fwd) if ln.startswith(" multicast static-group")]
    assert removes and all(i < i_no for i in removes)
    assert adds and all(i > i_no for i in adds)


def test_sim_strips_static_group_port_like_fastiron():
    cur = load()
    after, errs = sim.apply_lines(cur, ["vlan 169", " no untagged ethe 1/1/33", " exit"])
    assert not errs
    assert all("1/1/33" not in sg["ports"] for sg in after["vlans"]["169"]["static_groups"])


def test_tagged_port_leaving_keeps_other_ports_groups():
    cur = load()
    des = icx.clone(cur)
    plan.apply_action(des, {"type": "set_ports", "ports": ["1/1/34"], "native": 10}, CTX)
    roundtrip(cur, des)
