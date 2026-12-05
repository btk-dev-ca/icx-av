"""VLAN profiles (in the spirit of the NETGEAR M4250 AV templates).

A profile is a bundle of rules applied to a VLAN:
  igmp   snooping: unmanaged | off | passive | querier, version, fast_leave
  ports  rules for every member port: trust_dscp, eee_off
  qos    DSCP -> priority rows, each optionally strict

Built-in values come from the vendors' own requirements:
  * Audinate, "Dante Information for Network Administrators" (July 2026):
    PTP events CS7 (56) high, audio + PTPv2 EF (46) medium, strict priority,
    one IGMP querier per VLAN, short query interval, IGMP v2/v3, EEE off.
  * Q-SYS help "Quality of Service (QoS)": Q-LAN preset PTPv2 46 > audio 34 >
    video 26; PTP and audio strict, video not. IGMPv2 snooping + querier.
  * ETC Eos "Basic/Advanced Managed Network Requirements" and ENTTEC's sACN /
    Art-Net notes: snooping + one querier, IGMPv2, EEE/QoS/flow control off.
  * NETGEAR KB 000070430 / 000062313 list the M4250 template names, but NETGEAR
    does not publish their settings.

FastIron facts used: the DSCP map and scheduler are switch-global; default
DSCP d -> priority d>>3; "mixed-sp-wrr" makes qosp7+qosp6 strict and runs WRR
below; "strict" makes every queue strict.

Custom profiles live in <data>/profiles.json and are edited in the Profile
Manager. Built-ins can be cloned but not edited.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading

_PTP_DANTE = [{"dscp": 56, "priority": 7, "strict": True, "label": "PTP events (CS7)"},
              {"dscp": 46, "priority": 6, "strict": True, "label": "Audio, PTPv2 (EF)"}]
_FL_OFF = "off"

BUILTIN = [
    {
        "id": "none", "label": "Not managed",
        "about": "The tool shows this VLAN but enforces nothing on it.",
        "igmp": {"snooping": "unmanaged"}, "ports": {"trust_dscp": False, "eee_off": False}, "qos": [],
    },
    {
        "id": "data", "label": "Data",
        "about": "General networking. IGMP snooping passive, so mDNS/AirPlay keep working. No QoS.",
        "igmp": {"snooping": "passive", "version": None, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": False, "eee_off": False}, "qos": [],
    },
    {
        "id": "dante", "label": "Audio: Dante",
        "about": "Audinate requirements: PTP events CS7 above audio and PTPv2 EF, both strict; "
                 "IGMP snooping with exactly one querier; EEE off on every member port. "
                 "Also covers Shure Dante devices.",
        "igmp": {"snooping": "querier", "version": None, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": copy.deepcopy(_PTP_DANTE),
    },
    {
        "id": "dante_video", "label": "Video + Dante audio (Dante AV)",
        "about": "Dante rules plus video. Snooping is mandatory: unjoined video multicast floods "
                 "every port. IGMPv3 membership tracking ('multicast tracking') stops a stream "
                 "as soon as the last receiver on a port leaves; it is safe on trunks and is "
                 "ignored by the switch if any host in the VLAN speaks IGMPv2. "
                 "NDI belongs in its own VLAN (see the NDI profile).",
        "igmp": {"snooping": "querier", "version": None, "fast_leave": "tracking"},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": copy.deepcopy(_PTP_DANTE),
    },
    {
        "id": "ndi", "label": "Video: NDI",
        "about": "NDI is unicast by default; snooping and a querier keep multicast NDI from "
                 "flooding. NDI doesn't mark DSCP and asks for QoS off, jumbo off, flow "
                 "control on (ICX honours PAUSE by default). Keep Dante in a separate VLAN: "
                 "NDI's default multicast prefix 239.255.0.0/16 overlaps Dante's.",
        "igmp": {"snooping": "querier", "version": None, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "qsys", "label": "Audio: Q-SYS (Q-LAN preset)",
        "about": "Q-SYS default DSCP: PTPv2 46 above audio 34 above video 26. PTP and audio strict, "
                 "which needs strict scheduling down to qosp5, so the switch goes to 'qos mechanism "
                 "strict'. IGMPv2 only; a querier is mandatory (with snooping and no querier Q-SYS "
                 "stops after 2-3 min). Jumbo off. Multicasting NV-32-H video? Clone this and set "
                 "fast leave to IGMPv2.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": [{"dscp": 46, "priority": 6, "strict": True, "label": "PTPv2 (EF)"},
                {"dscp": 34, "priority": 5, "strict": True, "label": "Audio (AF41)"},
                {"dscp": 26, "priority": 4, "strict": False, "label": "Video (AF31)"}],
    },
    {
        "id": "qsys_audinate", "label": "Audio: Q-SYS (Audinate preset)",
        "about": "For a Q-SYS design set to the Audinate DSCP preset (Design Properties): PTPv2 56, "
                 "audio 46, video 26. Shares Dante's queues, so Q-SYS and Dante VLANs together keep "
                 "'mixed-sp-wrr'. IGMPv2 only, querier mandatory, jumbo off.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": [{"dscp": 56, "priority": 7, "strict": True, "label": "PTPv2 (CS7)"},
                {"dscp": 46, "priority": 6, "strict": True, "label": "Audio (EF)"},
                {"dscp": 26, "priority": 4, "strict": False, "label": "Video (AF31)"}],
    },
    {
        "id": "aes67", "label": "Audio: AES67",
        "about": "AES67 defaults: PTPv2 EF (46) above media AF41 (34), both strict. Strict media at "
                 "qosp5 puts the whole switch on 'qos mechanism strict'. A VLAN carrying only "
                 "Dante-made AES67 flows doesn't need this: Dante marks those 46, so the Dante "
                 "profile covers it. Jumbo off.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": [{"dscp": 46, "priority": 6, "strict": True, "label": "PTPv2 (EF)"},
                {"dscp": 34, "priority": 5, "strict": True, "label": "Media (AF41)"}],
    },
    {
        "id": "st2110", "label": "Audio: ST 2110-30 / RAVENNA",
        "about": "Broadcast AES67 family. PTPv2 at EF (46, AES67/ST 2110 default) or CS6 (48, "
                 "RAVENNA's usual default), media AF41 (34); all strict, so the switch goes to "
                 "'qos mechanism strict'. IGMPv3 so SSM receivers work (v2 hosts still join). "
                 "ST 2110 video essences need 10G or more and aren't covered here.",
        "igmp": {"snooping": "querier", "version": 3, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": True, "eee_off": True},
        "qos": [{"dscp": 48, "priority": 7, "strict": True, "label": "PTPv2 (CS6, RAVENNA)"},
                {"dscp": 46, "priority": 6, "strict": True, "label": "PTPv2 (EF)"},
                {"dscp": 34, "priority": 5, "strict": True, "label": "Media (AF41)"}],
    },
    {
        "id": "avoip", "label": "Video: 1G AV-over-IP",
        "about": "H.264/H.265/JPEG2000 encoders and decoders on 1G ports (AVPro MXNet, Just Add "
                 "Power, Atlona, Blustream and similar). IGMPv2 snooping with a querier and fast "
                 "leave so source switching is instant. EEE off. No QoS. Some systems also want "
                 "jumbo frames and unregistered multicast dropped; on ICX both are switch-wide, "
                 "so Health reports them instead of changing them.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": "v2"},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "nvx", "label": "Video: Crestron DM-NVX",
        "about": "Crestron: IGMPv2 snooping (NVX default), a querier, fast leave, about 1 Gbps per "
                 "endpoint. Crestron prioritises NVX by 802.1p (5-7), not DSCP, which this app "
                 "doesn't manage. NVX AES67 audio uses its stream address +1.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": "v2"},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "sdvoe", "label": "Video: SDVoE (10G)",
        "about": "SDVoE: IGMPv2 snooping, fast leave on, unregistered flooding off, one 10G port "
                 "per endpoint, so only SFP+ ports qualify on these switches. Unregistered "
                 "flooding is switch-wide on ICX; Health reports it.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": "v2"},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "sacn", "label": "Lighting: sACN (E1.31)",
        "about": "ETC Eos network requirements: IGMP snooping with one querier, IGMPv2 (don't mix "
                 "versions), query interval 30 s, EEE and QoS off. sACN sends one multicast group "
                 "per universe from 239.255.0.0/16 (universe 1 = 239.255.0.1), the same range Dante "
                 "and NDI use, so keep it in its own VLAN. ETC also wants unregistered multicast "
                 "forwarded for older gateways and flow control off; both are switch-wide on ICX.",
        "igmp": {"snooping": "querier", "version": 2, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "artnet", "label": "Lighting: Art-Net",
        "about": "Art-Net is broadcast by default (ArtPoll always is), so IGMP does little: "
                 "snooping passive, EEE off (it adds jitter), no QoS. Broadcast Art-Net starts to "
                 "fail around 40 universes (ENTTEC); above that, set the console to unicast. "
                 "Usual addressing is 2.x.x.x or 10.x.x.x /8 in a VLAN of its own.",
        "igmp": {"snooping": "passive", "version": None, "fast_leave": _FL_OFF},
        "ports": {"trust_dscp": False, "eee_off": True}, "qos": [],
    },
    {
        "id": "avb", "label": "AVB / Milan (not supported)", "unsupported": True,
        "about": "AVB needs 802.1AS gPTP, 802.1Qav credit-based shaping and MSRP stream "
                 "reservation in the switch silicon. The ICX 7450 and 7150 have none of these, "
                 "so no configuration can make them AVB switches.",
        "igmp": {"snooping": "unmanaged"}, "ports": {"trust_dscp": False, "eee_off": False}, "qos": [],
    },
]
for _p in BUILTIN:
    _p["builtin"] = True
    # static multicast groups:
    #   "follow" (default) = each VLAN keeps its own groups, always on every member port
    #   "list"   = exactly these groups, on every member port
    #   "keep"   = manual: groups and their ports are edited by hand in the VLAN's Details
    #   "none"   = remove them (the querier handles joins)
    _p.setdefault("static", {"mode": "follow", "groups": []})

GROUP_RE = re.compile(r"^2(2[4-9]|3\d)\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

_lock = threading.Lock()
_custom = []
_path = None


def load_custom(data_dir):
    global _custom, _path
    _path = os.path.join(data_dir, "profiles.json")
    try:
        with open(_path) as f:
            _custom = [normalise(p, custom=True) for p in json.load(f)]
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        _custom = []


def _save():
    if not _path:
        return
    tmp = _path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(_custom, f, indent=1)
    os.replace(tmp, _path)


def all_profiles():
    return {p["id"]: p for p in BUILTIN + _custom}


def get(pid):
    return all_profiles().get(pid)


def is_av(p):
    if not p:
        return False
    return p.get("igmp", {}).get("snooping") == "querier" or any(r.get("strict") for r in p.get("qos", []))


FAST_LEAVE_MODES = ("off", "v2", "tracking")
VIDEO_PROFILES = ("dante_video", "ndi", "avoip", "nvx", "sdvoe")
NO_JUMBO_PROFILES = ("qsys", "qsys_audinate", "aes67", "st2110", "ndi")
LIGHTING_PROFILES = ("sacn", "artnet")


def fast_leave_mode(v):
    """off | v2 (multicast fast-leave-v2) | tracking (multicast tracking, IGMPv3).
    Profiles from 0.4.x stored a bool; True meant fast-leave-v2."""
    if v is True:
        return "v2"
    return v if v in FAST_LEAVE_MODES else "off"


def strict_floor(p):
    strict = [int(r["priority"]) for r in p.get("qos", []) if r.get("strict")]
    return min(strict) if strict else 8


def normalise(p, custom=True):
    """Validate a profile coming from the editor."""
    if not isinstance(p, dict):
        raise ValueError("bad profile")
    label = re.sub(r"[\x00-\x1f]", "", str(p.get("label") or "")).strip()[:60]
    if not label:
        raise ValueError("A profile needs a name")
    pid = str(p.get("id") or "")
    if not re.match(r"^[a-z0-9_\-]{1,40}$", pid):
        pid = "c_" + re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:30]
    ig = p.get("igmp") or {}
    snoop = ig.get("snooping", "unmanaged")
    if snoop not in ("unmanaged", "off", "passive", "querier"):
        raise ValueError("IGMP snooping must be unmanaged, off, passive or querier")
    ver = ig.get("version")
    ver = int(ver) if ver not in (None, "", 0) else None
    if ver not in (None, 2, 3):
        raise ValueError("IGMP version must be 2 or 3")
    rows, seen = [], set()
    for r in p.get("qos") or []:
        d, pr = int(r["dscp"]), int(r["priority"])
        if not (0 <= d <= 63 and 0 <= pr <= 7):
            raise ValueError("DSCP 0-63, priority 0-7")
        if d in seen:
            raise ValueError(f"DSCP {d} is listed twice")
        seen.add(d)
        rows.append({"dscp": d, "priority": pr, "strict": bool(r.get("strict")),
                     "label": str(r.get("label") or "")[:40]})
    rows.sort(key=lambda r: -r["priority"])
    st = p.get("static") or {}
    mode = st.get("mode", "follow")
    if mode not in ("follow", "keep", "none", "list"):
        raise ValueError("Static groups: follow, keep, none or list")
    groups, seen_g = [], set()
    for g in st.get("groups") or []:
        grp = str(g.get("group", "")).strip()
        mm = GROUP_RE.match(grp)
        if not mm or any(int(x) > 255 for x in mm.groups()[1:]):
            raise ValueError(f"'{grp}' isn't a multicast address (224.0.0.0-239.255.255.255)")
        cnt = int(g.get("count") or 1)
        if not 1 <= cnt <= 256:
            raise ValueError("Group count 1-256")
        if grp in seen_g:
            raise ValueError(f"Group {grp} is listed twice")
        seen_g.add(grp)
        groups.append({"group": grp, "count": cnt, "label": str(g.get("label") or "")[:40]})
    if mode == "list" and not groups:
        raise ValueError("Add at least one static group, or pick another option")
    ports = p.get("ports") or {}
    return {"id": pid, "label": label, "about": str(p.get("about") or "")[:400],
            "builtin": False if custom else True,
            "igmp": {"snooping": snoop, "version": ver, "fast_leave": fast_leave_mode(ig.get("fast_leave"))},
            "ports": {"trust_dscp": bool(ports.get("trust_dscp")), "eee_off": bool(ports.get("eee_off"))},
            "qos": rows, "static": {"mode": mode, "groups": groups if mode == "list" else []}}


def save_custom(p):
    with _lock:
        p = normalise(p, custom=True)
        if any(b["id"] == p["id"] for b in BUILTIN):
            p["id"] = "c_" + p["id"]
        for i, c in enumerate(_custom):
            if c["id"] == p["id"]:
                _custom[i] = p
                break
        else:
            _custom.append(p)
        _save()
        return p


def delete_custom(pid):
    global _custom
    with _lock:
        if any(b["id"] == pid for b in BUILTIN):
            raise ValueError("Built-in profiles can't be deleted")
        _custom = [c for c in _custom if c["id"] != pid]
        _save()


def clone(pid):
    src = get(pid)
    if not src:
        raise ValueError("No such profile")
    p = copy.deepcopy(src)
    p["id"] = ""
    p["label"] = (src["label"] + " (copy)")[:60]
    p.pop("unsupported", None)
    return p


VLAN_PALETTE = ["#2f7de1", "#e2731b", "#14a37f", "#a855f7", "#d63864", "#0ea5b7",
                "#8a6d1f", "#5b6bd6", "#c2410c", "#4d7c0f", "#9d174d", "#475569"]
