"""A small FastIron CLI simulator.

It executes exactly the commands this tool generates, with the same rules the
real switch enforces that matter for ordering (one untagged VLAN per port,
removing a port that is not a member is an error, unknown commands are
rejected). Used by the tests and by the "simulated switch" demo source, so a
push can be tried end to end without touching hardware.
"""
from __future__ import annotations

import re

from . import icx

ERR_INVALID = "Invalid input -> {}\nType ? for a list"


class SimSwitch:
    def __init__(self, model, hostname=None):
        self.m = icx.clone(model)
        if hostname:
            self.m["hostname"] = hostname
        self.ctx = ("exec", None)
        self.startup = icx.render_running_config(self.m)
        self.log = []
        self.arp = []   # [(ip, mac, port)] for 'show arp'

    # ---- exec mode
    def prompt(self):
        h = self.m["hostname"] or "ICX7450-48P Router"
        k, v = self.ctx
        if k == "exec":
            return f"{h}#"
        if k == "config":
            return f"{h}(config)#"
        if k == "vlan":
            return f"{h}(config-vlan-{v})#"
        if k == "if":
            return f"{h}(config-if-e1000-{v})#"
        return f"{h}#"

    def run(self, line):
        """Returns output text for one command line."""
        s = line.strip()
        self.log.append(s)
        if not s or s.startswith("!"):
            return ""
        k, _ = self.ctx
        if k == "exec":
            return self._exec(s)
        if s == "end":
            self.ctx = ("exec", None)
            return ""
        if s == "exit":
            self.ctx = ("config", None) if k in ("vlan", "if") else ("exec", None)
            return ""
        if k in ("vlan", "if"):
            out = self._sub(s)
            if out is not None:
                return out
        return self._config(s)

    def _exec(self, s):
        if s in ("skip-page-display", "terminal length 0"):
            return ""
        if s in ("configure terminal", "conf t"):
            self.ctx = ("config", None)
            return ""
        if s == "show configuration":
            return self.startup
        if s.startswith("show running-config") or s == "show run":
            return icx.render_running_config(self.m)
        if s == "show version":
            return f"  SW: Version {self.m.get('version') or '08.0.95hT213'}\n  HW: Stackable {self.m.get('model') or 'ICX7450-48P'}\n"
        if s in ("write memory", "wr mem"):
            self.startup = icx.render_running_config(self.m)
            return "Write startup-config done."
        if s == "show inline power":
            rows = [" Power Capacity:   Total is 1500000 mWatts. Current Free is %d mWatts.", "",
                    " Interface  Admin-State  Oper-State  Power(mW)  Power(mW)  PD-Type  PD-Class  Pri  Fault/Error",
                    " ---------------------------------------------------------------------------------------"]
            used = 0
            for p in icx.sort_ports(self.m["ports"]):
                if not p.startswith("1/1/"):
                    continue
                port = self.m["ports"][p]
                on = port["poe"] is not False and not port["disabled"]
                k = int(p.split("/")[2])
                draw = (4200 + (k * 337) % 9000) if on and (port["name"] or k % 3 == 0) else 0
                used += draw
                cls = "802.3at  Class 4" if draw else "n/a      n/a"
                rows.append(f" {p:<10} {'On' if port['poe'] is not False else 'Off':<12} {'On' if draw else 'Off':<11} "
                            f"{draw:<10} {draw + 800 if draw else 0:<10} {cls}  {port['poe_priority'] or 3}    n/a")
            rows[0] = rows[0] % (1500000 - used)
            return "\n".join(rows)
        if s == "show chassis":
            return ("The stack unit 1 chassis info:\n\nPower supply 1 (AC - PoE) present, status ok\n"
                    "Power supply 2 (AC - PoE) present, status ok\n\nFan 1 ok, speed (auto): [[1]]<->2\n"
                    "Fan 2 ok, speed (auto): [[1]]<->2\n\nFan controlled temperature: 41.5 deg-C\n"
                    "Fan speed switching temperature thresholds:\n  Speed 1: NM<----->65       deg-C\n"
                    "MAC 1 Temperature Readings:\n        Current temperature : 44.0 deg-C\n"
                    "Stack unit 1 Temperature Readings:\n        Current temperature : 33.5 deg-C\n"
                    "        Warning level.......: 70.0 deg-C, shutdown level: 80.0 deg-C\n"
                    "Simulated switch: these numbers are made up.\n")
        if s == "show arp":
            rows = ["Total number of ARP entries: %d" % len(self.arp),
                    " No.   IP Address      MAC Address      Type     Age   Port     Status"]
            for i, (ip, mac, port) in enumerate(self.arp, 1):
                rows.append(f" {i:<5} {ip:<15} {mac:<16} Dynamic  0     {port:<8} Valid")
            return "\n".join(rows)
        if s.startswith("show "):
            return ""
        return ERR_INVALID.format(s.split()[0])

    # ---- global config
    def _config(self, s):
        tok = s.split()
        m = self.m
        g = m["globals"]
        if tok[0] == "vlan" and len(tok) >= 2 and tok[1].isdigit():
            vid = str(int(tok[1]))
            if not 1 <= int(vid) <= 4094:
                return ERR_INVALID.format(tok[1])
            v = m["vlans"].get(vid)
            if v is None:
                v = icx.new_vlan("")
                m["vlans"][vid] = v
            if "name" in tok:
                k = tok.index("name")
                end = tok.index("by") if "by" in tok else len(tok)
                v["name"] = icx.unquote_name(" ".join(tok[k + 1:end]))
            self.ctx = ("vlan", vid)
            return ""
        if tok[:2] == ["no", "vlan"] and len(tok) == 3:
            vid = tok[2]
            if vid not in m["vlans"] or vid == "1":
                return f"Error: vlan {vid} does not exist"
            del m["vlans"][vid]
            return ""
        if tok[:2] == ["interface", "ethernet"] and len(tok) == 3:
            if tok[2] not in m["ports"]:
                return ERR_INVALID.format(tok[2])
            self.ctx = ("if", tok[2])
            return ""
        if tok[:2] == ["qos", "mechanism"] and len(tok) == 3 and \
                tok[2] in ("strict", "weighted", "mixed-sp-wrr"):
            g["qos_mechanism"] = tok[2]
            return ""
        if tok[:3] == ["qos-tos", "map", "dscp-priority"] and "to" in tok:
            k = tok.index("to")
            try:
                pr = int(tok[k + 1])
                ds = [int(x) for x in tok[3:k]]
            except (ValueError, IndexError):
                return ERR_INVALID.format(s)
            if not 0 <= pr <= 7 or not ds or any(not 0 <= d <= 63 for d in ds):
                return ERR_INVALID.format(s)
            for d in ds:
                icx._set_dscp(g, d, pr)
            return ""
        if tok[:2] == ["ip", "multicast"]:
            if icx._parse_ip_multicast(g, tok[2:]):
                return ""
            return ERR_INVALID.format(" ".join(tok[2:3]))
        if tok[:3] == ["no", "ip", "multicast"] and len(tok) >= 4:
            key = tok[3]
            if key in ("active", "passive"):
                g["mcast"] = None
            elif key == "version":
                g["mcast_version"] = None
            elif key == "query-interval":
                g["query_interval"] = None
            elif key == "max-response-time":
                g["max_response"] = None
            else:
                return ERR_INVALID.format(key)
            return ""
        if tok[0] == "hostname" and len(tok) > 1:
            m["hostname"] = " ".join(tok[1:])
            return ""
        return ERR_INVALID.format(tok[0])

    # ---- vlan / interface sub-modes; None = not a sub-mode command
    def _sub(self, s):
        k, key = self.ctx
        tok = s.split()
        if k == "vlan":
            v = self.m["vlans"][key]
            neg = tok[0] == "no"
            t = tok[1:] if neg else tok
            if not t:
                return ERR_INVALID.format(s)
            if t[0] in ("tagged", "untagged"):
                ports = icx.parse_port_list(t[1:])
                if not ports:
                    return "Incomplete command."
                for p in ports:
                    if p not in self.m["ports"]:
                        return ERR_INVALID.format(p)
                if neg:
                    lst = v[t[0]]
                    bad = [p for p in ports if p not in lst]
                    if bad:
                        return f"Error: ports {' '.join(bad)} are not {t[0]} members of vlan {key}"
                    v[t[0]] = [p for p in lst if p not in ports]
                    # real FastIron 09.0: "Warning! multicast static-group ethe X are
                    # not in VLn, removed" -- the port is stripped from every static
                    # group of the VLAN (an entry left with no ports is assumed gone;
                    # unverified on hardware)
                    gone = set(ports)
                    for sg in v["static_groups"]:
                        sg["ports"] = [p for p in sg["ports"] if p not in gone]
                    v["static_groups"] = [sg for sg in v["static_groups"] if sg["ports"]]
                    return ""
                if t[0] == "untagged":
                    if key == "1":
                        return ""
                    for p in ports:
                        if p in v["tagged"]:
                            return f"Error: port {p} is a tagged member of vlan {key}"
                        for ovid, ov in self.m["vlans"].items():
                            if ovid not in ("1", key) and p in ov["untagged"]:
                                return f"Error: ports ethe {p} are untagged in vlan {ovid}"
                    v["untagged"] = icx.sort_ports(v["untagged"] + ports)
                else:
                    for p in ports:
                        if p in v["untagged"]:
                            return f"Error: port {p} is an untagged member of vlan {key}"
                    v["tagged"] = icx.sort_ports(v["tagged"] + ports)
                return ""
            if t[0] == "multicast" and len(t) >= 2:
                w = t[1]
                if w in ("active", "passive"):
                    if neg:
                        if v["mcast"] != w:
                            return f"Error: multicast {w} is not configured"
                        v["mcast"] = None
                    else:
                        v["mcast"] = w
                    return ""
                if w == "version":
                    if neg:
                        v["mcast_version"] = None
                    elif len(t) >= 3 and t[2] in ("2", "3"):
                        v["mcast_version"] = int(t[2])
                    else:
                        return ERR_INVALID.format(" ".join(t[2:3]))
                    return ""
                if w == "fast-leave-v2":
                    v["fast_leave"] = not neg
                    return ""
                if w == "tracking":
                    v["tracking"] = not neg
                    return ""
                if w == "static-group" and len(t) >= 3:
                    grp = t[2]
                    if not re.match(r"^2(2[4-9]|3\d)\.\d+\.\d+\.\d+$", grp):
                        return ERR_INVALID.format(grp)
                    cnt, rest = 1, t[3:]
                    if rest[:1] == ["count"]:
                        cnt, rest = int(rest[1]), rest[2:]
                    ports = icx.sort_ports(icx.parse_port_list(rest))
                    entry = {"group": grp, "count": cnt, "ports": ports}
                    if neg:
                        before = len(v["static_groups"])
                        v["static_groups"] = [x for x in v["static_groups"]
                                              if not (x["group"] == grp and int(x["count"]) == cnt
                                                      and icx.sort_ports(x["ports"]) == ports)]
                        if len(v["static_groups"]) == before:
                            return f"Error: static group {grp} not found"
                        return ""
                    members = set(v["untagged"] + v["tagged"]) | (
                        set(self.m["ports"]) if key == "1" else set())
                    bad = [p for p in ports if p not in members]
                    if bad:
                        return f"Error: port {bad[0]} is not a member of vlan {key}"
                    v["static_groups"].append(entry)
                    return ""
                return ERR_INVALID.format(w)
            if t[0] == "router-interface":
                return None
            return None
        if k == "if":
            p = self.m["ports"][key]
            if tok[0] == "port-name":
                p["name"] = s[len("port-name"):].strip()
                return ""
            if s == "no port-name":
                p["name"] = ""
                return ""
            if s == "inline power":
                p["poe"] = True
                return ""
            if s == "no inline power":
                p["poe"] = False
                p["poe_priority"] = None   # real FastIron 09.0 drops the priority line too
                return ""
            if tok[:3] == ["inline", "power", "priority"] and len(tok) == 4 and tok[3] in "123":
                p["poe_priority"] = int(tok[3])
                return ""
            if tok[:4] == ["no", "inline", "power", "priority"]:
                p["poe_priority"] = None
                return ""
            if s in ("trust dscp", "no trust dscp"):
                p["trust_dscp"] = not s.startswith("no")
                return ""
            if s in ("eee", "no eee"):
                p["eee"] = s == "eee"
                return ""
            if s in ("disable", "enable"):
                p["disabled"] = s == "disable"
                return ""
            if tok[0] == "dual-mode":
                p["dual_mode"] = int(tok[1]) if len(tok) > 1 else 1
                return ""
            if s == "no dual-mode":
                p["dual_mode"] = None
                return ""
            return None
        return None


def apply_lines(model, lines):
    """Replay CLI lines; returns (new_model, errors)."""
    sw = SimSwitch(model)
    sw.run("configure terminal")
    errors = []
    for ln in lines:
        out = sw.run(ln)
        if out and ("Invalid" in out or "Error" in out or "Incomplete" in out):
            errors.append((ln, out))
    sw.run("end")
    return sw.m, errors
