# ICX AV Manager

[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-PayPal-0070ba?logo=paypal&logoColor=white)](https://paypal.me/btkca)

A small self-hosted web app that gives **Ruckus ICX** switches an AV-style control surface, in the spirit of the NETGEAR M4250 AV UI, on hardware you already own. Pick a profile (Dante, Q-SYS, AES67, NDI, ST 2110, AV-over-IP…) for a VLAN, put ports in it, review the exact CLI, push. It talks to the switch over SSH CLI only and never writes anything without your review.

![Ports](screenshots/ports.png)

> **Status:** used daily on an ICX 7450-48P and an ICX 7150-12P running FastIron 09.0.10. Other ICX models are untested. See [Compatibility](#compatibility). Preview-only is the default, so trying it can't change your switch.

## Quick start (Docker)

Paste this into a **Portainer stack**, **Dockge**, your Docker host, or save it as `docker-compose.yml` and run `docker compose up -d`:

```yaml
services:
  icx-av:
    image: ghcr.io/btk-dev-ca/icx-av:latest
    container_name: icx-av
    restart: unless-stopped
    ports:
      - "8088:8088"
    volumes:
      - icx-av-data:/data
    environment:
      - TZ=Etc/UTC                  # your time zone
      - ICXAV_DEMO_DATA=/data/demo
      - ICXAV_LISTEN=0.0.0.0
volumes:
  icx-av-data:
```

Open `http://<host>:8088`, create the admin account, and you'll see a **simulated ICX 7450** to play with (push works against the simulator). Add your real switch under **Settings → Add switch**; the demo disappears once a real switch exists.

Images are built for `amd64` and `arm64` (Raspberry Pi 4/5, most NAS boxes). Pin a version (`:0.7.0`) instead of `:latest` if you prefer to update by hand.

Prefer a host folder over a named volume? Use `- /opt/icx-av/data:/data` and run `sudo mkdir -p /opt/icx-av/data && sudo chown 1000:1000 /opt/icx-av/data` first (the container runs as uid 1000).

**Build it yourself instead:** clone the repo and run `sudo ./install.sh`. It builds the image, keeps the previous one as `icx-av:previous` for rollback, and runs from `/opt/icx-av`.

**Without Docker:** `pip install "paramiko>=3.4,<4"`, then `python3 -m avswitch` (demo) or `python3 -m avswitch -c config.toml`.

## Adding a switch

1. On the ICX, create a dedicated account. Read-only is privilege 5, but some releases don't let level 5 run `show running-config`; in that case use level 0 and keep push off.
   ```
   username avmgr privilege 5 password <pick one>
   ```
2. **Settings → Add switch:** IP, SSH user and password, **protected ports** (the path to the switch's management address, e.g. the router uplink), router / Wi-Fi AP / uplink ports, then **Add and test**. It logs in, runs `show version` and pins the SSH host key.
3. Leave **Allow push** off until the previews look right for a while.

Passwords are stored in `/data/secrets` (mode 600) and never sent back to the page.

## What it does

Tabs: **Ports · VLANs · Profile Manager · PoE · Health · Changes · Backups · Status · Settings.**

- **Ports.** A front-panel view of every module. Fill colour = untagged VLAN, stripes = tagged, green LED = link, PoE watts, lock = protected, amber outline = edited but not pushed. Click, shift-click, drag or Ctrl/⌘-click to select; set untagged/tagged VLANs, name and admin state. What a VLAN *does* comes from its profile, not from per-port presets.
- **VLANs.** Every VLAN with its profile, querier candidate tick, members and static groups. Create and delete VLANs. Below it, an M4250-style membership matrix (click cycles · → U → T).
- **Profile Manager.** Built-in profiles you can clone and edit: Data; Dante; Video + Dante audio (Dante AV); NDI; Q-SYS (Q-LAN preset); Q-SYS (Audinate preset); AES67; ST 2110-30 / RAVENNA; 1G AV-over-IP video; Crestron DM-NVX; SDVoE (10G); Lighting: sACN (E1.31); Lighting: Art-Net. Each profile sets IGMP (unmanaged / off / passive / querier, version, fast-leave), member-port rules (trust DSCP, EEE off) and QoS (DSCP → queue, strict or not). Values come from each vendor's own network guide. FastIron's QoS map and scheduler are switch-wide, so the rules of every profile in use are merged and shown at the bottom. **AVB / Milan is listed but refused**: these switches have no 802.1AS / Qav / MSRP hardware.
- **Static groups follow membership** by default: with an AV profile, `multicast static-group` entries are rewritten whenever a port joins or leaves the VLAN. With a working querier you may not need them at all.
- **PoE.** Budget bar, the three priority groups with "turn group off/on", and a per-port table (on/off, priority, live draw, class). **Power-cycle** is immediate (off, 5 s, on; config unchanged).
- **Health.** Checks the live config against Audinate's Dante network requirements and the port roles you set: no querier, EEE on a Dante port, ports not trusting DSCP, WRR scheduler, stale static groups, an AV VLAN reaching a router or Wi-Fi port, primary and secondary Dante on one port, querier election across switches, sACN sharing a VLAN with Dante (both use 239.255.0.0/16). Most findings have a "Fix in working copy" button.
- **Changes.** The exact CLI it will send, in order, the exact rollback CLI, and what the change would fix or break. Copy or download it and paste it yourself if you prefer.
- **Backups and recall.** The running config is pulled every 6 h and around every push; a copy is kept only when it changed. Label, pin, view, diff, download, import a pasted config, and **recall** any backup into the working copy. **Scenes** are named working copies you can recall like show files.
- **Status.** Chassis card (PSUs, fans, temperatures), a read-only command line (any single `show` command; anything else is refused) and the audit log.
- **Accounts.** Admin or view-only. PBKDF2-hashed passwords, HttpOnly session cookie, lockout after 5 wrong passwords.
- **Appearance.** Auto, Light, Grey or Dark, per browser. VLAN colours are per VLAN id and the same on every switch.

## Safety model

1. **Preview only by default.** Without "Allow push", the transport refuses everything except a fixed list of `show` commands. This is enforced in the SSH layer, not just the UI.
2. **Push needs three things:** Allow push for that switch, arming it in the UI (disarms itself after 10 min), and the plan hash you previewed. If the plan changes after the preview, the push is refused.
3. **Drift check.** Right before pushing it re-reads the running config; if the switch changed since the preview, nothing is sent.
4. **Backup first**, then lines go one by one. If the switch rejects a line, it stops and rolls back.
5. **Verify.** It re-reads the config and compares it with the plan. Any mismatch → rollback.
6. **Confirm or auto-rollback.** After a verified push you get 120 s (configurable) to press Confirm, or it rolls back by itself. Pending state survives a restart.
7. **Nothing is saved** to startup-config until you press "Save running → startup" (`write memory`), and that's refused while a push is unconfirmed. Afterwards it reads the startup config back and shows whether it matches.
8. **Protected ports, including its own.** The app finds the switch port its own traffic arrives on (`show arp` / `show mac-address`) and never changes VLANs, admin state or PoE on it, nor on the protected ports you list. It won't delete the management VLAN.
9. **External edits aren't lost.** If the switch changes underneath your unpushed edits, they are replayed on top of the new config instead of silently reverting someone else's change.
10. SSH host keys are pinned; credentials live only under `/data/secrets`; POSTs need a custom header (no cross-site requests).

The CLI generator is tested by replaying every plan and its rollback through a FastIron simulator and checking the result matches exactly (including a fuzz test of thousands of random edit sequences). The SSH layer is tested against a fake ICX SSH server.

## Compatibility

| | Status |
|---|---|
| ICX 7450-48P, FastIron 09.0.10 | **Used in production** |
| ICX 7150-12P, FastIron 09.0.10 | **Used in production** |
| Other standalone ICX (7150 / 7250 / 7650 / 7850), FastIron 08.0.9x – 09.0.x | Expected to work, untested. Same CLI family; the panel is built from the modules in your config |
| FastIron 10.0.x | Untested |
| Stacks (unit 2+ ports, stack links) | Not handled yet |
| Non-PoE models | Expected to work, untested |

The parts most likely to differ between releases are the parsers for `show` output (chassis, PoE, LLDP, multicast). When one doesn't match, the app shows "—" rather than guessing; it never affects what is pushed. If your switch doesn't work, please [open an issue](../../issues/new/choose) with `show version`, the relevant `show` output and (scrubbed) running config.

Commands that are less certain across releases, and what happens if your switch rejects them (the line fails, the push stops and rolls back):

| Command | Notes |
|---|---|
| VLAN `multicast tracking` (IGMPv3 fast leave) | From the FastIron multicast guide |
| `ip multicast query-interval` / `max-response-time` | Check after the first push |
| `eee` / `no eee` per interface | Only sent where the config already says `eee` |
| Querier source address on a VLAN without a VE | Check *Status → show ip multicast vlan* after the first push |

Anything the app doesn't model (spanning tree, LAGs, ACLs, VEs, SNMP…) is left alone and never appears in a plan.

## Dante notes

- QoS: PTP CS7/56 high, audio + PTPv2 EF/46 medium, strict priority. FastIron maps DSCP 46 → priority 5 by default, which `mixed-sp-wrr` doesn't make strict, so the Dante profile remaps 46 → 6 and uses `mixed-sp-wrr` (qosp7 and qosp6 strict).
- ICX trusts 802.1p by default and Dante only marks DSCP, so every port in a Dante VLAN gets `trust dscp`, including trunks that carry it.
- IGMP: snooping on, querier candidate on every switch that carries the VLAN; they elect one per VLAN (lowest source address wins) and a candidate takes over on its own if it loses the link.
- EEE off on every Dante port.

## Lighting notes

- sACN: snooping with one querier per VLAN, IGMPv2, EEE and QoS off (ETC Eos network requirements). Every universe is its own multicast group in 239.255.0.0/16, the same range Dante and NDI use, so give lighting its own VLAN.
- Art-Net: broadcast by default, so the profile only sets snooping passive and EEE off. Broadcast starts to struggle around 40 universes; above that, set the console to unicast.
- ETC also asks for unregistered multicast to be forwarded (older gateways don't send joins) and flow control off. Both are switch-wide on ICX, so the app reports rather than changes them.

## Development

- `avswitch/icx.py` parser/renderer · `plan.py` edits, profiles, health, CLI diff · `sim.py` FastIron simulator · `transport.py` SSH/telnet/file/sim with the read-only guard · `service.py` snapshots, push, verify, rollback · `server.py` API · `static/` UI · `catalog.py` profiles · `status.py` `show` parsers · `drivers.py` switch families.
- Tests: `pip install paramiko pytest && python -m pytest -q tests`. `python -m tests.fake_icx_ssh sample/icx7450-demo.cfg` runs a fake ICX you can point the app at.
- Releases: tag `vX.Y.Z` and GitHub Actions builds and publishes `ghcr.io/btk-dev-ca/icx-av:X.Y.Z` and `:latest`.

## Support

ICX AV Manager is free. If it saved you time, you can [buy me a coffee via PayPal](https://paypal.me/btkca) ☕. GitHub also shows a **Sponsor** button at the top of the repo that points to the same link.

## Licence

MIT. Not affiliated with Ruckus / CommScope, Audinate, NETGEAR or any other vendor named here; their names are used only to describe compatibility.
