"""Switch families.

The app's model (ports, VLANs, globals, intent) is shared. A driver turns one
family's CLI into that model and back: read, parse, render, CLI generation,
simulation, live status and the few commands that differ (configure, save,
paging). Ruckus ICX is built in. Other switch families can be added as a local
package `avswitch/local/`: if it exists and defines `register(registry)`, its
drivers are added (see CONTRIBUTING.md).
"""
from __future__ import annotations

import importlib
import logging

from . import icx, plan, sim, status

log = logging.getLogger(__name__)


class IcxDriver:
    id = "icx"
    label = "Ruckus ICX (FastIron)"
    configure_cmd = "configure terminal"
    write_cmd = "write memory"
    paging_cmd = "skip-page-display"
    startup_cmd = "show configuration"
    write_ok = r"startup-config done|Copy Done"
    pagers = ("--More--",)
    login_prompts = None            # SSH login only
    profiles = None                 # every profile is allowed
    finds_self_port = True
    port_prefix = "ethernet"

    # ---- config
    def read_config(self, source):
        text = source.show("show running-config")
        if "Invalid input" in text or "vlan" not in text:
            raise RuntimeError("Unexpected output from 'show running-config': " + text[:200])
        return text

    def read_startup(self, source):
        return source.show(self.startup_cmd)

    def parse(self, text, model_hint=""):
        return icx.parse_running_config(text, model_hint)

    def render(self, m):
        return icx.render_running_config(m)

    def view(self, m):
        return icx.switch_view(m)

    def generate(self, cur, des):
        return plan.generate(cur, des)

    def apply_lines(self, m, lines):
        return sim.apply_lines(m, lines)

    def sim_switch(self, model):
        return sim.SimSwitch(model)

    def poe_lines(self, port, on):
        return [f"interface ethernet {port}", " inline power" if on else " no inline power", " exit"]

    def layout(self, m):
        return None

    # ---- live status
    def poll_live(self, source):
        live = {}
        live["ports"] = status.parse_int_brief(source.show("show interfaces brief"))
        live["poe"], live["poe_total"] = status.parse_inline_power(source.show("show inline power"))
        live["chassis"] = status.parse_chassis(source.show("show chassis"))
        if source.kind == "ssh":
            live["lldp"] = status.parse_lldp(source.show("show lldp neighbors"))
            live["mcast"] = status.parse_mcast_groups(source.show("show ip multicast group"))
            live["mcast_vlans"] = status.parse_mcast_vlans(source.show("show ip multicast vlan"))
        return live

    def test_info(self, source):
        v = status.parse_version(source.show("show version"))
        return {"version": v.get("version"), "hw": v.get("hw")}


REGISTRY = {"icx": IcxDriver()}
_loaded = False


def load_addons():
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        mod = importlib.import_module("avswitch.local")
    except ImportError:
        return
    try:
        mod.register(REGISTRY)
    except Exception:  # a broken add-on must not take the app down
        log.exception("avswitch.local failed to register")


def get(driver_id):
    load_addons()
    return REGISTRY.get(driver_id or "icx") or REGISTRY["icx"]


def available():
    load_addons()
    return [{"id": d.id, "label": d.label} for d in REGISTRY.values()]
