"""The server's way in, watched and repaired by the host: nb-lifeline
against a stand-in server, the settings it gets and verify's checks."""

import importlib.machinery
import importlib.util
import json
import os
import urllib.error
from pathlib import Path

import pytest
from conftest import fixture_config

from nullbill import lan, lifeline, tailnet
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.render import strip_notes

MINUTE = 60
LAN_FW = "[OPTIONS]\nenable: 1\n# the home network stays open\n"
SHUT_FW = "[OPTIONS]\nenable: 1\n\n[ALIASES]\nlocal_network 10.42.6.2\n\n[group gate]\nIN ACCEPT -p tcp -dport 443\n"
NTFY = "https://ntfy.example.internal/notarealtopic"


def planned(facts, cls="small", **config):
    model = build_model({**fixture_config(cls), **config})
    return build_plan(model, facts(cls)), model


@pytest.fixture
def nb(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("nb_lifeline", str(lifeline.script()))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("nb_lifeline", loader))
    loader.exec_module(module)
    for name, place in {
        "SETTINGS": "settings.json",
        "NTFY": "ntfy",
        "STATE_DIR": "state",
        "STATE": "state/lifeline.json",
        "LOCK": "state/lifeline.lock",
        "TEXTFILE": "",
        "CLUSTER_FW": "cluster.fw",
        "OPEN_FW": "cluster-lan-open.fw",
        "CLOSING": "lan-closing",
        "NIGHTLY": "nightly",
    }.items():
        monkeypatch.setattr(module, name, tmp_path / place)
    monkeypatch.setattr(module.syslog, "syslog", lambda text: None)
    monkeypatch.setattr(module, "uptime_s", lambda: 1e6)
    return module


class Server:
    """The host's qm, pct, ip and systemctl, and what stands behind them.
    `cure` names the command that mends what is wrong; until it ran, the
    vpn guest is not connected."""

    def __init__(self, nb, settings, tmp_path, monkeypatch):
        self.nb, self.settings, self.root, self.now = nb, settings, tmp_path, 1_800_000_000.0
        self.running = {settings[k]["vmid"]: True for k in ("router", "vpn", "controller")}
        self.locks: set[int] = set()
        self.legs = {settings["router"]["uplink"]: "192.0.2.20", **settings["router"]["legs"]}
        self.units = dict.fromkeys(settings["router"]["units"], "active")
        self.failed: list[str] = []
        self.agent = True
        self.online = True
        self.backend = "Running"
        self.reaches = ["page", "proxmox"]
        self.routes = list(settings["vpn"]["routes"])
        self.page = True
        self.processes: list[str] = []
        self.busy: list[int] = []
        self.internet = True
        self.route = True
        self.cure: str | None = None
        self.calls: list[str] = []
        self.marks: list[dict | None] = []
        self.sent: list[tuple[str, str, str]] = []
        nb.SETTINGS.write_text(json.dumps(settings))
        nb.NTFY.write_text(NTFY + "\n")
        nb.CLUSTER_FW.write_text(SHUT_FW)
        nb.OPEN_FW.write_text(LAN_FW)
        monkeypatch.setattr(nb, "run", self.run)
        monkeypatch.setattr(nb, "internet", lambda: self.internet)
        monkeypatch.setattr(nb.time, "time", lambda: self.now)
        monkeypatch.setattr(nb.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, request, timeout=0, context=None):
        if isinstance(request, str):
            if not (self.page and self.running[self.settings["controller"]["vmid"]]):
                raise urllib.error.URLError("refused")
        else:
            if not self.internet:
                raise urllib.error.URLError("no route")
            assert request.full_url == NTFY
            self.sent.append((request.headers["Title"], request.data.decode(), request.headers["Priority"]))

        class Answer:
            __enter__ = lambda s: s  # noqa: E731
            __exit__ = lambda *a: False  # noqa: E731
            read = lambda s: b""  # noqa: E731

        return Answer()

    def run(self, argv, timeout=60):
        line = " ".join(argv)
        kind = {"qm": "vm", "pct": "lxc"}.get(argv[0])
        if kind and argv[1] in ("status", "config"):
            vmid = int(argv[2])
            if vmid not in self.running:
                return 2, ""
            if argv[1] == "status":
                return 0, f"status: {'running' if self.running[vmid] else 'stopped'}\n"
            return 0, "hostname: x\n" + ("lock: backup\n" if vmid in self.locks else "")
        if argv[0] == "ip":
            if "addr" in argv:
                info = [
                    {"local": "192.0.2.10", "prefixlen": 24},
                    {"local": "10.42.1.254", "prefixlen": 24},
                ]
                return 0, json.dumps([{"ifname": "vmbr0", "addr_info": info}])
            if "default" in argv:
                return 0, json.dumps([{"dst": "default", "dev": "vmbr0"}])
            return 0, json.dumps([{"dst": "10.42.0.0/16"}] if self.route else [])
        if argv[:3] == ["systemctl", "is-active", "--quiet"]:
            return 3, ""
        if argv[:2] == ["qm", "guest"]:
            command = argv[argv.index("--") + 1 :]
            if not (self.agent and self.running[int(argv[3])]):
                return 255, ""
            if command[0] == "/bin/sh":
                return 0, json.dumps({"exitcode": 0, "out-data": self.inside_router()})
            self.does(" ".join(command))
            return 0, json.dumps({"exitcode": 0, "exited": 1})
        if argv[:2] == ["pct", "exec"]:
            vmid, command = int(argv[2]), argv[argv.index("--") + 1 :]
            if not self.running[vmid]:
                return 255, ""
            if command[0] == "/bin/bash":
                return 0, self.inside_vpn() if vmid == self.settings["vpn"]["vmid"] else self.inside_ours(command[2])
        self.does(line)
        return 0, ""

    def does(self, line):
        self.calls.append(line)
        words = line.split()
        if words[0] in ("qm", "pct") and words[1] in ("start", "reboot", "stop"):
            self.running[int(words[2])] = words[1] != "stop"
        if line == "systemctl restart nullbill-routes.service":
            self.route = True
        if self.cure is not None and line.startswith(self.cure):
            self.online = True

    def inside_router(self):
        cards = [{"ifname": "lo"}, *({"ifname": leg} for leg in self.legs)]
        addresses = [{"ifname": leg, "addr_info": [{"local": a}] if a else []} for leg, a in self.legs.items()]
        lines = [f"addresses {json.dumps(addresses)}", f"links {json.dumps(cards)}"]
        lines += [f"unit {u} {s}" for u, s in self.units.items()]
        lines += [f"failed {' '.join(self.failed)}"]
        return "\n".join(lines) + "\n"

    def inside_vpn(self):
        ok = self.online and self.running[self.settings["router"]["vmid"]]
        ours = {"Online": ok, "AllowedIPs": ["100.64.7.11/32", *self.routes], "PrimaryRoutes": self.routes or None}
        status = {"BackendState": self.backend, "Self": ours}
        busy = ["busy-packages"] if self.settings["vpn"]["vmid"] in self.busy else []
        return "\n".join([json.dumps(status), *(f"reach {r}" for r in self.reaches), *busy]) + "\n"

    def inside_ours(self, script):
        if self.nb.PAGE_MARK in script:
            self.marks.append(None if script.startswith("rm") else json.loads(script.split("'")[3]))
            return ""
        home = [{"ifname": "eth0", "addr_info": [{"local": "192.0.2.30"}]}]
        return "\n".join([f"home {json.dumps(home)}", *(f"ps {p}" for p in self.processes)]) + "\n"

    # --- driving it

    def ticks(self, minutes):
        for _ in range(round(minutes / 2)):
            self.now += 2 * MINUTE
            assert self.nb.tick() == 0

    def armed(self):
        self.ticks(4)
        self.calls.clear()
        return self

    @property
    def state(self):
        return json.loads(self.nb.STATE.read_text())

    @property
    def firewall(self):
        return self.nb.CLUSTER_FW.read_text()


@pytest.fixture
def server(nb, facts, tmp_path, monkeypatch):
    plan, model = planned(facts)
    return Server(nb, lifeline.settings(plan, model), tmp_path, monkeypatch)


def test_settings_name_the_routers_parts_and_what_the_vpn_guest_reaches(facts):
    plan, model = planned(facts)
    found = json.loads(lifeline.render(plan, model))
    assert found["home_after_min"] == 30 and found["base"] == "10.42.0.0/16"
    assert found["router"]["legs"]["nb-mgmt"] == "10.42.1.1"
    assert len(found["router"]["legs"]) == len(strip_notes(plan)["zones"])
    assert found["router"]["units"] == ["nullbill-uplink", "nftables", "nullbill-dnsmasq@internal", "nullbill-dnsmasq@external"]
    assert found["vpn"]["reaches"] == {"page": ["10.42.1.2", 8443], "proxmox": ["10.42.1.254", 8006]}
    assert found["vpn"]["routes"] == tailnet.routes(plan, model) and "10.42.1.0/24" in found["vpn"]["routes"]
    off = planned(facts, tailnet={"home_fallback_minutes": 0})
    assert lifeline.settings(*off)["home_after_min"] == 0


def test_a_way_in_that_works_costs_one_question_and_changes_nothing(server):
    server.ticks(20)
    assert server.calls == [] and server.sent == [] and server.firewall == SHUT_FW and server.marks == []
    assert server.state["armed"] is True and server.state["up"] is True
    metrics = (server.root / "nullbill-lifeline.prom").read_text()
    assert "nb_lifeline_way_in_down_seconds 0\n" in metrics and "nb_lifeline_router_faults 0\n" in metrics


def test_nothing_is_repaired_or_opened_before_tailscale_ever_worked(server):
    server.online, server.backend = False, "NeedsLogin"
    server.ticks(120)
    assert server.calls == [] and server.sent == [] and server.marks == [] and server.firewall == SHUT_FW


def test_a_router_that_is_off_is_started_within_minutes(server):
    server.armed().running[2001] = False
    server.cure = "qm start 2001"
    server.ticks(6)
    assert server.calls == ["qm start 2001"]
    # A short outage is no news for the phone; it stays in the record.
    assert server.sent == [] and server.state["up"] is True
    assert [e["text"] for e in server.state["events"]][-1].startswith("the way in is back after")


def test_the_uplinks_client_is_restarted_before_any_machine(server):
    """The December outage: the router ran, and its address on the home
    network was gone."""
    server.armed().legs["nb-uplink"] = None
    server.online = False
    server.ticks(6)
    assert server.calls == ["systemctl restart nullbill-uplink"]
    assert "no address from the home router" in server.state["outage"]["cause"]


def test_repairs_go_from_small_to_large_and_then_seldom(server):
    server.armed().online = False
    server.ticks(18)
    assert server.calls == ["pct exec 2011 -- systemctl restart tailscaled"] * 2
    server.ticks(4)
    assert server.calls[2:] == ["qm reboot 2001 --timeout 90", "pct reboot 2011 --timeout 90"]
    server.calls.clear()
    server.ticks(36)  # to minute 58
    assert server.calls == []
    server.ticks(12 * 60)
    # After 1, 3 and 12 hours, and twice a day from then on.
    assert server.calls.count("qm reboot 2001 --timeout 90") == 3
    server.ticks(12 * 60)
    assert server.calls.count("qm reboot 2001 --timeout 90") == 4


def test_no_machine_is_restarted_while_the_internet_at_home_is_out(server):
    server.armed().online = server.internet = False
    server.legs["nb-uplink"] = None  # the home router is off
    server.ticks(180)
    assert not [c for c in server.calls if "reboot" in c or "tailscaled" in c]
    assert server.sent == []  # nothing gets out
    # The way in at home is open meanwhile, and what waited says so once it can.
    assert server.marks and "dport 8006" in server.firewall
    server.online = server.internet = True
    server.legs["nb-uplink"] = "192.0.2.20"
    server.ticks(2)
    [(title, text, priority)] = server.sent
    assert title == "NullBill: Tailscale is back" and priority == "default" and "3 hours" in text


def test_a_signed_out_server_says_what_to_paste_and_restarts_nothing(server):
    server.armed().online, server.backend = False, "NeedsLogin"
    server.ticks(60)
    assert server.calls == []
    assert "paste a new auth key" in server.sent[0][1]


def test_setup_updates_and_backups_are_never_disturbed(server):
    server.armed().online = False
    server.processes = ["120 /usr/bin/python3 -m nullbill apply"]
    server.ticks(30)
    assert server.calls == [] and server.state["held"] == "a setup run or an update is at work"
    server.processes = ["90000 /opt/nullbill/venv/bin/python /opt/nullbill/venv/bin/nullbill apply"]  # hung a day ago
    server.locks = {2001}
    server.ticks(10)
    assert server.calls == [] and "router" in server.state["held"]
    server.locks = set()
    server.busy = [2011]
    server.ticks(10)
    assert server.calls == [] and "vpn" in server.state["held"]
    server.busy = []
    server.nb.NIGHTLY.touch()
    os.utime(server.nb.NIGHTLY, (server.now, server.now))
    server.ticks(10)
    assert server.calls == [] and server.state["held"] == "the server's nightly update is at work"
    server.nb.NIGHTLY.unlink()
    server.ticks(2)
    assert server.calls


@pytest.mark.parametrize(
    "args, counts",
    [
        ("/opt/nullbill/venv/bin/python -m nullbill apply --stage router", True),
        ("/opt/nullbill/venv/bin/python /opt/nullbill/venv/bin/nullbill nightly host", True),
        ("bash /opt/nullbill/tools/finish-upgrade", True),
        ("/opt/nullbill/venv/bin/python /opt/nullbill/venv/bin/nullbill web --listen 0.0.0.0:8443", False),
        ("/opt/nullbill/venv/bin/python -m nullbill verify", False),
        ("sh -c wrapper /var/lib/nullbill/jobs/1.rc python -m nullbill apply", False),
    ],
)
def test_which_processes_are_setup_at_work(nb, args, counts):
    assert bool(nb.SETUP.search(args)) is counts


def test_after_thirty_minutes_the_page_and_proxmox_open_at_home_until_it_is_back(server):
    server.armed().online = False
    server.ticks(28)
    assert server.firewall == SHUT_FW and server.marks == []
    title, text, priority = server.sent[0]
    assert title == "NullBill: Tailscale has been down for 16 minutes" and priority == "high"
    assert "restarted Tailscale" in text
    server.ticks(2)
    # Proxmox's web page from the home network alone: no SSH, no other source.
    assert server.firewall.startswith(SHUT_FW.rstrip())
    added = server.firewall.removeprefix(SHUT_FW.rstrip()).strip().splitlines()
    assert added[1:] == ["[RULES]", "IN ACCEPT -source 192.0.2.0/24 -p tcp -dport 8006"]
    mark = server.marks[-1]
    assert mark["why"] == "tailscale" and mark["until"] == server.now + 10 * MINUTE
    title, text, _ = server.sent[1]
    assert title == "NullBill: open on your home network for now"
    assert "https://192.0.2.30:8443" in text and "https://192.0.2.10:8006" in text
    # Kept open: setup writes the closed file again, and the page's mark runs out.
    server.nb.CLUSTER_FW.write_text(SHUT_FW)
    seen = len(server.marks)
    server.ticks(2)
    assert "dport 8006" in server.firewall and len(server.marks) == seen + 1
    server.online = True
    server.ticks(8)
    assert "dport 8006" in server.firewall  # a shaky connection does not open and close it
    server.ticks(4)
    assert server.firewall == SHUT_FW and server.marks[-1] is None and "home" not in server.state
    assert [t for t, _, _ in server.sent][2:] == ["NullBill: Tailscale is back"]


def test_an_open_home_network_and_a_waiting_close_are_left_alone(server):
    server.nb.CLUSTER_FW.write_text(LAN_FW)
    server.armed().online = False
    server.ticks(40)
    assert server.firewall == LAN_FW and server.marks == []
    server.nb.CLUSTER_FW.write_text(SHUT_FW)
    server.nb.CLOSING.touch()  # lan.py's own timer opens it
    server.ticks(4)
    assert server.firewall == SHUT_FW and server.marks == []


def test_the_owner_can_keep_it_closed_whatever_happens(server):
    server.settings["home_after_min"] = 0
    server.nb.SETTINGS.write_text(json.dumps(server.settings))
    server.armed().online = False
    server.ticks(120)
    assert server.firewall == SHUT_FW and server.marks == []


def test_opened_by_hand_at_the_hosts_keyboard(server, capsys):
    server.armed()
    assert server.nb.cmd_open(3) == 0
    said = capsys.readouterr().out
    assert "https://192.0.2.30:8443" in said and "https://192.0.2.10:8006" in said
    assert "dport 8006" in server.firewall and server.marks[-1]["why"] == "by hand"
    server.ticks(170)
    assert "dport 8006" in server.firewall
    server.ticks(12)
    assert server.firewall == SHUT_FW and server.marks[-1] is None
    server.nb.cmd_open(24)
    server.nb.cmd_close()
    assert server.firewall == SHUT_FW and server.marks[-1] is None
    assert server.nb.without(server.nb.opened(SHUT_FW, ["192.0.2.0/24"])) == SHUT_FW


def test_a_page_that_stopped_answering_is_restarted(server):
    server.armed().page = False
    server.ticks(20)
    again = "pct exec 2002 -- /bin/sh -c systemctl try-restart nullbill-routes; systemctl restart nullbill-web"
    assert server.calls[0] == again
    assert server.sent == [] and server.state["up"] is True
    server.page = True
    server.ticks(2)
    assert "page" not in server.state
    # It answers the host, but not the vpn guest: its route there is gone.
    server.calls.clear()
    server.reaches = ["proxmox"]
    server.ticks(6)
    assert server.calls == [again]


def test_a_page_the_host_never_reached_is_left_alone(server):
    """Before a first setup run gives the container its leg in the mgmt
    zone, the page works at home and the host cannot ask it."""
    server.page = False
    server.ticks(90)
    assert server.calls == []


def test_the_hosts_route_to_the_zones_is_put_back(server):
    server.armed().route = False
    server.ticks(12)
    assert server.calls == ["systemctl restart nullbill-routes.service"]


def test_a_card_the_router_lacks_is_named_but_no_reason_to_restart_it(server):
    del server.armed().legs["nb-media"]
    server.failed = ["ifup@nb-media.service", "e2scrub_all.service"]
    server.ticks(20)
    assert server.calls == []
    assert server.state["seen"]["router"]["faults"] == ["no network card for nb-media: run setup in full", "ifup@nb-media.service failed"]
    assert "nb_lifeline_router_faults 2\n" in (server.root / "nullbill-lifeline.prom").read_text()


def test_a_route_tailscale_does_not_send_here_is_named(server):
    server.armed().routes.remove("10.42.1.0/24")
    server.ticks(12)
    assert server.state["seen"]["vpn"]["unrouted"] == ["10.42.1.0/24"]
    assert server.calls == [] and server.state["up"] is True


def test_a_night_switched_off_and_a_wrong_clock_are_no_outage(server):
    server.armed().online = False
    server.now += 9 * 3600
    server.ticks(2)
    assert server.state["outage"]["s"] == 300 and server.firewall == SHUT_FW
    server.now -= 7 * 86400
    server.ticks(2)
    assert server.state["outage"]["s"] <= 420


def test_a_server_that_just_started_gets_time(server, monkeypatch):
    server.armed().online = False
    monkeypatch.setattr(server.nb, "uptime_s", lambda: 200.0)
    server.ticks(10)
    assert "outage" not in server.state and server.calls == []


# --- the page's side ---------------------------------------------------------


def test_the_pages_mark_counts_only_until_it_runs_out(tmp_path):
    mark = tmp_path / "nullbill-home-open"
    assert lan.opened_at_home(mark) is None
    mark.write_text(json.dumps({"since": 100, "until": 700, "why": "tailscale"}))
    assert lan.opened_at_home(mark, now=699)["why"] == "tailscale"
    assert lan.opened_at_home(mark, now=700) is None
    mark.write_text("not json")
    assert lan.opened_at_home(mark, now=1) is None


def test_the_mark_is_the_same_file_on_both_sides(nb):
    assert nb.PAGE_MARK == str(lan.OPENED)
    assert str(nb.OPEN_FW.name) == Path(lan.SAVED_OPEN).name and nb.CLOSING.name == Path(lan.MARKER).name


# --- verify --------------------------------------------------------------------


def answering(found, active=0, open_ports=""):
    def run(target, command):
        if command == lifeline.knock("192.0.2.30"):
            return 0, open_ports, ""
        if command == lifeline.INSTALLED:
            return active, "active\n", ""
        assert command == "/usr/local/sbin/nb-lifeline look --json"
        return 0, json.dumps(found), ""

    return run


def looked(**more):
    return {
        "at": 1000,
        "up": True,
        "home": None,
        "router": {"running": True, "answers": True, "faults": []},
        "page": {"home": "192.0.2.30"},
        "vpn": {"online": True, "unrouted": []},
    } | more


def statuses(results):
    return {r.name: r.status for r in results}


def test_verify_reads_the_hosts_look():
    good = lifeline.check("root@host", answering(looked()), now=1100)
    assert list(statuses(good)) == [lifeline.WATCHING, lifeline.LEGS, lifeline.ONLY_PAGE, lifeline.ROUTES]
    assert {r.status for r in good} == {"PASS"}
    assert statuses(lifeline.check("root@host", answering(looked()), now=9000))[lifeline.WATCHING] == "FAIL"
    assert statuses(lifeline.check("root@host", answering(looked(), active=3), now=1100))[lifeline.WATCHING] == "FAIL"
    lacking = looked(router={"running": True, "answers": True, "faults": ["no network card for nb-media: run setup in full"]})
    [_, legs, *_] = lifeline.check("root@host", answering(lacking), now=1100)
    assert (legs.status, legs.detail) == ("FAIL", "no network card for nb-media: run setup in full")
    leaky = lifeline.check("root@host", answering(looked(), open_ports="open 22\nopen 9100\n"), now=1100)[2]
    assert leaky.status == "FAIL" and "port 22 and 9100" in leaky.detail
    nowhere = lifeline.check("root@host", answering(looked(page={"home": "; reboot"})), now=1100)[2]
    assert nowhere.status == "SKIP"
    dropped = lifeline.check("root@host", answering(looked(vpn={"online": True, "unrouted": ["10.42.1.0/24"]})), now=1100)[-1]
    assert dropped.status == "DEGRADED" and "not 10.42.1.0/24" in dropped.detail
    opened = lifeline.check("root@host", answering(looked(home={"since": 1, "why": "tailscale"})), now=1100)
    assert opened[-1].name == lifeline.AT_HOME and opened[-1].status == "DEGRADED"


def test_verify_before_the_first_setup_with_it_skips():
    results = lifeline.check("root@host", lambda target, command: (3, "missing\ninactive\n", ""))
    assert {r.status for r in results} == {"SKIP"}
