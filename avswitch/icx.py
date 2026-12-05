"""Ruckus ICX (FastIron 08.0.9x / 09.0.x) running-config model, parser and renderer.

The model is plain JSON-able dicts so it can travel to the browser unchanged.

model = {
  "hostname": str, "version": str, "model": str,
  "modules": {"1/1": 48, "1/2": 4, ...},          # unit/module -> port count
  "ports":   {"1/1/1": PORT, ...},
  "vlans":   {"10": VLAN, ...},                    # keys are strings (JSON)
  "globals": GLOBALS,
  "extra":   [unparsed top-level lines]            # kept for the simulator only
}
"""
from __future__ import annotations

import copy
import re

PORT_RE = re.compile(r"^(\d+)/(\d+)/(\d+)$")

# Known module names -> port count (anything else falls back to a regex)
MODULE_PORTS = {
    "icx7450-48p-poe-port-management-module": 48,
    "icx7450-48-port-management-module": 48,
    "icx7450-24p-poe-port-management-module": 24,
    "icx7150-12p-poe-port-management-module": 12,
    "icx7150-2-copper-port-2g-module": 2,
    "icx7150-2-sfp-plus-port-20g-module": 2,
}

# Fallback port layouts when the config has no "stack unit" block
MODEL_LAYOUTS = {
    "ICX7450-48P": {"1/1": 48, "1/2": 4, "1/3": 4, "1/4": 4},
    "ICX7450-24P": {"1/1": 24, "1/2": 4, "1/3": 4, "1/4": 4},
    "ICX7150-12P": {"1/1": 12, "1/2": 2, "1/3": 2},
    "ICX7150-24P": {"1/1": 24, "1/2": 2, "1/3": 4},
    "ICX7150-48P": {"1/1": 48, "1/2": 2, "1/3": 4},
}


def new_port():
    return {
        "name": "",
        "poe": None,            # None = default (not in config), True/False explicit
        "poe_priority": None,   # 1..3
        "trust_dscp": False,
        "eee": False,
        "disabled": False,
        "dual_mode": None,      # only for firmware < 08.0.90
        "extra": [],
    }


def unquote_name(s):
    """FastIron prints names with spaces in double quotes: vlan 21 name "Tenant 1" by port"""
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        s = s[1:-1]
    return s


def name_arg(name):
    return f'"{name}"' if any(c.isspace() for c in name) else name


def vlan_header(vid, name):
    """FastIron's own form: an unnamed VLAN is just 'vlan N by port'."""
    vid = str(vid)
    if vid == "1" and not name:
        name = "DEFAULT-VLAN"
    return f"vlan {vid} name {name_arg(name)} by port" if name else f"vlan {vid} by port"


def new_vlan(name=""):
    return {
        "name": name,
        "untagged": [],
        "tagged": [],
        "mcast": None,          # None (follow global) | "passive" | "active"
        "mcast_version": None,  # None | 2 | 3
        "fast_leave": False,    # multicast fast-leave-v2 (IGMPv2, one host per port)
        "tracking": False,      # multicast tracking (IGMPv3 per-host tracking + fast leave)
        "static_groups": [],    # [{"group": "224.0.1.129", "count": 1, "ports": [...]}]
        "ve": None,
        "extra": [],
        # ---- intent (not on the switch; stored by the app) ----
        "profile": "none",
        "enforce": False,
        "querier": True,
        "static_auto": False,
        "dante_net": None,
    }


def new_globals():
    return {
        "mcast": None,            # ip multicast active|passive
        "mcast_version": None,    # ip multicast version 2|3
        "query_interval": None,   # ip multicast query-interval N
        "max_response": None,     # ip multicast max-response-time N
        "qos_mechanism": "weighted",  # FastIron default is WRR
        "dscp_map": {},           # {"46": 6} only non-default entries
        "qos_auto": True,         # intent: derive QoS from AV profiles
    }


def new_model():
    return {"hostname": "", "version": "", "model": "", "modules": {},
            "ports": {}, "vlans": {}, "globals": new_globals(), "extra": []}


# ---------------------------------------------------------------- ports ----

def port_key(p):
    m = PORT_RE.match(p)
    if not m:
        return (999, 999, 999, p)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), "")


def sort_ports(ports):
    return sorted(set(ports), key=port_key)


def parse_port_list(tokens):
    """['ethe','1/1/9','to','1/1/12','ethernet','1/3/1','lag','1'] -> ports."""
    out = []
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i].lower()
        if t in ("ethe", "ethernet", "eth", "e") and i + 1 < n:
            a = tokens[i + 1]
            if i + 3 < n and tokens[i + 2].lower() == "to":
                b = tokens[i + 3]
                out.extend(expand_range(a, b))
                i += 4
            else:
                out.append(a)
                i += 2
        elif t == "lag" and i + 1 < n:
            a = tokens[i + 1]
            if i + 3 < n and tokens[i + 2].lower() == "to":
                for k in range(int(a), int(tokens[i + 3]) + 1):
                    out.append(f"lag{k}")
                i += 4
            else:
                out.append(f"lag{a}")
                i += 2
        elif PORT_RE.match(tokens[i]):
            # bare port (some show outputs)
            if i + 2 < n and tokens[i + 1].lower() == "to":
                out.extend(expand_range(tokens[i], tokens[i + 2]))
                i += 3
            else:
                out.append(tokens[i])
                i += 1
        else:
            i += 1
    return out


def expand_range(a, b):
    ma, mb = PORT_RE.match(a), PORT_RE.match(b)
    if not ma or not mb:
        return [a, b]
    ua, sa, pa = map(int, ma.groups())
    ub, sb, pb = map(int, mb.groups())
    if (ua, sa) != (ub, sb):
        # FastIron never renders cross-module ranges; be safe anyway
        return [a, b]
    return [f"{ua}/{sa}/{k}" for k in range(min(pa, pb), max(pa, pb) + 1)]


def render_port_list(ports):
    """Compress to FastIron syntax: 'ethe 1/1/33 to 1/1/36 ethe 1/1/40 lag 1'."""
    eths = [p for p in ports if PORT_RE.match(p)]
    lags = sorted({int(p[3:]) for p in ports if p.startswith("lag")})
    parts = []
    eths = sort_ports(eths)
    i = 0
    while i < len(eths):
        u, s, p = map(int, PORT_RE.match(eths[i]).groups())
        j = i
        while j + 1 < len(eths):
            u2, s2, p2 = map(int, PORT_RE.match(eths[j + 1]).groups())
            if (u2, s2) == (u, s) and p2 == p + (j + 1 - i):
                j += 1
            else:
                break
        if j > i:
            parts.append(f"ethe {eths[i]} to {eths[j]}")
        else:
            parts.append(f"ethe {eths[i]}")
        i = j + 1
    for k in lags:
        parts.append(f"lag {k}")
    return " ".join(parts)


def chunk_port_list(ports, per_line=12):
    """FastIron accepts long lines, but keep generated lines readable."""
    ports = sort_ports(ports)
    rendered = render_port_list(ports)
    if not rendered:
        return []
    # split on 'ethe '/'lag ' groups
    groups = re.findall(r"(?:ethe \S+(?: to \S+)?|lag \d+)", rendered)
    return [" ".join(groups[i:i + per_line]) for i in range(0, len(groups), per_line)]


# --------------------------------------------------------------- parse -----

def _int(s, default=None):
    try:
        return int(s)
    except (TypeError, ValueError):
        return default


def _ensure_port(model, p):
    if p not in model["ports"]:
        model["ports"][p] = new_port()
    return model["ports"][p]


def parse_running_config(text, model_hint=""):
    m = new_model()
    m["model"] = model_hint or ""
    lines = text.replace("\r", "").split("\n")
    block = None      # (kind, key)
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.strip() == "!" or line.strip() == "end":
            block = None
            continue
        indented = line[:1] in (" ", "\t")
        s = line.strip()
        tok = s.split()
        if not indented:
            block = None
            low = s.lower()
            if tok[0] == "ver":
                m["version"] = tok[1] if len(tok) > 1 else ""
                continue
            if low.startswith("stack unit"):
                block = ("stack", tok[2] if len(tok) > 2 else "1")
                continue
            if tok[0] == "vlan" and len(tok) >= 2 and tok[1].isdigit():
                vid = tok[1]
                v = m["vlans"].setdefault(vid, new_vlan())
                if "name" in tok:
                    k = tok.index("name")
                    end = tok.index("by") if "by" in tok else len(tok)
                    v["name"] = unquote_name(" ".join(tok[k + 1:end]))
                block = ("vlan", vid)
                continue
            if low.startswith("interface ethernet") and len(tok) >= 3:
                block = ("if", tok[2])
                _ensure_port(m, tok[2])
                continue
            if low.startswith("interface "):
                block = ("other", s)
                m["extra"].append(s)
                continue
            if tok[0] == "hostname" and len(tok) > 1:
                m["hostname"] = " ".join(tok[1:])
                continue
            if low.startswith("ip multicast "):
                if _parse_ip_multicast(m["globals"], tok[2:]):
                    continue
            if low.startswith("qos mechanism") and len(tok) >= 3:
                m["globals"]["qos_mechanism"] = tok[2]
                continue
            if low.startswith("qos-tos map dscp-priority"):
                # qos-tos map dscp-priority 46 34 to 6
                if "to" in tok:
                    k = tok.index("to")
                    pr = _int(tok[k + 1])
                    for d in tok[3:k]:
                        if _int(d) is not None and pr is not None:
                            _set_dscp(m["globals"], int(d), pr)
                    continue
            m["extra"].append(s)
            # unknown top-level line: it may start a block we don't model
            block = ("other", s)
            continue

        # ---- indented line, inside a block
        if block is None:
            m["extra"].append(s)
            continue
        kind, key = block
        if kind == "stack":
            if tok[0] == "module" and len(tok) >= 3:
                mod = f"{key}/{tok[1]}"
                name = tok[2].lower()
                cnt = MODULE_PORTS.get(name)
                if cnt is None:
                    mm = re.search(r"(\d+)-?port", name) or re.search(r"-(\d+)p?-", name)
                    cnt = int(mm.group(1)) if mm else 0
                if cnt:
                    m["modules"][mod] = cnt
                if not m["model"]:
                    mm = re.match(r"(icx\d+-\d+p?)", name)
                    if mm and mod.endswith("/1"):
                        m["model"] = mm.group(1).upper()
        elif kind == "vlan":
            _parse_vlan_line(m, m["vlans"][key], tok, s)
        elif kind == "if":
            _parse_if_line(m["ports"][key], tok, s)
        else:
            m["extra"].append(" " + s)

    if not m["modules"] and m["model"] in MODEL_LAYOUTS:
        m["modules"] = dict(MODEL_LAYOUTS[m["model"]])
    # every module port exists in the model
    for mod, cnt in m["modules"].items():
        for k in range(1, cnt + 1):
            _ensure_port(m, f"{mod}/{k}")
    for v in m["vlans"].values():
        for p in v["untagged"] + v["tagged"]:
            if PORT_RE.match(p):
                _ensure_port(m, p)
        v["untagged"] = sort_ports(v["untagged"])
        v["tagged"] = sort_ports(v["tagged"])
    if "1" not in m["vlans"]:
        m["vlans"]["1"] = new_vlan("DEFAULT-VLAN")
    return m


def _set_dscp(g, d, pr):
    if pr == d >> 3:
        g["dscp_map"].pop(str(d), None)
    else:
        g["dscp_map"][str(d)] = pr


def _parse_ip_multicast(g, rest):
    if not rest:
        return False
    k = rest[0]
    if k in ("active", "passive"):
        g["mcast"] = k
        return True
    if k == "version" and len(rest) > 1:
        g["mcast_version"] = _int(rest[1])
        return True
    if k == "query-interval" and len(rest) > 1:
        g["query_interval"] = _int(rest[1])
        return True
    if k == "max-response-time" and len(rest) > 1:
        g["max_response"] = _int(rest[1])
        return True
    return False


def _parse_vlan_line(m, v, tok, s):
    t0 = tok[0]
    if t0 == "untagged":
        v["untagged"].extend(parse_port_list(tok[1:]))
    elif t0 == "tagged":
        v["tagged"].extend(parse_port_list(tok[1:]))
    elif t0 == "router-interface" and len(tok) >= 3:
        v["ve"] = _int(tok[2])
    elif t0 == "multicast" and len(tok) >= 2:
        k = tok[1]
        if k in ("active", "passive"):
            v["mcast"] = k
        elif k == "version" and len(tok) >= 3:
            v["mcast_version"] = _int(tok[2])
        elif k == "fast-leave-v2":
            v["fast_leave"] = True
        elif k == "tracking":
            v["tracking"] = True
        elif k == "static-group" and len(tok) >= 3:
            grp = tok[2]
            cnt = 1
            rest = tok[3:]
            if rest and rest[0] == "count" and len(rest) > 1:
                cnt = _int(rest[1], 1)
                rest = rest[2:]
            v["static_groups"].append({"group": grp, "count": cnt,
                                       "ports": sort_ports(parse_port_list(rest))})
        else:
            v["extra"].append(s)
    else:
        v["extra"].append(s)


def _parse_if_line(p, tok, s):
    t0 = tok[0]
    if t0 == "port-name":
        p["name"] = s[len("port-name"):].strip().strip('"')
    elif s == "inline power":
        p["poe"] = True
    elif s == "no inline power":
        p["poe"] = False
    elif t0 == "inline" and len(tok) >= 4 and tok[1] == "power" and tok[2] == "priority":
        p["poe_priority"] = _int(tok[3])
        if p["poe"] is None:
            p["poe"] = True
    elif s == "trust dscp":
        p["trust_dscp"] = True
    elif s == "eee":
        p["eee"] = True
    elif s == "disable":
        p["disabled"] = True
    elif t0 == "dual-mode":
        p["dual_mode"] = _int(tok[1], 1) if len(tok) > 1 else 1
    else:
        p["extra"].append(s)


# ------------------------------------------------------------ derived ------

def native_vlan(model, port):
    for vid, v in model["vlans"].items():
        if vid != "1" and port in v["untagged"]:
            return int(vid)
    return 1


def port_membership(model):
    """port -> {"native": vid, "tagged": [vids]}"""
    out = {p: {"native": 1, "tagged": []} for p in model["ports"]}
    for vid, v in model["vlans"].items():
        for p in v["untagged"]:
            out.setdefault(p, {"native": 1, "tagged": []})
            if vid != "1":
                out[p]["native"] = int(vid)
        for p in v["tagged"]:
            out.setdefault(p, {"native": 1, "tagged": []})
            out[p]["tagged"].append(int(vid))
    for p in out.values():
        p["tagged"].sort()
    return out


def vlan_members(v):
    return sort_ports(v["untagged"] + v["tagged"])


def global_flags(m):
    """Switch-wide settings the app reads but never changes."""
    ex = [e.strip().lower() for e in m.get("extra", [])]
    return {"jumbo": "jumbo" in ex,
            "flood_unregistered": "ip multicast flood-unregistered" in ex}


def fw_tuple(version):
    """'08.0.95hT213' -> (8, 0, 95)."""
    mm = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    return tuple(int(x) for x in mm.groups()) if mm else (9, 0, 0)


# -------------------------------------------------------------- render -----

def render_running_config(m):
    """Render a running-config the way FastIron prints it (close enough that
    parse(render(m)) == m for every field we manage)."""
    out = []
    out.append("Current configuration:")
    out.append("!")
    out.append(f"ver {m.get('version') or '08.0.95hT213'}")
    out.append("!")
    if m["modules"]:
        units = sorted({k.split('/')[0] for k in m["modules"]})
        for u in units:
            out.append(f"stack unit {u}")
            for mod in sorted((k for k in m["modules"] if k.split('/')[0] == u),
                              key=lambda k: int(k.split('/')[1])):
                out.append(f"  module {mod.split('/')[1]} "
                           f"{_module_name(m, mod)}")
            out.append("!")
    g = m["globals"]
    for vid in sorted(m["vlans"], key=int):
        v = m["vlans"][vid]
        out.append(vlan_header(vid, v["name"]))
        for line in chunk_port_list(v["tagged"]):
            out.append(f" tagged {line}")
        if vid != "1":
            for line in chunk_port_list(v["untagged"]):
                out.append(f" untagged {line}")
        if v.get("ve"):
            out.append(f" router-interface ve {v['ve']}")
        if v["mcast"]:
            out.append(f" multicast {v['mcast']}")
        if v["mcast_version"]:
            out.append(f" multicast version {v['mcast_version']}")
        if v["fast_leave"]:
            out.append(" multicast fast-leave-v2")
        if v.get("tracking"):
            out.append(" multicast tracking")
        for sg in v["static_groups"]:
            out.append(" " + render_static_group(sg))
        for e in v["extra"]:
            out.append(" " + e)
        out.append("!")
    if g["qos_mechanism"] and g["qos_mechanism"] != "weighted":
        out.append(f"qos mechanism {g['qos_mechanism']}")
    by_pr = {}
    for d, pr in g["dscp_map"].items():
        by_pr.setdefault(pr, []).append(int(d))
    for pr in sorted(by_pr):
        out.append(f"qos-tos map dscp-priority {' '.join(str(d) for d in sorted(by_pr[pr]))} to {pr}")
    out.append("!")
    if m["hostname"]:
        out.append(f"hostname {m['hostname']}")
    if g["mcast"]:
        out.append(f"ip multicast {g['mcast']}")
    if g["mcast_version"]:
        out.append(f"ip multicast version {g['mcast_version']}")
    if g["query_interval"]:
        out.append(f"ip multicast query-interval {g['query_interval']}")
    if g["max_response"]:
        out.append(f"ip multicast max-response-time {g['max_response']}")
    for e in m["extra"]:
        out.append(e)
    out.append("!")
    for p in sort_ports(m["ports"]):
        port = m["ports"][p]
        body = []
        if port["name"]:
            body.append(f" port-name {port['name']}")
        if port["dual_mode"]:
            body.append(f" dual-mode {port['dual_mode']}" if port["dual_mode"] != 1 else " dual-mode")
        if port["poe"] is True and not port["poe_priority"]:
            body.append(" inline power")
        if port["poe_priority"]:
            body.append(f" inline power priority {port['poe_priority']}")
        if port["poe"] is False:
            body.append(" no inline power")
        if port["trust_dscp"]:
            body.append(" trust dscp")
        if port["eee"]:
            body.append(" eee")
        if port["disabled"]:
            body.append(" disable")
        for e in port["extra"]:
            body.append(" " + e)
        if body:
            out.append(f"interface ethernet {p}")
            out.extend(body)
            out.append("!")
    out.append("end")
    return "\n".join(out) + "\n"


def _module_name(m, mod):
    cnt = m["modules"][mod]
    for name, c in MODULE_PORTS.items():
        mdl = (m.get("model") or "").lower()
        if c == cnt and mod.endswith("/1") and name.startswith(mdl[:7]) and mdl:
            return name
    return f"generic-{cnt}port-module"


def render_static_group(sg):
    s = f"multicast static-group {sg['group']}"
    if int(sg.get("count") or 1) > 1:
        s += f" count {int(sg['count'])}"
    pl = render_port_list(sg["ports"])
    if pl:
        s += " " + pl
    return s


# ------------------------------------------------------------- compare -----

INTENT_VLAN_KEYS = ("profile", "enforce", "querier", "static_auto", "dante_net")


def switch_view(m):
    """Only the fields that exist on the switch (drops intent and extras),
    normalised for comparison."""
    v2 = {}
    for vid, v in m["vlans"].items():
        v2[vid] = {
            "name": v["name"] if vid != "1" else "",
            "untagged": sort_ports(v["untagged"]) if vid != "1" else [],
            "tagged": sort_ports(v["tagged"]),
            "mcast": v["mcast"],
            "mcast_version": v["mcast_version"],
            "fast_leave": bool(v["fast_leave"]),
            "tracking": bool(v.get("tracking")),
            "static_groups": sorted(
                [(sg["group"], int(sg.get("count") or 1), tuple(sort_ports(sg["ports"])))
                 for sg in v["static_groups"]]),
        }
    p2 = {}
    for p, port in m["ports"].items():
        p2[p] = {k: port[k] for k in ("name", "poe_priority", "trust_dscp",
                                      "eee", "disabled", "dual_mode")}
        p2[p]["poe"] = port["poe"] is not False   # None (default) == on
        if not p2[p]["poe"]:
            # FastIron drops `inline power priority N` with `no inline power`,
            # so a PoE-off port has no priority to compare
            p2[p]["poe_priority"] = None
    g = dict(m["globals"])
    g.pop("qos_auto", None)
    g["dscp_map"] = {k: v for k, v in g["dscp_map"].items() if v != int(k) >> 3}
    return {"vlans": v2, "ports": p2, "globals": g, "hostname": m["hostname"]}


def clone(m):
    return copy.deepcopy(m)
