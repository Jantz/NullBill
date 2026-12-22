"""Router and egress-proxy files. tools/check-guests parses them with the real tools."""

import json
import re

import pytest
from conftest import fixture_config
from fixturedata import torrents_config

from nullbill.errors import NullBillError
from nullbill.firewall import render_firewall
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.proxy import render_proxy
from nullbill.render import strip_notes
from nullbill.router import _iface, render_router


def planned(facts, cls: str, **config) -> tuple[dict, dict]:
    model = build_model({**fixture_config(cls), **config})
    return build_plan(model, facts(cls)), model


def test_router_forwards_only_planned_flows(facts):
    plan, model = planned(facts, "mid")
    nft = render_router(plan, model)["etc/nftables.conf"]
    assert nft.count("policy drop;") == 2
    assert "ip saddr { 10.42.2.17 } ip daddr { 10.42.2.13 } tcp dport 5432 accept" in nft
    egress = [line for line in nft.splitlines() if 'oifname "nb-uplink"' in line and "accept" in line]
    # Only direct zones reach the uplink, and never a private range, except
    # tailscaled's own port on the vpn guest, for direct paths to devices at home.
    tailscale = f'ip saddr {plan["guests"]["vpn"]["ip"]} oifname "nb-uplink" udp sport 41642 accept'
    assert [line.strip().split(" #")[0] for line in egress if "iifname" not in line] == [tailscale]
    egress = [line for line in egress if "iifname" in line]
    assert [re.search(r'iifname "(\S+)"', line)[1] for line in egress] == ["nb-services", "nb-access"]
    assert all("ip daddr != @private" in line for line in egress)


def test_router_passes_tailscales_port_on_to_the_vpn_guest_and_asks_the_home_router_for_it(facts):
    plan, model = planned(facts, "mid")
    files = render_router(plan, model)
    nft, vpn = files["etc/nftables.conf"], plan["guests"]["vpn"]["ip"]
    # What the home router forwards arrives for the router's own address.
    assert f'iifname "nb-uplink" udp dport 41642 dnat to {vpn}:41642' in nft
    assert f'iifname "nb-uplink" ip daddr {vpn} udp dport 41642 accept' in nft
    # Nothing else is let in from the uplink: the forward rule above, and
    # the port nb-portmap hears the home router's UPnP answer on.
    arriving = [line.split(" #")[0].strip() for line in nft.splitlines() if line.strip().startswith('iifname "nb-uplink"')]
    assert arriving == [
        f'iifname "nb-uplink" ip saddr {model["network"]["base"]} counter drop',
        'iifname "nb-uplink" udp dport 1901 accept',
        f'iifname "nb-uplink" ip daddr {vpn} udp dport 41642 accept',
        f'iifname "nb-uplink" udp dport 41642 dnat to {vpn}:41642',
    ]
    assert json.loads(files["etc/nullbill/portmap.json"]) == {"enabled": True, "port": 41642, "ssdp_port": 1901, "uplink": "nb-uplink"}
    unit = files["etc/systemd/system/nullbill-portmap.service"]
    assert "ExecStart=/usr/local/sbin/nb-portmap /etc/nullbill/portmap.json\n" in unit
    # It reads what the home router sends back: as nobody, and never to a NullBill zone.
    assert "DynamicUser=yes\n" in unit and f"IPAddressDeny={model['network']['base']}\n" in unit
    assert "OnUnitActiveSec=15min\n" in files["etc/systemd/system/nullbill-portmap.timer"]


def test_port_mapping_switched_off_asks_nothing_and_still_passes_a_port_forwarded_by_hand(facts):
    plan, model = planned(facts, "mid", tailnet={"port_mapping": False})
    files = render_router(plan, model)
    nft, vpn = files["etc/nftables.conf"], plan["guests"]["vpn"]["ip"]
    assert f'iifname "nb-uplink" udp dport 41642 dnat to {vpn}:41642' in nft
    # nb-portmap still runs, to give back a mapping it held; over UPnP that needs the home router's answer let in.
    assert 'iifname "nb-uplink" udp dport 1901 accept' in nft
    assert json.loads(files["etc/nullbill/portmap.json"])["enabled"] is False
    assert "etc/systemd/system/nullbill-portmap.timer" in files


def test_proxy_zones_resolve_internal_names_only(facts):
    plan, model = planned(facts, "mid")
    files = render_router(plan, model)
    internal = files["etc/nullbill/dnsmasq-internal.conf"]
    external = files["etc/nullbill/dnsmasq-external.conf"]
    assert "no-resolv" in internal and "no-resolv" not in external
    assert re.findall(r"^interface=(\S+)", internal, re.M) == ["nb-mgmt", "nb-build", "nb-inference", "nb-windows"]
    assert re.findall(r"^interface=(\S+)", external, re.M) == ["nb-services", "nb-access"]
    # Pool clones take their address from the internal instance.
    assert "dhcp-range=10.42.3.130,10.42.3.190" in internal
    # The golden image keeps one address while apply bakes it; clones get new MACs.
    assert "dhcp-host=02:4e:42:00:03:1e,10.42.3.129 # linux-runner golden image" in internal


@pytest.mark.parametrize("cls", ["mid", "large-torrents"])
def test_each_zone_asks_for_names_at_its_own_leg_only(facts, cls):
    # dnsmasq, binding addresses, does not check where an IPv4 query arrived: a
    # guest with internal names only asking the forwarding instance at
    # another zone's address got every name outside.
    if cls == "large-torrents":
        model = build_model(torrents_config())
        plan = build_plan(model, facts("large"))
    else:
        plan, model = planned(facts, cls)
    nft = render_router(plan, model)["etc/nftables.conf"]
    dns = [line.strip().split(" #")[0] for line in nft.splitlines() if "dport 53 " in line]
    zones = strip_notes(plan)["zones"]
    expected = [
        f'iifname "{_iface(zone)}" ip daddr {z["gateway"]} {proto} dport 53 accept' for proto in ("udp", "tcp") for zone, z in zones.items()
    ]
    assert dns == expected and all("saddr" not in line for line in dns)
    # The guests' own firewall lets each send to its zone's leg alone.
    files = render_firewall(plan, model)
    for name, guest in strip_notes(plan)["guests"].items():
        if guest["kind"] in ("lxc", "vm") and name != "router" and not guest.get("installed"):
            rules = files[f"{guest['vmid']}.fw"]
            assert re.findall(r"OUT ACCEPT -dest (\S+) -p udp -dport 53 ", rules) == [zones[guest["zone"]]["gateway"]], name


def test_router_links_are_unique_and_short(facts):
    plan, model = planned(facts, "large")
    links = {p: t for p, t in render_router(plan, model).items() if p.endswith(".link")}
    macs = [re.search(r"MACAddress=(\S+)", t)[1] for t in links.values()]
    names = [re.search(r"Name=(\S+)", t)[1] for t in links.values()]
    assert len(set(macs)) == len(macs) == len(strip_notes(plan)["zones"]) + 1
    assert all(m.startswith("02:4e:42:") for m in macs)
    assert all(len(n) <= 15 for n in names)


def test_squid_admits_proxy_zones_only(facts):
    plan, model = planned(facts, "mid")
    conf = render_proxy(plan, model)["etc/squid/squid.conf"]
    clients = re.search(r"^acl clients src (.+)$", conf, re.M)[1].split()
    assert clients == ["10.42.1.0/24", "10.42.3.0/24", "10.42.4.0/24", "10.42.5.0/24"]
    access = re.findall(r"^http_access .+$", conf, re.M)
    assert access[-1] == "http_access deny all"
    assert "http_access allow allowed" in access
    assert access.index("http_access deny private") < access.index("http_access allow allowed")


def test_config_allow_list_replaces_catalog(facts):
    allow = [".example.org", "deb.debian.org", ".smallstep.com"]
    plan, model = planned(facts, "small", proxy={"allow": allow})
    conf = render_proxy(plan, model)["etc/squid/squid.conf"]
    assert "acl allowed dstdomain -n .example.org deb.debian.org .smallstep.com\n" in conf


def test_verify_name_must_be_on_the_allow_list(facts):
    with pytest.raises(NullBillError) as exc:
        planned(facts, "small", proxy={"allow": [".example.org", ".smallstep.com"]})
    assert exc.value.messages == ["verify.public_name: deb.debian.org is not on proxy.allow, so verify could not prove the proxy works"]


def test_operator_alone_reaches_the_model_api(facts):
    plan, model = planned(facts, "mid")
    conf = render_proxy(plan, model)["etc/squid/squid.conf"]
    operator = strip_notes(plan)["guests"]["operator"]["ip"]
    assert f"acl from_operator src {operator}/32\n" in conf
    assert "acl allowed_operator dstdomain -n api.anthropic.com\n" in conf
    assert "api.anthropic.com" not in re.search(r"^acl allowed dstdomain .+$", conf, re.M)[0]
    access = re.findall(r"^http_access .+$", conf, re.M)
    assert access.index("http_access deny private") < access.index("http_access allow from_operator allowed_operator")
    assert access[-1] == "http_access deny all"


def test_every_proxied_guest_reaches_smallsteps_repository_and_its_redirect(facts):
    # packages.smallstep.com answers 307 to pkgs.infra.smallstep.com, and
    # tls_cert installs step-cli from it on monitoring, pbs and the rest.
    plan, model = planned(facts, "mid")
    conf = render_proxy(plan, model)["etc/squid/squid.conf"]
    allowed = re.search(r"^acl allowed dstdomain .+$", conf, re.M)[0].split()
    assert "packages.smallstep.com" in allowed and "pkgs.infra.smallstep.com" in allowed
    with pytest.raises(NullBillError) as exc:
        planned(facts, "small", proxy={"allow": [".debian.org", "packages.smallstep.com"]})
    missing = "proxy.allow: pkgs.infra.smallstep.com is missing; guests behind the proxy install step-ca and step-cli from it"
    assert exc.value.messages == [missing]


@pytest.mark.parametrize("service", ["forgejo", "linux-runner"])
def test_own_allow_list_needs_a_fixed_address_behind_the_proxy(facts, service):
    with pytest.raises(NullBillError) as exc:
        planned(facts, "mid", services={service: {"proxy_allow": ["api.example.org"]}})
    assert exc.value.messages == [
        f"services.{service}.proxy_allow: only a single-address guest in an egress: proxy zone can have its own allow-list"
    ]
