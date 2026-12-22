"""`nullbill status` for the moment the page does not open."""

import json

import pytest
from conftest import fixture_config, guest_exec, tailscale_status

from nullbill import lan, status
from nullbill.cli import main
from nullbill.errors import NullBillError
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.render import strip_notes
from nullbill.router import UPLINK, _iface

HOST = "root@192.0.2.10"


class Server:
    """A set-up server's answers over SSH; a test breaks one of them."""

    def __init__(self, plan: dict):
        self.plan = plan
        self.rc = 0
        guests = [g for g in plan["guests"].values() if g["kind"] != "vm-pool"]
        self.states = {g["vmid"]: "running" for g in guests}
        self.kinds = {g["vmid"]: g["kind"] for g in guests}
        self.legs = {UPLINK: "192.0.2.20"} | {_iface(z): v["gateway"] for z, v in plan["zones"].items()}
        self.failed: list[str] = []
        self.used = "41.20%"
        self.tailscale = tailscale_status()
        self.asked: list[str] = []

    def run(self, target, command):
        self.asked.append(command)
        assert target == HOST
        if self.rc:
            return self.rc, "", "ssh: connect to host 192.0.2.10 port 22: No route to host\n"
        if command == status.HOST:
            lxc = [f"{v} {s}  name" for v, s in self.states.items() if self.kinds[v] == "lxc"]
            vm = [f"{v} name {s} 1024 16.00 0" for v, s in self.states.items() if self.kinds[v] != "lxc"]
            store = ["Name Type Status Total Used Available %", f"local-lvm lvmthin active 100 41 59 {self.used}"]
            root = ["Filesystem 1024-blocks Used Available Capacity Mounted on", "/dev/x 100 20 80 20% /"]
            lxc, vm = ["VMID Status Lock Name", *lxc], ["VMID NAME STATUS MEM BOOTDISK PID", *vm]
            parts = {"lxc": lxc, "vm": vm, "storage": store, "root": root}
            return 0, "".join(f"== {k}\n" + "\n".join(v) + "\n" for k, v in parts.items()), ""
        if command.startswith("qm guest exec"):
            links = [{"ifname": n, "addr_info": [{"local": a}] if a else []} for n, a in self.legs.items()]
            return 0, guest_exec(json.dumps(links) + "\n" + "".join(f"{u} loaded failed failed x\n" for u in self.failed)), ""
        if command.startswith("pct exec"):
            return 0, self.tailscale, ""
        return 127, "", "nb-power: not found"


@pytest.fixture
def server(facts):
    return Server(strip_notes(build_plan(build_model(fixture_config("large")), facts("large"))))


def said(home, server, plan=None, here="active\n"):
    lines = []
    (home / "config.yaml").touch()
    found = status.looks(home, lambda: HOST, plan or (lambda: server.plan), server.run, lambda argv: (0, here))
    rc = status.report(found, lines.append)
    return rc, "\n".join(lines)


def test_a_server_that_works_says_so_in_a_few_lines(tmp_path, server):
    rc, text = said(tmp_path, server)
    assert rc == 0 and "BAD" not in text and "Nothing is wrong that this can see" in text and len(text.splitlines()) < 12


@pytest.mark.parametrize(
    ("breaks", "first"),
    [
        (lambda s: s.legs.pop("nb-desktop", None) or s.legs.pop(_iface("access")), "the router is not in access"),
        (lambda s: s.legs.update({UPLINK: ""}), "the router has no address on your home network"),
        (lambda s: s.failed.append("networking.service"), "failed on the router: networking.service"),
        (lambda s: s.states.update({s.plan["guests"]["vpn"]["vmid"]: "stopped"}), "vpn is stopped"),
        (lambda s: setattr(s, "used", "99.10%"), "Proxmox's storage local-lvm is 99.10% full"),
        (lambda s: setattr(s, "tailscale", tailscale_status(backend="NeedsLogin")), "Tailscale has signed this server out"),
        (lambda s: setattr(s, "tailscale", "no"), "Tailscale does not answer in the vpn guest"),
        (lambda s: setattr(s, "rc", 255), "the host does not answer this container over SSH: ssh: connect to host"),
    ],
)
def test_what_is_wrong_is_named_with_what_to_do(tmp_path, server, breaks, first):
    breaks(server)
    rc, text = said(tmp_path, server)
    assert rc == 1 and f"Put this right first: {first}" in text


def test_the_page_that_does_not_run_comes_first(tmp_path, server):
    server.legs[UPLINK] = ""
    rc, text = said(tmp_path, server, here="failed\n")
    assert rc == 1 and "Put this right first: the page does not run (failed)" in text and "no address on your home network" in text


def test_choices_that_no_longer_plan_do_not_hide_the_server(tmp_path, server):
    """The last plan written says which guests to look for."""
    (tmp_path / "plan.yaml").write_text(json.dumps(server.plan))

    def broken():
        raise NullBillError("config.yaml line 3: a mistake")

    rc, text = said(tmp_path, server, plan=broken)
    assert rc == 1 and "the saved choices cannot be set up: config.yaml line 3: a mistake" in text
    assert "the router is on your home network and in every zone" in text


def test_a_broken_config_still_finds_the_host(tmp_path, server):
    def nowhere():
        raise NullBillError("config.yaml: a mistake")

    with pytest.raises(NullBillError):
        status.host_address(tmp_path, server.plan, nowhere)
    (tmp_path / "install.json").write_text('{"host": "192.0.2.10"}')
    assert status.host_address(tmp_path, server.plan, nowhere) == HOST
    lan.write(tmp_path, lan.CLOSED)
    assert status.host_address(tmp_path, server.plan, nowhere) == f"root@{server.plan['zones']['mgmt']['host_ip']}"


def test_before_the_first_setup_run_nothing_is_wrong(tmp_path, server):
    nullbill = server.plan["guests"]["nullbill"]["vmid"]
    server.states = {nullbill: "running"}
    rc, text = said(tmp_path, server)
    assert rc == 0 and "no guest is on the server yet" in text and "no setup run yet" in text


def test_the_last_setup_run_is_told_with_where_it_stopped(tmp_path, server):
    jobs = tmp_path / "web" / "jobs"
    jobs.mkdir(parents=True)
    (jobs / "1.json").write_text(json.dumps({"action": "apply", "args": ["apply"], "started": 1_790_000_000.0, "pid": 0}))
    (jobs / "1.log").write_text("--- stage tofu, 10:00:00\nnullbill: apply stopped at tofu: no\n")
    (jobs / "1.rc").write_text("1\n")
    rc, text = said(tmp_path, server)
    assert rc == 1 and "failed" in text and "Put this right first: setup of" in text


def test_the_command_reads_on_without_a_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NULLBILL_HOME", str(tmp_path))
    assert main(["status"]) == 1
    out = capsys.readouterr().out
    assert "where the host is, is not known" in out and "Traceback" not in out
