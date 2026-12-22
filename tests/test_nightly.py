"""The server's own nightly (nullbill/nightly.py, localpins.py and
data/nb-host-update): new versions under a guard, held steps that wait,
Proxmox updates on the host and its restart."""

import contextlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest
from conftest import fixture_config
from fixturedata import games_config

from nullbill import apply, localpins, model, nightly, pins, vendors
from nullbill.apply import ApplyError, Context, Step
from nullbill.artifacts import render_all
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.results import Result
from nullbill.secretfile import Secrets

MONITORING = "ansible/roles/monitoring/defaults/main.yml"


class Codec:
    def __init__(self):
        self.saved = None

    def load(self):
        return self.saved

    def save(self, data):
        self.saved = data

    alone = staticmethod(contextlib.nullcontext)


class Host:
    """The PVE host: each command recorded, answered by the first rule whose
    text is in it."""

    def __init__(self, rules=None):
        self.calls = []
        self.rules = dict(rules or {})

    def host(self, command, stdin=None, timeout=900):
        self.calls.append(command)
        for text, answer in self.rules.items():
            if text in command:
                return answer(command) if callable(answer) else answer
        return 0, "", ""

    def ran(self, text):
        return [c for c in self.calls if text in c]


def later(version: str, part: int = -1) -> str:
    """The version one step after: the last number, or the first (a major)."""
    numbers = [int(n) for n in version.split(".")]
    if part == 0:
        return ".".join([str(numbers[0] + 1)] + ["0"] * (len(numbers) - 1))
    numbers[-1] += 1
    return ".".join(map(str, numbers))


def now(name):
    return localpins.checkout()[name]


@pytest.fixture
def server(facts, tmp_path, monkeypatch):
    """A built mid-class server whose vendors answer as `offers` says, with
    a recording host, a fake setup run and fake checks."""

    class Server:
        offers: dict[str, object] = {}
        runs: list[set[str]] = []
        fail_runs = 0
        checks: list[list[Result]] = []
        host = Host()
        said: list[str] = []
        config = fixture_config("mid")
        fixture = "mid"

        def context(self):
            m = build_model(self.config)
            plan = build_plan(m, facts(self.fixture))
            return Context(plan, m, tmp_path, "root@pve.internal", self.host, Secrets(Codec()), render_all(plan, m))

        def verify(self, ctx):
            return self.checks.pop(0) if self.checks else [Result("PASS", "everything")]

        clock = 1_000_000.0

        def sleep(self, seconds):
            self.clock += seconds

        def night(self):
            return nightly.Night(tmp_path, self.context, self.verify, say=self.said.append, sleep=self.sleep, clock=lambda: self.clock)

    s = Server()
    s.offers, s.runs, s.checks, s.said, s.host = {}, [], [], [], Host()

    def source(name):
        def read():
            found = s.offers.get(name)
            if found is None:
                raise RuntimeError("no answer")
            return found

        return read

    monkeypatch.setattr(vendors, "SOURCES", {n: source(n) for n in pins.table()})
    monkeypatch.setattr(vendors, "FOLLOW_MINECRAFT", {})

    def run_apply(ctx, only=None):
        s.runs.append(set(only))
        if s.fail_runs:
            s.fail_runs -= 1
            raise ApplyError("monitoring", "the monitoring role's checks failed")

    monkeypatch.setattr(apply, "run_apply", run_apply)
    monkeypatch.setattr(nightly, "released", lambda ctx: [])
    monitoring = Step("monitoring", "monitoring.yml", "monitoring", {})
    vpn = Step("vpn", "vpn.yml", "vpn", {})
    monkeypatch.setattr(nightly, "foreseen", lambda ctx: [monitoring, vpn])
    (tmp_path / apply.GUESTS).write_text(json.dumps({"guests": sorted(s.context().bare["guests"])}))
    monkeypatch.setattr(model, "LOCAL_HOME", tmp_path)
    return s


def grafana(version):
    return [(MONITORING, "monitoring_grafana_version", version)]


def loki(version):
    return [(MONITORING, "monitoring_loki_version", version)]


def vmid(s, name):
    return s.context().bare["guests"][name]["vmid"]


def test_grafana_and_loki_point_releases_install_by_themselves_under_a_copy(server, tmp_path):
    g, lk = later(now("grafana")), later(now("loki"))
    server.offers = {"grafana": grafana(g), "loki": loki(lk)}
    server.host.rules = {"status": (0, "status: running\n", "")}
    report = nightly.run_pins(server.night())
    assert report.installed == [f"Grafana {g}", f"Loki {lk}"]
    assert not report.rolled_back and not report.waits
    # Each pin under a snapshot of the guest it changes, then only its stage.
    snapshot = f"pct snapshot {vmid(server, 'monitoring')} {nightly.SNAPSHOT}"
    assert len(server.host.ran(snapshot)) == 2
    assert server.runs == [{"monitoring"}, {"monitoring"}]
    assert localpins.current(tmp_path)["grafana"] == g
    assert localpins.current(tmp_path)["loki"] == lk
    # Setup takes them over the checkout's: the role's variables.
    assert localpins.variables(tmp_path, "monitoring.yml") == {"monitoring_grafana_version": g, "monitoring_loki_version": lk}
    assert localpins.variables(tmp_path, "vpn.yml") == {}
    assert not server.host.ran("rollback")
    # The next night, the same answer is nothing new.
    server.runs.clear()
    assert nightly.run_pins(server.night()).installed == []
    assert server.runs == []


def test_a_vendor_answer_a_pin_may_not_hold_moves_nothing(server, tmp_path):
    bad = now("grafana") + "\n{{ lookup('pipe', 'id') }}"
    server.offers = {"grafana": grafana(bad)}
    unread: dict[str, str] = {}
    assert vendors.offered(["grafana"], False, unread, localpins.checkout()) == {}
    assert "grafana" in unread
    report = nightly.run_pins(server.night())
    assert report.installed == [] and server.runs == []
    assert localpins.read(tmp_path) == {"installed": {}, "waiting": {}, "failed": {}}
    assert any(line.startswith(f"pins: grafana stays at {now('grafana')}") for line in server.said)


def test_a_bad_value_in_the_local_file_is_not_used(server, tmp_path):
    localpins.write(tmp_path, {"installed": {"grafana": localpins.entry(grafana("99.0.0; id"), "99.0.0")}})
    assert localpins.effective(tmp_path) == {}
    assert localpins.variables(tmp_path, "monitoring.yml") == {}


def test_a_failed_role_check_puts_the_guest_and_the_pin_back(server, tmp_path):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    server.host.rules = {"status": (0, "status: running\n", "")}
    server.fail_runs = 1
    report = nightly.run_pins(server.night())
    assert report.installed == []
    assert len(report.rolled_back) == 1 and "monitoring role's checks failed" in report.rolled_back[0]
    guest = vmid(server, "monitoring")
    (rollback,) = server.host.ran(f"pct rollback {guest} {nightly.SNAPSHOT}")
    assert rollback.endswith(f"pct start {guest}")  # it was running
    # Set up again with the version from before, which is the checkout's.
    assert server.runs == [{"monitoring"}, {"monitoring"}]
    assert localpins.current(tmp_path)["grafana"] == now("grafana")
    assert localpins.variables(tmp_path, "monitoring.yml") == {}
    # Kept as failed: waiting for the owner, said by the alert's metric.
    assert localpins.pending(tmp_path)["grafana"]["why"] == "failed"
    assert 'nb_updates_waiting{name="grafana",title="Grafana",' in nightly.metrics(tmp_path)
    assert 'why="failed"} 1' in nightly.metrics(tmp_path)
    # Not tried again by itself.
    server.runs.clear()
    again = nightly.run_pins(server.night())
    assert again.installed == [] and server.runs == []
    assert any("failed here before" in line for line in server.said)


def test_a_check_that_fails_only_after_the_new_version_rolls_back(server, tmp_path):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    server.host.rules = {"status": (0, "status: stopped\n", "")}
    server.checks = [
        [Result("FAIL", "the router answers names"), Result("PASS", "Grafana answers")],
        [Result("FAIL", "the router answers names"), Result("FAIL", "Grafana answers")],
    ]
    report = nightly.run_pins(server.night())
    assert report.installed == []
    assert "Grafana answers" in report.rolled_back[0]
    (rollback,) = server.host.ran("rollback")
    assert "start" not in rollback  # it was off, it stays off
    assert localpins.read(tmp_path)["failed"]["grafana"]["version"] == g


def test_an_earlier_local_pin_comes_back_after_a_failure(server, tmp_path):
    first = later(now("grafana"))
    localpins.mark_installed(tmp_path, "grafana", grafana(first), first)
    second = later(first)
    server.offers = {"grafana": grafana(second)}
    server.fail_runs = 1
    nightly.run_pins(server.night())
    assert localpins.current(tmp_path)["grafana"] == first


def test_a_held_step_waits_for_the_owners_yes(server, tmp_path):
    major = later(now("grafana"), 0)
    server.offers = {"grafana": grafana(major)}
    report = nightly.run_pins(server.night())
    assert report.waits == [f"Grafana {now('grafana')} to {major} waits for your yes on the Updates page"]
    assert server.runs == [] and not server.host.ran("snapshot")
    assert localpins.current(tmp_path)["grafana"] == now("grafana")
    assert localpins.pending(tmp_path)["grafana"] | {} == {
        "title": "Grafana",
        "from": now("grafana"),
        "to": major,
        "why": "yes",
    }
    assert [w["name"] for w in nightly.waiting(tmp_path)] == ["grafana"]
    # Another night: still waiting, never installed by itself.
    assert nightly.run_pins(server.night()).installed == []
    assert server.runs == []
    # The owner's yes installs it, under the same guard.
    report = nightly.run_pins(server.night(), yes=["grafana"])
    assert report.installed == [f"Grafana {major}"]
    assert server.runs == [{"monitoring"}]
    assert localpins.pending(tmp_path) == {}
    assert nightly.waiting(tmp_path) == []


def test_a_yes_for_nothing_waiting_is_refused(server):
    with pytest.raises(Exception, match="no step waits"):
        nightly.run_pins(server.night(), yes=["grafana"])


def test_a_newer_pin_from_the_checkout_replaces_the_local_one(server, tmp_path):
    g = later(now("grafana"))
    localpins.mark_installed(tmp_path, "grafana", grafana(g), g)
    localpins.mark_waiting(tmp_path, "loki", loki(later(now("loki"), 0)), later(now("loki"), 0))
    assert localpins.current(tmp_path)["grafana"] == g
    # Update NullBill brought this version, or a newer one.
    repo = localpins.checkout() | {"grafana": later(g), "loki": later(now("loki"), 0)}
    assert localpins.current(tmp_path, repo)["grafana"] == later(g)
    assert localpins.effective(tmp_path, repo) == {}
    assert localpins.pending(tmp_path, repo) == {}
    assert sorted(localpins.prune(tmp_path, repo)) == ["installed/grafana", "waiting/loki"]
    assert localpins.read(tmp_path)["installed"] == {}


def test_a_catalog_pin_reaches_the_model(server, tmp_path):
    version = later(now("terraria"))
    edits = [(pins.CATALOG, "games.terraria.version", version)]
    localpins.mark_installed(tmp_path, "terraria", edits, version)
    assert build_model(fixture_config("mid"))["games"]["terraria"]["version"] == version
    model.use_local_pins(None)
    assert build_model(fixture_config("mid"))["games"]["terraria"]["version"] == now("terraria")


def test_local_pins_are_parsed_once_until_a_file_changes(tmp_path, monkeypatch):
    """The page asks for a playbook's local pins once per playbook run it
    foresees; parsing every role's defaults each time took over 20 s."""
    parsed = []
    real = pins.current
    monkeypatch.setattr(localpins, "_checkout_seen", None)
    monkeypatch.setattr(localpins, "_values_seen", None)
    monkeypatch.setattr(pins, "current", lambda *a: parsed.append(1) or real(*a))
    newer = later(real(pins.checkout(localpins.REPO_ROOT))["grafana"])
    localpins.write(tmp_path, {"installed": {"grafana": localpins.entry(grafana(newer), newer)}})
    for _ in range(50):
        assert localpins.variables(tmp_path, "monitoring.yml")["monitoring_grafana_version"] == newer
    assert len(parsed) == 1
    localpins.write(tmp_path, {})
    assert localpins.variables(tmp_path, "monitoring.yml") == {}
    # What a caller does to its answer stays with that caller.
    localpins.checkout().clear()
    assert localpins.checkout()["grafana"]


def test_nothing_built_yet_moves_nothing(server, tmp_path):
    (tmp_path / apply.GUESTS).unlink()
    server.offers = {"grafana": grafana(later(now("grafana")))}
    assert nightly.run_pins(server.night()).installed == []
    assert localpins.read(tmp_path)["installed"] == {}


# --- The host ------------------------------------------------------------------


def host_script():
    path = Path(__file__).parents[1] / "src/nullbill/data/nb-host-update"
    loader = importlib.machinery.SourceFileLoader("nb_host_update", str(path))
    spec = importlib.util.spec_from_loader("nb_host_update", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


SIMULATED = """\
Reading package lists...
Inst pve-manager [9.1.1] (9.1.2 Proxmox:9.1/stable [amd64])
Inst proxmox-kernel-6.17 (6.17.4-1 Proxmox:9.1/stable [amd64])
Inst libc6 [2.41-12] (2.41-12+deb13u1 Debian:13.2/stable [amd64]) []
Conf pve-manager (9.1.2 Proxmox:9.1/stable [amd64])
"""


def test_the_host_script_reads_aptS_plan():
    script = host_script()
    found = script.simulated(SIMULATED)
    assert [p["name"] for p in found["upgrades"]] == ["pve-manager", "libc6"]
    assert [p["name"] for p in found["installs"]] == ["proxmox-kernel-6.17"]
    assert found["removes"] == [] and found["major"] == []
    assert script.refusal(found) is None


def test_a_host_upgrade_that_would_remove_a_package_is_refused():
    script = host_script()
    found = script.simulated(SIMULATED + "Remv ifupdown2 [3.3.0-1+pmx9]\n")
    assert found["removes"] == ["ifupdown2"]
    assert script.refusal(found) == "it would remove ifupdown2"
    found = script.simulated("Inst proxmox-ve [9.1.0] (10.0.1 Proxmox:10.0/stable [all])\n")
    assert "another major release" in script.refusal(found)


def test_a_refused_host_upgrade_installs_nothing_and_waits(server, tmp_path):
    look = {"upgrades": [], "installs": [], "removes": ["ifupdown2"], "major": [], "refused": "it would remove ifupdown2"}
    server.host.rules = {"nb-host-update look": (0, json.dumps(look) + "\n", "")}
    report = nightly.run_host(server.night())
    assert report.waits == ["Proxmox updates wait: it would remove ifupdown2"]
    assert not server.host.ran("systemd-run") and not server.host.ran(" install")
    assert nightly.waiting(tmp_path)[-1] | {} == {"name": "proxmox", "title": "Proxmox updates", "step": "on the host", "why": "yes"}


def test_the_host_update_waits_out_ssh_while_pve_cluster_restarts(server, tmp_path):
    look = {"upgrades": [{"name": "pve-manager", "from": "9.1.1", "to": "9.1.2"}], "installs": [], "refused": None}
    done = json.dumps({"state": "done", "said": "installed 1 packages"})
    answers = iter([(255, "", "Permission denied (publickey)"), (255, "", "Permission denied"), (0, "inactive\n" + done, "")])
    after = {"restarted": ["pvestatd"], "dead": [], "reboot": [], "kernel": "6.17.4-1-pve", "dkms_missing": []}
    server.host.rules = {
        "nb-host-update look": (0, json.dumps(look), ""),
        "systemctl is-active nb-host-update": lambda c: next(answers),
        "nb-host-update after": (0, json.dumps(after), ""),
    }
    report = nightly.run_host(server.night())
    assert report.installed == ["Proxmox and Debian updates on the host (1 packages)"]
    assert report.failed == []
    assert server.host.ran("systemd-run --quiet --unit nb-host-update")
    assert any("restarted pvestatd" in line for line in server.said)
    assert nightly.host_record(tmp_path)["reboot"] == []


def players_on(server, count):
    server.config = games_config()
    server.fixture = "large"
    server.host.rules = {
        "nb-host-update reboot": (0, json.dumps({"reboot": ["kernel 6.17.4-1-pve"], "kernel": "6.17.4-1-pve", "dkms_missing": []}), ""),
        "nb-game players": lambda c: (0, count if f"pct exec {vmid(server, 'minecraft')} " in c else "0", ""),
        "pct status": (0, "status: running\n", ""),
        "pvesh get /nodes/localhost/tasks": (0, "[]", ""),
        "nullbill-backups.prom": (0, f'nb_backup_last_success_timestamp_seconds{{guest="forgejo"}} {server.clock - 3600}\n', ""),
        "boot_id": (0, "one-boot\n", ""),
    }


def test_the_hosts_restart_waits_while_players_are_on(server, tmp_path):
    players_on(server, "2")
    report = nightly.run_reboot(server.night())
    assert report.installed == []
    assert report.waits == ["The host's restart for kernel 6.17.4-1-pve waits for another night: players are on minecraft"]
    assert not server.host.ran("systemctl reboot")


def test_the_host_restarts_when_nothing_is_in_use(server, tmp_path):
    players_on(server, "0")
    report = nightly.run_reboot(server.night())
    assert report.waits == []
    assert server.host.ran("systemd-run --quiet --on-active=60 --unit nb-host-reboot systemctl reboot")
    assert nightly.reboot_record(tmp_path)["boot_id"] == "one-boot"


def test_nothing_restarts_without_a_reason(server):
    server.host.rules = {"nb-host-update reboot": (0, json.dumps({"reboot": [], "kernel": None, "dkms_missing": []}), "")}
    assert nightly.run_reboot(server.night()).as_dict() == {"installed": [], "rolled_back": [], "waits": [], "failed": []}
    assert not server.host.ran("systemctl reboot")


def test_after_the_restart_every_guest_that_starts_at_boot_runs(server, tmp_path):
    (tmp_path / nightly.REBOOT_RECORD).write_text(json.dumps({"boot_id": "one-boot", "for": ["kernel 6.17.4-1-pve"]}))
    server.host.rules = {"boot_id": (0, "two-boot\n", ""), "onboot": (0, "2001 running\n2003 stopped\n", "")}
    report = nightly.run_after_reboot(server.night())
    assert report.failed and "did not start" in report.failed[0]
    server.host.rules["onboot"] = (0, "2001 running\n", "")
    report = nightly.run_after_reboot(server.night())
    assert report.failed == []
    assert report.installed == ["The host restarted for kernel 6.17.4-1-pve; every check passed"]


def test_the_morning_message():
    assert nightly.summary({"installed": ["Grafana 13.3.2"]}) == "Grafana 13.3.2"
    text = nightly.summary({"installed": ["Grafana 13.3.2", "Loki 3.7.11"], "waits": ["Minecraft 1.22 to 1.23 waits"]})
    assert text == "Installed:\n- Grafana 13.3.2\n- Loki 3.7.11\nWaits for you:\n- Minecraft 1.22 to 1.23 waits"


def test_the_host_names_dkms_modules_not_built_for_the_next_kernel(monkeypatch):
    script = host_script()
    status = ["nvidia/580.95.05, 6.17.2-1-pve, x86_64: installed\n"]
    ran = []

    class Done:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def run(argv, **kw):
        ran.append(argv[:2])
        return Done(status[-1] if argv[:2] == ["dkms", "status"] else "")

    monkeypatch.setattr(script.subprocess, "run", run)
    assert script.dkms("6.17.4-1-pve") == ["nvidia/580.95.05"]
    assert ["dkms", "autoinstall"] in ran  # one try to build it first
    status.append(status[0] + "nvidia/580.95.05, 6.17.4-1-pve, x86_64: installed\n")
    assert script.dkms("6.17.4-1-pve") == []
