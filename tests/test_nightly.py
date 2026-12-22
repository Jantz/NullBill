"""The server's own nightly (nullbill/nightly.py, localpins.py and
data/nb-host-update): new versions under a guard, held steps that wait,
Proxmox updates on the host and its restart."""

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import fixture_config
from fixturedata import games_config

from nullbill import apply, localpins, model, nightly, pins, power, vendors
from nullbill.apply import ApplyError, Context, Step
from nullbill.artifacts import render_all
from nullbill.errors import NullBillError
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.results import Result
from nullbill.secretfile import Secrets
from nullbill.web import progress

MONITORING = "ansible/roles/monitoring/defaults/main.yml"


class Codec:
    def __init__(self):
        self.saved = None

    def load(self):
        return self.saved

    def save(self, data):
        self.saved = data

    alone = staticmethod(contextlib.nullcontext)


COPIED = {"kind": "snapshot", "name": nightly.SNAPSHOT, "running": True}


class Host:
    """The PVE host: each command recorded, answered by the first rule whose
    text is in it, a test's own before what every host answers."""

    def __init__(self, rules=None):
        self.calls = []
        self.rules = dict(rules or {})

    ALWAYS = {
        "nb-guest-copy take": (0, json.dumps(COPIED) + "\n", ""),
        "nb-guest-copy back": (0, json.dumps({"back": [], "failed": {}}) + "\n", ""),
        "nb-guest-copy drop": (0, json.dumps({"dropped": ""}) + "\n", ""),
        "pvesh get /nodes/localhost/tasks": (0, "[]", ""),
    }

    def host(self, command, stdin=None, timeout=900):
        self.calls.append(command)
        for text, answer in [*self.rules.items(), *self.ALWAYS.items()]:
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
                raise vendors.Same
            if isinstance(found, BaseException):
                raise found
            return found

        return read

    monkeypatch.setattr(vendors, "SOURCES", {n: source(n) for n in pins.table()})
    monkeypatch.setattr(vendors, "FOLLOW_MINECRAFT", {})

    def run_apply(ctx, only=None, hold=False):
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
    report = nightly.run_pins(server.night())
    assert report.installed == [f"Grafana {g}", f"Loki {lk}"]
    assert not report.rolled_back and not report.waits
    # Each pin under a snapshot of the guest it changes, then only its stage.
    assert len(server.host.ran(f"nb-guest-copy take {nightly.SNAPSHOT} {vmid(server, 'monitoring')} ")) == 2
    assert server.runs == [{"monitoring"}, {"monitoring"}]
    assert localpins.current(tmp_path)["grafana"] == g
    assert localpins.current(tmp_path)["loki"] == lk
    # Setup takes them over the checkout's: the role's variables.
    assert localpins.variables(tmp_path, "monitoring.yml") == {"monitoring_grafana_version": g, "monitoring_loki_version": lk}
    assert localpins.variables(tmp_path, "vpn.yml") == {}
    assert not server.host.ran("nb-guest-copy back")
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


def test_a_vendor_that_cannot_be_read_for_nights_is_told_of_once_a_week(server, tmp_path):
    """Ten nights once passed with no signed version read, said nowhere but
    in the job's log."""
    broken = SystemExit("gpg could not read the pinned key: no gpg-agent")
    # The mid server runs no download client: its silence is not the owner's.
    unread = {"grafana": broken, "loki": broken, "qbittorrent": broken}
    reports = []
    for night in range(13):
        # One night without an answer is no news, and starts the count anew.
        server.offers = {"tailscale": RuntimeError("timed out")} if night == 1 else dict(unread)
        reports.append(nightly.run_pins(server.night()))
        server.clock += 86400
    told = {night: line for night, report in enumerate(reports) for line in report.failed}
    listed = {night: line for night, report in enumerate(reports) for line in report.later}
    assert list(told) == [5, 12] and list(listed) == [0, 1, 2, 3, 4, 6, 7, 8, 9, 10, 11]
    assert re.fullmatch(
        r"No newer version could be looked up since \d+ \w+ for Grafana, Loki: gpg could not read the pinned key: no gpg-agent",
        told[5],
    )
    assert "Tailscale" in listed[1]
    assert any(line.startswith("pins: qbittorrent stays at") for line in server.said)


def test_a_bad_value_in_the_local_file_is_not_used(server, tmp_path):
    localpins.write(tmp_path, {"installed": {"grafana": localpins.entry(grafana("99.0.0; id"), "99.0.0")}})
    assert localpins.effective(tmp_path) == {}
    assert localpins.variables(tmp_path, "monitoring.yml") == {}


def test_a_failed_role_check_puts_the_guest_and_the_pin_back(server, tmp_path):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    server.fail_runs = 1
    report = nightly.run_pins(server.night())
    assert report.installed == []
    assert len(report.rolled_back) == 1 and "monitoring role's checks failed" in report.rolled_back[0]
    (rollback,) = server.host.ran("nb-guest-copy back")
    assert rollback.endswith(f" {nightly.SNAPSHOT} {vmid(server, 'monitoring')}:on")  # it was running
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
    server.host.rules = {"nb-guest-copy take": (0, json.dumps(COPIED | {"running": False}), "")}
    before = [Result("FAIL", "the router answers names"), Result("PASS", "Grafana answers")]
    after = [Result("FAIL", "the router answers names"), Result("FAIL", "Grafana answers")]
    # Each look that finds something new is made twice.
    server.checks = [before, before, after, after, before]
    report = nightly.run_pins(server.night())
    assert report.installed == []
    assert "Grafana answers" in report.rolled_back[0]
    (rollback,) = server.host.ran("nb-guest-copy back")
    assert rollback.endswith(f" {vmid(server, 'monitoring')}")  # it was off, it stays off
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
    assert server.runs == [] and not server.host.ran("nb-guest-copy take")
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


def test_the_message_names_a_minecraft_server_that_stays_behind():
    played = {"title": "Minecraft", "version": "26.4"}
    modded = {"title": "Modded", "version": "26.3", "held": {"version": "26.4", "by": ["Chunky"]}}
    model = {"games": {"minecraft": played, "modded": modded}}
    said = nightly.stayed(model, {"minecraft": "26.4", "paper": "26.4.60"})
    assert said == " (Modded stays on 26.3 until its plugins or mods have a version for it)"
    assert nightly.stayed({"games": {"minecraft": played}}, {"minecraft": "26.4"}) == ""
    assert nightly.stayed(model, {"grafana": "13.4.0"}) == ""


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


def test_a_check_that_misses_once_rolls_nothing_back(server, tmp_path):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    good, missed = [Result("PASS", "Grafana answers")], [Result("FAIL", "Grafana answers")]
    server.checks = [good, missed, good]
    report = nightly.run_pins(server.night())
    assert report.installed == [f"Grafana {g}"] and not report.rolled_back


def busy(server, name, why):
    """nb-busy's answer from an always-on guest, as in_use's loop prints it."""
    return {nightly.BUSY_LOOK: (0, f"{vmid(server, name)} {why}\n", "")}


def test_a_guest_in_use_keeps_its_version_until_another_night(server, tmp_path):
    server.offers = {"grafana": grafana(later(now("grafana")))}
    server.host.rules = busy(server, "monitoring", "1 SSH session")
    report = nightly.run_pins(server.night())
    assert report.later == [f"Grafana {later(now('grafana'))}: in use (monitoring: 1 SSH session)"]
    assert report.installed == [] and report.waits == [] and server.runs == []
    assert localpins.read(tmp_path) == {"installed": {}, "waiting": {}, "failed": {}}
    # Prometheus' own readers are nobody at work.
    server.host.rules = busy(server, "monitoring", "3 connections")
    assert nightly.run_pins(server.night()).installed


def test_the_owners_yes_does_not_wait_for_who_is_on(server):
    major = later(now("grafana"), 0)
    server.offers = {"grafana": grafana(major)}
    nightly.run_pins(server.night())
    server.host.rules = busy(server, "monitoring", "1 SSH session")
    assert nightly.run_pins(server.night(), yes=["grafana"]).installed == [f"Grafana {major}"]


def test_no_copy_means_no_change_and_no_failure(server, tmp_path):
    server.offers = {"grafana": grafana(later(now("grafana")))}
    server.host.rules = {"nb-guest-copy take": (1, "", "no copy could be made (snapshot: CT is locked (backup))")}
    report = nightly.run_pins(server.night())
    assert "CT is locked (backup)" in report.later[0]
    assert report.failed == [] and report.rolled_back == [] and server.runs == []
    assert localpins.read(tmp_path) == {"installed": {}, "waiting": {}, "failed": {}}


def test_new_versions_wait_for_the_nightly_backup(server):
    server.offers = {"grafana": grafana(later(now("grafana")))}
    running = (0, json.dumps([{"type": "vzdump"}]), "")
    answers = iter([running, running])
    server.host.rules = {"pvesh get /nodes/localhost/tasks": lambda c: next(answers, (0, "[]", ""))}
    assert nightly.run_pins(server.night()).installed
    server.offers = {"loki": loki(later(now("loki")))}
    server.host.rules = {"pvesh get /nodes/localhost/tasks": running}
    report = nightly.run_pins(server.night())
    assert report.later == ["New versions wait for the next night: a backup was still running"] and not report.installed


def test_forgejos_database_is_copied_and_put_back_with_it(server, monkeypatch):
    version = later(now("forgejo"))
    edits = [("ansible/roles/forgejo/defaults/main.yml", "forgejo_version", version)]
    server.offers = {"forgejo": edits}
    monkeypatch.setattr(nightly, "foreseen", lambda ctx: [Step("forgejo", "forgejo.yml", "forgejo", {})])
    server.fail_runs = 1
    report = nightly.run_pins(server.night())
    assert report.rolled_back
    guests = [vmid(server, "postgres"), vmid(server, "forgejo")]
    assert [f" {v} " in c for v, c in zip(guests, server.host.ran("nb-guest-copy take"), strict=True)] == [True, True]
    (back,) = server.host.ran("nb-guest-copy back")
    assert back.endswith(f"{guests[0]}:on {guests[1]}:on")  # the database is up again first


def test_a_night_that_was_stopped_is_finished_by_the_next(server, tmp_path, monkeypatch):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    ran = apply.run_apply

    def stopped(ctx, only=None, hold=False):
        raise SystemExit(143)

    monkeypatch.setattr(apply, "run_apply", stopped)
    with pytest.raises(SystemExit):
        nightly.run_pins(server.night())
    assert (tmp_path / nightly.TRYING).exists()
    monkeypatch.setattr(apply, "run_apply", ran)
    report = nightly.run_pins(server.night())
    assert report.installed == [f"Grafana {g}"] and server.runs == [{"monitoring"}]
    assert not (tmp_path / nightly.TRYING).exists()


def test_a_day_old_copy_is_not_put_back_over_what_people_did_since(server, tmp_path, monkeypatch):
    g = later(now("grafana"))
    server.offers = {"grafana": grafana(g)}
    ran = apply.run_apply

    def stopped(ctx, only=None, hold=False):
        raise SystemExit(143)

    monkeypatch.setattr(apply, "run_apply", stopped)
    with pytest.raises(SystemExit):
        nightly.run_pins(server.night())
    monkeypatch.setattr(apply, "run_apply", ran)
    server.clock += 86400
    server.fail_runs = 1
    report = nightly.run_pins(server.night())
    assert "from an earlier night" in report.rolled_back[0]
    assert not server.host.ran("nb-guest-copy back")
    # The version from before is set up again all the same.
    assert localpins.current(tmp_path)["grafana"] == now("grafana") and len(server.runs) == 2


def test_a_host_that_stops_answering_leaves_the_step_for_the_next_night(server, tmp_path):
    server.offers = {"grafana": grafana(later(now("grafana")))}
    server.fail_runs = 1
    server.host.rules = {"true": (255, "", "Connection timed out")}
    report = nightly.run_pins(server.night())
    assert "the host stopped answering" in report.failed[0] and not report.rolled_back
    assert (tmp_path / nightly.TRYING).exists()


def test_a_copy_goes_after_its_week(server, tmp_path):
    server.offers = {"grafana": grafana(later(now("grafana")))}
    nightly.run_pins(server.night())
    server.offers = {}
    server.clock += 6 * 86400
    nightly.run_pins(server.night())
    assert not server.host.ran("nb-guest-copy drop")
    server.clock += 86400
    nightly.run_pins(server.night())
    assert server.host.ran(f"nb-guest-copy drop {vmid(server, 'monitoring')} {nightly.SNAPSHOT}")
    server.host.calls.clear()
    nightly.run_pins(server.night())
    assert not server.host.ran("nb-guest-copy drop")


def paper(minecraft, build):
    at = "games.minecraft.servers.paper"
    return [(pins.CATALOG, f"{at}.version", minecraft), (pins.CATALOG, f"{at}.build", build)]


def test_papers_builds_count_anew_under_each_minecraft(server, tmp_path):
    """PaperMC numbers from the start for each Minecraft: a low build for a
    newer one is ahead, and a high one for an older is behind."""
    here, build = now("minecraft"), int(now("paper"))
    localpins.mark_installed(tmp_path, "paper", paper(later(here, 0), 3), "3")
    assert localpins.current(tmp_path)["paper"] == "3"
    assert localpins.grounds(tmp_path)["paper"] == later(here, 0)
    localpins.mark_installed(tmp_path, "paper", paper("1.0", build + 500), str(build + 500))
    assert localpins.current(tmp_path)["paper"] == str(build)
    assert localpins.prune(tmp_path) == ["installed/paper"]
    localpins.mark_installed(tmp_path, "paper", paper(here, build + 1), str(build + 1))
    assert localpins.current(tmp_path)["paper"] == str(build + 1)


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


def test_a_host_update_that_cannot_be_worked_out_is_said_and_counted(server, tmp_path):
    server.host.rules = {"nb-host-update look": (100, "", "apt-get -q -o failed: Could not resolve host")}
    report = nightly.run_host(server.night())
    assert "Could not resolve host" in report.failed[0]
    assert nightly.waiting(tmp_path) == []  # one bad night waits for nobody
    nightly.run_host(server.night())
    assert [w["name"] for w in nightly.waiting(tmp_path)] == ["proxmox"]


def test_what_a_host_update_broke_is_named(server, tmp_path):
    look = {"upgrades": [{"name": "pve-manager", "from": "9.1.1", "to": "9.1.2"}], "installs": [], "refused": None}
    server.host.rules = {
        "nb-host-update look": (0, json.dumps(look), ""),
        "systemctl is-active nb-host-update": (0, "inactive\n" + json.dumps({"state": "done", "said": "installed"}), ""),
        "nb-host-update after": (0, json.dumps({"reboot": [], "dkms_missing": []}), ""),
    }
    old, new = Result("FAIL", "the router answers names"), Result("FAIL", "Jellyfin plays")
    server.checks = [[old], [old], [old, new], [old, new]]
    report = nightly.run_host(server.night())
    assert report.installed and report.failed == ["After the host's updates, 1 check fails that passed before: Jellyfin plays"]
    # The night's check, right after, does not say it again.
    server.checks = [[old, new]]
    assert nightly.run_check(server.night()).failed == ["1 check fails: the router answers names"]


def test_the_nights_check_tells_of_a_failure_once_a_week(server, tmp_path):
    bad = [Result("FAIL", "Forgejo answers"), Result("PASS", "Grafana answers")]
    server.checks = [bad, bad]
    assert nightly.run_check(server.night()).failed == ["1 check fails: Forgejo answers"]
    assert (tmp_path / apply.FULL_NEXT).exists()
    server.clock += 86400
    server.checks = [bad]  # known: asked once, not twice
    assert nightly.run_check(server.night()).failed == []
    server.clock += 7 * 86400
    server.checks = [bad]
    assert nightly.run_check(server.night()).failed == ["1 check fails: Forgejo answers"]
    server.clock += 86400
    assert nightly.run_check(server.night()).failed == []  # it passes again
    assert not (tmp_path / apply.FULL_NEXT).exists()
    server.clock += 86400
    server.checks = [bad, bad]
    assert nightly.run_check(server.night()).failed == ["1 check fails: Forgejo answers"]


def test_the_waiting_metrics_have_a_file_of_their_own():
    """nb-update-metrics writes the host's nullbill-updates.prom each day:
    the first version wrote there too, and each wiped the other's out."""
    script = (Path(__file__).parents[1] / "ansible/roles/updates/files/nb-update-metrics").read_text()
    for path in (nightly.TEXTFILE, nightly.PLANNED):
        assert Path(path).name not in script


def players_on(server, who):
    server.config = games_config()
    server.fixture = "large"
    server.host.rules = {
        "nb-host-update reboot": (0, json.dumps({"reboot": ["kernel 6.17.4-1-pve"], "kernel": "6.17.4-1-pve", "dkms_missing": []}), ""),
        "nb-power status": (0, json.dumps({"groups": []}), ""),
        **(busy(server, "minecraft", who) if who else {}),
        "nullbill-backups.prom": (0, f'nb_backup_last_success_timestamp_seconds{{guest="forgejo"}} {server.clock - 3600}\n', ""),
        "boot_id": (0, "one-boot\n", ""),
    }


def test_the_hosts_restart_waits_while_players_are_on(server, tmp_path):
    players_on(server, "2 players in Minecraft")
    line = "The host's restart for kernel 6.17.4-1-pve waits for another night: in use: minecraft: 2 players in Minecraft"
    report = nightly.run_reboot(server.night())
    assert report.installed == []
    assert report.later == [line] and report.waits == []
    assert not server.host.ran("systemctl reboot")
    # Someone is on every night: after a week it is the owner's to do.
    server.clock += 7 * 86400
    server.host.rules["nullbill-backups.prom"] = (0, f'nb_backup_last_success_timestamp_seconds{{guest="forgejo"}} {server.clock}\n', "")
    report = nightly.run_reboot(server.night())
    assert report.waits == [f"{line}. It has waited for 7 days; restart the host yourself when it suits you"]


def test_the_hosts_restart_waits_for_a_ci_job_and_a_shell(server):
    server.config, server.fixture = games_config() | {"power": {"minecraft": {"run": "on-demand"}}}, "large"
    plan = server.context().bare
    pool = next(g for g in plan["guests"].values() if g.get("clone_vmids"))
    clone = pool["clone_vmids"].split("-")[0]
    server.host.rules = {"qm list": (0, f"{clone}\n", ""), **busy(server, "forgejo", "a tmux or screen session is open")}
    server.host.rules["nb-power status"] = (0, json.dumps({"groups": []}), "")
    found = nightly.in_use(server.context())
    assert "1 CI job running" in found.values() and found["forgejo"] == "a tmux or screen session is open"
    # What runs on demand is asked of nb-power, which looks every minute.
    demand = next(iter(power.on_demand(plan)))
    film = {"name": "media", "guests": [{"name": demand, "kind": "lxc", "state": "running"}], "busy": ["a film is playing"]}
    server.host.rules["nb-power status"] = (0, json.dumps({"groups": [film]}), "")
    assert nightly.in_use(server.context())[demand] == "a film is playing"


def test_downloads_that_are_only_shared_do_not_hold_the_night_up(server):
    """A download client shares what it has for as long as it runs: on the
    first real server that kept the host on an old kernel for good."""
    server.config, server.fixture = games_config() | {"power": {"minecraft": {"run": "on-demand"}}}, "large"
    plan = server.context().bare
    script = (Path(__file__).parents[1] / "ansible/roles/qbittorrent/files/nb-torrents").read_text()
    one, many = re.search(r'count\(up, "(.+?)", "(.+?)"\)', script).groups()
    demand = next(iter(power.on_demand(plan)))
    group = {"name": "x", "guests": [{"name": demand, "kind": "lxc", "state": "running"}]}
    for shared in (f"1 {one}", f"361 {many}"):
        server.host.rules = busy(server, "forgejo", shared)
        server.host.rules["nb-power status"] = (0, json.dumps({"groups": [group | {"busy": [shared]}]}), "")
        assert nightly.in_use(server.context()) == {}
        # Whoever uses it besides still counts, in whichever order it is said.
        both = f"{shared}\n{vmid(server, 'forgejo')} 1 download in progress"
        server.host.rules = busy(server, "forgejo", both)
        server.host.rules["nb-power status"] = (0, json.dumps({"groups": [group | {"busy": [shared, "a film is playing"]}]}), "")
        assert nightly.in_use(server.context()) == {"forgejo": "1 download in progress", demand: "a film is playing"}


def test_the_loop_that_asks_each_guest_runs_in_a_shell(tmp_path):
    fake = tmp_path / "pct"
    fake.write_text(
        '#!/bin/sh\ncase "$1 $2" in\n"status 101") echo "status: stopped";; status*) echo "status: running";;\n'
        '"exec 102") printf "1 SSH session\\nupdates are installing\\n";; "exec 103") ;;\n'
        '"exec 104") exit 127;; "exec 105") exit 1;;\nesac\n'
    )
    fake.chmod(0o755)
    command = f"{nightly.BUSY_LOOK} 101 102 103 104 105; do {nightly.BUSY_ASK}; done"
    env = os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env=env, check=True)
    assert done.stdout.splitlines() == ["102 1 SSH session", "102 updates are installing", "105 does not answer"]


def test_programs_in_a_guest_are_called_by_their_whole_path():
    """pct exec knows no /usr/local/sbin: nb-game without it was not found,
    which read as players who never left, and the host waited ten nights."""
    root = Path(__file__).parents[1]
    assert "/usr/local/sbin/nb-busy" in nightly.BUSY_ASK
    bare = re.compile(r"(?<!-)-- nb-[a-z]|exec nb-[a-z]")
    files = [
        *(root / "src/nullbill").rglob("*.py"),
        *(root / "ansible/roles").glob("*/tasks/*.yml"),
        *(root / "ansible/roles").glob("*/files/nb-*"),
    ]
    assert [str(f) for f in files if bare.search(f.read_text())] == []


def test_the_host_restarts_when_nothing_is_in_use(server, tmp_path):
    players_on(server, "")
    report = nightly.run_reboot(server.night())
    assert report.waits == [] and report.later == []
    assert server.host.ran("systemd-run --quiet --on-active=60 --unit nb-host-reboot systemctl reboot")
    assert nightly.reboot_record(tmp_path)["boot_id"] == "one-boot"


def test_nothing_restarts_without_a_reason(server):
    server.host.rules = {"nb-host-update reboot": (0, json.dumps({"reboot": [], "kernel": None, "dkms_missing": []}), "")}
    assert not any(nightly.run_reboot(server.night()).as_dict().values())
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
    # A host that does not say which guests run has not said that all do.
    server.host.rules["onboot"] = (255, "", "Connection refused")
    report = nightly.run_after_reboot(server.night())
    assert report.failed == ["After the host's restart, it did not say which guests run"] and report.installed == []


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


def test_the_host_knows_while_guests_go_down_on_purpose(server, tmp_path):
    seen = []

    def part(night):
        seen.append(list(server.host.calls))
        raise NullBillError("no plan")

    with pytest.MonkeyPatch.context() as patch, pytest.raises(NullBillError):
        patch.setitem(nightly.PART_RUNS, "host", part)
        nightly.run(server.night(), "host")
    assert seen == [[f"touch {nightly.AT_WORK}"]] and server.host.calls[-1] == f"rm -f {nightly.AT_WORK}"
    server.host.calls.clear()
    nightly.run(server.night(), "check")
    assert not server.host.ran(nightly.AT_WORK)


def test_the_morning_says_what_waits_once_and_then_each_week():
    report = {"installed": ["Grafana 13.3.2"], "waits": ["Forgejo 16 waits"]}
    said, told = nightly.news(report, {}, 0)
    assert "Grafana 13.3.2" in said and "Forgejo 16 waits" in said
    said, told = nightly.news(report, told, 86400)
    assert said == "Grafana 13.3.2"
    assert nightly.news({"waits": ["Forgejo 16 waits"]}, told, 2 * 86400)[0] == ""
    assert nightly.news({"waits": ["Forgejo 16 waits"]}, told, 7 * 86400)[0] == "Forgejo 16 waits"


def test_the_page_reads_the_last_round_of_the_nights_checks():
    fails, passes = Result("FAIL", "Forgejo answers", "502"), Result("PASS", "Forgejo answers")
    log = "\n".join([fails.line(), "checks: 1 failed; asking once more in 2 minutes", passes.line(), "check: done"]) + "\n"
    times = {"started": 0.0, "now": 9.0, "ended": 9.0, "output": 9.0, "stopped": None, "unrecorded": False}
    found = progress.summarize("night-check", log, "done", times)["verify"]
    assert found["counts"] == {"PASS": 1, "FAIL": 0, "SKIP": 0, "DEGRADED": 0} and not found["problems"]


def test_a_press_on_install_answers_at_once_when_it_cannot(server, tmp_path):
    major = later(now("grafana"), 0)
    localpins.mark_waiting(tmp_path, "grafana", [(pins.table()["grafana"]["file"], pins.table()["grafana"]["key"], major)], major)
    server.host.rules = {"--source active": (0, json.dumps([{"type": "vzdump"}]), "")}
    started = server.clock
    with pytest.raises(NullBillError, match="a backup is running"):
        nightly.run(server.night(), "pins", yes=["grafana"])
    assert server.clock == started and not server.runs
    # Nor does it end well when no copy can be made: nothing tries it again by itself.
    server.host.rules = {"nb-guest-copy take": (1, "", "no room for a copy")}
    with pytest.raises(NullBillError, match="not installed: Grafana"):
        nightly.run(server.night(), "pins", yes=["grafana"])
    assert not server.runs and "grafana" in localpins.read(tmp_path)["waiting"]
