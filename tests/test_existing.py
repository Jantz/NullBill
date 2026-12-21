"""What the probe reads of the guests a server holds already, and what a
plan makes of it: a server set up once plans the same again, the owner's own
guests are left their VMIDs and memory, and nothing moves to a storage that
has more room by now."""

import json
import subprocess

import pytest
import yaml
from fixturedata import FIXTURES, fixture_config, write_raw

from nullbill import backups, existing
from nullbill.errors import NullBillError
from nullbill.model import build_model
from nullbill.plan import build_plan, disk_over, guest_storage, memory_over
from nullbill.probe import COMMANDS, parse
from nullbill.render import strip_notes

WRITTEN = 30  # per cent of each thin volume that was written to


def built(plan: dict, storage: str = "local-lvm") -> tuple[str, dict[str, float]]:
    """The probe's `guests` output on a server that holds the plan's guests,
    as OpenTofu and install.sh leave them, and each volume's size."""
    out, volumes = [], {}

    def volume(vmid: int, n: int, size: float) -> str:
        name = f"vm-{vmid}-disk-{n}"
        volumes[name] = size
        return f"{storage}:{name}"

    for name, g in plan["guests"].items():
        vmid = g.get("vmid") or g["template_vmid"]
        if g["kind"] == "lxc":
            # install.sh's container is on the first storage it found.
            root = f"local:{vmid}/vm-{vmid}-disk-0.raw" if name == "nullbill" else volume(vmid, 0, g["disk_gib"])
            out += [f"== /etc/pve/lxc/{vmid}.conf", f"hostname: {name}", f"memory: {g['memory_mib']}", "onboot: 1", "tags: nullbill"]
            out += [f"rootfs: {root},size={g['disk_gib']}G", "mp0: /mnt/nb-legacy/old/films,mp=/srv/share/films,ro=1"]
            continue
        out += [f"== /etc/pve/qemu-server/{vmid}.conf", f"memory: {g['memory_mib']}", f"name: {name}", "tags: infra;nullbill"]
        out += [f"scsi0: {volume(vmid, 0, g['disk_gib'])},discard=on,iothread=1,size={g['disk_gib']}G"]
        out += [f"scsi1: {volume(vmid, 1, 0.004)},media=cdrom,size=4M", "ide2: none,media=cdrom"]
        if name == "pbs":
            size = plan["backups"]["size_gib"]
            out += [f"virtio1: {volume(vmid, 2, size)},serial={backups.DISK_SERIAL},size={size}G"]
    return "\n".join([*out, "== running", ""]), volumes


def lvs(volumes: dict[str, float]) -> str:
    rows = [{"lv_name": n, "lv_size": str(int(s * 2**30)), "data_percent": f"{WRITTEN}.00"} for n, s in volumes.items()]
    rows.append({"lv_name": "data", "lv_size": str(300 * 2**30), "data_percent": "12.00"})
    rows.append({"lv_name": "root", "lv_size": str(60 * 2**30), "data_percent": ""})
    return json.dumps({"report": [{"lv": rows}]})


@pytest.fixture
def server(tmp_path):
    """facts(fixture, guests, lvs, extra storages) of a server in use: the
    fixture's hardware with what stands on it."""

    def read(fixture: str, guests: str, lv_text: str = "", storages: tuple = (), taken_gib: float = 0) -> dict:
        raw = write_raw(tmp_path / fixture / "raw", fixture)
        for name, text in (("guests", guests), ("lvs", lv_text)):
            (raw / f"{name}.out").write_text(text)
            (raw / f"{name}.rc").write_text("0\n")
        found = json.loads(yaml.safe_load((FIXTURES / f"{fixture}.yaml").read_text())["storage"]["out"])
        for s in found:
            if s["storage"] == "local-lvm":
                s["avail"] -= int(taken_gib * 2**30)
        (raw / "storage.out").write_text(json.dumps([*found, *storages]))
        return parse(raw)

    return read


ROOMIER = {"storage": "nb-data", "type": "lvmthin", "content": "images,rootdir", "avail": 9000 * 2**30, "active": 1, "enabled": 1}


@pytest.mark.parametrize("fixture", ["small", "mid", "large"])
def test_a_server_that_is_set_up_plans_the_same_after_its_hardware_is_read_again(facts, server, fixture):
    """The guests' disks took room meanwhile and a roomier storage appeared
    (a disk made storage): neither changes the plan."""
    model = build_model(fixture_config(fixture))
    before = strip_notes(build_plan(model, facts(fixture)))
    text, volumes = built(before)
    taken = sum(volumes.values()) * WRITTEN / 100
    after = strip_notes(build_plan(model, server(fixture, text, lvs(volumes), (ROOMIER,), taken)))
    # Read in whole GiB, so the room may differ by one.
    assert before["disk"]["free_gib"] - after["disk"]["free_gib"] in (0, 1)
    before["disk"].pop("free_gib"), after["disk"].pop("free_gib")
    assert after == before


def test_a_first_setup_run_takes_the_roomiest_storage_and_later_ones_stay(facts, server):
    config = build_model(fixture_config("small"))
    fresh = server("small", "== running\n", storages=(ROOMIER,))
    assert fresh["guests"] == [] and guest_storage(fresh)["name"] == "nb-data"
    text, volumes = built(strip_notes(build_plan(config, facts("small"))))
    there = server("small", text, lvs(volumes), (ROOMIER,))
    assert guest_storage(there)["name"] == "local-lvm"
    # Gone, it is a problem to solve, not a reason to make every guest again.
    there["storage"] = [s for s in there["storage"] if s["name"] != "local-lvm"]
    with pytest.raises(NullBillError) as exc:
        build_plan(config, there)
    assert exc.value.messages == [
        "probe: storage local-lvm, which NullBill's guests are on, is not active or no longer holds VM images and container "
        "root disks; setup would make every guest again elsewhere. Bring it back in Proxmox and read the hardware again"
    ]


def test_reads_each_guest_from_proxmoxs_own_files(server):
    text = """== /etc/pve/qemu-server/2001.conf
memory: 1024
name: router
onboot: 1
scsi0: local-lvm:vm-2001-disk-0,discard=on,iothread=1,size=8G
scsi1: local-lvm:vm-2001-cloudinit,media=cdrom,size=4M
tags: nullbill
== /etc/pve/qemu-server/3001.conf
memory: current=2048
name: job
scsi0: local-lvm:base-2031-disk-0/vm-3001-disk-0,size=32G
tags: nullbill
== /etc/pve/qemu-server/100.conf
efidisk0: tank:vm-100-disk-1,efitype=4m,size=1M
ide2: local:iso/installer.iso,media=cdrom,size=5T
memory: 8192
name: nas
onboot: 1
sata0: tank:vm-100-disk-0,size=1T
scsi1: /dev/disk/by-id/ata-SYNTHETIC_HDD_0009,size=4000787030016
== /etc/pve/lxc/101.conf
hostname: pihole
rootfs: local:101/vm-101-disk-0.raw,size=8G
== running
101
3001
"""
    volumes = {"vm-2001-disk-0": 8, "vm-3001-disk-0": 32}
    router, job, nas, pihole = sorted(
        server("small", text, lvs(volumes))["guests"], key=lambda g: ("router", "job", "nas", "pihole").index(g["name"])
    )
    assert (router["vmid"], router["kind"], router["ours"], router["starts"], router["running"]) == (2001, "vm", True, True, False)
    assert router["disk_gib"] == 8 and router["volumes"] == [
        {"storage": "local-lvm", "volume": "local-lvm:vm-2001-disk-0", "size_gib": 8.0, "serial": None, "used_gib": 2.4}
    ]
    assert job["memory_mib"] == 2048 and job["running"] and job["volumes"][0]["used_gib"] == 9.6
    # A disk passed through by path is on no storage, an ISO is no volume of its own.
    assert not nas["ours"] and nas["disk_gib"] == 1024 and [v["storage"] for v in nas["volumes"]] == ["tank", "tank"]
    # PVE's default memory where the file names none; a directory does not say what a file takes.
    assert (pihole["kind"], pihole["memory_mib"], pihole["running"], pihole["volumes"][0]["used_gib"]) == ("lxc", 512, True, None)


def test_the_command_reads_the_files_as_they_are_now(tmp_path):
    """Snapshots repeat a guest's settings below its own; its notes and
    network are nobody's business here."""
    pve, tools = tmp_path / "pve", tmp_path / "bin"
    for folder in (pve / "qemu-server", pve / "lxc", tools):
        folder.mkdir(parents=True)
    (pve / "qemu-server/2001.conf").write_text(
        "#notes of the owner's\nmemory: 512\nname: router\nnet0: virtio,bridge=vmbr0\n"
        "scsi0: local-lvm:vm-2001-disk-0,size=8G\ntags: nullbill\n\n[before]\nmemory: 4096\nscsi0: local-lvm:vm-2001-disk-0,size=4G\n"
    )
    for name, text in (
        ("qm", "      VMID NAME    STATUS     MEM(MB)    BOOTDISK(GB) PID\n      2001 router  running    512   8.00 1234\n"),
        ("pct", "VMID       Status     Lock         Name\n2010       stopped                 postgres\n"),
    ):
        (tools / name).write_text(f"#!/bin/sh\ncat <<'E'\n{text}E\n")
        (tools / name).chmod(0o755)
    command = COMMANDS["guests"][0].replace("/etc/pve", str(pve))
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env={"PATH": f"{tools}:/usr/bin:/bin"})
    assert done.returncode == 0 and "notes" not in done.stdout and "bridge" not in done.stdout
    raw = write_raw(tmp_path / "raw", "small")
    (raw / "guests.out").write_text(done.stdout.replace(str(pve), "/etc/pve"))
    (raw / "guests.rc").write_text("0\n")
    (router,) = parse(raw)["guests"]
    assert (router["memory_mib"], router["disk_gib"], router["running"], len(router["volumes"])) == (512, 8, True, 1)


def test_zfs_volumes_take_what_zfs_says(tmp_path):
    raw = write_raw(tmp_path / "raw", "small")
    conf = "== /etc/pve/lxc/2010.conf\nhostname: postgres\nrootfs: local-zfs:subvol-2010-disk-0,size=8G\ntags: nullbill\n== running\n"
    for name, text in (("guests", conf), ("zfs", f"rpool/data\t{90 * 2**30}\nrpool/data/subvol-2010-disk-0\t{3 * 2**30}\n")):
        (raw / f"{name}.out").write_text(text)
        (raw / f"{name}.rc").write_text("0\n")
    assert existing.taken_gib(parse(raw), "local-zfs") == 3


def test_a_reading_from_before_says_nothing_of_guests(facts):
    f = facts("small")
    assert f["guests"] is None and existing.home_storage(f) is None and existing.taken_gib(f, "local-lvm") == 0
    del f["guests"]
    assert existing.vmid_problems(f, {2001: "router"}) == [] and existing.memory(f, 50) == (0, [])


OWN = """== /etc/pve/qemu-server/2001.conf
memory: 3072
name: nas
== /etc/pve/lxc/150.conf
hostname: pihole
memory: 1024
onboot: 1
== /etc/pve/qemu-server/151.conf
memory: 65536
name: asleep
== running
2001
"""


def test_the_owners_guests_keep_their_vmids_and_memory(facts, server):
    config = fixture_config("small")
    with pytest.raises(NullBillError) as exc:
        build_plan(build_model(config), server("small", OWN))
    assert exc.value.messages[0] == (
        "network.vmid_base: router would be guest 2001, which is your VM nas; set network.vmid_base to a range that is free"
    )
    # What runs or starts with the server counts, a container at its share; one that is off does not.
    config = {**config, "network": {"vmid_base": 5000}}
    with pytest.raises(NullBillError) as exc:
        build_plan(build_model(config), server("small", OWN))
    (message,) = exc.value.messages
    assert message.startswith("memory: planned guests need") and message.endswith(", 3584 MiB of it for guests of your own: pihole, nas")
    model = build_model({**fixture_config("mid"), "network": {"vmid_base": 5000}})
    plan = build_plan(model, server("mid", OWN))
    alone = build_plan(model, facts("mid"))
    reserve, before = plan["host"]["reserve_mib"], alone["host"]["reserve_mib"]
    assert reserve.value - before.value == 3072 + 512
    assert reserve.why.endswith("Includes 3584 MiB for guests of your own: pihole, nas.")
    assert memory_over(model, server("mid", OWN)) - memory_over(model, facts("mid")) == 3072 + 512


def test_a_thin_storage_that_filled_up_does_not_stop_a_server_that_is_built(facts, server):
    """Nothing new is asked of the storage; a larger disk or another guest is."""
    config = fixture_config("small") | {"overrides": {"linux-runner": {"count": 1}}}
    plan = strip_notes(build_plan(build_model(config), facts("small")))
    text, volumes = built(plan)
    full = server("small", text, lvs(volumes), taken_gib=340)
    again = strip_notes(build_plan(build_model(config), full))
    assert again["guests"] == plan["guests"]
    # The backups' volume keeps its size: apply stops at a smaller one.
    assert again["backups"] == plan["backups"]
    more = {**config, "overrides": {**config["overrides"], "forgejo": {"disk_gib": 100}}}
    with pytest.raises(NullBillError) as exc:
        build_plan(build_model(more), full)
    assert exc.value.messages[0].startswith("disk: guests need") and disk_over(build_model(more), full) > 0


def test_a_ryzens_own_graphics_and_a_server_boards_are_not_cards(tmp_path):
    raw = write_raw(tmp_path / "raw", "mid")
    lspci = (raw / "lspci.out").read_text()
    (raw / "lspci.out").write_text(
        lspci
        + "0000:0c:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Synthetic Graphics [1002:0001] (rev c1)\n"
        + "0000:0c:00.2 Encryption controller [1080]: Advanced Micro Devices, Inc. [AMD] Synthetic PSP/CCP [1022:0002]\n"
        + "0000:06:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000] (rev 52)\n"
        + "0000:0d:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Synthetic Card 8G [1002:0003]\n"
        + "0000:0d:00.1 Audio device [0403]: Advanced Micro Devices, Inc. [AMD/ATI] Synthetic Card Audio [1002:0004]\n"
    )
    facts = parse(raw)
    assert {g["pci"][5:]: g["integrated"] for g in facts["gpus"]} == {"01:00.0": False, "0c:00.0": True, "06:00.0": True, "0d:00.0": False}
    # The other card beside the NVIDIA one asks nothing and stops nothing.
    plan = strip_notes(build_plan(build_model(fixture_config("mid")), facts))
    assert plan["gpus"]["0000:0d:00.0"]["consumers"] == {} and plan["gpus"]["0000:01:00.0"]["consumers"] == {"inference": 24564}
    # A pin for what the probe once took for a card is left over, not wrong.
    pinned = fixture_config("mid") | {"gpus": {"0000:0c:00.0": {"vram_mib": 512}}}
    assert strip_notes(build_plan(build_model(pinned), facts))["gpus"] == plan["gpus"]
