"""host_baseline's nb-host-health against stand-ins for pvesh, lvs, lsblk,
smartctl and systemctl."""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "ansible/roles/host_baseline/files/nb-host-health"

# Each stand-in logs how it was called and answers from a file; smartctl one
# per disk, with the exit status beside it.
FAKE = """#!/bin/sh
echo "${0##*/} $*" >>"$NB_FAKE/calls"
f="$NB_FAKE/${0##*/}"
[ "${0##*/} $1" = "systemctl start" ] && [ -f "$f-started" ] && cp "$f-started" "$f"
[ "${0##*/}" = smartctl ] && { for last; do :; done; f="$f-${last##*/}"; }
[ -f "$f" ] || exit 1
cat "$f"
[ ! -f "$f.rc" ] || exit "$(cat "$f.rc")"
"""

STORAGES = [
    {"storage": "local-lvm", "type": "lvmthin", "active": 1, "total": 1000, "used": 940},
    {"storage": "nb-pbs-disk", "type": "lvm", "active": 1, "total": 500, "used": 500},
    {"storage": "nas", "type": "nfs", "active": 1, "total": 9, "used": 1},
    {"storage": "gone", "type": "dir", "active": 0, "total": 0, "used": 0},
]
POOLS = {"report": [{"lv": [{"vg_name": "pve", "lv_name": "data", "metadata_percent": "12.50"}]}]}
SSD = {
    "model_name": "Example SSD",
    "smart_status": {"passed": True},
    "nvme_smart_health_information_log": {"critical_warning": 0, "media_errors": 0, "percentage_used": 7},
}
HDD = {
    "model_name": "Example HDD",
    "smart_status": {"passed": True},
    "ata_smart_attributes": {
        "table": [
            {"id": 5, "name": "Reallocated_Sector_Ct", "value": 100, "raw": {"value": 4}},
            {"id": 197, "name": "Current_Pending_Sector", "value": 100, "raw": {"value": 8}},
            {"id": 198, "name": "Offline_Uncorrectable", "value": 100, "raw": {"value": 3}},
        ]
    },
}


@pytest.fixture
def host(tmp_path):
    fake, bindir = tmp_path / "fake", tmp_path / "bin"
    fake.mkdir()
    bindir.mkdir()
    for name in ("pvesh", "lvs", "lsblk", "smartctl", "systemctl"):
        (bindir / name).write_text(FAKE)
        (bindir / name).chmod(0o755)

    class Host:
        def says(self, name, value, rc=0):
            (fake / name).write_text(json.dumps(value))
            (fake / f"{name}.rc").write_text(str(rc))

        def silent(self, name):
            (fake / name).unlink()

        def calls(self, name):
            return [c for c in (fake / "calls").read_text().splitlines() if c.startswith(name)]

        def run(self):
            env = os.environ | {
                "PATH": f"{bindir}:{os.environ['PATH']}",
                "NB_FAKE": str(fake),
                "NB_TEXTFILE_DIR": str(tmp_path / "textfile"),
                "NB_STATE_DIR": str(tmp_path / "state"),
                "NB_NIGHTLY_MARK": str(tmp_path / "nullbill-nightly"),
                "NB_SETTLE_S": "0",
            }
            return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)

        def metrics(self, name="nullbill-health.prom"):
            text = (tmp_path / "textfile" / name).read_text()
            return dict(re.findall(r"^(nb_\w+\{[^}]*\}) (\S+)$", text, re.M))

        def daemons(self, name="systemctl", **states):
            """What systemctl show says; "started" beside it is what it says
            once one of them was started."""
            units = {"pvestatd": "active", "pve-firewall": "active", "proxmox-firewall": None, "pve-ha-lrm": "disabled"} | states
            blocks = []
            for unit, state in units.items():
                kept = {None: "", "disabled": "disabled"}.get(state, "enabled")
                active = "inactive" if state in (None, "disabled") else state
                blocks.append(f"Id={unit}.service\nActiveState={active}\nUnitFileState={kept}\n")
            (fake / name).write_text("\n".join(blocks))

        def nightly(self, age=0):
            mark = tmp_path / "nullbill-nightly"
            mark.touch()
            os.utime(mark, (mark.stat().st_mtime - age,) * 2)

        def up(self):
            found = self.metrics("nullbill-services.prom")
            return {k.split('"')[1]: v for k, v in found.items() if k.startswith("nb_pve_service_up")}

        def an_hour_passes(self):
            state = tmp_path / "state/disk-health.json"
            state.write_text(json.dumps(json.loads(state.read_text()) | {"at": 0}))

    h = Host()
    h.daemons()
    h.says("pvesh", STORAGES)
    h.says("lvs", POOLS)
    h.says("lsblk", {"blockdevices": [{"name": n, "type": "disk"} for n in ("zram0", "nvme0n1", "sda")] + [{"name": "sr0", "type": "rom"}]})
    h.says("smartctl-nvme0n1", SSD)
    h.says("smartctl-sda", HDD)
    return h


def test_storages_pools_and_disks(host):
    assert host.run().stdout == "2 storages, 2 disks\n"
    assert host.metrics() == {
        'nb_pve_storage_bytes{storage="local-lvm",type="lvmthin",kind="size"}': "1000",
        'nb_pve_storage_bytes{storage="local-lvm",type="lvmthin",kind="used"}': "940",
        'nb_pve_storage_bytes{storage="nb-pbs-disk",type="lvm",kind="size"}': "500",
        'nb_pve_storage_bytes{storage="nb-pbs-disk",type="lvm",kind="used"}': "500",
        'nb_pve_thin_metadata_ratio{pool="pve/data"}': "0.1250",
        'nb_pve_disk_healthy{disk="nvme0n1",model="Example SSD"}': "1",
        'nb_pve_disk_healthy{disk="sda",model="Example HDD"}': "1",
        'nb_pve_disk_unreadable_sectors{disk="nvme0n1",model="Example SSD"}': "0",
        'nb_pve_disk_unreadable_sectors{disk="sda",model="Example HDD"}': "8",
        'nb_pve_disk_worn_ratio{disk="nvme0n1",model="Example SSD"}': "0.07",
    }
    # Only storages for guests' disks: asking PBS, itself a guest, could hang.
    assert all("--content images,rootdir" in c for c in host.calls("pvesh"))


def test_disks_are_asked_once_an_hour_and_a_sleeping_one_is_not_woken(host):
    host.run()
    host.run()
    assert len(host.calls("smartctl")) == 2
    host.an_hour_passes()
    host.says("smartctl-sda", {"smartctl": {"exit_status": 3}}, rc=3)
    host.run()
    assert len(host.calls("smartctl")) == 4 and all("--nocheck=standby,3" in c for c in host.calls("smartctl"))
    # Its last answer stands.
    assert host.metrics()['nb_pve_disk_unreadable_sectors{disk="sda",model="Example HDD"}'] == "8"


def test_a_disk_that_fails_says_so_and_one_that_is_hot_does_not(host):
    # smartctl's exit status has a bit set for a failing disk; its answer counts.
    host.says("smartctl-sda", HDD | {"smart_status": {"passed": False}}, rc=8)
    hot = {"critical_warning": 2, "media_errors": 1, "percentage_used": 104}
    host.says("smartctl-nvme0n1", SSD | {"smart_status": {"passed": False}, "nvme_smart_health_information_log": hot}, rc=8)
    host.run()
    found = host.metrics()
    assert found['nb_pve_disk_healthy{disk="sda",model="Example HDD"}'] == "0"
    assert found['nb_pve_disk_healthy{disk="nvme0n1",model="Example SSD"}'] == "1"
    assert found['nb_pve_disk_worn_ratio{disk="nvme0n1",model="Example SSD"}'] == "1.04"


def test_a_sata_ssds_life_counts_down(host):
    table = [{"id": 177, "name": "Wear_Leveling_Count", "value": 88, "raw": {"value": 120}}]
    host.says("smartctl-sda", {"model_name": "Example SATA SSD", "ata_smart_attributes": {"table": table}})
    host.run()
    assert host.metrics()['nb_pve_disk_worn_ratio{disk="sda",model="Example SATA SSD"}'] == "0.12"


def test_what_does_not_answer_is_left_out_and_no_storage_list_keeps_the_last(host):
    host.silent("lvs")
    host.silent("smartctl-sda")
    host.run()
    assert not [k for k in host.metrics() if "metadata" in k or "sda" in k]
    before = host.metrics()
    host.silent("pvesh")
    done = host.run()
    assert done.returncode == 1 and "pvesh" in done.stderr and host.metrics() == before


FIREWALL = {"pve-firewall": "failed"}


def starts(host):
    return [c for c in host.calls("systemctl") if c.startswith("systemctl start")]


def test_a_service_that_ended_is_started_at_the_second_look(host):
    host.run()
    # One that is off on purpose, or not there, is no metric.
    assert host.up() == {"pvestatd": "1", "pve-firewall": "1"}
    host.daemons(**FIREWALL)
    host.daemons("systemctl-started")
    # An update in Proxmox stops and starts it: the first look only counts.
    host.run()
    assert starts(host) == [] and host.up()["pve-firewall"] == "0"
    done = host.run()
    assert "pve-firewall had ended; started it again" in done.stdout
    assert starts(host) == ["systemctl start pve-firewall.service"] and host.up()["pve-firewall"] == "1"
    assert host.metrics("nullbill-services.prom")['nb_pve_service_starts_total{service="pve-firewall"}'] == "1"
    # It runs, so the next time counts from the first look again.
    host.daemons(**FIREWALL)
    host.run()
    assert len(starts(host)) == 1


def test_a_service_that_does_not_start_stays_down_and_is_not_counted_as_started(host):
    host.daemons(**FIREWALL)
    host.run()
    done = host.run()
    assert "pve-firewall had ended; it does not start" in done.stdout
    found = host.metrics("nullbill-services.prom")
    assert host.up()["pve-firewall"] == "0" and found['nb_pve_service_starts_total{service="pve-firewall"}'] == "0"
    # It is tried again at every look, and told of by PveServiceDown.
    host.run()
    assert len(starts(host)) == 2


def test_nothing_is_started_while_the_nightly_update_is_at_work(host):
    host.daemons(**FIREWALL)
    host.nightly()
    host.run()
    host.run()
    assert starts(host) == [] and host.up()["pve-firewall"] == "0"
    # A mark a killed night left behind counts for four hours.
    host.nightly(age=5 * 3600)
    host.run()
    assert len(starts(host)) == 1


def test_services_are_said_when_proxmox_answers_nothing(host):
    """pvesh needs pve-cluster and pvedaemon themselves."""
    host.silent("pvesh")
    host.daemons(**{"pve-cluster": "failed"})
    assert host.run().returncode == 1
    assert host.up()["pve-cluster"] == "0"


def test_both_scripts_look_after_the_same_services():
    def daemons(path):
        tree = ast.parse((Path(__file__).parents[1] / path).read_text())
        return next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "DAEMONS")

    assert daemons("src/nullbill/data/nb-host-update") == daemons("ansible/roles/host_baseline/files/nb-host-health")
