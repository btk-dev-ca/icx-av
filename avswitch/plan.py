"""Working-copy edits, AV profile enforcement, health checks and CLI generation.

generate(current, desired) returns the FastIron CLI that turns `current` into
`desired`. The rollback is simply generate(desired, current). Both are checked
in the tests by replaying them on the switch simulator (sim.py).
"""
from __future__ import annotations

import hashlib
import json

from . import icx
from . import catalog

# ------------------------------------------------------------------ edits --


class EditError(ValueError):
    pass


def _vlan(m, vid):
    vid = str(int(vid))
    if vid not in m["vlans"]:
        raise EditError(f"VLAN {vid} does not exist")
    return m["vlans"][vid]


def _ports(m, ports):
    out = []
    for p in ports:
        if p not in m["ports"]:
            raise EditError(f"Unknown port {p}")
        out.append(p)
    return out


def _clear_quirks(m, port):
    """A driver may flag membership the model can't express (`quirks`). Once
    the user sets the port's VLANs, the desired state is the clean one."""
    if m["ports"].get(port, {}).get("quirks"):
        m["ports"][port]["quirks"] = []


def set_native(m, port, vid):
    """Make `vid` the untagged VLAN of `port` (1 = default VLAN)."""
    _clear_quirks(m, port)
    vid = str(int(vid))
    if vid != "1":
        _vlan(m, vid)
    for k, v in m["vlans"].items():
        if port in v["untagged"] and k != vid:
            v["untagged"].remove(port)
        if k == vid and port in v["tagged"]:
            v["tagged"].remove(port)
    if vid != "1":
        v = m["vlans"][vid]
        if port not in v["untagged"]:
            v["untagged"] = icx.sort_ports(v["untagged"] + [port])


def set_tagged(m, port, vids):
    _clear_quirks(m, port)
    vids = {str(int(x)) for x in vids}
    native = str(icx.native_vlan(m, port))
    for k in vids:
        _vlan(m, k)
        if k == native:
            raise EditError(f"{port}: VLAN {k} is already its untagged VLAN")
        if k == "1":
            raise EditError("Tagging the default VLAN 1 is not supported here")
    for k, v in m["vlans"].items():
        if k in vids and port not in v["tagged"]:
            v["tagged"] = icx.sort_ports(v["tagged"] + [port])
        if k not in vids and port in v["tagged"]:
            v["tagged"].remove(port)


def apply_action(m, act, ctx):
    """Mutates working model `m`. ctx: {"settings": {...}, "protected": [...]}"""
    t = act.get("type")
    if t == "set_ports":
        ports = _ports(m, act.get("ports", []))
        for p in ports:
            port = m["ports"][p]
            if "native" in act and act["native"] is not None:
                set_native(m, p, act["native"])
            if "tagged" in act and act["tagged"] is not None:
                set_tagged(m, p, act["tagged"])
            if act.get("add_tagged"):
                cur = icx.port_membership(m)[p]["tagged"]
                set_tagged(m, p, set(cur) | {int(x) for x in act["add_tagged"]})
            if act.get("remove_tagged"):
                cur = icx.port_membership(m)[p]["tagged"]
                set_tagged(m, p, set(cur) - {int(x) for x in act["remove_tagged"]})
            if "name" in act and act["name"] is not None:
                port["name"] = _clean_name(act["name"]) if len(ports) == 1 else port["name"]
            for k in ("poe", "trust_dscp", "eee", "disabled"):
                if k in act and act[k] is not None:
                    port[k] = bool(act[k])
            if "poe_priority" in act:
                pr = act["poe_priority"]
                port["poe_priority"] = int(pr) if pr else None
    elif t == "poe_group":
        # turn PoE off/on for every port in a PoE priority group (ICX default is 3)
        pr = int(act["priority"])
        protected = set(ctx.get("protected", []))
        # front-panel ports only (1/1/x, or 1/0/x on some families); modules have no PoE
        hit = [p for p, port in m["ports"].items()
               if p.count("/") == 2 and p.split("/")[1] in ("0", "1")
               and port.get("poe_capable", True)]
        hit = [p for p in hit if (m["ports"][p]["poe_priority"] or 3) == pr and p not in protected]
        if not hit:
            raise EditError(f"No unprotected ports in PoE priority {pr}")
        for p in hit:
            m["ports"][p]["poe"] = bool(act.get("on"))
    elif t == "membership":
        # one cell of the VLAN x port matrix: state U | T | -
        vid, p, st = str(int(act["vlan"])), act["port"], act["state"]
        _vlan(m, vid)
        _ports(m, [p])
        mem = icx.port_membership(m)[p]
        tagged = set(mem["tagged"])
        if st == "U":
            tagged.discard(int(vid))
            set_tagged(m, p, tagged)
            set_native(m, p, vid)
        elif st == "T":
            if mem["native"] == int(vid):
                set_native(m, p, 1)
            set_tagged(m, p, tagged | {int(vid)})
        else:
            if mem["native"] == int(vid):
                set_native(m, p, 1)
            tagged.discard(int(vid))
            set_tagged(m, p, tagged)
    elif t == "vlan_upsert":
        vid = str(int(act["vlan"]))
        if not 1 <= int(vid) <= 4094:
            raise EditError("VLAN id must be 1-4094")
        v = m["vlans"].get(vid)
        if v is None:
            v = icx.new_vlan(_clean_name(act.get("name") or ""))
            m["vlans"][vid] = v
        if "name" in act and act["name"] is not None and vid != "1":
            v["name"] = _clean_name(act["name"])[:32] or v["name"]
        for k in ("querier", "static_auto", "fast_leave", "tracking"):
            if k in act and act[k] is not None:
                v[k] = bool(act[k])
        if "dante_net" in act:
            v["dante_net"] = act["dante_net"] or None
        if "mcast" in act:
            v["mcast"] = act["mcast"] or None
        if "mcast_version" in act:
            v["mcast_version"] = int(act["mcast_version"]) if act["mcast_version"] else None
        if "profile" in act and act["profile"] is not None:
            prof = catalog.get(act["profile"])
            if not prof:
                raise EditError("Unknown profile")
            if prof.get("unsupported"):
                raise EditError(prof["about"])
            v["profile"] = act["profile"]
            v["enforce"] = act["profile"] != "none"
    elif t == "vlan_delete":
        vid = str(int(act["vlan"]))
        if vid == "1":
            raise EditError("VLAN 1 cannot be deleted")
        v = _vlan(m, vid)
        if v.get("ve"):
            raise EditError(f"VLAN {vid} has router-interface ve {v['ve']}; remove that by hand first")
        del m["vlans"][vid]
    elif t == "static_groups":
        v = _vlan(m, act["vlan"])
        groups = []
        for g in act.get("groups", []):
            grp = str(g["group"]).strip()
            parts = grp.split(".")
            if len(parts) != 4 or not all(x.isdigit() and 0 <= int(x) <= 255 for x in parts) \
                    or not 224 <= int(parts[0]) <= 239:
                raise EditError(f"{grp} is not a multicast group address")
            ports = icx.sort_ports(_ports(m, g.get("ports") or []))
            groups.append({"group": grp, "count": max(1, int(g.get("count") or 1)),
                           "ports": ports})
        v["static_groups"] = groups
        if "static_auto" in act:
            v["static_auto"] = bool(act["static_auto"])
    elif t == "globals":
        g = m["globals"]
        for k in ("qos_mechanism",):
            if act.get(k):
                if act[k] not in ("weighted", "strict", "mixed-sp-wrr"):
                    raise EditError("qos mechanism must be weighted, strict or mixed-sp-wrr")
                g[k] = act[k]
        for k in ("query_interval", "max_response", "mcast_version"):
            if k in act:
                g[k] = int(act[k]) if act[k] else None
        if "mcast" in act:
            g["mcast"] = act["mcast"] or None
        if "qos_auto" in act:
            g["qos_auto"] = bool(act["qos_auto"])
        if "dscp_map" in act and act["dscp_map"] is not None:
            g["dscp_map"] = {str(int(d)): int(p) for d, p in act["dscp_map"].items()
                             if int(p) != int(d) >> 3}
    else:
        raise EditError(f"Unknown action {t}")
    conform(m, ctx.get("settings", {}))
    return m


def _clean_name(s):
    s = "".join(ch for ch in str(s) if ch.isprintable() and ch not in '"\\?')
    return s.strip()[:60]


# ---------------------------------------------------------------- conform --

def conform(m, settings):
    """Enforce AV profiles on VLANs where the user applied one. Idempotent."""
    profs = catalog.all_profiles()
    enforced = {vid: v for vid, v in m["vlans"].items()
                if v.get("enforce") and v.get("profile") in profs}
    trust_ports, eee_off_ports = set(), set()
    ext = {str(x) for x in settings.get("external_querier_vlans", [])}
    for vid, v in enforced.items():
        prof = profs[v["profile"]]
        ig = prof.get("igmp") or {}
        snoop = ig.get("snooping", "unmanaged")
        if snoop == "querier":
            v["mcast"] = "active" if (v.get("querier", True) and vid not in ext) else "passive"
        elif snoop == "passive":
            v["mcast"] = "passive"
        elif snoop == "off":
            v["mcast"] = None
        if snoop in ("querier", "passive"):
            if ig.get("version"):
                v["mcast_version"] = int(ig["version"])
            fl = catalog.fast_leave_mode(ig.get("fast_leave"))
            v["tracking"] = fl == "tracking"
            v["fast_leave"] = fl == "v2" and not fast_leave_v2_unsafe(v, settings)
        members = icx.vlan_members(v)
        st = prof.get("static") or {}
        smode = st.get("mode", "follow")
        if smode == "follow":
            v["static_auto"] = True
        elif smode == "list":
            v["static_groups"] = [{"group": g["group"], "count": int(g.get("count") or 1), "ports": []}
                                  for g in st.get("groups", [])]
            v["static_auto"] = True
        elif smode == "none":
            v["static_groups"] = []
            v["static_auto"] = False
        if prof["ports"].get("trust_dscp"):
            trust_ports.update(members)
        if prof["ports"].get("eee_off"):
            eee_off_ports.update(members)
    for p in trust_ports:
        if p in m["ports"]:
            m["ports"][p]["trust_dscp"] = True
    for p in eee_off_ports:
        if p in m["ports"]:
            m["ports"][p]["eee"] = False
    # static groups follow VLAN membership
    for vid, v in m["vlans"].items():
        members = icx.vlan_members(v)
        if v.get("static_auto"):
            for sg in v["static_groups"]:
                sg["ports"] = [p for p in members if icx.PORT_RE.match(p)]
        elif vid != "1" and v["static_groups"]:
            # manual groups: a port that leaves the VLAN leaves its groups too,
            # as FastIron does it by itself ("... are not in VLn, removed")
            mem = set(members)
            for sg in v["static_groups"]:
                sg["ports"] = [p for p in sg["ports"] if p in mem]
            v["static_groups"] = [sg for sg in v["static_groups"] if sg["ports"]]
    # switch-global QoS from the profiles in use
    g = m["globals"]
    if g.get("qos_auto") and enforced:
        dmap, floor = {}, 8
        for v in enforced.values():
            prof = profs[v["profile"]]
            for r in prof["qos"]:
                d, pr = int(r["dscp"]), int(r["priority"])
                dmap[d] = max(dmap.get(d, 0), pr)
            floor = min(floor, catalog.strict_floor(prof))
        if dmap:
            newmap = dict(g["dscp_map"])
            for d, pr in dmap.items():
                if pr == d >> 3:
                    newmap.pop(str(d), None)
                else:
                    newmap[str(d)] = pr
            g["dscp_map"] = newmap
            if floor < 8:
                g["qos_mechanism"] = "strict" if floor < 6 else "mixed-sp-wrr"
        if any(profs[v["profile"]]["igmp"].get("snooping") == "querier" and v.get("mcast") == "active"
               for v in enforced.values()):
            qi = settings.get("query_interval")
            if qi:
                g["query_interval"] = int(qi)
    return m


def fast_leave_v2_unsafe(v, settings):
    """FastIron: with fast-leave-v2 no port in the VLAN may have several hosts, and the
    querier must not use it when receivers sit behind another switch. So skip it on a
    querier VLAN that has an uplink or any tagged (trunk) member."""
    if v.get("mcast") != "active":
        return False
    up = set(settings.get("uplink_ports") or [])
    return bool(v["tagged"]) or bool(up & set(icx.vlan_members(v)))


# ------------------------------------------------------------------- lint --

def lint(m, sw):
    """Health findings. sw = switch settings from config.toml.
    Each finding: {id, level: block|warn|info, title, detail, fix: action|None}"""
    out = []
    mem = icx.port_membership(m)
    g = m["globals"]
    router_ports = set(sw.get("router_ports", []))
    wifi_ports = set(sw.get("wifi_ports", []))
    ext_q = {str(k) for k in sw.get("external_querier_vlans", [])}

    def add(id_, level, title, detail, fix=None):
        out.append({"id": id_, "level": level, "title": title, "detail": detail, "fix": fix})

    for key, label in (("protected_ports", "Protected"), ("uplink_ports", "Uplink"),
                       ("router_ports", "Router"), ("wifi_ports", "Wi-Fi AP")):
        missing = [p for p in sw.get(key, []) or [] if p not in m["ports"]]
        if missing:
            ex = next(iter(icx.sort_ports(list(m["ports"]))), "")
            add(f"noport-{key}", "warn", f"{label} port {', '.join(missing)} doesn't exist on this switch",
                f"Check the port numbers in Settings (this switch's ports look like {ex})."
                + (" Until then those ports are NOT protected." if key == "protected_ports" else ""))

    # structural errors
    seen = {}
    for vid, v in m["vlans"].items():
        if vid == "1":
            continue
        for p in v["untagged"]:
            if p in seen:
                add(f"dup-untagged-{p}", "block", f"{p} is untagged in two VLANs",
                    f"VLAN {seen[p]} and {vid}. FastIron allows one untagged VLAN per port.")
            seen[p] = vid
        for p in v["tagged"]:
            if p in v["untagged"]:
                add(f"tag-and-untag-{vid}-{p}", "block", f"{p} is both tagged and untagged in VLAN {vid}", "")

    profs = catalog.all_profiles()
    lx = catalog.LIGHTING_PROFILES
    av_vlans = {vid: v for vid, v in m["vlans"].items()
                if catalog.is_av(profs.get(v.get("profile"))) or _looks_dante(v)
                or v.get("profile") in lx}
    for vid, v in sorted(av_vlans.items(), key=lambda x: int(x[0])):
        label = f"VLAN {vid} ({v['name']})" if v['name'] else f"VLAN {vid}"
        prof = v.get("profile") if (catalog.is_av(profs.get(v.get("profile")))
                                    or v.get("profile") in lx) else "dante"
        lighting = prof in lx
        wants_querier = profs.get(prof, {}).get("igmp", {}).get("snooping") == "querier"
        if prof == "sacn" and (v.get("dante_net") or _looks_dante(v)):
            add(f"sacn-dante-{vid}", "warn", f"{label} mixes sACN with Dante",
                "sACN universes use 239.255.0.0/16, the same range as Dante multicast, so the two "
                "collide on one VLAN. Give lighting its own VLAN.")
        if v.get("profile") in (None, "none") and _looks_dante(v):
            add(f"profile-{vid}", "info", f"{label} looks like a Dante VLAN but has no AV profile",
                "Apply the Dante profile so the tool keeps its QoS, IGMP and EEE settings right.",
                {"type": "vlan_upsert", "vlan": int(vid), "profile": "dante"})
        mode = v["mcast"] or g["mcast"]
        if not mode:
            add(f"snoop-{vid}", "warn", f"IGMP snooping is off on {label}",
                "Multicast (PTP, mDNS, multicast flows) floods every port in the VLAN.",
                {"type": "vlan_upsert", "vlan": int(vid), "profile": prof})
        elif mode == "passive" and vid not in ext_q and wants_querier:
            add(f"querier-{vid}", "warn", f"No IGMP querier on {label}",
                ("ETC: one querier per lighting network. Without it, sACN nodes lose their "
                 "group memberships and stop receiving after a few minutes." if lighting else
                 "Audinate: one querier per VLAN. With snooping on and no querier, group "
                 "memberships age out and multicast stops or floods. That is usually why "
                 "static groups get added by hand."),
                {"type": "vlan_upsert", "vlan": int(vid), "profile": prof, "querier": True})
        if v["static_groups"]:
            members = set(icx.vlan_members(v))
            for sg in v["static_groups"]:
                missing = sorted(members - set(sg["ports"]), key=icx.port_key)
                extra = sorted(set(sg["ports"]) - members, key=icx.port_key)
                if missing or extra:
                    add(f"sg-stale-{vid}-{sg['group']}", "warn",
                        f"Static group {sg['group']} on {label} doesn't match the VLAN's ports",
                        (f"Not on: {', '.join(missing)}. " if missing else "") +
                        (f"Not VLAN members: {', '.join(extra)}." if extra else ""),
                        {"type": "static_groups", "vlan": int(vid), "static_auto": True,
                         "groups": [{"group": s["group"], "count": s["count"],
                                     "ports": list(members)} for s in v["static_groups"]]})
            if (mode == "active" or vid in ext_q) and \
                    (profs.get(prof) or {}).get("static", {}).get("mode", "follow") not in ("list", "follow"):
                add(f"sg-unneeded-{vid}", "info", f"{label} has a querier and static groups",
                    "With a working querier, Dante devices join their groups themselves. "
                    "Static groups can usually be removed (test a flow after).",
                    {"type": "static_groups", "vlan": int(vid), "groups": [], "static_auto": False})
        members = icx.vlan_members(v)
        if profs[prof]["ports"].get("trust_dscp"):
            nt = [p for p in members if p in m["ports"] and not m["ports"][p]["trust_dscp"]]
            if nt:
                add(f"trust-{vid}", "warn", f"{len(nt)} port(s) in {label} don't trust DSCP",
                    "ICX trusts 802.1p by default. Dante marks DSCP only, so without "
                    "'trust dscp' PTP and audio land in queue 0. Ports: " + _plist(nt),
                    {"type": "set_ports", "ports": nt, "trust_dscp": True})
        ee = [p for p in members if p in m["ports"] and m["ports"][p]["eee"]]
        if ee:
            add(f"eee-{vid}", "warn", f"EEE is on for {len(ee)} port(s) in {label}",
                ("ETC and ENTTEC: EEE power-state changes add jitter to DMX data. Ports: " if lighting
                 else "Audinate: EEE causes poor sync and dropouts. Ports: ") + _plist(ee),
                {"type": "set_ports", "ports": ee, "eee": False})
        rp = [p for p in members if p in router_ports]
        if rp:
            add(f"router-{vid}", "warn", f"{label} is carried to a router port",
                ("ETC: keep the lighting network separate from the facility network; "
                 "routing and broadcast/multicast to the router don't belong there." if lighting else
                 "AV multicast should stay off the router: it floods the uplink and the router "
                 "gains nothing from it.") + " Router ports are set per switch in Settings. Ports: " + _plist(rp),
                {"type": "set_ports", "ports": rp, "remove_tagged": [int(vid)]})
        wp = [p for p in members if p in wifi_ports or
              (m["ports"].get(p, {}).get("name", "").upper().startswith("AP"))]
        if wp:
            add(f"wifi-{vid}", "warn", f"{label} is tagged to Wi-Fi APs",
                ("Lighting data over Wi-Fi drops frames, and the AP uplinks get every "
                 "broadcast and flooded universe. Ports: " if lighting else
                 "Dante can't run over Wi-Fi, and the AP uplinks get every flooded Dante "
                 "multicast. Ports: ") + _plist(wp),
                {"type": "set_ports", "ports": wp, "remove_tagged": [int(vid)]})
    # QoS (only VLANs that rely on strict queues, i.e. Dante-style audio)
    if any(profs.get(v.get("profile"), {}).get("qos") or _looks_dante(v) for v in av_vlans.values()):
        mech = g["qos_mechanism"]
        d46 = int(g["dscp_map"].get("46", 5))
        d56 = int(g["dscp_map"].get("56", 7))
        if mech == "weighted":
            add("qos-wrr", "warn", "QoS scheduler is weighted round robin (default)",
                "Dante needs strict priority for PTP and audio.",
                {"type": "globals", "qos_auto": True})
        elif mech == "mixed-sp-wrr" and d46 < 6:
            add("qos-ef", "warn", "Dante audio (EF/46) is not in a strict queue",
                f"DSCP 46 maps to priority {d46}; mixed-sp-wrr only makes 6 and 7 strict.",
                {"type": "globals", "qos_auto": True})
        if d56 < d46:
            add("qos-order", "warn", "PTP (CS7/56) is below audio (EF/46)",
                "Audinate requires PTP above audio.", {"type": "globals", "qos_auto": True})
        if m["globals"]["query_interval"] and m["globals"]["query_interval"] > 125:
            add("qi", "info", "IGMP query interval is long",
                "Audinate: query intervals should be short.", None)
    # switch-wide settings the profiles can't set per VLAN
    flags = icx.global_flags(m)
    used = {vid: v.get("profile") for vid, v in m["vlans"].items() if v.get("profile")}
    vids = lambda ids: ", ".join(sorted((k for k, pid in used.items() if pid in ids), key=int))
    if flags["flood_unregistered"] and vids(catalog.VIDEO_PROFILES):
        add("flood-unreg", "warn", "Unregistered multicast is flooded switch-wide",
            "'ip multicast flood-unregistered' is on. A video stream nobody has joined yet goes to "
            f"every port in its VLAN (video VLANs: {vids(catalog.VIDEO_PROFILES)}). It also hides a "
            "broken querier. Dante VLANs that rely on static groups may need it, so the app "
            "doesn't change it: remove it from the CLI once the querier is proven.")
    if flags["jumbo"] and vids(catalog.NO_JUMBO_PROFILES):
        add("jumbo", "warn", "Jumbo frames are on",
            "Q-SYS, AES67 and NDI ask for jumbo frames off (VLANs: "
            f"{vids(catalog.NO_JUMBO_PROFILES)}). Jumbo is switch-wide on ICX and needs a reload, "
            "so the app doesn't change it.")
    for vid, v in sorted(m["vlans"].items(), key=lambda x: int(x[0])):
        prof = profs.get(v.get("profile")) or {}
        if v.get("enforce") and catalog.fast_leave_mode((prof.get("igmp") or {}).get("fast_leave")) == "v2" \
                and fast_leave_v2_unsafe(v, {"uplink_ports": sw.get("uplink_ports", [])}):
            add(f"fl-skip-{vid}", "info", f"Fast leave left off on VLAN {vid}",
                "This switch is a querier for the VLAN and the VLAN has a trunk or uplink port. "
                "FastIron's fast-leave-v2 drops a group from a port on the first leave, which would "
                "cut receivers behind the other switch. It is applied only on VLANs without trunks, or "
                "on a switch that isn't a querier for the VLAN.")
    # Dante primary and secondary on one port
    pri = [vid for vid, v in m["vlans"].items() if v.get("dante_net") == "primary"]
    sec = [vid for vid, v in m["vlans"].items() if v.get("dante_net") == "secondary"]
    if pri and sec:
        both = []
        for p, mm in mem.items():
            vs = {str(mm["native"])} | {str(x) for x in mm["tagged"]}
            if vs & set(pri) and vs & set(sec) and p not in sw.get("uplink_ports", []):
                both.append(p)
        if both:
            add("redund", "info", f"{len(both)} port(s) carry both Dante primary and secondary",
                "Fine for an inter-switch trunk (list those as uplink_ports), but on an "
                "endpoint it defeats redundancy. Ports: " + _plist(both))
    return out


def _looks_dante(v):
    return "dante" in (v.get("name") or "").lower()


def _plist(ports):
    return icx.render_port_list(ports).replace("ethe ", "") or "—"


# ------------------------------------------------------------- protection --

def protection_findings(cur, des, sw):
    """Blocks changes that could cut the tool off from the switch."""
    out = []
    prot = [p for p in list(sw.get("protected_ports", [])) + list(sw.get("auto_protected", []))
            if p in cur["ports"]]
    mv = str(sw.get("mgmt_vlan", "")) if sw.get("mgmt_vlan") else None
    cm, dm = icx.port_membership(cur), icx.port_membership(des)
    for p in prot:
        a, b = cur["ports"][p], des["ports"][p]
        if cm.get(p) != dm.get(p) or a["disabled"] != b["disabled"] or \
                ((a["poe"] is not False) and b["poe"] is False):
            mine = p in sw.get("auto_protected", [])
            out.append({"id": f"prot-{p}", "level": "block",
                        "title": f"{p} is a protected port" + (" (this app's own connection)" if mine else ""),
                        "detail": ("This app reaches the switch through this port. Changing its VLANs, "
                                   "shutting it or cutting its PoE would cut the app off mid-change."
                                   if mine else
                                   "This port carries the path to the switch's management address. "
                                   "Change it from the console, not from here."),
                        "fix": None})
    if mv and mv in cur["vlans"] and mv not in des["vlans"]:
        out.append({"id": "prot-mgmt-vlan", "level": "block",
                    "title": f"Management VLAN {mv} would be deleted", "detail": "", "fix": None})
    return out


# -------------------------------------------------------------- generate --

def generate(cur, des, fw=None):
    """FastIron CLI (config mode, no 'configure terminal'/'end') with comments.
    Returns list of (section, [lines])."""
    fw = fw or icx.fw_tuple(cur.get("version"))
    secs = []
    cg, dg = cur["globals"], des["globals"]

    # --- 1. global QoS / multicast
    lines = []
    if cg["qos_mechanism"] != dg["qos_mechanism"]:
        lines.append(f"qos mechanism {dg['qos_mechanism']}")
    dscps = sorted({int(k) for k in list(cg["dscp_map"]) + list(dg["dscp_map"])})
    changes = {}
    for d in dscps:
        a = int(cg["dscp_map"].get(str(d), d >> 3))
        b = int(dg["dscp_map"].get(str(d), d >> 3))
        if a != b:
            changes.setdefault(b, []).append(d)
    for pr in sorted(changes, reverse=True):
        lines.append(f"qos-tos map dscp-priority {' '.join(map(str, changes[pr]))} to {pr}")
    if cg["mcast"] != dg["mcast"]:
        lines.append(f"ip multicast {dg['mcast']}" if dg["mcast"] else f"no ip multicast {cg['mcast']}")
    for key, kw in (("mcast_version", "version"), ("query_interval", "query-interval"),
                    ("max_response", "max-response-time")):
        if cg[key] != dg[key]:
            lines.append(f"ip multicast {kw} {dg[key]}" if dg[key] else f"no ip multicast {kw} {cg[key]}")
    if lines:
        secs.append(("Global QoS and IGMP", lines))

    # --- 2. VLAN removals first (a port must leave its old untagged VLAN
    #        before it can join a new one)
    lines = []
    # FastIron strips a port from the VLAN's static groups when it leaves the
    # VLAN ("Warning! multicast static-group ethe X are not in VLn, removed"),
    # even if it comes straight back (untagged -> tagged). A group that should
    # stay as it is is therefore removed whole while all its ports are still
    # members, and re-added after the ports are back (section 3).
    readd = {}
    for vid in sorted(cur["vlans"], key=int):
        a = cur["vlans"][vid]
        # a VLAN that is going away gives up its ports here too, so they are
        # free to join their new VLAN before the 'no vlan' at the end
        b = des["vlans"].get(vid) or {"untagged": [], "tagged": [], "static_groups": []}
        body = []
        gone_u = [p for p in a["untagged"] if p not in b["untagged"]] if vid != "1" else []
        gone_t = [p for p in a["tagged"] if p not in b["tagged"]]
        leaving = set(gone_u) | set(gone_t)
        bsg = {_sgkey(s) for s in b["static_groups"]}
        for sg in a["static_groups"]:
            if _sgkey(sg) not in bsg:
                body.append("no " + icx.render_static_group(sg))
            elif leaving & set(sg["ports"]):
                body.append("no " + icx.render_static_group(sg))
                readd.setdefault(vid, set()).add(_sgkey(sg))
        if vid != "1":
            for chunk in icx.chunk_port_list(gone_u):
                body.append(f"no untagged {chunk}")
        for chunk in icx.chunk_port_list(gone_t):
            body.append(f"no tagged {chunk}")
        if body:
            lines.append(f"vlan {vid}")
            lines.extend(" " + x for x in body)
            lines.append(" exit")
    if lines:
        secs.append(("Remove ports and stale static groups", lines))

    # dual-mode must be dropped before a port leaves its native VLAN on old FW
    if fw < (8, 0, 90):
        lines = []
        for p in icx.sort_ports(set(cur["ports"]) & set(des["ports"])):
            if cur["ports"][p]["dual_mode"] and not des["ports"][p]["dual_mode"]:
                lines += [f"interface ethernet {p}", " no dual-mode", " exit"]
        if lines:
            secs.append(("Drop dual-mode", lines))

    # --- 3. VLAN create / add
    lines = []
    for vid in sorted(des["vlans"], key=int):
        b = des["vlans"][vid]
        a = cur["vlans"].get(vid)
        body = []
        header = f"vlan {vid}"
        if a is None:
            header = icx.vlan_header(vid, b["name"])
        elif a["name"] != b["name"] and vid != "1" and b["name"]:
            header = icx.vlan_header(vid, b["name"])
        # a name can be set or changed but not removed: there is no verified FastIron
        # command for that, so going back to "no name" keeps the current name.
        a = a or icx.new_vlan()
        new_t = [p for p in b["tagged"] if p not in a["tagged"]]
        for chunk in icx.chunk_port_list(new_t):
            body.append(f"tagged {chunk}")
        if vid != "1":
            new_u = [p for p in b["untagged"] if p not in a["untagged"]]
            for chunk in icx.chunk_port_list(new_u):
                body.append(f"untagged {chunk}")
        if a["mcast"] != b["mcast"]:
            body.append(f"multicast {b['mcast']}" if b["mcast"] else f"no multicast {a['mcast']}")
        if a["mcast_version"] != b["mcast_version"]:
            body.append(f"multicast version {b['mcast_version']}" if b["mcast_version"]
                        else f"no multicast version {a['mcast_version']}")
        if bool(a["fast_leave"]) != bool(b["fast_leave"]):
            body.append("multicast fast-leave-v2" if b["fast_leave"] else "no multicast fast-leave-v2")
        if bool(a.get("tracking")) != bool(b.get("tracking")):
            body.append("multicast tracking" if b.get("tracking") else "no multicast tracking")
        asg = {_sgkey(s) for s in a["static_groups"]} - readd.get(vid, set())
        for sg in b["static_groups"]:
            if _sgkey(sg) not in asg and sg["ports"]:
                body.append(icx.render_static_group(sg))
        if body or header != f"vlan {vid}":
            lines.append(header)
            lines.extend(" " + x for x in body)
            lines.append(" exit")
    if lines:
        secs.append(("Create VLANs, add ports, IGMP per VLAN", lines))

    # --- 4. per-port settings
    lines = []
    for p in icx.sort_ports(des["ports"]):
        a = cur["ports"].get(p) or icx.new_port()
        b = des["ports"][p]
        body = []
        if a["name"] != b["name"]:
            body.append(f"port-name {b['name']}" if b["name"] else "no port-name")
        if fw < (8, 0, 90) and a["dual_mode"] != b["dual_mode"] and b["dual_mode"]:
            body.append(f"dual-mode {b['dual_mode']}")
        # None = factory default, which is PoE on for a PoE port
        if (a["poe"] is not False) != (b["poe"] is not False):
            body.append("no inline power" if b["poe"] is False else "inline power")
        if a["poe_priority"] != b["poe_priority"]:
            body.append(f"inline power priority {b['poe_priority']}" if b["poe_priority"]
                        else "no inline power priority " + str(a["poe_priority"]))
        if a["trust_dscp"] != b["trust_dscp"]:
            body.append("trust dscp" if b["trust_dscp"] else "no trust dscp")
        if a["eee"] != b["eee"]:
            body.append("eee" if b["eee"] else "no eee")
        if a["disabled"] != b["disabled"]:
            body.append("disable" if b["disabled"] else "enable")
        if body:
            lines.append(f"interface ethernet {p}")
            lines.extend(" " + x for x in body)
            lines.append(" exit")
    if lines:
        secs.append(("Port settings", lines))

    # --- 5. VLAN deletions last
    lines = [f"no vlan {vid}" for vid in sorted(set(cur["vlans"]) - set(des["vlans"]), key=int)
             if vid != "1"]
    if lines:
        secs.append(("Delete VLANs", lines))
    return secs


def _sgkey(sg):
    return (sg["group"], int(sg.get("count") or 1), tuple(icx.sort_ports(sg["ports"])))


def flatten(secs):
    return [ln for _, lines in secs for ln in lines]


def plan_text(secs, title="", configure="configure terminal"):
    out = []
    if title:
        out.append(f"! {title}")
    out.append(configure)
    for name, lines in secs:
        out.append(f"! --- {name}")
        out.extend(lines)
    out.append("end")
    return "\n".join(out) + "\n"


def plan_hash(cur, des):
    blob = json.dumps([icx.switch_view(cur), icx.switch_view(des)], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def build(cur, des, sw, drv=None):
    """Everything the Changes tab needs."""
    gen = drv.generate if drv else generate
    secs = gen(cur, des)
    rb = gen(des, cur)
    _cfg = getattr(drv, "configure_cmd", None) or "configure terminal"
    findings = protection_findings(cur, des, sw) + lint(des, sw)
    if drv is not None and hasattr(drv, "findings"):
        findings += drv.findings(cur, des, sw)
    return {
        "sections": [{"name": n, "lines": ls} for n, ls in secs],
        "text": plan_text(secs, "Generated by ICX AV Manager", _cfg) if secs else "",
        "driver": drv.id if drv else "icx",
        "rollback": plan_text(rb, "Rollback", _cfg) if rb else "",
        "rollback_notes": [f"VLAN {vid}: the rollback keeps the new name \"{des['vlans'][vid]['name']}\". "
                           "FastIron has no verified command to remove a VLAN name, so it can't go back to unnamed."
                           for vid in sorted(des["vlans"], key=int) if not drv or drv.id == "icx"
                           if vid in cur["vlans"] and vid != "1" and not cur["vlans"][vid]["name"]
                           and des["vlans"][vid]["name"]],
        "count": len(flatten(secs)),
        "hash": plan_hash(cur, des),
        "findings": findings,
        "blocked": any(f["level"] == "block" for f in findings),
    }
