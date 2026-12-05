"""Parsers for live 'show' output. All best-effort: a parse failure only means
the panel shows less, never an error."""
from __future__ import annotations

import re

P = r"(\d+/\d+/\d+)"


def parse_int_brief(text):
    out = {}
    for line in (text or "").splitlines():
        m = re.match(rf"^{P}\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(Yes|No)\s+(\S+)\s+(\d+)\s+(\S+)\s*(.*)$", line.strip())
        if not m:
            continue
        port, link, state, dupl, speed = m.group(1, 2, 3, 4, 5)
        out[port] = {"link": link.lower() == "up", "link_text": link, "state": state,
                     "duplex": dupl, "speed": None if speed == "None" else speed}
    return out


def _pd_desc(rest):
    """PD-Type + PD-Class columns: '802.3at Class 4', 'Legacy', 'n/a'."""
    if not rest:
        return ""
    t = rest[0]
    if len(rest) > 2 and rest[1].lower() == "class":
        return f"{t} Class {rest[2]}"
    if len(rest) > 1 and rest[1].lower() not in ("n/a",) and not rest[1].isdigit():
        return f"{t} {rest[1]}"
    return "" if t.lower() == "n/a" else t


def parse_inline_power(text):
    out, total = {}, {}
    for line in (text or "").splitlines():
        s = line.strip()
        mt = re.search(r"Total is (\d+) mWatts\.\s*Current Free is (\d+) mWatts", s)
        if mt:
            total = {"capacity_mw": int(mt.group(1)), "free_mw": int(mt.group(2))}
            continue
        m = re.match(rf"^{P}\s+(On|Off)\s+(\S+)\s+(\d+)\s+(\d+)\s+(.*)$", s)
        if m:
            rest = m.group(6).split()
            out[m.group(1)] = {"admin": m.group(2) == "On", "oper": m.group(3),
                               "mw": int(m.group(4)), "alloc_mw": int(m.group(5)),
                               "pd": _pd_desc(rest)}
    return out, total


def parse_lldp(text):
    """Column positions come from the header line."""
    out = {}
    lines = (text or "").splitlines()
    hdr = next((i for i, l in enumerate(lines) if "Lcl Port" in l and "System Name" in l), None)
    if hdr is None:
        return out
    h = lines[hdr]
    col_sys = h.index("System Name")
    col_desc = h.index("Port Description") if "Port Description" in h else None
    for line in lines[hdr + 1:]:
        m = re.match(rf"^\s*{P}\s", line)
        if not m:
            continue
        name = line[col_sys:].strip() if len(line) > col_sys else ""
        desc = line[col_desc:col_sys].strip() if col_desc and len(line) > col_desc else ""
        out[m.group(1)] = {"system": name.strip('"'), "port": desc}
    return out


def parse_mcast_groups(text):
    """'show ip multicast group' -> list of {vlan, group, ports, static, dynamic}.

    FastIron 08/09 prints a 'VL169 : 5 groups, 31 group-port' header per VLAN and one
    row per (group, port): '1  224.0.1.129  e1/1/10  yes  yes  80  EX  0' where the
    first yes/no is ST (static). Older releases say 'VLAN ID 169'. One entry per group."""
    out, idx = [], {}
    vlan = None
    for line in (text or "").splitlines():
        mv = re.match(r"\s*(?:VL|VLAN\s*(?:ID)?\s*:?\s*)(\d+)\b", line, re.I)
        if mv:
            vlan = int(mv.group(1))
            continue
        mg = re.search(r"\b(2(?:2[4-9]|3\d)\.\d+\.\d+\.\d+)\b", line)
        if not mg:
            continue
        ports = re.findall(r"\b[eE]?(?:thernet)?" + P, line)
        st = re.search(P + r"\s+(yes|no)\b", line)
        key = (vlan, mg.group(1))
        if key not in idx:
            idx[key] = {"vlan": vlan, "group": mg.group(1), "ports": [], "static": [], "dynamic": []}
            out.append(idx[key])
        g = idx[key]
        for p in ports:
            if p not in g["ports"]:
                g["ports"].append(p)
            if st:
                (g["static"] if st.group(2) == "yes" else g["dynamic"]).append(p)
    return out


def parse_mcast_vlans(text):
    """'show ip multicast vlan' summary -> {vid: {version, active, groups, rtr_dynamic, rtr_static}}

    'VL169: cfg V3, vlan cfg active, 5 grp, 6 (SG) cache, (dy-1, st-0) rtr ports'
    'VL11: dft V2, glb cfg active, 0 grp, 0 (*G) cache, no rtr port'
    'VL1 no snoop : no local config'
    A dynamic router port on an active VLAN means this switch hears another querier
    there (with a lower address) and has stepped back."""
    out = {}
    for line in (text or "").splitlines():
        m = re.match(r"\s*VL(\d+)\s*:\s*(.*)$", line)
        if not m:
            continue
        rest = m.group(2)
        ver = re.search(r"\bV(\d)\b", rest)
        mode = re.search(r"cfg\s+(active|passive)", rest)
        grp = re.search(r"(\d+)\s+grp", rest)
        dy = re.search(r"dy-(\d+)", rest)
        st = re.search(r"st-(\d+)", rest)
        out[m.group(1)] = {
            "version": int(ver.group(1)) if ver else None,
            "mode": mode.group(1) if mode else None,
            "groups": int(grp.group(1)) if grp else 0,
            "rtr_dynamic": int(dy.group(1)) if dy else 0,
            "rtr_static": int(st.group(1)) if st else 0,
        }
    return out


def parse_version(text):
    m = re.search(r"SW: Version\s+(\S+)", text or "")
    hw = re.search(r"HW:\s+(?:Stackable\s+)?(ICX\S+)", text or "")
    return {"version": m.group(1) if m else "", "hw": hw.group(1) if hw else ""}


MAC = r"([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})"


def find_self_port(arp_text, mac_text, ip):
    """Port where `ip` is learned: 'show arp' gives the MAC (and often the
    port); 'show mac-address' maps the MAC to a port."""
    if not ip:
        return None, None
    mac = None
    for line in (arp_text or "").splitlines():
        if re.search(rf"(^|\s){re.escape(ip)}(\s|$)", line):
            mm = re.search(MAC, line.lower())
            mac = mm.group(1) if mm else None
            mp = re.search(rf"\s{P}(\s|$)", line)
            if mp:
                return mp.group(1), mac
    if mac:
        for line in (mac_text or "").splitlines():
            if mac in line.lower():
                mp = re.search(rf"\s{P}(\s|$)", " " + line)
                if mp:
                    return mp.group(1), mac
    return None, mac


def parse_chassis(text):
    """'show chassis' -> {"psus": [...], "fans": [...], "temps": [...], "warn": float|None}.
    Lenient: anything it doesn't recognise is left to the raw output."""
    out = {"psus": [], "fans": [], "temps": [], "warn": None, "shutdown": None}
    unit, label = "1", None
    for raw in (text or "").splitlines():
        ln = raw.strip()
        m = re.match(r"^The stack unit (\d+) chassis info", ln, re.I)
        if m:
            unit = m.group(1)
            continue
        m = re.match(r"^Power supply (\d+)(?:\s*\(([^)]*)\))?\s*(not present|present)(?:,\s*status\s+(\S+))?", ln, re.I)
        if m:
            present = m.group(3).lower() == "present"
            st = (m.group(4) or ("ok" if present else "absent")).rstrip(".").lower()
            out["psus"].append({"unit": unit, "id": m.group(1), "type": m.group(2) or "",
                                "present": present, "ok": present and st == "ok", "status": st})
            continue
        m = re.match(r"^Fan (\d+)\s+(ok|failed|not present|\w+)\b(.*)$", ln, re.I)
        if m and not re.search(r"controlled|speed switching|air\s*flow|^fan \d+\s+air\b", ln, re.I):
            sp = re.search(r"speed\s*\(([^)]*)\):\s*(.*)$", m.group(3))
            out["fans"].append({"unit": unit, "id": m.group(1), "status": m.group(2).lower(),
                                "ok": m.group(2).lower() == "ok",
                                "speed": (sp.group(1) + " " + sp.group(2)).strip() if sp else ""})
            continue
        m = re.match(r"^(.*?)\s*Temperature Readings:?$", ln, re.I)
        if m:
            label = m.group(1).strip() or "Sensor"
            continue
        m = re.match(r"^Fan controlled temperature:\s*([\d.]+)", ln, re.I)
        if m:
            out["temps"].append({"unit": unit, "name": "Chassis (fan-control sensor)", "c": float(m.group(1))})
            continue
        m = re.match(r"^Current temperature\s*:\s*([\d.]+)", ln, re.I)
        if m:
            out["temps"].append({"unit": unit, "name": label or "Sensor", "c": float(m.group(1))})
            continue
        m = re.match(r"^Warning level\.*:\s*([\d.]+).*?shutdown level:\s*([\d.]+)", ln, re.I)
        if m:
            out["warn"], out["shutdown"] = float(m.group(1)), float(m.group(2))
    return out
