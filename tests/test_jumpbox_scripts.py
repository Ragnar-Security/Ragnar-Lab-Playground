"""The jumpbox is the router for every lab VLAN. Its tooling must rebuild that
router exactly, never rewrite live network config by surprise, keep the
Tailscale key off every command line, and never lock the operator out."""

import configparser
import fnmatch
import importlib.util
import ipaddress
import json
import os
import pty
import re
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.backends.network_slots import parse_vlan_bands, proxmox_slot_cidr

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
NETGEN = SCRIPTS / "jumpbox_netgen.py"
CONFIGURE = SCRIPTS / "jumpbox_configure.sh"
PROVISION = SCRIPTS / "jumpbox_provision.sh"
ACCOUNTS = SCRIPTS / "jumpbox_accounts.sh"

LOG_CALL = 'printf "%s %s\\n" "$(basename "$0")" "$*" >> "$CALL_LOG"\n'
MUTATING = (
    "apt-get", "snap", "lvextend", "netplan apply", "netplan try",
    "systemctl restart", "systemctl reload", "systemctl enable", "systemctl try", "systemctl start", "sysctl -p",
    "qm create", "qm set", "qm resize", "qm start", "qm destroy", "qm stop",
    "curl", "passwd -l", "passwd -u", "chage",
)


def _netgen():
    spec = importlib.util.spec_from_file_location("jumpbox_netgen", NETGEN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _base_env(tmp_path: Path, site_text: str) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    site = tmp_path / "site.env"
    site.write_text(site_text)
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("JUMPBOX_") and k not in ("HEADSCALE_URL", "SUDO_USER", "SSH_CONNECTION", "SSH_CLIENT")
    }
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CALL_LOG=str(tmp_path / "calls.log"),
        SITE_ENV_FILE=str(site),
    )
    _tool(bin_dir, "id", 'if [ "$1" = "-u" ]; then echo 0; exit 0; fi\nexec /usr/bin/id "$@"\n')
    return env


def _calls(tmp_path: Path) -> str:
    log = tmp_path / "calls.log"
    return log.read_text() if log.exists() else ""


def _mutations(calls: str) -> list:
    return [line for line in calls.splitlines() if line.startswith(MUTATING)]


def _tree(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _run(script: Path, args, env, input=None, stdin=None):
    kwargs = {"input": input} if input is not None else {"stdin": stdin if stdin is not None else subprocess.DEVNULL}
    return subprocess.run(
        ["bash", str(script), *args], env=env, capture_output=True, text=True,
        timeout=60, **kwargs,
    )


# --- address plan -----------------------------------------------------------

@pytest.mark.parametrize("tag, gateway, first, last", [
    (100, "10.100.0.1/24", "10.100.0.50", "10.100.0.254"),
    (199, "10.199.0.1/24", "10.199.0.50", "10.199.0.254"),
    (200, "10.100.1.1/24", "10.100.1.50", "10.100.1.254"),
    (299, "10.199.1.1/24", "10.199.1.50", "10.199.1.254"),
    (300, "10.100.2.1/24", "10.100.2.50", "10.100.2.254"),
    (399, "10.199.2.1/24", "10.199.2.50", "10.199.2.254"),
    (400, "10.100.4.1/24", "10.100.4.50", "10.100.4.254"),
    (500, "10.200.4.1/24", "10.200.4.50", "10.200.4.254"),
])
def test_vlan_gateway_and_dhcp_pool_follow_the_lab_address_plan(tag, gateway, first, last):
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    assert ng.gateway(tag, bands) == gateway
    assert ng.dhcp_pool(tag, bands) == (first, last)


@pytest.mark.parametrize("tag", [99, 501, 600])
def test_vlans_outside_the_routed_bands_get_no_gateway(tag):
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    assert tag not in ng.vlan_tags(bands)
    with pytest.raises(ValueError):
        ng.gateway(tag, bands)


def test_jumpbox_routes_every_vlan_the_portal_hands_out():
    # A VLAN the portal assigns but the jumpbox does not serve leaves that
    # student's VMs without DHCP or a route; the allocator bounds are inclusive.
    from app import vlan_allocator

    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    (user_lo, user_hi), (ui_lo, ui_hi) = vlan_allocator._pool_for("user")
    (ge_lo, ge_hi), (gi_lo, gi_hi) = vlan_allocator._pool_for("group")
    portal = (set(range(user_lo, user_hi + 1)) | set(range(ui_lo, ui_hi + 1))
              | set(range(ge_lo, ge_hi + 1)) | set(range(gi_lo, gi_hi + 1)))
    served = set(ng.vlan_tags(bands))
    assert sorted(portal - served) == []
    gateways = [ng.gateway(t, bands) for t in served]
    assert len(set(gateways)) == len(gateways)


# Catches VLAN 200 (or any tag) belonging to the entry and internal bands at once.
def test_each_student_pool_sits_in_its_own_band():
    from app import vlan_allocator
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    (e_lo, e_hi), (i_lo, i_hi) = vlan_allocator._pool_for("user")
    assert {ng._band_for(t, bands).name for t in range(e_lo, e_hi + 1)} == {"entry"}
    assert {ng._band_for(t, bands).name for t in range(i_lo, i_hi + 1)} == {"internal"}
    assert (ng.gateway(142, bands), ng.gateway(242, bands)) == ("10.142.0.1/24", "10.142.1.1/24")


def test_overlapping_or_out_of_range_bands_are_rejected():
    ng = _netgen()
    with pytest.raises(ValueError):
        ng.parse_bands("a:100-200:0:0 b:150-250:0:1")
    with pytest.raises(ValueError):
        ng.parse_bands("a:100-300:0:0")  # 10.256.0.0 is not an address


# --- generated files ----------------------------------------------------------

def test_generated_netplan_is_valid_yaml_with_a_gateway_on_every_lab_vlan():
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    doc = yaml.safe_load(ng.render_netplan("ens18", "ens19", bands))
    net = doc["network"]
    assert net["version"] == 2
    assert net["ethernets"]["ens18"] == {"dhcp4": True}
    assert net["ethernets"]["ens19"] == {"dhcp4": False}
    vlans = net["vlans"]
    assert set(vlans) == {f"vlan{t}" for t in ng.vlan_tags(bands)}
    assert vlans["vlan100"] == {"id": 100, "link": "ens19", "addresses": ["10.100.0.1/24"]}
    assert vlans["vlan200"] == {"id": 200, "link": "ens19", "addresses": ["10.100.1.1/24"]}
    assert vlans["vlan399"] == {"id": 399, "link": "ens19", "addresses": ["10.199.2.1/24"]}
    assert vlans["vlan499"] == {"id": 499, "link": "ens19", "addresses": ["10.199.4.1/24"]}
    with pytest.raises(ValueError):
        ng.render_netplan("ens18", "ens19\n  evil: true", bands)


def test_dnsmasq_serves_twelve_hour_leases_on_lab_vlans_and_never_on_management():
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    lines = ng.render_dnsmasq(
        "ens18", bands, upstreams=["192.0.2.53"],
        reservations=["group-internal=02:00:00:00:00:01,dc,10"],
    ).splitlines()
    for required in ("no-resolv", "server=192.0.2.53", "no-dhcp-interface=ens18",
                     "interface=vlan*", "bind-dynamic"):
        assert required in lines
    ranges = [l for l in lines if l.startswith("dhcp-range=")]
    assert len(ranges) == len(ng.vlan_tags(bands))
    assert "dhcp-range=tag:vlan100,10.100.0.50,10.100.0.254,255.255.255.0,12h" in ranges
    assert "dhcp-range=tag:vlan200,10.100.1.50,10.100.1.254,255.255.255.0,12h" in ranges
    assert not any(",10.200.0." in r for r in ranges)
    assert "dhcp-range=tag:vlan300,10.100.2.50,10.100.2.254,255.255.255.0,12h" in ranges
    assert "dhcp-range=tag:vlan499,10.199.4.50,10.199.4.254,255.255.255.0,12h" in ranges
    hosts = [l for l in lines if l.startswith("dhcp-host=")]
    internal = [t for t in ng.vlan_tags(bands) if 400 <= t]
    assert len(hosts) == len(internal)
    assert "dhcp-host=02:00:00:00:00:01,dc,10.100.4.10,infinite" in hosts
    assert all(re.search(r"10\.\d+\.4\.10,", h) for h in hosts)


def test_zeek_watches_the_trunk_and_treats_lab_routes_as_local():
    ng = _netgen()
    assert "interface=ens19" in ng.render_zeek_node("ens19").splitlines()
    assert ng.render_zeek_networks(["10.0.0.0/8"]).splitlines()[-1].startswith("10.0.0.0/8")


# Catches the jumpbox advertising 10.0.0.0/8 again. Headscale hands a client
# every advertised route that overlaps a network the policy grants it, so a
# /8 lands whole in the client's route table (table 52, looked up before
# main) and shadows the student's own pivot route to an internal network the
# policy withholds. One /24 per routed VLAN reaches a client only when the
# policy grants that VLAN.
def test_the_jumpbox_advertises_one_slash24_per_routed_vlan():
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    routes = ng.advertised_routes(bands)
    assert len(routes) == len(set(routes)) == len(ng.vlan_tags(bands)) == 401
    assert routes[:3] == ["10.100.0.0/24", "10.101.0.0/24", "10.102.0.0/24"]
    assert routes[-1] == "10.200.4.0/24"
    for tag in (100, 200, 300, 400, 500):
        assert str(ipaddress.ip_interface(ng.gateway(tag, bands)).network) in routes
    assert all(ipaddress.ip_network(r).prefixlen == 24 for r in routes)
    out = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "routes", "--bands", ng.DEFAULT_BANDS],
                         capture_output=True, encoding='utf-8', check=True).stdout
    assert out == ",".join(routes) + "\n"


# Catches the jumpbox and the Headscale policy disagreeing on a network's address.
def test_advertised_routes_match_the_policy_slot_cidrs():
    ng = _netgen()
    spec = "entry:100-109:0:0 internal:200-209:100:1 group-entry:300-309:200:2 group-internal:400-410:300:4"
    portal = parse_vlan_bands(spec)
    assert ng.advertised_routes(ng.parse_bands(spec)) == [
        proxmox_slot_cidr(t, portal) for t in sorted(t for b in portal for t in range(b.first, b.last + 1))]


# --- configure (runs on the jumpbox) ----------------------------------------

SITE = (
    "HEADSCALE_URL=https://vpn.example.edu\n"
    "JUMPBOX_MGMT_IF=ens18\n"
    "JUMPBOX_TRUNK_IF=ens19\n"
)


# The jumpbox's advertisement for the default bands, built from the portal's
# address arithmetic rather than the jumpbox's: one /24 per VLAN, by tag.
_PORTAL_BANDS = parse_vlan_bands(_netgen().DEFAULT_BANDS)
_PORTAL_TAGS = sorted(t for b in _PORTAL_BANDS for t in range(b.first, b.last + 1))
DEFAULT_ROUTES = ",".join(proxmox_slot_cidr(t, _PORTAL_BANDS) for t in _PORTAL_TAGS)

def _gateway_snapshot(bands):
    """The IPv4 gateways as reported by ip after netplan applies the layout."""
    interfaces = []
    for band in bands:
        for tag in range(band.first, band.last + 1):
            network = ipaddress.ip_network(proxmox_slot_cidr(tag, bands))
            interfaces.append({"ifname": f"vlan{tag}", "addr_info": [
                {"family": "inet", "local": str(network.network_address + 1), "prefixlen": network.prefixlen},
            ]})
    return json.dumps(interfaces)


DEFAULT_IP_ADDRESSES = _gateway_snapshot(_PORTAL_BANDS)
IP_ADDRESS_CASE = '  "-j -4 address show") cat "$IP_ADDRESSES"; exit $? ;;\n'

# Every --apply installs the lab egress table and enables its unit; the stubs
# keep that unit's state in $UNIT_STATE_DIR so a converged run changes nothing.
EGRESS_SYSTEMCTL_CASES = (
    '  "is-active --quiet jumpbox-lab-egress.service") [ -f "$UNIT_STATE_DIR/egress-active" ] || exit 1 ;;\n'
    '  "is-enabled jumpbox-lab-egress.service")\n'
    '    if [ -f "$UNIT_STATE_DIR/egress-enabled" ]; then echo enabled; else echo disabled; exit 1; fi ;;\n'
    '  "enable jumpbox-lab-egress.service") touch "$UNIT_STATE_DIR/egress-enabled" ;;\n'
    '  "start jumpbox-lab-egress.service") touch "$UNIT_STATE_DIR/egress-active" ;;\n'
)


# dnsmasq as a unit with a main PID: start gives a new PID, stop clears it.
# Failure knobs: DNSMASQ_STOP_FAILS, DNSMASQ_START_FAILS_WITH_LAB (start fails
# while the lab-hosts file is installed), DNSMASQ_START_KEEPS_PID (the old
# process answers). A dnsmasq-absent marker means the service package is missing.
DNSMASQ_SYSTEMCTL_CASES = (
    '  "is-active --quiet dnsmasq") [ -f "$UNIT_STATE_DIR/dnsmasq-active" ] || exit 3 ;;\n'
    '  "show --property=MainPID --value dnsmasq") cat "$UNIT_STATE_DIR/dnsmasq-active" 2>/dev/null || echo 0 ;;\n'
    '  "cat dnsmasq.service") [ ! -f "$UNIT_STATE_DIR/dnsmasq-absent" ] || exit 1 ;;\n'
    '  "stop dnsmasq") [ -z "$DNSMASQ_STOP_FAILS" ] || exit 1; rm -f "$UNIT_STATE_DIR/dnsmasq-active" ;;\n'
    '  "start dnsmasq"|"restart dnsmasq")\n'
    '    if [ "$*" = "start dnsmasq" ] && [ -f "$UNIT_STATE_DIR/dnsmasq-active" ]; then exit 0; fi\n'
    '    if [ -n "$DNSMASQ_START_FAILS_WITH_LAB" ] && [ -e "$JUMPBOX_SYSROOT/etc/dnsmasq.d/jumpbox-lab-hosts.conf" ]; then\n'
    '      rm -f "$UNIT_STATE_DIR/dnsmasq-active"; exit 1; fi\n'
    '    n=$(cat "$UNIT_STATE_DIR/dnsmasq-pid" 2>/dev/null || echo 100)\n'
    '    [ -n "$DNSMASQ_START_KEEPS_PID" ] || n=$((n + 1))\n'
    '    echo "$n" > "$UNIT_STATE_DIR/dnsmasq-pid"; echo "$n" > "$UNIT_STATE_DIR/dnsmasq-active" ;;\n'
)


PROTECTION_FILE = "etc/jumpbox/tailnet-protection.json"
# What scripts/apply_headscale_policy.sh installs: two protected internal
# VLANs (a group's 400, a KOTH game's 450) and no staff exemption.
PROTECTION = {"vlans": [400, 450], "staff_ips": []}


NETWORKD_DIR = "run/systemd/network"
NETWORKD_CONFIG = "10-netplan-ens19.network"
NETPLAN_GENERATE_CASE = (
    f'  generate) staged="$3/{NETWORKD_DIR}"; mkdir -p "$staged";\n'
    f'    printf "[Match]\\nName=ens19\\n[Network]\\nVLAN=vlan100\\n" > "$staged/{NETWORKD_CONFIG}";\n'
    '    printf "%s\\n" "$staged" > "$UNIT_STATE_DIR/netplan-stage" ;;\n'
)


def _configure_env(tmp_path: Path, site_extra: str = "", protection=PROTECTION, *, live_bands=None):
    sysroot = tmp_path / "root"
    for d in ("etc/netplan", "sys/class/net/ens18", "sys/class/net/ens19", "run"):
        (sysroot / d).mkdir(parents=True)
    # The auth key's directory must sit under directories no one else can write.
    for d in (sysroot, sysroot / "run"):
        d.chmod(0o755)
    if protection is not None:
        (sysroot / PROTECTION_FILE).parent.mkdir(parents=True)
        (sysroot / PROTECTION_FILE).write_text(
            protection if isinstance(protection, str) else json.dumps(protection))
    env = _base_env(tmp_path, SITE + site_extra)
    bin_dir = tmp_path / "bin"
    for name in ("sysctl", "apt-get", "snap", "dnsmasq", "lvextend", "nft"):
        _tool(bin_dir, name, LOG_CALL)
    _tool(bin_dir, "netplan", LOG_CALL + 'case "$1" in\n' + NETPLAN_GENERATE_CASE + (
        f'  apply|try) live="$JUMPBOX_SYSROOT/{NETWORKD_DIR}"; mkdir -p "$live";\n'
        '    staged=$(cat "$UNIT_STATE_DIR/netplan-stage"); cp "$staged"/10-netplan-* "$live/" ;;\n'
        'esac\n'))
    _tool(bin_dir, "systemctl", LOG_CALL + 'case "$*" in\n' + EGRESS_SYSTEMCTL_CASES + DNSMASQ_SYSTEMCTL_CASES + 'esac\nexit 0\n')
    _tool(bin_dir, "qemu-ga", "exit 0\n")  # guest agent already installed
    _tool(bin_dir, "findmnt", "echo /dev/vda1\n")
    _tool(bin_dir, "ip", 'case "$*" in\n' + IP_ADDRESS_CASE + 'esac\nexit 1\n')
    addresses = tmp_path / "ip-addresses.json"
    addresses.write_text(DEFAULT_IP_ADDRESSES if live_bands is None else _gateway_snapshot(live_bands))
    env["IP_ADDRESSES"] = str(addresses)
    env["JUMPBOX_SYSROOT"] = str(sysroot)
    env["UNIT_STATE_DIR"] = str(tmp_path)
    return env, sysroot


NETPLAN = "etc/netplan/60-jumpbox-vlans.yaml"
DNSMASQ = "etc/dnsmasq.d/jumpbox.conf"
SYSCTL = "etc/sysctl.d/90-jumpbox-router.conf"


def test_configure_dry_run_shows_the_change_and_writes_nothing(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    before = _tree(sysroot)
    result = _run(CONFIGURE, [], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    assert f"/{NETPLAN}: new file; content not shown" in result.stdout
    assert "vlan100:" not in result.stdout
    assert "+dhcp-range=tag:vlan499,10.199.4.50,10.199.4.254,255.255.255.0,12h" in result.stdout
    assert "+net.ipv4.conf.all.rp_filter = 2" in result.stdout
    assert "--apply" in result.stdout


def test_configure_apply_converges_and_a_second_run_changes_nothing(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    # networkd can add the gateway addresses after the netplan command returns.
    (tmp_path / "ip-not-ready").touch()
    _tool(tmp_path / "bin", "ip", (
        'if [ "$*" = "-j -4 address show" ] && [ -f "$UNIT_STATE_DIR/ip-not-ready" ]; then\n'
        '    rm "$UNIT_STATE_DIR/ip-not-ready"; echo "[]"; exit 0\n'
        'fi\n'
        'case "$*" in\n' + IP_ADDRESS_CASE + 'esac\nexit 1\n'))
    first = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert first.returncode == 0, first.stdout + first.stderr
    netplan = sysroot / NETPLAN
    assert yaml.safe_load(netplan.read_text())["network"]["vlans"]["vlan300"]["addresses"] == ["10.100.2.1/24"]
    assert stat.S_IMODE(netplan.stat().st_mode) == 0o600
    assert "dhcp-range=tag:vlan100,10.100.0.50,10.100.0.254,255.255.255.0,12h" in (sysroot / DNSMASQ).read_text()
    sysctl = (sysroot / SYSCTL).read_text().splitlines()
    for line in ("net.ipv4.conf.all.rp_filter = 2", "net.ipv4.conf.default.rp_filter = 2"):
        assert line in sysctl
    # Forwarding is switched on only by the lab egress unit, once its table loaded.
    assert not [l for l in sysctl if "forward" in l and not l.startswith("#")]
    calls = _calls(tmp_path)
    assert "netplan apply" in calls
    assert calls.index("systemctl stop dnsmasq") < calls.index("systemctl start dnsmasq")
    assert "sysctl -p" in calls

    converged = _tree(sysroot)
    (tmp_path / "calls.log").unlink()
    second = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == []


DNSMASQ_LIMITS = "etc/systemd/system/dnsmasq.service.d/60-jumpbox-limits.conf"


# Catches dnsmasq failing to start on a full band string. With bind-dynamic it opens a
# UDP and a TCP DNS socket per address, and every VLAN interface has an IPv4 and an IPv6
# link-local address: 401 VLANs took 1,617 descriptors on a staging jumpbox, over
# systemd's default soft limit of 1,024 ("Too many open files").
def test_configure_raises_dnsmasq_open_file_limit_above_its_vlan_sockets(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"changes:   /{DNSMASQ_LIMITS} (mode 644)" in dry.stdout
    assert "would run: systemctl daemon-reload" in dry.stdout

    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    limits = sysroot / DNSMASQ_LIMITS
    assert stat.S_IMODE(limits.stat().st_mode) == 0o644
    lines = limits.read_text().splitlines()
    assert "[Service]" in lines
    limit = int(next(l for l in lines if l.startswith("LimitNOFILE=")).split("=", 1)[1])
    vlans = sum(1 for l in (sysroot / DNSMASQ).read_text().splitlines() if l.startswith("dhcp-range="))
    assert vlans == 401
    assert limit >= 4 * vlans + 1024
    # The new limit reaches dnsmasq only through a daemon-reload before the restart.
    calls = _calls(tmp_path).splitlines()
    assert calls.index("systemctl daemon-reload") < calls.index("systemctl start dnsmasq")


# Catches the lab egress drop waiting for --isolate-vlans (J2), or any later
# --apply leaving it out: every --apply installs it, validated, enabled and
# started, before IP forwarding is switched on.
def test_every_configure_apply_installs_the_lab_egress_table(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "changes:   /etc/nftables.d/jumpbox-lab-egress.nft (mode 644)" in dry.stdout
    assert '+        iifname "vlan*" oifname != "tailscale0" counter drop' in dry.stdout
    assert "would run: systemctl enable jumpbox-lab-egress.service" in dry.stdout

    first = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert first.returncode == 0, first.stdout + first.stderr
    egress = (sysroot / "etc/nftables.d/jumpbox-lab-egress.nft").read_text()
    assert _nft_structure(egress)[3] == TAILNET_RULES + EGRESS_RULES
    # Exactly the protection file's VLANs, and no staff exemption.
    assert _nft_sets(egress) == {"tailnet_internal": ["vlan400", "vlan450"],
                                 "tailnet_staff_v4": [], "tailnet_staff_v6": []}
    unit = (sysroot / "etc/systemd/system/jumpbox-lab-egress.service").read_text()
    assert "ExecStart=/usr/sbin/nft -f /etc/nftables.d/jumpbox-lab-egress.nft" in unit
    assert not (sysroot / "etc/nftables.d/jumpbox-vlan-isolation.nft").exists()  # J2 stays opt-in
    calls = _calls(tmp_path).splitlines()
    check = next(i for i, c in enumerate(calls) if c.startswith("nft -c -f "))
    assert check < calls.index("systemctl enable jumpbox-lab-egress.service")
    assert calls.index("systemctl start jumpbox-lab-egress.service") < calls.index(
        next(c for c in calls if c.startswith("sysctl -p")))

    converged = _tree(sysroot)
    (tmp_path / "calls.log").unlink()
    second = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == []


# Catches the jumpbox protecting a stale or invented VLAN list: it takes the
# set the apply script derived from the real assignments, and refuses to
# install anything when that file is missing or malformed.
def test_configure_takes_the_protected_vlans_and_staff_from_the_protection_file(tmp_path):
    env, sysroot = _configure_env(tmp_path, protection={"vlans": [250, 400], "staff_ips": ["100.64.0.10"]})
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    sets = _nft_sets((sysroot / "etc/nftables.d/jumpbox-lab-egress.nft").read_text())
    assert sets["tailnet_internal"] == ["vlan250", "vlan400"]
    assert sets["tailnet_staff_v4"] == ["100.64.0.10"]

    for i, bad in enumerate((None, "{not json", {"vlans": [400]},
                             {"vlans": [1], "staff_ips": []},
                             {"vlans": [400], "staff_ips": ["100.64.0.0/10"]},
                             {"vlans": [], "staff_ips": ["nope"]})):
        bad_dir = tmp_path / f"bad{i}"
        bad_env, bad_root = _configure_env(bad_dir, protection=bad)
        before = _tree(bad_root)
        refused = _run(CONFIGURE, ["--apply", "--no-try"], bad_env)
        assert refused.returncode != 0, bad
        assert "tailnet-protection.json" in refused.stderr, refused.stderr
        assert _tree(bad_root) == before
        assert _mutations(_calls(bad_dir)) == []


def test_configure_apply_refuses_without_nft_and_dry_run_only_notes_it(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    _without_nft(tmp_path, env)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode != 0 and "nftables" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "nft not installed" in dry.stdout + dry.stderr


def _apply_with_netplan_try(env):
    controller, terminal = pty.openpty()
    try:
        return _run(CONFIGURE, ["--apply"], env, stdin=terminal)
    finally:
        os.close(terminal)
        os.close(controller)


def test_configure_uses_netplan_try_so_a_bad_change_reverts_itself(tmp_path):
    env, _ = _configure_env(tmp_path)
    result = _apply_with_netplan_try(env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path)
    assert "netplan try --timeout 120" in calls
    assert "netplan apply" not in calls


@pytest.mark.parametrize("difference", ["different-content", "missing", "extra"])
def test_configure_rolls_back_when_netplan_try_leaves_old_networkd_files(tmp_path, difference):
    env, sysroot = _configure_env(tmp_path)
    managed = sysroot / NETPLAN
    managed.write_text("network:\n  version: 2\n  ethernets:\n    ens20:\n      dhcp4: false\n")
    live = sysroot / NETWORKD_DIR
    live.mkdir(parents=True)
    _tool(tmp_path / "bin", "netplan", LOG_CALL + 'case "$1" in\n' + NETPLAN_GENERATE_CASE + (
        '  try) echo "Reverting." ;;\n'
        f'  apply) cat "$JUMPBOX_SYSROOT/{NETPLAN}" > "$UNIT_STATE_DIR/last-applied-netplan" ;;\n'
        'esac\n'))
    if difference != "missing":
        trunk = "ens20" if difference == "different-content" else "ens19"
        (live / NETWORKD_CONFIG).write_text(f"[Match]\nName={trunk}\n[Network]\nVLAN=vlan100\n")
    if difference == "extra":
        (live / "10-netplan-ens20.network").write_text("[Match]\nName=ens20\n")
    before = managed.read_bytes()

    result = _apply_with_netplan_try(env)
    assert result.returncode != 0, result.stderr
    assert "Done." not in result.stdout
    assert "networkd" in result.stderr
    assert managed.read_bytes() == before
    assert (tmp_path / "last-applied-netplan").read_bytes() == before
    calls = _calls(tmp_path).splitlines()
    assert calls.index("netplan try --timeout 120") < calls.index("netplan apply")
    assert "systemctl start dnsmasq" not in calls


def test_configure_reapplies_the_previous_network_when_netplan_apply_errors(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    managed = sysroot / NETPLAN
    managed.write_text("network:\n  version: 2\n  ethernets:\n    ens20:\n      dhcp4: false\n")
    before = managed.read_bytes()
    _tool(tmp_path / "bin", "netplan", LOG_CALL + 'case "$1" in\n' + NETPLAN_GENERATE_CASE + (
        '  apply)\n'
        '    last="$UNIT_STATE_DIR/last-applied-netplan";\n'
        '    if [ ! -f "$last" ]; then touch "$last"; exit 1; fi\n'
        f'    cat "$JUMPBOX_SYSROOT/{NETPLAN}" > "$last" ;;\n'
        'esac\n'))

    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode != 0, result.stderr
    assert "Done." not in result.stdout
    assert managed.read_bytes() == before
    assert _calls(tmp_path).splitlines().count("netplan apply") == 2
    assert (tmp_path / "last-applied-netplan").read_bytes() == before


def test_gateway_wait_allows_more_time_for_a_large_layout(monkeypatch):
    ng = _netgen()
    now = 0

    def sleep(seconds):
        nonlocal now
        now += seconds

    def snapshot(*args, timeout):
        return DEFAULT_IP_ADDRESSES if now > 30 else "[]"

    monkeypatch.setattr(ng, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(ng.subprocess, "check_output", snapshot)
    assert ng.main(["wait-gateways"]) == 0


@pytest.mark.parametrize("wake_at", [29.9, 31], ids=["just-before-deadline", "after-deadline"])
def test_gateway_wait_preserves_missing_gateway_diagnostic_at_deadline(monkeypatch, capsys, wake_at):
    ng = _netgen()
    now = 0

    def snapshot(command, *, timeout):
        nonlocal now
        if now == 0:
            now = 29
        elif timeout < 1 or now >= 30.05:
            raise subprocess.TimeoutExpired(command, timeout)
        else:
            now = 30.1
        return "[]"

    def sleep(seconds):
        nonlocal now
        now = wake_at

    monkeypatch.setattr(ng, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(ng.subprocess, "check_output", snapshot)
    assert ng.main(["wait-gateways", "--bands", "entry:100-100:0:0"]) != 0
    assert "vlan100 does not have its IPv4 gateway 10.100.0.1/24" in capsys.readouterr().err


@pytest.mark.parametrize("use_try, missing_gateway", [
    (True, "vlan100"),
    (False, "vlan500"),
], ids=["try-reverted", "apply-wrong-prefix"])
def test_configure_rolls_back_when_netplan_exits_zero_without_the_gateways(
        tmp_path, use_try, missing_gateway):
    env, sysroot = _configure_env(tmp_path)
    managed = sysroot / NETPLAN
    managed.write_text("network:\n  version: 2\n  ethernets:\n    ens19:\n      dhcp4: false\n")
    managed.chmod(0o640)
    unmanaged = managed.with_name("01-management.yaml")
    unmanaged.write_text("network:\n  version: 2\n  ethernets:\n    ens18:\n      dhcp4: true\n")
    archive = managed.with_name("02-custom-vlans.yaml.saved")
    archive.write_text("network:\n  version: 2\n  vlans:\n    vlan100:\n      id: 100\n"
                       "      link: ens19\n      addresses: [10.100.0.1/24]\n")
    before = _tree(managed.parent)

    addresses = Path(env["IP_ADDRESSES"])
    live = json.loads(addresses.read_text())
    if use_try:
        live = [{"ifname": row["ifname"], "addr_info": []} for row in live]
    else:
        live[-1]["addr_info"][0]["prefixlen"] = 25
    addresses.write_text(json.dumps(live))
    _tool(tmp_path / "bin", "netplan", LOG_CALL + 'case "$1" in\n' + NETPLAN_GENERATE_CASE + (
        '  try) echo "Reverting." ;;\n'
        f'  apply) cat "$JUMPBOX_SYSROOT/{NETPLAN}" > "$UNIT_STATE_DIR/last-applied-netplan" ;;\n'
        'esac\n'))

    result = _apply_with_netplan_try(env) if use_try else _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Done." not in result.stdout
    assert missing_gateway in result.stderr
    assert _tree(managed.parent) == before
    assert (tmp_path / "last-applied-netplan").read_bytes() == before[managed.name][0]
    calls = _calls(tmp_path).splitlines()
    assert calls.count("netplan apply") == (1 if use_try else 2)
    assert "systemctl start dnsmasq" not in calls


def test_configure_will_not_apply_netplan_without_a_terminal_to_confirm(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply"], env)
    assert result.returncode != 0
    assert "netplan try" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


@pytest.mark.parametrize("path, text", [
    ("etc/netplan/70-group-vlans.yaml",
     "network:\n  version: 2\n  vlans:\n    vlan300:\n      id: 300\n      link: ens19\n"
     "      addresses: [10.100.2.1/24]\n"),
    ("etc/dnsmasq.conf",
     "no-resolv\ndhcp-range=ens19.100,10.100.0.50,10.100.0.255,255.255.255.0,12h\n"),
])
def test_configure_refuses_to_apply_over_a_hand_built_config_it_would_duplicate(tmp_path, path, text):
    env, sysroot = _configure_env(tmp_path)
    (sysroot / path).parent.mkdir(parents=True, exist_ok=True)
    (sysroot / path).write_text(text)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode != 0
    assert Path(path).name in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_configure_grows_an_lvm_root_into_the_whole_volume_group(tmp_path):
    # The Ubuntu installer gives the root LV half the VG; the jumpbox filled
    # its disk and dnsmasq could no longer write its lease file.
    env, sysroot = _configure_env(tmp_path)
    bin_dir = tmp_path / "bin"
    free = tmp_path / "vg_free"
    free.write_text("3839\n")
    env["VG_FREE_FILE"] = str(free)
    _tool(bin_dir, "findmnt", "echo /dev/mapper/ubuntu--vg-ubuntu--lv\n")
    _tool(bin_dir, "lvs", "echo '  ubuntu-vg'\n")
    _tool(bin_dir, "vgs", 'printf "  %s\\n" "$(cat "$VG_FREE_FILE")"\n')
    _tool(bin_dir, "lvextend", LOG_CALL + 'echo 0 > "$VG_FREE_FILE"\n')
    grow = "lvextend -r -l +100%FREE /dev/mapper/ubuntu--vg-ubuntu--lv"

    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert grow in dry.stdout
    assert grow not in _calls(tmp_path)

    applied = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert _calls(tmp_path).count(grow) == 1
    again = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _calls(tmp_path).count(grow) == 1


def _fake_tailscale(tmp_path: Path, state: str) -> Path:
    log = tmp_path / "tailscale.log"
    _tool(tmp_path / "bin", "tailscale",
          'printf "ARGV %s\\n" "$*" >> "$TS_LOG"\n'
          'env > "$TS_LOG.env"\n'
          'case "$1" in\n'
          f"  status) echo '{{\"BackendState\": \"{state}\"}}' ;;\n"
          '  up) for a; do case "$a" in --auth-key=file:*)\n'
          '      f="${a#--auth-key=file:}"\n'
          '      printf "KEYFILE %s\\n" "$(cat "$f")" >> "$TS_LOG"\n'
          '      printf "KEYMODE %s\\n" "$(ls -l "$f" | cut -c1-10)" >> "$TS_LOG"\n'
          '      printf "%s" "$f" > "$TS_LOG.path" ;; esac; done ;;\n'
          "esac\n")
    return log


def test_tailscale_auth_key_reaches_tailscale_without_ever_being_on_a_command_line(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    log = _fake_tailscale(tmp_path, "NeedsLogin")
    env["TS_LOG"] = str(log)
    key = "hskey-auth-" + "Zq8sExampleOnly0123456789"
    args = ["--apply", "--no-try", "--tailscale"]
    result = _run(CONFIGURE, args + ["--authkey-stdin"], env, input=key + "\n")
    assert result.returncode == 0, result.stdout + result.stderr

    text = log.read_text()
    argv = [l for l in text.splitlines() if l.startswith("ARGV")]
    up = next(l for l in argv if l.startswith("ARGV up")).split()
    for flag in ("--login-server=https://vpn.example.edu", f"--advertise-routes={DEFAULT_ROUTES}",
                 "--snat-subnet-routes=false", "--stateful-filtering=false"):
        assert flag in up
    # Headscale 0.29 refuses requested tags together with a tagged key.
    assert not any(flag.startswith("--advertise-tags") for flag in up)
    assert key not in "\n".join(argv)
    assert f"KEYFILE {key}" in text
    assert "KEYMODE -rw-------" in text
    assert not Path((tmp_path / "tailscale.log.path").read_text()).exists()
    assert key not in Path(str(log) + ".env").read_text()
    assert key not in result.stdout + result.stderr + _calls(tmp_path)


def test_tailscale_on_a_joined_jumpbox_reasserts_routing_without_a_key(tmp_path):
    env, sysroot = _configure_env(tmp_path)
    log = _fake_tailscale(tmp_path, "Running")
    env["TS_LOG"] = str(log)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    argv = [l for l in log.read_text().splitlines() if l.startswith("ARGV")]
    assert not any(l.startswith("ARGV up") for l in argv)
    set_line = next(l for l in argv if l.startswith("ARGV set")).split()
    for flag in (f"--advertise-routes={DEFAULT_ROUTES}", "--snat-subnet-routes=false",
                 "--stateful-filtering=false"):
        assert flag in set_line
    assert "10.0.0.0/8" not in log.read_text()


# Catches a site override putting the whole 10.0.0.0/8 back into every
# client's route table: the routes now follow VLAN_BANDS only.
def test_configure_refuses_the_retired_jumpbox_ts_routes_setting(tmp_path):
    env, sysroot = _configure_env(tmp_path, "JUMPBOX_TS_ROUTES=10.0.0.0/8\n")
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--tailscale"], env)
    assert result.returncode != 0
    assert "JUMPBOX_TS_ROUTES" in result.stderr and "VLAN_BANDS" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def _ssh_env(tmp_path: Path, authorized_keys: str):
    env, sysroot = _configure_env(tmp_path, "JUMPBOX_ADMIN_USER=labadmin\n")
    home = tmp_path / "home" / "labadmin"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "authorized_keys").write_text(authorized_keys)
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "getent", f'[ "$2" = labadmin ] && echo "labadmin:x:1000:1000::{home}:/bin/bash"\n')
    _tool(bin_dir, "sshd", LOG_CALL + '[ "$1" = -T ] && echo "passwordauthentication no"\nexit 0\n')
    return env, sysroot


def test_ssh_keys_only_refuses_when_the_admin_has_no_authorized_key(tmp_path):
    # A commented-out key logs nobody in.
    env, sysroot = _ssh_env(
        tmp_path, "# ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyMaterial old@example\n")
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-keys-only"], env)
    assert result.returncode != 0
    assert "authorized" in result.stderr and "labadmin" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_ssh_keys_only_disables_password_logins_once_the_admin_has_a_key(tmp_path):
    env, sysroot = _ssh_env(
        tmp_path, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyMaterial admin@example\n")
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-keys-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    conf = (sysroot / "etc/ssh/sshd_config.d/10-jumpbox-keys-only.conf").read_text().splitlines()
    assert "PasswordAuthentication no" in conf
    assert "KbdInteractiveAuthentication no" in conf
    calls = _calls(tmp_path)
    assert "sshd -t" in calls
    assert "systemctl try-reload-or-restart ssh" in calls


def test_ssh_keys_only_retries_after_a_failed_reload(tmp_path):
    env, sysroot = _ssh_env(tmp_path, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyMaterial\n")
    args = ["--apply", "--no-try", "--ssh-keys-only"]
    _tool(tmp_path / "bin", "systemctl", LOG_CALL + (
        'case "$*" in\n' + EGRESS_SYSTEMCTL_CASES + DNSMASQ_SYSTEMCTL_CASES +
        '  "try-reload-or-restart ssh") [ -z "$SSH_RELOAD_FAIL" ] || exit 1; '
        'touch "$UNIT_STATE_DIR/ssh-reloaded" ;;\n'
        'esac\nexit 0\n'))

    failed = _run(CONFIGURE, args, dict(env, SSH_RELOAD_FAIL="1"))
    assert failed.returncode != 0
    retried = _run(CONFIGURE, args, env)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert (tmp_path / "ssh-reloaded").exists()
    assert "PasswordAuthentication no" in (
        sysroot / "etc/ssh/sshd_config.d/10-jumpbox-keys-only.conf").read_text()


# --- staff-only SSH filter ----------------------------------------------------

STAFF = "100.64.0.10, fd7a:115c:a1e0::a 100.64.0.11,fd7a:115c:a1e0::b"
SSH_NFT = "etc/nftables.d/jumpbox-ssh.nft"
SSH_UNIT = "etc/systemd/system/jumpbox-ssh-filter.service"


def _rules(text: str) -> list:
    return [l.strip() for l in text.splitlines() if "tcp dport 22" in l]


def test_ssh_filter_orders_loopback_management_staff_then_drop_with_mixed_family_sets():
    ng = _netgen()
    text = ng.render_ssh_filter("ens18", ["100.64.0.10", "fd7a:115c:a1e0::a", "100.64.0.11"])
    assert _rules(text) == [
        'iifname "lo" tcp dport 22 accept',
        'iifname "ens18" tcp dport 22 accept',
        'iifname "tailscale0" ip saddr @staff_v4 tcp dport 22 accept',
        'iifname "tailscale0" ip6 saddr @staff_v6 tcp dport 22 accept',
        "tcp dport 22 counter drop",
    ]
    assert "hook input priority -10; policy accept;" in text
    # Idempotent load: declare, delete, then recreate.
    lines = [l for l in text.splitlines() if l.startswith(("table", "delete"))]
    assert lines == ["table inet jumpbox_ssh", "delete table inet jumpbox_ssh",
                     "table inet jumpbox_ssh {"]
    v4 = re.search(r"set staff_v4 \{.*?\n\s*\}", text, re.S).group(0)
    v6 = re.search(r"set staff_v6 \{.*?\n\s*\}", text, re.S).group(0)
    assert "ipv4_addr" in v4 and "100.64.0.10" in v4 and "100.64.0.11" in v4 and ":" not in v4.split("{", 1)[1]
    assert "ipv6_addr" in v6 and "fd7a:115c:a1e0::a" in v6 and "100.64" not in v6


def test_ssh_filter_is_deterministic_and_ignores_order_and_duplicates():
    ng = _netgen()
    a = ng.render_ssh_filter("ens18", ["100.64.0.11", "fd7a:115c:a1e0::a", "100.64.0.10"])
    b = ng.render_ssh_filter("ens18", ["100.64.0.10", "100.64.0.10", "100.64.0.11", "fd7a:115c:a1e0::a"])
    assert a == b == ng.render_ssh_filter("ens18", ["100.64.0.10", "100.64.0.11", "fd7a:115c:a1e0::a"])


def test_ssh_filter_with_no_staff_is_still_a_valid_table_for_management_and_loopback_only():
    ng = _netgen()
    text = ng.render_ssh_filter("ens18", [])
    assert "elements" not in text  # nft rejects an empty element list
    assert _rules(text)[:2] == ['iifname "lo" tcp dport 22 accept', 'iifname "ens18" tcp dport 22 accept']
    assert _rules(text)[-1] == "tcp dport 22 counter drop"
    assert text.count("{") == text.count("}")


@pytest.mark.parametrize("bad", ["not-an-ip", "100.64.0.999", "100.64.0.10; drop"])
def test_ssh_filter_rejects_malformed_staff_addresses_and_interface_names(bad):
    ng = _netgen()
    with pytest.raises(ValueError):
        ng.render_ssh_filter("ens18", [bad])
    with pytest.raises(ValueError):
        ng.render_ssh_filter('ens18" accept #', [])


def test_ssh_filter_unit_loads_before_the_network_and_sshd_and_removes_its_table():
    ng = _netgen()
    unit = ng.render_ssh_filter_unit("/etc/nftables.d/jumpbox-ssh.nft")
    lines = unit.splitlines()
    for required in ("DefaultDependencies=no",
                     "Before=network-pre.target ssh.socket ssh.service",
                     "Type=oneshot", "RemainAfterExit=yes",
                     "ExecStart=/usr/sbin/nft -f /etc/nftables.d/jumpbox-ssh.nft",
                     # Reload swaps the table atomically; a bad file leaves the old one in place.
                     "ExecReload=/usr/sbin/nft -f /etc/nftables.d/jumpbox-ssh.nft",
                     # The leading "-" keeps a missing table from failing a stop.
                     "ExecStop=-/usr/sbin/nft delete table inet jumpbox_ssh",
                     "WantedBy=multi-user.target"):
        assert required in lines
    assert unit == ng.render_ssh_filter_unit("/etc/nftables.d/jumpbox-ssh.nft")


def test_netgen_cli_emits_the_filter_and_unit():
    out = subprocess.run(
        ["python3", "-X", "utf8", str(NETGEN), "ssh-filter", "--mgmt-if", "ens18", "--staff-ips", STAFF],
        capture_output=True, encoding='utf-8', check=True).stdout
    assert "100.64.0.11" in out and "fd7a:115c:a1e0::b" in out
    unit = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "ssh-filter-unit"],
                          capture_output=True, encoding='utf-8', check=True).stdout
    assert "jumpbox-ssh.nft" in unit


def _ssh_filter_env(tmp_path: Path, staff: str = STAFF):
    extra = f"JUMPBOX_SSH_STAFF_IPS=\"{staff}\"\n" if staff else ""
    env, sysroot = _configure_env(tmp_path, extra)
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "nft", LOG_CALL)
    # No host sshd, no real unit state, no real routing table. Tests set SSHD_PORTS,
    # SSHD_LISTEN, SSHD_RC, SOCKET_LISTEN, SOCKET_RC, ROUTE_DEV, ROUTE_FAIL.
    _tool(bin_dir, "sshd", LOG_CALL + (
        'set -f\nfor p in $SSHD_PORTS; do echo "port $p"; done\n'
        'for a in $SSHD_LISTEN; do echo "listenaddress $a"; done\nexit ${SSHD_RC:-0}\n'))
    _tool(bin_dir, "systemctl", LOG_CALL + (
        'case "$*" in\n' + EGRESS_SYSTEMCTL_CASES + DNSMASQ_SYSTEMCTL_CASES +
        '  "show -p Listen ssh.socket") printf "%b" "$SOCKET_LISTEN"; exit ${SOCKET_RC:-0} ;;\n'
        '  "is-active --quiet jumpbox-ssh-filter.service") [ -f "$UNIT_STATE_DIR/ssh-filter-active" ] || exit 1 ;;\n'
        '  "is-enabled jumpbox-ssh-filter.service")\n'
        '    if [ -f "$UNIT_STATE_DIR/ssh-filter-enabled" ]; then echo enabled; else echo disabled; exit 1; fi ;;\n'
        '  "enable jumpbox-ssh-filter.service") touch "$UNIT_STATE_DIR/ssh-filter-enabled" ;;\n'
        '  "daemon-reload") [ "$NFT_ACTIVATION_FAIL" != daemon-reload ] || exit 1 ;;\n'
        '  "start jumpbox-ssh-filter.service") touch "$UNIT_STATE_DIR/ssh-filter-active"; '
        f'cp "$JUMPBOX_SYSROOT/{SSH_NFT}" "$UNIT_STATE_DIR/loaded-ssh-filter" ;;\n'
        '  "reload jumpbox-ssh-filter.service") [ "$NFT_ACTIVATION_FAIL" != reload ] || exit 1; '
        f'cp "$JUMPBOX_SYSROOT/{SSH_NFT}" "$UNIT_STATE_DIR/loaded-ssh-filter" ;;\n'
        'esac\nexit 0\n'))
    _tool(bin_dir, "ip", (
        'case "$*" in\n' + IP_ADDRESS_CASE +
        '  "-o route get "*|"-6 -o route get "*)\n'
        '    [ -z "$ROUTE_FAIL" ] || exit 1\n'
        '    for last; do :; done; echo "$last dev ${ROUTE_DEV:-ens18} src 192.0.2.5 uid 0" ;;\n'
        'esac\nexit 0\n'))
    env.update(SSHD_PORTS="22", SSHD_LISTEN="", SSHD_RC="", SOCKET_LISTEN="", SOCKET_RC="",
               ROUTE_DEV="ens18", ROUTE_FAIL="")
    return env, sysroot


def test_ssh_staff_only_dry_run_writes_and_runs_nothing(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    assert "+        iifname \"tailscale0\" ip saddr @staff_v4 tcp dport 22 accept" in result.stdout
    assert "would run: systemctl enable jumpbox-ssh-filter.service" in result.stdout


def test_ssh_staff_only_apply_installs_file_and_unit_enables_it_and_is_idempotent(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    first = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert first.returncode == 0, first.stdout + first.stderr
    nft = (sysroot / SSH_NFT).read_text()
    assert "100.64.0.10" in nft and "fd7a:115c:a1e0::a" in nft
    assert 'iifname "ens18" tcp dport 22 accept' in nft
    assert "ExecStart=/usr/sbin/nft -f /etc/nftables.d/jumpbox-ssh.nft" in (sysroot / SSH_UNIT).read_text()
    calls = _calls(tmp_path).splitlines()
    assert any(c.startswith("nft -c -f") for c in calls)  # validated before loading
    check = next(i for i, c in enumerate(calls) if c.startswith("nft -c -f"))
    enable = calls.index("systemctl enable jumpbox-ssh-filter.service")
    assert check < enable
    assert "systemctl start jumpbox-ssh-filter.service" in calls  # inactive: start, never restart
    assert "systemctl restart jumpbox-ssh-filter.service" not in calls

    converged = _tree(sysroot)
    (tmp_path / "calls.log").unlink()
    second = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == []


@pytest.mark.parametrize("state", ["enabled", "active"])
def test_ssh_staff_only_repairs_a_disabled_or_stopped_unit_without_file_changes(tmp_path, state):
    env, sysroot = _ssh_filter_env(tmp_path)
    args = ["--apply", "--no-try", "--ssh-staff-only"]
    first = _run(CONFIGURE, args, env)
    assert first.returncode == 0, first.stdout + first.stderr
    converged = _tree(sysroot)
    marker = tmp_path / f"ssh-filter-{state}"
    marker.unlink()
    (tmp_path / "calls.log").unlink()

    repaired = _run(CONFIGURE, args, env)
    assert repaired.returncode == 0, repaired.stdout + repaired.stderr
    assert marker.exists()
    assert _tree(sysroot) == converged
    repair = "enable" if state == "enabled" else "start"
    assert _mutations(_calls(tmp_path)) == [f"systemctl {repair} jumpbox-ssh-filter.service"]


@pytest.mark.parametrize("failure", ["daemon-reload", "reload"])
def test_ssh_staff_only_retries_an_atomic_update_after_activation_failure(tmp_path, failure):
    env, sysroot = _ssh_filter_env(tmp_path)
    args = ["--apply", "--no-try", "--ssh-staff-only"]
    first = _run(CONFIGURE, args, env)
    assert first.returncode == 0, first.stdout + first.stderr
    loaded = tmp_path / "loaded-ssh-filter"
    original = loaded.read_bytes()
    unit = sysroot / SSH_UNIT
    unit.write_text(unit.read_text() + "# previous configuration\n")
    on_disk = _tree(sysroot)
    config = Path(env["SITE_ENV_FILE"])
    config.write_text(config.read_text().replace(STAFF, "100.64.0.11"))
    (tmp_path / "calls.log").unlink()

    failed = _run(CONFIGURE, args, dict(env, NFT_ACTIVATION_FAIL=failure))
    assert failed.returncode != 0
    assert _tree(sysroot) == on_disk
    assert loaded.read_bytes() == original

    retried = _run(CONFIGURE, args, env)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert b"100.64.0.10" not in loaded.read_bytes()
    assert loaded.read_bytes() == (sysroot / SSH_NFT).read_bytes()
    assert not any(command.startswith(("systemctl restart", "systemctl stop", "systemctl start"))
                   for command in _mutations(_calls(tmp_path)))


def test_ssh_staff_only_refuses_a_ruleset_nft_rejects(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    _tool(tmp_path / "bin", "nft", LOG_CALL + 'echo "syntax error" >&2\nexit 1\n')
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0
    assert "nft" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_ssh_staff_only_refuses_with_no_staff_and_no_management_interface(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path, staff="")
    Path(env["SITE_ENV_FILE"]).write_text("HEADSCALE_URL=https://vpn.example.edu\nJUMPBOX_TRUNK_IF=ens19\n")
    _tool(tmp_path / "bin", "ip", "exit 0\n")  # no default route to learn the management NIC from
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0
    assert "JUMPBOX_SSH_STAFF_IPS" in result.stderr and "lock" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_ssh_staff_only_with_no_staff_but_a_management_interface_is_allowed(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path, staff="")
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    nft = (sysroot / SSH_NFT).read_text()
    assert 'iifname "ens18" tcp dport 22 accept' in nft and "@staff_v4" in nft


def _ports_rules(text):
    return [l.strip() for l in text.splitlines() if "tcp dport" in l]


def test_ssh_filter_covers_every_listening_port_with_a_port_set():
    ng = _netgen()
    text = ng.render_ssh_filter("ens18", ["100.64.0.10"], ports=[2222, 22, 2222])
    assert _ports_rules(text) == [
        'iifname "lo" tcp dport { 22, 2222 } accept',
        'iifname "ens18" tcp dport { 22, 2222 } accept',
        'iifname "tailscale0" ip saddr @staff_v4 tcp dport { 22, 2222 } accept',
        'iifname "tailscale0" ip6 saddr @staff_v6 tcp dport { 22, 2222 } accept',
        "tcp dport { 22, 2222 } counter drop",
    ]
    assert _ports_rules(ng.render_ssh_filter("ens18", [], ports=[2222]))[-1] == "tcp dport 2222 counter drop"
    assert _ports_rules(ng.render_ssh_filter("ens18", []))[-1] == "tcp dport 22 counter drop"


@pytest.mark.parametrize("bad", [0, 65536, -1, "22x", "ssh", True, 2.5])
def test_ssh_filter_rejects_invalid_ports(bad):
    ng = _netgen()
    with pytest.raises(ValueError):
        ng.render_ssh_filter("ens18", [], ports=[22, bad])


def test_netgen_cli_ports_are_validated():
    ok = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "ssh-filter", "--mgmt-if", "ens18", "--ports", "22,2222"],
                        capture_output=True, encoding='utf-8')
    assert ok.returncode == 0 and "tcp dport { 22, 2222 } counter drop" in ok.stdout
    bad = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "ssh-filter", "--mgmt-if", "ens18", "--ports", "22,70000"],
                         capture_output=True, encoding='utf-8')
    assert bad.returncode == 2 and "port" in bad.stderr


def test_ssh_staff_only_filters_the_ports_sshd_and_ssh_socket_actually_listen_on(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    env["SSHD_PORTS"] = "22 2222"
    env["SOCKET_LISTEN"] = "Listen=[::]:22 (Stream)\\nListen=0.0.0.0:2022 (Stream)\\nListen=/run/x.sock (Datagram)\\n"
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    rules = _ports_rules((sysroot / SSH_NFT).read_text())
    assert len(rules) == 5
    assert all("{ 22, 2022, 2222 }" in r for r in rules)


def test_ssh_staff_only_defaults_to_port_22_only_when_sshd_is_truly_absent(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    _without_tools(tmp_path, env, "sshd")
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no sshd or ssh.socket" in result.stdout
    assert _ports_rules((sysroot / SSH_NFT).read_text())[-1] == "tcp dport 22 counter drop"


@pytest.mark.parametrize("listen, expected", [
    ("0.0.0.0:2222", "{ 22, 2222 }"),
    ("[::]:2223", "{ 22, 2223 }"),
    ("[fe80::1%eth0]:2224 192.0.2.7:2225", "{ 22, 2224, 2225 }"),
    ("0.0.0.0 :: [::] ::1 fe80::1", "22"),  # no port: the port values apply
])
def test_ssh_staff_only_adds_the_ports_of_sshd_listen_addresses(tmp_path, listen, expected):
    env, sysroot = _ssh_filter_env(tmp_path)
    env["SSHD_LISTEN"] = listen
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    rules = _ports_rules((sysroot / SSH_NFT).read_text())
    assert len(rules) == 5
    match = f"tcp dport {expected}"
    assert all(f"{match} " in r for r in rules), rules


@pytest.mark.parametrize("what", [
    {"SSHD_RC": "1"},                       # sshd -T fails
    {"SSHD_PORTS": ""},                     # sshd -T succeeds but reports no port
    {"SOCKET_RC": "1"},                     # ssh.socket state cannot be read
])
def test_ssh_staff_only_fails_closed_when_the_ssh_ports_cannot_be_determined(tmp_path, what):
    env, sysroot = _ssh_filter_env(tmp_path)
    env.update(what)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0
    assert "port" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    dry = _run(CONFIGURE, ["--ssh-staff-only"], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "--apply will refuse" in dry.stderr + dry.stdout


def test_ssh_staff_only_on_an_active_unit_reloads_and_never_restarts(tmp_path):
    # A restart runs ExecStop, which deletes the table and leaves SSH open until ExecStart.
    env, sysroot = _ssh_filter_env(tmp_path)
    (tmp_path / "ssh-filter-active").touch()
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path).splitlines()
    assert "systemctl reload jumpbox-ssh-filter.service" in calls
    assert not any(c.startswith(("systemctl restart", "systemctl start")) and "jumpbox-ssh-filter" in c
                   for c in calls)


UNLISTED = "198.51.100.7 50000 192.0.2.5 22"
STAFF_TO_VLAN_GATEWAY = "100.64.0.10 50000 10.100.0.1 22"


@pytest.mark.parametrize("session, dev, args, ok", [
    # Survival follows the interface the session arrives on, not the destination address.
    (STAFF_TO_VLAN_GATEWAY, "tailscale0", [], True),
    ("100.64.0.77 50000 192.0.2.5 22", "tailscale0", [], False),   # dest on mgmt, but not staff
    (UNLISTED, "ens18", [], True),                                 # route back is the management NIC
    (UNLISTED, "tailscale0", [], False),
    (UNLISTED, "tailscale0", ["--i-have-console"], True),
    ("fd7a:115c:a1e0::a 50000 fd7a:115c:a1e0::99 22", "tailscale0", [], True),
    ("::ffff:100.64.0.10 50000 100.64.0.99 22", "tailscale0", [], True),   # v4-mapped staff source
    ("::ffff:100.64.0.77 50000 100.64.0.99 22", "tailscale0", [], False),
    ("127.0.0.1 50000 127.0.0.1 22", "lo", [], True),
    ("100.64.0.10 50000 10.100.0.1 22", "ens19", [], False),       # staff, but arrived on a VLAN
])
def test_ssh_staff_only_apply_over_ssh_survives_only_by_ingress_interface(tmp_path, session, dev, args, ok):
    env, sysroot = _ssh_filter_env(tmp_path)
    env.update(SSH_CONNECTION=session, ROUTE_DEV=dev)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only", *args], env)
    if ok:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "running over SSH" in result.stderr
    else:
        assert result.returncode != 0
        assert "--i-have-console" in result.stderr
        assert _tree(sysroot) == before
        assert _mutations(_calls(tmp_path)) == []


def test_ssh_staff_only_refuses_when_the_route_back_to_the_session_cannot_be_found(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    env.update(SSH_CONNECTION=STAFF_TO_VLAN_GATEWAY, ROUTE_DEV="tailscale0", ROUTE_FAIL="1")
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0 and "--i-have-console" in result.stderr
    assert _tree(sysroot) == before
    env["ROUTE_FAIL"] = ""
    allowed = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only", "--i-have-console"], env)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr


@pytest.mark.parametrize("session", [
    "--help 1 2 3",
    "100.64.0.10 50000 10.100.0.1",             # three fields
    "100.64.0.10 50000 10.100.0.1 22 extra",    # five fields
    "100.64.0.10 0 10.100.0.1 22",
    "100.64.0.10 50000 10.100.0.1 65536",
    "100.64.0.10 port 10.100.0.1 22",
    "100.64.0.10 50000 not-an-ip 22",
    "not-an-ip 50000 10.100.0.1 22",
    "100.64.0.10 -1 10.100.0.1 22",
])
def test_ssh_staff_only_refuses_a_malformed_ssh_connection(tmp_path, session):
    env, sysroot = _ssh_filter_env(tmp_path)
    env.update(SSH_CONNECTION=session, ROUTE_DEV="tailscale0")
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0 and "--i-have-console" in result.stderr
    assert _tree(sysroot) == before
    assert "usage:" not in result.stdout + result.stderr


def test_netgen_staff_has_never_reads_an_address_as_an_option():
    run = lambda *a: subprocess.run(["python3", "-X", "utf8", str(NETGEN), *a], capture_output=True, encoding='utf-8')
    assert run("staff-has", "--staff-ips", STAFF, "--", "100.64.0.10").returncode == 0
    assert run("staff-has", "--staff-ips", STAFF, "--", "::ffff:100.64.0.10").returncode == 0
    assert run("staff-has", "--staff-ips", STAFF, "--", "100.64.0.99").returncode == 1
    bad = run("staff-has", "--staff-ips", STAFF, "--", "--help")
    assert bad.returncode not in (0, 1) and "usage:" not in bad.stdout


def test_ssh_staff_only_dry_run_over_ssh_still_only_warns(tmp_path):
    env, _ = _ssh_filter_env(tmp_path)
    env["SSH_CONNECTION"] = UNLISTED
    env["ROUTE_DEV"] = "tailscale0"
    result = _run(CONFIGURE, ["--ssh-staff-only"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "running over SSH" in result.stderr


def _without_tools(tmp_path: Path, env: dict, *names: str) -> None:
    """PATH with the fake bin dir plus every real tool except `names`."""
    hide = tmp_path / "hidden-tools"
    hide.mkdir(exist_ok=True)
    for d in os.environ["PATH"].split(os.pathsep):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            link = hide / name
            if name not in names and not os.path.lexists(link):
                link.symlink_to(Path(d) / name)
    for name in names:
        if (tmp_path / "bin" / name).exists():
            (tmp_path / "bin" / name).unlink()
    env["PATH"] = f"{tmp_path / 'bin'}{os.pathsep}{hide}"


def _without_nft(tmp_path: Path, env: dict) -> None:
    _without_tools(tmp_path, env, "nft")


def test_ssh_staff_only_apply_refuses_without_nft_and_dry_run_only_notes_it(tmp_path):
    env, sysroot = _ssh_filter_env(tmp_path)
    _without_nft(tmp_path, env)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--ssh-staff-only"], env)
    assert result.returncode != 0
    assert "nftables" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    dry = _run(CONFIGURE, ["--ssh-staff-only"], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "tcp dport 22 counter drop" in dry.stdout
    assert "nft not installed" in dry.stdout + dry.stderr


# --- VLAN isolation ----------------------------------------------------------

VLAN_NFT = "etc/nftables.d/jumpbox-vlan-isolation.nft"
VLAN_UNIT = "etc/systemd/system/jumpbox-vlan-isolation.service"
VLAN_UNIT_NAME = "jumpbox-vlan-isolation.service"
ISOLATION_RULES = ['iifname "vlan*" oifname "vlan*" counter drop']
EGRESS_NFT = "etc/nftables.d/jumpbox-lab-egress.nft"
EGRESS_UNIT = "etc/systemd/system/jumpbox-lab-egress.service"
EGRESS_UNIT_NAME = "jumpbox-lab-egress.service"
# Routed lab traffic leaves the jumpbox only to the tailnet; VLAN to VLAN is J2's.
EGRESS_RULES = ['iifname "vlan*" oifname "vlan*" return',
                'iifname "vlan*" oifname != "tailscale0" counter drop']

# Group and KOTH internal networks are reached only by pivoting through a host
# on the entry network: the tailnet may not forward to or from them, except
# for the listed staff addresses (staff devices, and the portal host whose
# KOTH service probes and beacon claims reach every box).
TAILNET_RULES = [
    'iifname "tailscale0" oifname @tailnet_internal ip saddr @tailnet_staff_v4 accept',
    'iifname "tailscale0" oifname @tailnet_internal ip6 saddr @tailnet_staff_v6 accept',
    'iifname "tailscale0" oifname @tailnet_internal counter drop',
    'iifname @tailnet_internal oifname "tailscale0" ip daddr @tailnet_staff_v4 '
    'ct direction reply ct state established,related accept',
    'iifname @tailnet_internal oifname "tailscale0" ip6 daddr @tailnet_staff_v6 '
    'ct direction reply ct state established,related accept',
    'iifname @tailnet_internal oifname "tailscale0" counter drop',
]


def _nft_structure(text):
    """Parse the rendered table rather than matching substrings of it."""
    lines = [l.strip() for l in text.splitlines()
             if l.strip() and not l.strip().startswith("#")]
    tables = [l for l in lines if l.startswith("table ") and l.endswith("{")]
    chains = [l for l in lines if l.startswith("chain ")]
    hooks = [l for l in lines if l.startswith("type ")]
    start = lines.index(hooks[0]) + 1
    rules = lines[start:lines.index("}", start)]
    return tables, chains, hooks, rules


def _nft_sets(text):
    """Named sets of a rendered table: name -> its elements, unquoted."""
    sets = {}
    for name, body in re.findall(r"^\s*set (\w+) \{(.*)\}\s*$", text, re.M):
        m = re.search(r"elements = \{(.*?)\}", body)
        sets[name] = [e.strip().strip('"') for e in m.group(1).split(",")] if m else []
    return sets


def _nft_verdict(rules, iif, oif, policy="accept", sets=None, src=None, dst=None, ct="new",
                 direction="original"):
    """First-match verdict of one table's forward rules for one packet: its
    interface pair, for rules that match one its source or destination, and
    for rules that match one its conntrack state (`new`, `established`, ...)
    and direction (`original` for the side that opened the connection).

    `return` in a base chain ends that chain with its policy."""
    def matches(spec, name):
        negate = spec.startswith("!= ")
        spec = spec[3:] if negate else spec
        names = sets[spec[1:]] if spec.startswith("@") else re.findall(r'"([^"]+)"', spec)
        hit = any(fnmatch.fnmatchcase(name, n) for n in names)
        return hit != negate

    def address_matches(family, field, set_name):
        addr = src if field == "saddr" else dst
        if addr is None:
            return False
        addr = ipaddress.ip_address(addr)
        if addr.version != (4 if family == "ip" else 6):
            return False
        return any(addr in ipaddress.ip_network(n) for n in sets[set_name])
    for rule in rules:
        m = re.fullmatch(r'iifname (.+?) oifname (.+?)(?: (ip6?) (saddr|daddr) @(\w+))?'
                         r'(?: ct direction (original|reply))?(?: ct state ([a-z,]+))?'
                         r' (?:counter )?(accept|drop|return)', rule)
        assert m, f"unparsed rule {rule!r}"
        if matches(m.group(1), iif) and matches(m.group(2), oif) and (
                m.group(3) is None or address_matches(m.group(3), m.group(4), m.group(5))) and (
                m.group(6) is None or (ct != "new" and direction == m.group(6))) and (
                m.group(7) is None or ct in m.group(7).split(",")):
            return policy if m.group(8) == "return" else m.group(8)
    return policy


def _forwarded(tables, iif, oif, **packet):
    """A packet is forwarded only if no base chain on the hook drops it."""
    return all(_nft_verdict(rules, iif, oif, **packet) == "accept" for rules in tables)


def test_vlan_isolation_drops_only_vlan_to_vlan_forwarding():
    # Catches a broad forward drop breaking VPN access to every lab, or J2
    # taking over the egress drop that must not wait for J2.
    text = _netgen().render_vlan_isolation()
    tables, chains, hooks, rules = _nft_structure(text)
    assert tables == ["table inet jumpbox_vlan_isolation {"]
    assert chains == ["chain forward {"]
    assert hooks == ["type filter hook forward priority -10; policy accept;"]
    assert rules == ISOLATION_RULES
    # Declare-then-delete-then-recreate makes a repeated load idempotent.
    stmts = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")][:3]
    assert stmts == ["table inet jumpbox_vlan_isolation", "delete table inet jumpbox_vlan_isolation",
                     "table inet jumpbox_vlan_isolation {"]


def test_lab_egress_lets_lab_vlans_leave_only_to_the_tailnet_and_leaves_vlan_to_vlan_to_j2():
    # Catches a lab VM routing through the jumpbox into the management LAN, the
    # Proxmox API or the internet: measured on staging, the jumpbox forwarded a lab
    # VM's SYNs to the node's API port and its NTP to the internet (no NAT, so only
    # the replies were missing). And catches the egress table dropping VLAN to
    # VLAN, which must stay allowed until --isolate-vlans.
    text = _netgen().render_lab_egress()
    tables, chains, hooks, rules = _nft_structure(text)
    assert tables == ["table inet jumpbox_lab_egress {"]
    assert chains == ["chain forward {"]
    assert hooks == ["type filter hook forward priority -10; policy accept;"]
    assert rules == EGRESS_RULES
    stmts = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")][:3]
    assert stmts == ["table inet jumpbox_lab_egress", "delete table inet jumpbox_lab_egress",
                     "table inet jumpbox_lab_egress {"]
    egress_only = [rules]
    with_j2 = [rules, ISOLATION_RULES]
    for iif, oif, before_j2, after_j2 in [
            ("vlan200", "tailscale0", True, True), ("tailscale0", "vlan200", True, True),
            ("vlan100", "vlan101", True, False), ("vlan200", "eth0", False, False),
            ("vlan200", "ens18", False, False), ("vlan500", "docker0", False, False),
            ("eth0", "tailscale0", True, True), ("eth0", "vlan200", True, True)]:
        assert _forwarded(egress_only, iif, oif) == before_j2, (iif, oif)
        assert _forwarded(with_j2, iif, oif) == after_j2, (iif, oif)


# Catches the jumpbox forwarding a VPN client straight into a group's or a
# KOTH game's internal network (or a box there calling back to the tailnet),
# which would skip the pivot the lab is built around; and catches the drop
# reaching an entry network or a student's own internal network.
def test_lab_egress_drops_the_tailnet_to_and_from_internal_networks_but_staff():
    ng = _netgen()
    internal = [250, 400, 450]
    text = ng.render_lab_egress(internal, staff_ips=["100.64.0.10", "fd7a:115c:a1e0::a"])
    tables, chains, hooks, rules = _nft_structure(text)
    assert (tables, chains) == (["table inet jumpbox_lab_egress {"], ["chain forward {"])
    assert hooks == ["type filter hook forward priority -10; policy accept;"]
    assert rules == TAILNET_RULES + EGRESS_RULES
    sets = _nft_sets(text)
    assert sets["tailnet_internal"] == ["vlan250", "vlan400", "vlan450"]
    assert sets["tailnet_staff_v4"] == ["100.64.0.10"]
    assert sets["tailnet_staff_v6"] == ["fd7a:115c:a1e0::a"]
    student, staff = "100.64.0.20", "100.64.0.10"
    for tables_, j2 in (([rules], False), ([rules, ISOLATION_RULES], True)):
        for iif, oif, packet, forwarded in [
                ("tailscale0", "vlan400", {"src": student}, False),  # group internal
                ("vlan400", "tailscale0", {"dst": student}, False),
                ("tailscale0", "vlan450", {"src": student}, False),  # KOTH internal
                ("tailscale0", "vlan250", {"src": student}, False),  # internal outside the band
                ("vlan250", "tailscale0", {"dst": student}, False),
                ("tailscale0", "vlan400", {"src": staff}, True),
                # A box may answer staff, but never open a connection to a
                # staff device or the portal host (measured on staging: a
                # protected box reached the portal host's Tailscale service).
                ("vlan400", "tailscale0", {"dst": staff, "ct": "established",
                                           "direction": "reply"}, True),
                ("vlan400", "tailscale0", {"dst": staff, "ct": "related",
                                           "direction": "reply"}, True),
                ("vlan400", "tailscale0", {"dst": staff}, False),
                # A connection the box opened before the rule was loaded.
                ("vlan400", "tailscale0", {"dst": staff, "ct": "established"}, False),
                ("vlan450", "tailscale0", {"dst": "fd7a:115c:a1e0::a"}, False),
                ("vlan450", "tailscale0", {"dst": "fd7a:115c:a1e0::a", "ct": "established",
                                           "direction": "reply"}, True),
                ("tailscale0", "vlan401", {"src": student}, True),  # not assigned: not protected
                ("tailscale0", "vlan300", {"src": student}, True),  # group entry
                ("vlan300", "tailscale0", {"dst": student}, True),
                ("tailscale0", "vlan200", {"src": student}, True),  # own internal
                ("tailscale0", "vlan100", {"src": student}, True),  # own entry
                ("vlan400", "eth0", {"dst": "192.0.2.1"}, False),
                ("vlan300", "vlan400", {}, not j2)]:
            assert _forwarded(tables_, iif, oif, sets=sets, **packet) == forwarded, (iif, oif, packet, j2)


# Catches missing or malformed protection data reaching the jumpbox: the
# file must name both keys, VLAN tags 2-4094 and single node addresses only
# (never a network such as a whole tailnet or a default route).
@pytest.mark.parametrize("text", [
    "", "{not json", "[]", '{"vlans": [400]}', '{"staff_ips": []}',
    '{"vlans": [400], "staff_ips": [], "extra": 1}', '{"vlans": "400", "staff_ips": []}',
    '{"vlans": [1], "staff_ips": []}', '{"vlans": [4095], "staff_ips": []}',
    '{"vlans": [true], "staff_ips": []}', '{"vlans": [400], "staff_ips": ["100.64.0.0/10"]}',
    '{"vlans": [400], "staff_ips": ["0.0.0.0/0"]}', '{"vlans": [], "staff_ips": ["nope"]}',
    '{"vlans": [], "staff_ips": ["100.64.0.10/32"]}'])
def test_protection_data_is_validated_before_anything_renders(text):
    with pytest.raises(ValueError):
        _netgen().parse_protection(text)


def test_protection_data_parses_and_an_empty_set_protects_nothing():
    ng = _netgen()
    assert ng.parse_protection('{"vlans": [450, 400, 400], "staff_ips": ["fd7a::1", "100.64.0.10"]}') \
        == ([400, 450], ["100.64.0.10", "fd7a::1"])
    text = ng.render_lab_egress([400])
    assert _nft_structure(text)[3] == TAILNET_RULES + EGRESS_RULES
    assert _nft_sets(text) == {"tailnet_internal": ["vlan400"], "tailnet_staff_v4": [],
                               "tailnet_staff_v6": []}
    assert "elements = { }" not in text
    assert _nft_structure(ng.render_lab_egress([]))[3] == EGRESS_RULES
    for bad in (["not-an-address"], ["100.64.0.0/10"]):
        with pytest.raises(ValueError):
            ng.render_lab_egress([], staff_ips=bad)


def test_netgen_cli_renders_the_lab_egress_table_from_a_protection_file(tmp_path):
    good = tmp_path / "protection.json"
    good.write_text('{"vlans": [250, 400], "staff_ips": ["100.64.0.10"]}')
    out = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "lab-egress", "--protection", str(good)],
                         capture_output=True, encoding='utf-8', check=True).stdout
    assert _nft_structure(out)[3] == TAILNET_RULES + EGRESS_RULES
    sets = _nft_sets(out)
    assert sets["tailnet_internal"] == ["vlan250", "vlan400"]
    assert sets["tailnet_staff_v4"] == ["100.64.0.10"]
    for args in ([], ["--protection", str(tmp_path / "absent.json")]):
        bad = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "lab-egress", *args],
                             capture_output=True, encoding='utf-8')
        assert bad.returncode == 2 and "ERROR" in bad.stderr, args


def test_allow_vlans_exempts_listed_tags_between_vlans_only():
    # Catches KOTH team VLANs losing their route to the KOTH VLAN, or the
    # exemption opening the management LAN to a KOTH VLAN.
    text = _netgen().render_vlan_isolation(allow_vlans=[300, 301])
    _tables, _chains, _hooks, rules = _nft_structure(text)
    assert rules == [
        'iifname "vlan*" oifname { "vlan300", "vlan301" } accept',
        'iifname { "vlan300", "vlan301" } oifname "vlan*" accept',
        *ISOLATION_RULES,
    ]
    tables = [_nft_structure(_netgen().render_lab_egress())[3], rules]
    for iif, oif, forwarded in [
            ("vlan200", "vlan300", True), ("vlan301", "vlan200", True),
            ("vlan200", "vlan201", False), ("vlan300", "eth0", False),
            ("vlan300", "tailscale0", True)]:
        assert _forwarded(tables, iif, oif) == forwarded, (iif, oif)


def test_allow_vlans_leaves_the_hook_and_policy_unchanged():
    _t, _c, hooks, _r = _nft_structure(_netgen().render_vlan_isolation(allow_vlans=[300]))
    assert hooks == ["type filter hook forward priority -10; policy accept;"]


@pytest.mark.parametrize("spec,expected", [
    ("", []), ("300", [300]), ("301,300-302", [300, 301, 302]), ("2,4094", [2, 4094])])
def test_parse_vlan_list_accepts_lists_and_ranges(spec, expected):
    assert _netgen().parse_vlan_list(spec) == expected


@pytest.mark.parametrize("spec", ["1", "4095", "302-300", "vlan300", "300,,x", "300,"])
def test_parse_vlan_list_rejects_invalid_tags(spec):
    # Catches an exemption for a tag no VLAN can carry, or a typo widening it.
    with pytest.raises(ValueError):
        _netgen().parse_vlan_list(spec)


@pytest.mark.parametrize("spec", [
    _netgen().DEFAULT_BANDS, "entry:100-150:0:0 group-internal:400-450:300:4"])
def test_portal_and_jumpbox_band_parsers_agree(spec):
    # Catches Headscale policy granting a subnet the jumpbox does not serve.
    netgen = _netgen()
    jumpbox = netgen.parse_bands(spec)
    portal = parse_vlan_bands(spec)
    assert [(b.name, b.first, b.last, b.offset, b.third) for b in portal] == [
        (b.name, b.first, b.last, b.offset, b.third) for b in jumpbox]
    for tag in netgen.vlan_tags(jumpbox):
        assert proxmox_slot_cidr(tag, portal) == str(
            ipaddress.ip_network(netgen.gateway(tag, jumpbox), strict=False))


@pytest.mark.parametrize("spec", [
    "entry:100-50:0:0", "a:100-110:0:0 b:105-120:0:1", "a:100-101:0:0 b:200-201:100:0"])
def test_portal_and_jumpbox_reject_the_same_bad_bands(spec):
    with pytest.raises(ValueError):
        _netgen().parse_bands(spec)
    with pytest.raises(ValueError):
        parse_vlan_bands(spec)


def _unit(text):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(text)
    return parser


FORWARDING = "net.ipv4.ip_forward={0} net.ipv6.conf.all.forwarding={0}"


# Catches a boot or a failed load that forwards lab traffic unfiltered. The
# egress unit switches both forwarding sysctls off, loads its table, and
# switches them on only when the load succeeded (ExecStartPost runs only after
# a successful ExecStart); it runs after systemd-sysctl, so no sysctl file can
# switch forwarding on behind it, and stopping it switches forwarding off.
def test_the_lab_egress_unit_owns_forwarding_and_enables_it_only_after_a_successful_load():
    nft_file = "/etc/nftables.d/jumpbox-lab-egress.nft"
    parser = _unit(_netgen().render_lab_egress_unit())
    service = parser["Service"]
    assert service["Type"] == "oneshot" and service["RemainAfterExit"] == "yes"
    assert service["ExecStartPre"] == f"/usr/sbin/sysctl -w {FORWARDING.format(0)}"
    assert service["ExecStart"] == f"/usr/sbin/nft -f {nft_file}"
    assert service["ExecStartPost"] == f"/usr/sbin/sysctl -w {FORWARDING.format(1)}"
    assert service["ExecReload"] == f"/usr/sbin/nft -f {nft_file}"
    stop = _unit_values(_netgen().render_lab_egress_unit(), "ExecStop")
    assert stop == [f"/usr/sbin/sysctl -w {FORWARDING.format(0)}",
                    "-/usr/sbin/nft delete table inet jumpbox_lab_egress"]
    unit = parser["Unit"]
    assert unit["DefaultDependencies"] == "no"
    assert unit["After"] == "systemd-sysctl.service"
    assert unit["Before"] == "network-pre.target"
    assert unit["Wants"] == "network-pre.target"
    assert unit["RequiresMountsFor"].split() == ["/usr/sbin/nft", "/usr/sbin/sysctl", nft_file]
    assert parser["Install"]["WantedBy"] == "multi-user.target"


def _unit_values(text, key):
    return [line.split("=", 1)[1] for line in text.splitlines() if line.startswith(f"{key}=")]


# Catches the VLAN isolation table (J2) loading after forwarding is switched on.
def test_the_vlan_isolation_unit_loads_before_forwarding_and_never_touches_it():
    nft_file = "/etc/nftables.d/jumpbox-vlan-isolation.nft"
    text = _netgen().render_vlan_isolation_unit()
    parser = _unit(text)
    service = parser["Service"]
    assert service["ExecStart"] == f"/usr/sbin/nft -f {nft_file}"
    assert service["ExecReload"] == f"/usr/sbin/nft -f {nft_file}"
    assert service["ExecStop"] == "-/usr/sbin/nft delete table inet jumpbox_vlan_isolation"
    assert "sysctl" not in text
    unit = parser["Unit"]
    assert unit["DefaultDependencies"] == "no"
    assert unit["Before"].split() == ["jumpbox-lab-egress.service", "network-pre.target"]
    assert unit["RequiresMountsFor"].split() == ["/usr/sbin/nft", nft_file]
    assert "After" not in unit


def test_netgen_cli_emits_the_isolation_table_and_unit():
    out = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "isolate-vlans", "--allow-vlans", "300-301"],
                         capture_output=True, encoding='utf-8', check=True).stdout
    assert _nft_structure(out)[3][0] == 'iifname "vlan*" oifname { "vlan300", "vlan301" } accept'
    unit = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "isolate-vlans-unit"],
                          capture_output=True, encoding='utf-8', check=True).stdout
    assert "jumpbox-vlan-isolation.nft" in unit and "jumpbox-ssh" not in unit
    bad = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "isolate-vlans", "--allow-vlans", "1"],
                         capture_output=True, encoding='utf-8')
    assert bad.returncode == 2 and "ERROR" in bad.stderr
    unit = subprocess.run(["python3", "-X", "utf8", str(NETGEN), "lab-egress-unit"],
                          capture_output=True, encoding='utf-8', check=True).stdout
    assert "jumpbox-lab-egress.nft" in unit


def _isolate_env(tmp_path: Path):
    env, sysroot = _configure_env(tmp_path)
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "nft", LOG_CALL)
    _tool(bin_dir, "systemctl", LOG_CALL + (
        'case "$*" in\n' + EGRESS_SYSTEMCTL_CASES + DNSMASQ_SYSTEMCTL_CASES +
        '  "is-active --quiet jumpbox-vlan-isolation.service") [ -n "$UNIT_ACTIVE" ] || [ -f "$UNIT_STATE_DIR/active" ] || exit 1 ;;\n'
        '  "is-enabled jumpbox-vlan-isolation.service")\n'
        '    if [ -f "$UNIT_STATE_DIR/enabled" ]; then echo enabled\n'
        '    elif [ -f "$UNIT_STATE_DIR/runtime" ]; then echo enabled-runtime\n'
        '    else echo disabled; exit 1; fi ;;\n'
        '  "enable jumpbox-vlan-isolation.service") rm -f "$UNIT_STATE_DIR/runtime"; touch "$UNIT_STATE_DIR/enabled" ;;\n'
        '  "start jumpbox-vlan-isolation.service") touch "$UNIT_STATE_DIR/active" ;;\n'
        'esac\nexit 0\n'))
    env["UNIT_ACTIVE"] = ""
    env["UNIT_STATE_DIR"] = str(tmp_path)
    return env, sysroot


def test_isolate_vlans_dry_run_writes_and_mutates_nothing(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--isolate-vlans"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _tree(sysroot) == before and _mutations(_calls(tmp_path)) == []
    assert '+        iifname "vlan*" oifname "vlan*" counter drop' in result.stdout
    assert "would run: systemctl enable jumpbox-vlan-isolation.service" in result.stdout


def test_isolate_vlans_apply_validates_installs_enables_and_converges(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    first = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert first.returncode == 0, first.stdout + first.stderr
    nft_path, unit_path = sysroot / VLAN_NFT, sysroot / VLAN_UNIT
    assert _nft_structure(nft_path.read_text())[3] == ISOLATION_RULES
    assert "ExecStart=/usr/sbin/nft -f /etc/nftables.d/jumpbox-vlan-isolation.nft" in unit_path.read_text()
    assert stat.S_IMODE(nft_path.stat().st_mode) == 0o644
    assert stat.S_IMODE(unit_path.stat().st_mode) == 0o644
    calls = _calls(tmp_path).splitlines()
    check = next(i for i, c in enumerate(calls) if c.startswith("nft -c -f"))
    assert check < calls.index(f"systemctl enable {VLAN_UNIT_NAME}")
    assert f"systemctl start {VLAN_UNIT_NAME}" in calls  # inactive: start, never restart
    assert f"systemctl restart {VLAN_UNIT_NAME}" not in calls

    converged = _tree(sysroot)
    (tmp_path / "calls.log").unlink()
    second = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == []

    (tmp_path / "enabled").unlink()
    (tmp_path / "active").unlink()
    (tmp_path / "calls.log").unlink()
    third = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert third.returncode == 0, third.stdout + third.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == [
        f"systemctl enable {VLAN_UNIT_NAME}",
        f"systemctl start {VLAN_UNIT_NAME}",
    ]

    (tmp_path / "enabled").unlink()
    (tmp_path / "runtime").touch()
    (tmp_path / "calls.log").unlink()
    fourth = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert fourth.returncode == 0, fourth.stdout + fourth.stderr
    assert _mutations(_calls(tmp_path)) == [f"systemctl enable {VLAN_UNIT_NAME}"]
    assert (tmp_path / "enabled").exists()


def test_isolate_vlans_with_allow_vlans_installs_the_exemption_rules(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans", "--allow-vlans", "300-301"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _nft_structure((sysroot / VLAN_NFT).read_text())[3] == [
        'iifname "vlan*" oifname { "vlan300", "vlan301" } accept',
        'iifname { "vlan300", "vlan301" } oifname "vlan*" accept',
        *ISOLATION_RULES,
    ]


@pytest.mark.parametrize("args", [
    ["--allow-vlans", "300"],
    ["--allow-vlans", ""],
    ["--isolate-vlans", "--allow-vlans", "1"],
    ["--isolate-vlans", "--allow-vlans", "300-"],
    ["--isolate-vlans", "--allow-vlans"],
])
def test_allow_vlans_misuse_exits_nonzero_before_any_mutation(tmp_path, args):
    env, sysroot = _isolate_env(tmp_path)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", *args], env)
    assert result.returncode != 0
    assert _tree(sysroot) == before and _calls(tmp_path) == ""


def test_isolate_vlans_accepts_an_empty_allow_list(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans", "--allow-vlans", ""], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _nft_structure((sysroot / VLAN_NFT).read_text())[3] == ISOLATION_RULES


def test_isolate_vlans_refuses_a_ruleset_nft_rejects(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    _tool(tmp_path / "bin", "nft", LOG_CALL + 'echo "syntax error" >&2\nexit 1\n')
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert result.returncode != 0
    assert "nft" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_isolate_vlans_apply_refuses_without_nft_and_dry_run_only_notes_it(tmp_path):
    env, sysroot = _isolate_env(tmp_path)
    _without_nft(tmp_path, env)
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert result.returncode != 0 and "nftables" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []
    dry = _run(CONFIGURE, ["--isolate-vlans"], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "nft not installed" in dry.stdout + dry.stderr


def test_isolate_vlans_on_an_active_unit_reloads_and_never_restarts(tmp_path):
    # A restart runs ExecStop, which deletes the table and leaves the VLANs open until ExecStart.
    env, _sysroot = _isolate_env(tmp_path)
    env["UNIT_ACTIVE"] = "1"
    result = _run(CONFIGURE, ["--apply", "--no-try", "--isolate-vlans"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path).splitlines()
    assert f"systemctl reload {VLAN_UNIT_NAME}" in calls
    assert not any(c.startswith(("systemctl restart", "systemctl start")) and "vlan-isolation" in c
                   for c in calls)


def test_monitoring_refuses_a_root_disk_too_small_for_zeek_and_rita(tmp_path):
    # Zeek logs and RITA's ClickHouse filled the reference jumpbox's disk,
    # and a full disk stopped dnsmasq from recording leases.
    env, sysroot = _configure_env(tmp_path, "JUMPBOX_MONITORING_MIN_GB=1000000\n")
    before = _tree(sysroot)
    result = _run(CONFIGURE, ["--apply", "--no-try", "--monitoring"], env)
    assert result.returncode != 0
    assert "JUMPBOX_MONITORING_MIN_GB" in result.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path)) == []


def test_monitoring_retries_zeek_deploy_after_failure(tmp_path):
    env, sysroot = _configure_env(tmp_path, "JUMPBOX_MONITORING_MIN_GB=0\n")
    zeek = sysroot / "opt/zeek"
    (zeek / "bin").mkdir(parents=True)
    (zeek / "etc").mkdir()
    (zeek / "etc/zeekctl.cfg").write_text("# LogExpireInterval = 0\n")
    _tool(zeek / "bin", "zeekctl",
          '[ "$1" = deploy ] && [ -z "$ZEEK_DEPLOY_FAIL" ] || exit 1\n'
          'touch "$UNIT_STATE_DIR/zeek-deployed"\n')
    _tool(tmp_path / "bin", "rita", "exit 0\n")
    args = ["--apply", "--no-try", "--monitoring"]

    failed = _run(CONFIGURE, args, dict(env, ZEEK_DEPLOY_FAIL="1"))
    assert failed.returncode != 0
    retried = _run(CONFIGURE, args, env)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert (tmp_path / "zeek-deployed").exists()
    assert "interface=ens19" in (zeek / "etc/node.cfg").read_text()
    assert (zeek / "etc/zeekctl.cfg").read_text() == "LogExpireInterval = 7day\n"


# --- provision (runs on the Proxmox node) -----------------------------------

def _provision_env(tmp_path: Path, node: str = "node1", exists: bool = False):
    pubkey = tmp_path / "admin.pub"
    pubkey.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyMaterial admin@example\n")
    image = tmp_path / "noble-server-cloudimg-amd64.img"
    image.write_bytes(b"qcow2")
    env = _base_env(tmp_path, (
        "JUMPBOX_NODE=node1\nJUMPBOX_STORAGE=local-zfs\nJUMPBOX_VMID=4000\n"
        f"JUMPBOX_SSH_PUBKEY={pubkey}\nJUMPBOX_CLOUD_IMAGE={image}\n"
    ))
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "hostname", f"echo {node}\n")
    _tool(bin_dir, "curl", LOG_CALL)
    _tool(bin_dir, "qm", LOG_CALL + ('[ "$1" = status ] && exit 0\n' if exists
                                     else '[ "$1" = status ] && exit 2\n') + "exit 0\n")
    return env, pubkey, image


def test_provision_dry_run_prints_the_plan_and_creates_nothing(tmp_path):
    env, _pubkey, _image = _provision_env(tmp_path)
    result = _run(PROVISION, [], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "qm create 4000" in result.stdout
    assert _mutations(_calls(tmp_path)) == []


def test_provision_builds_a_two_nic_full_disk_cloud_init_vm(tmp_path):
    env, pubkey, image = _provision_env(tmp_path)
    result = _run(PROVISION, ["--apply"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [l for l in _calls(tmp_path).splitlines() if l.startswith("qm ") and not l.startswith("qm status")]
    create = calls[0]
    assert create.startswith("qm create 4000 ")
    for option in ("--cores 2", "--memory 4096", "--onboot 1", "--agent enabled=1",
                   "--net0 virtio,bridge=vmbr0,tag=1", "--net1 virtio,bridge=vmbr0,firewall=1"):
        assert option in create
    joined = "\n".join(calls)
    assert f"--scsi0 local-zfs:0,import-from={image}" in joined
    assert "--ide2 local-zfs:cloudinit" in joined
    assert "--ciuser ubuntu" in joined
    assert f"--sshkeys {pubkey}" in joined
    assert "--ipconfig0 ip=dhcp" in joined
    disk = next(i for i, l in enumerate(calls) if "import-from=" in l)
    resize = calls.index("qm resize 4000 scsi0 32G")
    assert disk < resize < len(calls) - 1
    assert calls[-1] == "qm start 4000"


@pytest.mark.parametrize("node, exists", [("node2", False), ("node1", True)])
def test_provision_refuses_the_wrong_node_or_an_existing_vmid(tmp_path, node, exists):
    env, _pubkey, _image = _provision_env(tmp_path, node=node, exists=exists)
    result = _run(PROVISION, ["--apply"], env)
    assert result.returncode != 0
    assert _mutations(_calls(tmp_path)) == []


# --- accounts (optional; run on the jumpbox) --------------------------------

def test_create_accounts_uses_unique_random_passwords_via_stdin(tmp_path):
    csv = tmp_path / "students.csv"
    csv.write_text("SIS User ID,SIS Login ID\n100000001,alice\n100000002,bob\n")
    sysroot = tmp_path / "root"
    (sysroot / "root").mkdir(parents=True)
    for d in (sysroot, sysroot / "root"):
        d.chmod(0o755)
    creds = sysroot / "root" / "creds" / "creds.csv"
    stdin_log = tmp_path / "chpasswd.stdin"
    env = _base_env(tmp_path, "")
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "getent", "exit 2\n")
    _tool(bin_dir, "useradd", LOG_CALL)
    _tool(bin_dir, "chage", LOG_CALL)
    _tool(bin_dir, "chpasswd", LOG_CALL + 'cat >> "$STDIN_LOG"\n')
    _tool(bin_dir, "usermod", LOG_CALL)
    env.update(STDIN_LOG=str(stdin_log), JUMPBOX_SYSROOT=str(sysroot),
               JUMPBOX_CREDENTIALS_FILE="/root/creds/creds.csv")

    result = _run(ACCOUNTS, ["create", str(csv)], env)

    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    rows = [line.split(",") for line in creds.read_text().splitlines()]
    assert [r[0] for r in rows] == ["alice", "bob"]
    passwords = [r[1] for r in rows]
    assert len(set(passwords)) == 2 and all(len(p) >= 12 for p in passwords)
    assert stdin_log.read_text().splitlines() == [f"alice:{passwords[0]}", f"bob:{passwords[1]}"]
    for password in passwords:
        assert password not in calls
        assert password not in result.stdout + result.stderr
    assert "chage -d 0 alice" in calls and "chage -d 0 bob" in calls
    assert str(creds) in result.stdout


PASSWD = """root:x:0:0:root:/root:/bin/bash
syslog:x:104:110::/home/syslog:/usr/sbin/nologin
labadmin:x:1000:1000::/home/labadmin:/bin/bash
alice:x:1001:1001::/home/alice:/bin/bash
bob:x:1002:1002::/home/bob:/bin/bash
carol:x:1003:1003::/home/carol:/bin/bash
dave:x:1004:1004::/home/dave:/bin/bash
erin:x:1005:1005::/home/erin:/usr/sbin/nologin
nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin
"""


def _accounts_env(tmp_path: Path):
    env = _base_env(tmp_path, "")
    passwd = tmp_path / "passwd"
    passwd.write_text(PASSWD)
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "getent",
          '[ "$1" = passwd ] || exit 2\n'
          'if [ -n "$2" ]; then grep "^$2:" "$PASSWD_FILE"; else cat "$PASSWD_FILE"; fi\n')
    _tool(bin_dir, "lastlog",
          'echo "Username         Port     From             Latest"\n'
          'case "$2" in\n'
          '  labadmin|bob) printf "%-16s pts/0    192.0.2.7        Mon Oct 26 10:00:00 -0400 2026\\n" "$2" ;;\n'
          '  *) printf "%-16s                           **Never logged in**\\n" "$2" ;;\n'
          "esac\n")
    _tool(bin_dir, "passwd", LOG_CALL +
          'if [ "$1" = -S ]; then\n'
          '  if [ "$2" = carol ]; then echo "carol L 02/08/2026 0 99999 7 -1";\n'
          '  else echo "$2 P 02/08/2026 0 99999 7 -1"; fi\nfi\n')
    _tool(bin_dir, "chage", LOG_CALL)
    env.update(PASSWD_FILE=str(passwd), JUMPBOX_LOCK_LIST_DIR=str(lock_dir))
    return env, lock_dir


def test_lock_stale_locks_only_accounts_that_never_logged_in_and_records_them_for_undo(tmp_path):
    env, lock_dir = _accounts_env(tmp_path)

    dry = _run(ACCOUNTS, ["lock-stale"], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "alice" in dry.stdout and "dave" in dry.stdout
    for kept in ("bob", "carol", "labadmin", "erin"):
        assert kept not in dry.stdout
    assert _mutations(_calls(tmp_path)) == []
    assert list(lock_dir.iterdir()) == []

    applied = _run(ACCOUNTS, ["lock-stale", "--apply"], env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert sorted(_mutations(_calls(tmp_path))) == [
        "chage -E 0 alice", "chage -E 0 dave", "passwd -l alice", "passwd -l dave"]
    [undo] = list(lock_dir.iterdir())
    assert stat.S_IMODE(undo.stat().st_mode) == 0o600
    assert undo.read_text().splitlines() == ["alice", "dave"]
    assert str(undo) in applied.stdout

    (tmp_path / "calls.log").unlink()
    dry_unlock = _run(ACCOUNTS, ["unlock", str(undo)], env)
    assert dry_unlock.returncode == 0, dry_unlock.stdout + dry_unlock.stderr
    assert _mutations(_calls(tmp_path)) == []
    unlocked = _run(ACCOUNTS, ["unlock", str(undo), "--apply"], env)
    assert unlocked.returncode == 0, unlocked.stdout + unlocked.stderr
    assert sorted(_mutations(_calls(tmp_path))) == [
        "chage -E -1 alice", "chage -E -1 dave", "passwd -u alice", "passwd -u dave"]

    # The account running the script is never locked, even if lastlog says
    # it never logged in.
    env["SUDO_USER"] = "alice"
    as_alice = _run(ACCOUNTS, ["lock-stale"], env)
    assert as_alice.returncode == 0, as_alice.stdout + as_alice.stderr
    assert "alice" not in as_alice.stdout and "dave" in as_alice.stdout


# --- fixed lab addresses and lab DNS -------------------------------------------

LAB_HOSTS = "etc/dnsmasq.d/jumpbox-lab-hosts.conf"
LEASES = "var/lib/misc/dnsmasq.leases"
ORIGIN_MAIN_DNSMASQ = ROOT / "tests" / "fixtures" / "jumpbox" / "dnsmasq-origin-main.conf"
ORIGIN_MAIN_SITE = (
    'JUMPBOX_DNS_UPSTREAM="192.0.2.53 198.51.100.53"\n'
    'JUMPBOX_DHCP_RESERVATIONS="group-internal=02:00:00:00:00:01,dc,10"\n'
)
_LAB_MAC_PATTERN = re.compile(r"(?<![0-9a-f:*])[0-9a-f*]{1,2}(?::[0-9a-f*]{1,2}){5}(?![0-9a-f:*])")


def _lab_hosts(fixed="10-29", empty_entry_dns=None):
    ng = _netgen()
    if empty_entry_dns is None:
        empty_entry_dns = ng.EMPTY_ENTRY_DNS
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    return ng, bands, ng.render_lab_hosts(bands, ng.parse_fixed_hosts(fixed, dhcp_start=50),
                                          empty_entry_dns=empty_entry_dns)


def _lab_env(tmp_path: Path, fixed="10-29", site_extra=""):
    extra = (f"LAB_FIXED_HOSTS={fixed}\n" if fixed else "") + site_extra
    return _configure_env(tmp_path, site_extra=extra)


def _origin_main_with_scoped_ranges(ng, bands):
    """The fixture (main's render, kept unchanged as evidence) with the one
    deliberate change: every dhcp-range names its VLAN's interface tag."""
    tags = iter(ng.vlan_tags(bands))
    lines = [f"dhcp-range=tag:vlan{next(tags)},{line[len('dhcp-range='):]}"
             if line.startswith("dhcp-range=") else line
             for line in ORIGIN_MAIN_DNSMASQ.read_text().splitlines()]
    assert next(tags, None) is None
    return "\n".join(lines) + "\n"


# Catches an enabled site changing the main DHCP file every site already
# serves: the lab lines live in their own file, so jumpbox.conf is main's
# render with only its ranges scoped to their VLAN, with the setting off and on.
@pytest.mark.parametrize("fixed", ["", "20-29"])
def test_render_dnsmasq_is_origin_main_with_vlan_scoped_ranges(tmp_path, fixed):
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    expected = _origin_main_with_scoped_ranges(ng, bands)
    rendered = ng.render_dnsmasq("ens18", bands, ["192.0.2.53", "198.51.100.53"],
                                 ["group-internal=02:00:00:00:00:01,dc,10"])
    assert rendered == expected
    env, sysroot = _lab_env(tmp_path, fixed, ORIGIN_MAIN_SITE)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (sysroot / DNSMASQ).read_text() == expected
    assert (sysroot / LAB_HOSTS).exists() == bool(fixed)


# Catches entry NICs of lab DNS machines keeping the jumpbox as their DNS
# server: their replies carry no DNS server, on entry VLANs only.
def test_entry_nics_get_no_dns_server_by_default():
    ng, bands, text = _lab_hosts()
    assert ng.EMPTY_ENTRY_DNS is True
    lines = text.splitlines()
    assert "dhcp-mac=set:lab-entry,0a:4c:*:*:*:*" in lines
    entry = [l for l in lines if "tag:lab-entry" in l and l.startswith("dhcp-option=")]
    assert entry[0] == "dhcp-option=tag:vlan100,tag:lab-entry,option:dns-server"
    assert len(entry) == 200
    cli = subprocess.run(["python3", str(NETGEN), "dnsmasq-lab-hosts", "--fixed-hosts", "10-29"],
                         capture_output=True, text=True, check=True).stdout
    assert cli == text


def test_lab_mac_layouts():
    ng = _netgen()
    assert ng.fixed_mac(242, 10, 10) == "02:4c:0a:00:f2:0a"
    assert ng.fixed_mac(400, 20) == "02:4c:00:01:90:14"
    assert ng.member_mac(70123, 10) == "06:4c:0a:01:11:eb"
    assert ng.entry_mac(70123) == "0a:4c:00:01:11:eb"
    for mac in (ng.fixed_mac(4094, 253, 253), ng.member_mac(2 ** 24 - 1, 2), ng.entry_mac(1)):
        first = int(mac.split(":")[0], 16)
        # Locally administered (bit 1) unicast (bit 0 clear), lower-case colon form.
        assert first & 0b10 and not first & 0b1
        assert mac == mac.lower() and ng.is_lab_mac(mac) and ng.is_lab_mac(mac.upper())
    for other in ("bc:24:11:00:00:01", "02:00:00:00:00:01", "4c:02:00:00:00:01", "02:4c:00:00:00"):
        assert not ng.is_lab_mac(other)


@pytest.mark.parametrize("vmid", [0, 2 ** 24, -1, True])
def test_member_mac_refuses_vmid_out_of_range(vmid):
    ng = _netgen()
    with pytest.raises(ValueError):
        ng.member_mac(vmid, 10)
    with pytest.raises(ValueError):
        ng.entry_mac(vmid)


def test_fixed_hosts_must_sit_below_pool():
    ng = _netgen()
    assert ng.parse_fixed_hosts("", dhcp_start=50) is None
    assert ng.parse_fixed_hosts("10-29", dhcp_start=50) == range(10, 30)
    assert ng.parse_fixed_hosts("10-252", dhcp_start=None) == range(10, 253)
    for bad, start in (("10-50", 50), ("1-9", 50), ("10-254", None), ("29-10", 50),
                       ("10", 50), ("10-29,40", 50), ("a-b", 50)):
        with pytest.raises(ValueError):
            ng.parse_fixed_hosts(bad, dhcp_start=start)


# Catches a reservation that strands its address: dnsmasq reassigns an address
# only to a MAC the reservation lists exactly, so every alias must be there,
# with no wildcard, the client identifier ignored, and its own VLAN's tag.
def test_reservation_lists_every_alias_exactly_with_id_star_and_vlan_tag():
    ng, bands, text = _lab_hosts()
    line = next(l for l in text.splitlines()
                if l.startswith("dhcp-host=") and ",10.142.1.10," in l)
    fields = line[len("dhcp-host="):].split(",")
    macs = [f for f in fields if re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", f)]
    expected = ["02:4c:00:00:f2:0a"] + [f"02:4c:{d:02x}:00:f2:0a" for d in range(10, 30)]
    assert macs == expected and len(macs) == 21
    assert fields[len(macs):] == ["id:*", "tag:vlan242", "10.142.1.10", "infinite"]
    assert "*" not in "".join(macs)


@pytest.mark.parametrize("empty_entry_dns", [False, True])
def test_lab_hosts_counts(empty_entry_dns):
    ng, bands, text = _lab_hosts(empty_entry_dns=empty_entry_dns)
    lines = text.splitlines()
    assert sum(l.startswith("dhcp-host=") for l in lines) == 4020
    assert sum(l.startswith("dhcp-mac=set:lab-dns-") for l in lines) == 40
    assert sum(l.startswith("dhcp-option=") and "tag:lab-dns-" in l for l in lines) == 4020
    entry_macs = sum(l.startswith("dhcp-mac=set:lab-entry,") for l in lines)
    entry_options = sum(l.startswith("dhcp-option=") and "tag:lab-entry" in l for l in lines)
    assert (entry_macs, entry_options) == ((1, 200) if empty_entry_dns else (0, 0))


def test_every_option_carries_its_vlan_tag():
    ng, bands, text = _lab_hosts(empty_entry_dns=True)
    internal = set(ng.band_tags(bands, ng.INTERNAL_BANDS))
    entry = set(ng.band_tags(bands, ng.ENTRY_BANDS))
    for line in text.splitlines():
        if not line.startswith(("dhcp-option=", "dhcp-host=")):
            continue
        tags = [int(t) for t in re.findall(r"\btag:vlan(\d+)\b", line)]
        assert len(tags) == 1, line
        if "tag:lab-entry" in line:
            assert tags[0] in entry and line.endswith("option:dns-server"), line
        else:
            assert tags[0] in internal, line
            if line.startswith("dhcp-option="):
                dns = int(re.search(r"tag:lab-dns-(\d+)", line).group(1))
                assert line.endswith(f",{ng.host_address(tags[0], bands, dns)}"), line


# Catches a lab line that would select an ordinary guest: every MAC and MAC
# pattern in the file is in a lab family, so a Proxmox bc:24:11 MAC matches nothing.
def test_ordinary_macs_match_no_lab_line():
    ng, bands, text = _lab_hosts(empty_entry_dns=True)
    macs = [m for l in text.splitlines() if not l.startswith("#") for m in _LAB_MAC_PATTERN.findall(l)]
    assert len(macs) > 4020 * 21
    for mac in macs:
        assert mac[:5] in ("02:4c", "06:4c", "0a:4c"), mac
        assert not fnmatch.fnmatch("bc:24:11:00:f2:0a", mac)


def test_lab_hosts_addresses_match_host_address():
    ng, bands, text = _lab_hosts()
    seen = 0
    for line in text.splitlines():
        if not line.startswith("dhcp-host="):
            continue
        fields = line[len("dhcp-host="):].split(",")
        octets = fields[0].split(":")
        tag, host = int(octets[3] + octets[4], 16), int(octets[5], 16)
        assert f"tag:vlan{tag}" in fields
        assert fields[-2] == ng.host_address(tag, bands, host)
        seen += 1
    assert seen == 4020


def test_reservation_inside_fixed_range_refused():
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    fixed = ng.parse_fixed_hosts("10-29", dhcp_start=50)
    with pytest.raises(ValueError, match="reservation dc host 10 on band group-internal is inside LAB_FIXED_HOSTS 10-29"):
        ng.check_reservations(bands, fixed, ["group-internal=02:00:00:00:00:01,dc,10"])
    # Outside the range, or on an entry band, the reservation stays.
    ng.check_reservations(bands, fixed, ["group-internal=02:00:00:00:00:01,dc,30",
                                         "entry=02:00:00:00:00:02,gw,10"])


def test_reservation_with_lab_mac_refused_only_when_enabled(tmp_path):
    ng = _netgen()
    bands = ng.parse_bands(ng.DEFAULT_BANDS)
    with pytest.raises(ValueError, match="lab network MAC"):
        ng.check_reservations(bands, range(10, 30), ["entry=06:4C:0a:01:11:eb,ws,40"])
    site = 'JUMPBOX_DHCP_RESERVATIONS="entry=06:4c:0a:01:11:eb,ws,40"\n'
    env, sysroot = _lab_env(tmp_path / "off", "", site)
    assert _run(CONFIGURE, ["--apply", "--no-try"], env).returncode == 0
    env, sysroot = _lab_env(tmp_path / "on", "10-29", site)
    before = _tree(sysroot)
    refused = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert refused.returncode != 0 and "lab network MAC" in refused.stderr
    assert _tree(sysroot) == before
    assert _mutations(_calls(tmp_path / "on")) == []


# Catches a legacy infinite lease keeping a fixed address from the new
# reservation: only a lease on a fixed address whose MAC is not one of that
# address's aliases is removed, with dnsmasq stopped around the edit.
def test_apply_retires_foreign_leases_on_fixed_addresses(tmp_path):
    ng = _netgen()
    legacy = "0 02:00:00:00:00:01 10.100.4.10 dc *\n"
    alias = f"1999999999 {ng.fixed_mac(400, 11, 10)} 10.100.4.11 srv 01:02\n"
    pool = "1999999999 bc:24:11:00:00:01 10.100.4.60 ws *\n"
    env, sysroot = _lab_env(tmp_path)
    (sysroot / LEASES).parent.mkdir(parents=True)
    (sysroot / LEASES).write_text(legacy + alias + pool)

    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    retired = [l for l in dry.stdout.splitlines() if l.startswith("retires:")]
    assert retired == ["retires:   lease 10.100.4.10 02:00:00:00:00:01 dc (not a MAC of that fixed address)"]
    assert (sysroot / LEASES).read_text() == legacy + alias + pool
    assert re.search(rf"changes:   /{LAB_HOSTS} \(mode 644\) lines=\d+ sha256=[0-9a-f]{{64}}", dry.stdout)
    assert "+dhcp-host=02:4c" not in dry.stdout  # a summary, not a diff

    applied = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (sysroot / LEASES).read_text() == alias + pool
    calls = _calls(tmp_path).splitlines()
    assert calls.index("systemctl stop dnsmasq") < calls.index("systemctl start dnsmasq")

    converged = _tree(sysroot)
    (tmp_path / "calls.log").unlink()
    again = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _tree(sysroot) == converged
    assert _mutations(_calls(tmp_path)) == []


def test_lab_hosts_file_absent_when_unset(tmp_path):
    env, sysroot = _lab_env(tmp_path, "")
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (sysroot / LAB_HOSTS).exists()
    assert "jumpbox-lab-hosts" not in result.stdout
    assert "lab network fingerprint" not in result.stdout


def test_configure_removes_lab_hosts_when_unset(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    assert _run(CONFIGURE, ["--apply", "--no-try"], env).returncode == 0
    assert (sysroot / LAB_HOSTS).exists()
    (tmp_path / "site.env").write_text(SITE)
    (tmp_path / "calls.log").unlink()
    dry = _run(CONFIGURE, [], env)
    assert f"removes:   /{LAB_HOSTS}" in dry.stdout and (sysroot / LAB_HOSTS).exists()
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (sysroot / LAB_HOSTS).exists()
    assert "systemctl start dnsmasq" in _calls(tmp_path)


def test_foreign_config_check_exempts_lab_hosts_file(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    (sysroot / LAB_HOSTS).parent.mkdir(parents=True)
    (sysroot / LAB_HOSTS).write_text("dhcp-host=02:4c:00:00:f2:0a,id:*,tag:vlan242,10.142.1.10,infinite\n")
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (sysroot / LAB_HOSTS).read_text() == _lab_hosts()[2]
    # Any other file holding DHCP keys is still refused.
    (sysroot / "etc/dnsmasq.d/other.conf").write_text("dhcp-host=02:00:00:00:00:09,x,10.100.0.9\n")
    refused = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert refused.returncode != 0 and "other.conf" in refused.stderr


# A fake dnsmasq that loads configuration the way dnsmasq does: --conf-file
# (default /etc/dnsmasq.conf), every --conf-dir/-7, and conf-file= and
# conf-dir= lines inside them, with conf-dir's extension filters. `--test`
# fails on a loaded line `no-such-option`, or when DNSMASQ_TEST_STATUS=1, and
# copies every loaded file by name into $DNSMASQ_SEEN, adding a line to .runs
# that says whether the live lab-hosts file existed at the time.
FAKE_DNSMASQ_PY = r'''
import os, shutil, sys
args = sys.argv[1:]
if "--test" not in args:
    sys.exit(0)
main, dirs, i = "/etc/dnsmasq.conf", [], 0
while i < len(args):
    a = args[i]
    if a.startswith("--conf-file="):
        main = a.split("=", 1)[1]
    elif a.startswith("--conf-dir="):
        dirs.append(a.split("=", 1)[1])
    elif a in ("-C", "-7"):
        i += 1
        if a == "-C":
            main = args[i]
        else:
            dirs.append(args[i])
    i += 1
loaded = []
def load_dir(spec):
    path, *filters = spec.split(",")
    keep = [f[1:] for f in filters if f.startswith("*")]
    skip = [f for f in filters if not f.startswith("*")]
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        if (name.startswith(".") or name.endswith("~") or not os.path.isfile(full)
                or (keep and not any(name.endswith(k) for k in keep))
                or any(name.endswith(k) for k in skip)):
            continue
        load(full)
def load(path):
    loaded.append(path)
    for line in open(path):
        line = line.strip()
        if line.startswith("conf-file="):
            load(line.split("=", 1)[1])
        elif line.startswith("conf-dir="):
            load_dir(line.split("=", 1)[1])
if os.path.exists(main):
    load(main)
elif main != "/etc/dnsmasq.conf":
    sys.exit("dnsmasq: cannot read " + main)
for spec in dirs:
    load_dir(spec)
seen = os.environ.get("DNSMASQ_SEEN")
if seen:
    os.makedirs(seen, exist_ok=True)
    for path in loaded:
        shutil.copy(path, os.path.join(seen, os.path.basename(path)))
    live = os.path.exists(os.environ["JUMPBOX_SYSROOT"] + "/etc/dnsmasq.d/jumpbox-lab-hosts.conf")
    with open(os.path.join(seen, ".runs"), "a") as fh:
        fh.write("live\n" if live else "absent\n")
bad = any("no-such-option" in open(path).read() for path in loaded)
sys.exit(1 if bad or os.environ.get("DNSMASQ_TEST_STATUS") == "1" else 0)
'''
FAKE_DNSMASQ = LOG_CALL + "exec python3 - \"$@\" <<'PYEOF'\n" + FAKE_DNSMASQ_PY + "PYEOF\n"


def _loading_dnsmasq(tmp_path, env):
    _tool(tmp_path / "bin", "dnsmasq", FAKE_DNSMASQ)
    env["DNSMASQ_SEEN"] = str(tmp_path / "seen")


def _seen(tmp_path):
    """The files the fake loaded, without the stand-in for a missing main file."""
    return sorted(p.name for p in (tmp_path / "seen").iterdir()
                  if not p.name.startswith(".") and p.name != "empty.conf")


def _runs(tmp_path):
    runs = tmp_path / "seen" / ".runs"
    return runs.read_text().split() if runs.exists() else []


def test_full_candidate_config_tested_before_install(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    _loading_dnsmasq(tmp_path, env)
    (sysroot / "etc/dnsmasq.d").mkdir(parents=True)
    (sysroot / "etc/dnsmasq.d/extra.conf").write_text("log-dhcp\n")

    env["DNSMASQ_TEST_STATUS"] = "1"
    refused = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert refused.returncode != 0 and "dnsmasq rejected" in refused.stderr
    assert not (sysroot / DNSMASQ).exists() and not (sysroot / LAB_HOSTS).exists()
    assert _runs(tmp_path) == ["absent"]
    assert "dnsmasq" not in " ".join(c for c in _mutations(_calls(tmp_path)) if c.startswith("systemctl"))

    del env["DNSMASQ_TEST_STATUS"]
    shutil.rmtree(tmp_path / "seen")
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    seen = tmp_path / "seen"
    # Tested before the lab-hosts file was installed.
    assert _runs(tmp_path) == ["absent"]
    assert _seen(tmp_path) == ["extra.conf", "jumpbox-lab-hosts.conf", "jumpbox.conf"]
    assert (seen / "jumpbox.conf").read_text() == (sysroot / DNSMASQ).read_text()
    assert (seen / "jumpbox-lab-hosts.conf").read_text() == (sysroot / LAB_HOSTS).read_text()
    calls = _calls(tmp_path).splitlines()
    assert next(i for i, c in enumerate(calls) if c.startswith("dnsmasq --test")) < calls.index("systemctl start dnsmasq")


BAD = "no-such-option\n"


# Catches a candidate test that reads less than the service does: the main
# file and what it includes outside /etc/dnsmasq.d, the drop-in directory the
# service passes (plain `dnsmasq --test` reads none), /etc/default/dnsmasq's
# CONFIG_DIR and DNSMASQ_OPTS, and nested includes. Files dnsmasq skips stay skipped.
@pytest.mark.parametrize("files, refused", [
    ({"etc/dnsmasq.conf": "conf-file=/etc/extra/bad.conf\n", "etc/extra/bad.conf": BAD}, True),
    ({"etc/dnsmasq.d/bad.conf": BAD}, True),
    ({"etc/default/dnsmasq": "CONFIG_DIR=/etc/dnsmasq.d,.bak\n",
      "etc/dnsmasq.d/old.conf.bak": BAD}, False),
    ({"etc/default/dnsmasq": "CONFIG_DIR=/etc/dnsmasq.d,.dpkg-old\n",
      "etc/dnsmasq.d/old.conf.bak": BAD}, True),
    ({"etc/default/dnsmasq": 'DNSMASQ_OPTS="--conf-file=/etc/dnsmasq.alt"\n'
                             "CONFIG_DIR=/etc/dnsmasq.d\n", "etc/dnsmasq.alt": BAD}, True),
    ({"etc/default/dnsmasq": 'DNSMASQ_OPTS="--log-dhcp -C/etc/dnsmasq.alt"\n'
                             "CONFIG_DIR=/etc/dnsmasq.d\n", "etc/dnsmasq.alt": BAD}, True),
    ({"etc/default/dnsmasq": 'DNSMASQ_OPTS="--log-dhcp -7/etc/more.d"\n'
                             "CONFIG_DIR=/etc/dnsmasq.d\n", "etc/more.d/bad.conf": BAD}, True),
    ({"etc/default/dnsmasq": 'DNSMASQ_OPTS="--conf-dir /etc/more.d"\n'
                             "CONFIG_DIR=/etc/dnsmasq.d\n", "etc/more.d/bad.conf": BAD}, True),
    ({"etc/default/dnsmasq": 'DNSMASQ_OPTS="--log-dhcp"\nCONFIG_DIR=/etc/dnsmasq.d\n'}, False),
    ({"etc/dnsmasq.d/a.conf": "conf-dir=/etc/nested.d,*.conf\n", "etc/nested.d/b.conf": BAD,
      "etc/nested.d/c.txt": BAD.replace("no-such", "ignored")}, True),
    ({"etc/dnsmasq.d/x.dpkg-old": BAD}, False),
], ids=["include-outside-d", "bad-in-d", "default-skips-ext", "default-reads-ext",
        "dnsmasq-opts-main", "opts-main-attached", "opts-dir-attached", "opts-dir-next-word",
        "opts-one-flag", "nested-conf-dir", "dpkg-old-skipped"])
def test_candidate_reads_what_the_service_reads(tmp_path, files, refused):
    env, sysroot = _lab_env(tmp_path)
    _loading_dnsmasq(tmp_path, env)
    for rel, text in files.items():
        (sysroot / rel).parent.mkdir(parents=True, exist_ok=True)
        (sysroot / rel).write_text(text)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    if refused:
        assert result.returncode != 0 and "dnsmasq rejected" in result.stderr
        assert not (sysroot / DNSMASQ).exists() and not (sysroot / LAB_HOSTS).exists()
        assert "systemctl start dnsmasq" not in _calls(tmp_path)
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert {"jumpbox.conf", "jumpbox-lab-hosts.conf"} <= set(_seen(tmp_path))


# Catches a managed file the service would never read: with CONFIG_DIR unset in
# /etc/default/dnsmasq, nothing in /etc/dnsmasq.d is loaded.
def test_candidate_refuses_when_the_service_would_not_read_the_managed_file(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    _loading_dnsmasq(tmp_path, env)
    (sysroot / "etc/default").mkdir(parents=True)
    (sysroot / "etc/default/dnsmasq").write_text("#CONFIG_DIR=/etc/dnsmasq.d\n")
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode != 0
    assert "would not read" in result.stderr and "/etc/dnsmasq.d/jumpbox.conf" in result.stderr
    assert not (sysroot / DNSMASQ).exists()


# The same layouts against the real dnsmasq binary, which proves the staged
# paths and options are ones dnsmasq itself accepts and rejects.
@pytest.mark.skipif(not shutil.which("dnsmasq"), reason="dnsmasq is not installed")
@pytest.mark.parametrize("files, refused", [
    ({}, False),
    ({"etc/dnsmasq.conf": "conf-file=/etc/extra/bad.conf\n", "etc/extra/bad.conf": BAD}, True),
    ({"etc/dnsmasq.d/bad.conf": BAD}, True),
], ids=["clean", "include-outside-d", "bad-in-d"])
def test_real_dnsmasq_candidate(tmp_path, files, refused):
    env, sysroot = _lab_env(tmp_path)
    _tool(tmp_path / "bin", "dnsmasq", LOG_CALL + f'exec {shutil.which("dnsmasq")} "$@"\n')
    for rel, text in files.items():
        (sysroot / rel).parent.mkdir(parents=True, exist_ok=True)
        (sysroot / rel).write_text(text)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert (result.returncode != 0) == refused, result.stdout + result.stderr
    assert (sysroot / LAB_HOSTS).exists() != refused


# A fake apt-get: dnsmasq-base puts the loading fake dnsmasq on PATH; the
# dnsmasq package records what policy-rc.d answered for its start, then exists.
FAKE_APT = LOG_CALL + (
    'case " $* " in\n'
    '  *" dnsmasq-base "*) cp "$FAKE_DNSMASQ_SRC" "$FAKE_BIN/dnsmasq"; chmod +x "$FAKE_BIN/dnsmasq" ;;\n'
    '  *" dnsmasq "*)\n'
    '    if [ -x "$JUMPBOX_SYSROOT/usr/sbin/policy-rc.d" ]; then\n'
    '      "$JUMPBOX_SYSROOT/usr/sbin/policy-rc.d" dnsmasq.service start; echo "policy-rc.d $?" >> "$CALL_LOG"\n'
    '    else echo "policy-rc.d none" >> "$CALL_LOG"; fi\n'
    '    rm -f "$UNIT_STATE_DIR/dnsmasq-absent" ;;\n'
    'esac\n'
)


# Catches a first install whose package start runs an untested configuration:
# the binary comes alone (dnsmasq-base ships no service), the candidate is
# tested before any file is installed, the service package installs with its
# start held by policy-rc.d, the configuration is tested again with the
# package's files, and only then does dnsmasq start.
def test_first_install_tests_before_the_service_can_start(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "fake-dnsmasq", FAKE_DNSMASQ)
    (bin_dir / "dnsmasq").unlink()
    _without_tools(tmp_path, env, "dnsmasq")
    _tool(bin_dir, "apt-get", FAKE_APT)
    env.update(FAKE_DNSMASQ_SRC=str(bin_dir / "fake-dnsmasq"), FAKE_BIN=str(bin_dir),
               DNSMASQ_SEEN=str(tmp_path / "seen"))
    (tmp_path / "dnsmasq-absent").touch()
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(tmp_path).splitlines()
    base = calls.index("apt-get install -y dnsmasq-base")
    tests = [i for i, c in enumerate(calls) if c.startswith("dnsmasq --test")]
    service = calls.index("apt-get install -y dnsmasq")
    assert base < tests[0] < service < tests[1] < calls.index("systemctl start dnsmasq")
    assert calls[service + 1] == "policy-rc.d 101"
    # The first test ran before any file was installed, the second after.
    assert _runs(tmp_path) == ["absent", "live"]
    assert not (sysroot / "usr/sbin/policy-rc.d").exists()
    assert (tmp_path / "dnsmasq-active").exists()


def _failing_apply(tmp_path, env, **knobs):
    env.update(knobs)
    _tool(tmp_path / "bin", "sleep", "exit 0\n")
    (tmp_path / "calls.log").unlink(missing_ok=True)
    return _run(CONFIGURE, ["--apply", "--no-try"], env)


def _running_site(tmp_path, leases=None):
    """A converged site without lab hosts, dnsmasq running, then LAB_FIXED_HOSTS set."""
    env, sysroot = _lab_env(tmp_path, "")
    assert _run(CONFIGURE, ["--apply", "--no-try"], env).returncode == 0
    if leases is not None:
        (sysroot / LEASES).parent.mkdir(parents=True)
        (sysroot / LEASES).write_text(leases)
    (tmp_path / "site.env").write_text(SITE + "LAB_FIXED_HOSTS=10-29\n")
    return env, sysroot, _tree(sysroot), (tmp_path / "dnsmasq-active").read_text()


LEGACY_LEASES = "0 02:00:00:00:00:01 10.100.4.10 dc *\n1999999999 bc:24:11:00:00:01 10.100.4.60 ws *\n"


# Catches a bad file taking DHCP down for every lab: dnsmasq that does not come
# back gets the previous files and lease file back, and is restarted on them.
def test_restart_failure_restores_previous_files_and_service(tmp_path):
    env, sysroot, before, pid = _running_site(tmp_path, LEGACY_LEASES)
    result = _failing_apply(tmp_path, env, DNSMASQ_START_FAILS_WITH_LAB="1")
    assert result.returncode != 0
    assert "restored the previous dnsmasq configuration" in result.stderr
    assert "dnsmasq is running on them" in result.stderr
    assert _tree(sysroot) == before
    assert (tmp_path / "dnsmasq-active").exists()
    assert "lab network fingerprint" not in result.stdout


# Catches lease edits under a dnsmasq that is still running: a failed stop
# ends the apply before the lease file is read for editing, and the old
# process keeps serving the old files.
def test_failed_stop_leaves_previous_dnsmasq_running(tmp_path):
    env, sysroot, before, pid = _running_site(tmp_path, LEGACY_LEASES)
    result = _failing_apply(tmp_path, env, DNSMASQ_STOP_FAILS="1")
    assert result.returncode != 0
    assert "systemctl stop dnsmasq failed" in result.stderr
    assert _tree(sysroot) == before
    assert (tmp_path / "dnsmasq-active").read_text() == pid


# Catches a lease write that fails after dnsmasq was stopped leaving every lab
# without DHCP: the same rollback restores the files and starts dnsmasq again.
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores a read-only directory")
def test_lease_write_failure_after_stop_restores_previous_state(tmp_path):
    env, sysroot, before, pid = _running_site(tmp_path, LEGACY_LEASES)
    lease_dir = (sysroot / LEASES).parent
    lease_dir.chmod(0o555)
    try:
        result = _failing_apply(tmp_path, env)
    finally:
        lease_dir.chmod(0o755)
    assert result.returncode != 0
    calls = _calls(tmp_path).splitlines()
    assert "systemctl stop dnsmasq" in calls
    assert "dnsmasq is running on them" in result.stderr
    assert _tree(sysroot) == before
    assert (tmp_path / "dnsmasq-active").exists()


# Catches an apply that calls a jumpbox done while nothing answers DHCP: every
# file is unchanged, but dnsmasq has stopped.
def test_a_stopped_dnsmasq_is_started_again_when_no_file_changed(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    assert _run(CONFIGURE, ["--apply", "--no-try"], env).returncode == 0
    before = _tree(sysroot)
    active = tmp_path / "dnsmasq-active"
    active.unlink()

    dry = _run(CONFIGURE, [], env)
    assert dry.returncode == 0 and "dnsmasq is not running" in dry.stdout
    assert not active.exists()

    failed = _failing_apply(tmp_path, env, DNSMASQ_START_FAILS_WITH_LAB="1")
    assert failed.returncode != 0 and "lab network fingerprint" not in failed.stdout
    del env["DNSMASQ_START_FAILS_WITH_LAB"]

    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert active.exists() and _tree(sysroot) == before


# Catches the old process passing for a start: a new configuration counts as
# running only under a new main PID.
def test_start_requires_a_new_process(tmp_path):
    env, sysroot, before, pid = _running_site(tmp_path)
    result = _failing_apply(tmp_path, env, DNSMASQ_START_KEEPS_PID="1")
    assert result.returncode != 0
    assert "new process" in result.stderr
    assert _tree(sysroot) == before


# Catches a rollback that restores dnsmasq's files but leaves the network or
# the unit drop-in of the same apply: everything it wrote goes back, the old
# network is applied again, and a dnsmasq that was not running stays stopped.
def test_failed_start_restores_every_service_input(tmp_path):
    env, sysroot = _lab_env(tmp_path)
    result = _failing_apply(tmp_path, env, DNSMASQ_START_FAILS_WITH_LAB="1")
    assert result.returncode != 0
    assert "left stopped" in result.stderr
    for rel in (DNSMASQ, LAB_HOSTS, DNSMASQ_LIMITS, NETPLAN):
        assert not (sysroot / rel).exists(), rel
    calls = _calls(tmp_path).splitlines()
    assert calls.count("netplan apply") == 2
    reloads = [i for i, c in enumerate(calls) if c == "systemctl daemon-reload"]
    assert reloads[-1] > calls.index("systemctl start dnsmasq")
    assert not (tmp_path / "dnsmasq-active").exists()


def test_apply_prints_fingerprint_matching_render(tmp_path):
    ng, bands, text = _lab_hosts()
    env, sysroot = _lab_env(tmp_path)
    result = _run(CONFIGURE, ["--apply", "--no-try"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"lab network fingerprint: {ng.lab_hosts_fingerprint(text)}" in result.stdout.splitlines()
    assert (sysroot / LAB_HOSTS).read_text() == text
    assert stat.S_IMODE((sysroot / LAB_HOSTS).stat().st_mode) == 0o644


@pytest.mark.skipif(not shutil.which("dnsmasq"), reason="dnsmasq is not installed")
@pytest.mark.parametrize("empty_entry_dns", [False, True])
def test_rendered_lab_hosts_pass_dnsmasq_test(tmp_path, empty_entry_dns):
    ng, bands, text = _lab_hosts(empty_entry_dns=empty_entry_dns)
    conf_dir = tmp_path / "dnsmasq.d"
    conf_dir.mkdir()
    (conf_dir / "jumpbox-lab-hosts.conf").write_text(text)
    main = tmp_path / "dnsmasq.conf"
    main.write_text(f"conf-dir={conf_dir}\n")

    def dnsmasq_test(reservation):
        (conf_dir / "jumpbox.conf").write_text(ng.render_dnsmasq(
            "ens18", bands, ["192.0.2.53"], [reservation]))
        return subprocess.run([shutil.which("dnsmasq"), "--test", f"--conf-file={main}"],
                              capture_output=True, text=True, timeout=120)

    result = dnsmasq_test("group-internal=02:00:00:00:00:01,dc,30")
    assert result.returncode == 0, result.stdout + result.stderr
    # dnsmasq itself refuses the band reservation check_reservations refuses.
    assert dnsmasq_test("group-internal=02:00:00:00:00:01,dc,10").returncode != 0


def test_netgen_cli_lists_and_retires_foreign_leases(tmp_path):
    leases = tmp_path / "leases"
    leases.write_text("0 02:00:00:00:00:01 10.100.4.10 dc *\n1 bc:24:11:00:00:01 10.100.4.60 ws *\n")
    listed = subprocess.run(["python3", str(NETGEN), "lab-leases", "--fixed-hosts", "10-29", str(leases)],
                            capture_output=True, text=True)
    assert listed.stdout == "10.100.4.10 02:00:00:00:00:01 dc\n"
    kept = subprocess.run(["python3", str(NETGEN), "lab-leases", "--retire", "--fixed-hosts", "10-29",
                           str(leases)], capture_output=True, text=True)
    assert kept.stdout == "1 bc:24:11:00:00:01 10.100.4.60 ws *\n"
    refused = subprocess.run(["python3", str(NETGEN), "dnsmasq-lab-hosts", "--fixed-hosts", "10-60"],
                             capture_output=True, text=True)
    assert refused.returncode == 2 and "DHCP pool" in refused.stderr


# --- repo hygiene -------------------------------------------------------------

@pytest.mark.parametrize("script", sorted(SCRIPTS.glob("*.sh")), ids=lambda p: p.name)
def test_every_shell_script_parses(script):
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_docs_name_only_scripts_that_exist():
    docs = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")), *sorted(ROOT.glob("*.md")),
            SCRIPTS / "site.env.example"]
    missing = sorted({
        f"{doc.name}: {ref}" for doc in docs
        for ref in re.findall(r"scripts/[A-Za-z0-9_.-]+\.(?:sh|py)", doc.read_text())
        if not (ROOT / ref).exists()
    })
    assert missing == []
    assert not (ROOT / "JUMPBOX_SETUP.md").exists() and not (ROOT / "JUMPBOX_SIMPLE.md").exists()
