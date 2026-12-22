"""data/nb-guest-copy: a guest's copy before new versions and the way back,
against stand-ins for pct, qm, pvesm and vzdump that keep their state in
files as PVE keeps its own."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "src/nullbill/data/nb-guest-copy"
NAME = "nb-before-pins"

# One guest per <vmid>.conf, its snapshots in <vmid>.snap/, whether it runs
# in <vmid>.on; each call goes to `calls`.
FAKE = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
state = Path(os.environ["NB_FAKE"])
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
with (state / "calls").open("a") as f:
    f.write(" ".join([tool, *args]) + "\n")
if tool == "pvesm":
    if args[0] == "status":
        print("Name Type Status Total Used Available %")
        print(f"{args[2]} dir active 1 1 {os.environ.get('NB_FREE_KIB', '1')} 1%")
    elif args[0] == "list":
        print("Volid Format Type Size VMID")
        print(f"{args[1]}:backup/vzdump-lxc-{args[3]}-2026_12_20-03_00_00.tar.zst tar.zst backup 1 {args[3]}")
    sys.exit(0)
if tool == "vzdump":
    sys.exit(0)
command, vmid = args[0], args[1]
conf = Path(os.environ["NB_PVE_DIR"]) / ("lxc" if tool == "pct" else "qemu-server") / f"{vmid}.conf"
on, snaps = state / f"{vmid}.on", state / f"{vmid}.snap"
snaps.mkdir(exist_ok=True)
lines = conf.read_text().splitlines()
now = lines[: next((n for n, x in enumerate(lines) if x.startswith("[")), len(lines))]
if command == "status":
    print("status:", "running" if on.exists() else "stopped")
elif command in ("shutdown", "stop"):
    on.unlink(missing_ok=True)
elif command == "start":
    on.touch()
elif command == "listsnapshot":
    print("\n".join(f"`-> {p.name}" for p in snaps.iterdir()), "\n `-> current")
elif command == "delsnapshot":
    (snaps / args[2]).unlink()
elif command == "set" and args[2] == "--delete":
    if on.exists():
        sys.exit("a running container keeps its mounts until it stops")
    conf.write_text("\n".join(x for x in lines if x.split(":")[0] not in args[3].split(",")) + "\n")
elif command == "set":
    more = [f"{k.lstrip('-')}: {v}" for k, v in zip(args[2::2], args[3::2])]
    conf.write_text("\n".join(lines[:1] + more + lines[1:]) + "\n")
elif command == "snapshot":
    if os.environ.get("NB_NO_SNAPSHOT") or any(x.startswith("mp") and ": /" in x for x in now):
        sys.exit("snapshot feature is not available")
    (snaps / args[2]).write_text(conf.read_text())
elif command == "rollback":
    if on.exists():
        sys.exit("cannot roll back a running guest")
    conf.write_text((snaps / args[2]).read_text())
"""


@pytest.fixture
def pve(tmp_path):
    class Pve:
        env = {}

        def guest(self, vmid, *lines, tool="pct", on=True):
            folder = tmp_path / "pve" / ("lxc" if tool == "pct" else "qemu-server")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{vmid}.conf").write_text("\n".join(lines) + "\n")
            if on:
                (tmp_path / f"{vmid}.on").touch()
            return folder / f"{vmid}.conf"

        def run(self, *args, check=True):
            env = os.environ | {
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "NB_FAKE": str(tmp_path),
                "NB_PVE_DIR": str(tmp_path / "pve"),
                "NB_COPIES_DIR": str(tmp_path / "copies"),
            }
            done = subprocess.run([sys.executable, str(SCRIPT), *args], env=env | self.env, capture_output=True, text=True, check=False)
            if not check:
                return done
            assert done.returncode == 0, done.stderr
            return json.loads(done.stdout)

        def on(self, vmid):
            return (tmp_path / f"{vmid}.on").exists()

        def calls(self):
            path = tmp_path / "calls"
            found = path.read_text().splitlines() if path.exists() else []
            path.unlink(missing_ok=True)
            return found

        copies = tmp_path / "copies"

    (tmp_path / "bin").mkdir()
    for tool in ("pct", "qm", "pvesm", "vzdump"):
        (tmp_path / "bin" / tool).write_text(FAKE)
        (tmp_path / "bin" / tool).chmod(0o755)
    return Pve()


ROOTFS = "rootfs: local-lvm:vm-2013-disk-0,size=8G"
LIBRARY = "mp0: /mnt/nb-legacy/media,mp=/media/films,ro=1"


def test_a_guest_is_copied_while_it_runs_and_put_back(pve):
    conf = pve.guest("2013", ROOTFS, "memory: 512")
    assert pve.run("take", NAME, "2013", "local") == {"kind": "snapshot", "name": NAME, "running": True}
    assert not [c for c in pve.calls() if c.startswith("pct shutdown")]
    conf.write_text(f"{ROOTFS}\nmemory: 1024\n")
    assert pve.run("back", NAME, "2013") == {"back": ["2013"], "failed": {}}
    assert "memory: 512" in conf.read_text() and pve.on("2013")
    # The next copy replaces it; dropping it twice is no error.
    pve.run("take", NAME, "2013", "local")
    assert any(c == f"pct delsnapshot 2013 {NAME}" for c in pve.calls())
    assert pve.run("drop", "2013", NAME) == pve.run("drop", "2013", NAME) == {"dropped": NAME}


def test_a_container_with_a_folder_of_the_host_is_copied_without_it(pve):
    """PVE makes no snapshot of one, and Jellyfin and the download client
    had only a backup that nothing put back."""
    conf = pve.guest("2013", ROOTFS, LIBRARY, "", "[old]", "mp3: /mnt/gone,mp=/x")
    assert pve.run("take", NAME, "2013", "local")["kind"] == "snapshot"
    assert LIBRARY in conf.read_text() and pve.on("2013") and not list(pve.copies.iterdir())
    pve.run("back", NAME, "2013")
    assert LIBRARY in conf.read_text() and pve.on("2013") and not list(pve.copies.iterdir())


def test_what_an_earlier_use_took_away_is_set_again(pve):
    conf = pve.guest("2013", ROOTFS, on=False)
    pve.copies.mkdir()
    (pve.copies / "2013.json").write_text(json.dumps({"away": {"mp0": LIBRARY.split(": ", 1)[1]}, "running": True}))
    pve.run("take", NAME, "2013", "local")
    assert LIBRARY in conf.read_text() and pve.on("2013")


def test_guests_go_back_together_and_start_in_the_given_order(pve):
    pve.guest("2015", ROOTFS)
    pve.guest("2017", ROOTFS)
    pve.guest("2018", ROOTFS, on=False)
    for vmid in ("2015", "2017", "2018"):
        pve.run("take", NAME, vmid)
    pve.calls()
    pve.run("back", NAME, "2015:on", "2017", "2018")
    did = [c.split()[1:3] for c in pve.calls() if c.split()[1] in ("stop", "rollback", "start")]
    assert did == [["stop", "2017"], ["stop", "2015"]] + [["rollback", v] for v in ("2015", "2017", "2018")] + [
        ["start", "2015"],
        ["start", "2017"],
    ]
    assert not pve.on("2018")


def test_without_a_snapshot_a_backup_and_only_where_it_fits(pve):
    pve.guest("2013", ROOTFS)
    pve.env = {"NB_NO_SNAPSHOT": "1", "NB_FREE_KIB": str(4 * 1024 * 1024)}
    done = pve.run("take", NAME, "2013", "local", check=False)
    assert done.returncode == 1 and "local has 4096 MiB free and the copy may need 8192" in done.stderr
    assert not [c for c in pve.calls() if c.startswith("vzdump")]
    pve.env["NB_FREE_KIB"] = str(9 * 1024 * 1024)
    found = pve.run("take", NAME, "2013", "local")
    assert found["kind"] == "backup" and found["volume"].startswith("local:backup/vzdump-lxc-2013-")
    assert pve.run("drop", "2013", found["volume"])["dropped"] == found["volume"]


def test_a_guest_that_cannot_go_back_is_named_and_the_others_do(pve):
    pve.guest("2013", ROOTFS)
    pve.guest("2017", ROOTFS)
    pve.run("take", NAME, "2017")
    found = pve.run("back", NAME, "2013:on", "2017:on")
    assert found["back"] == ["2017"] and list(found["failed"]) == ["2013"]
    assert pve.on("2013") and pve.on("2017")


def test_a_vm_is_copied_with_qm(pve):
    pve.guest("2001", "scsi0: local-lvm:vm-2001-disk-0,size=8G", tool="qm")
    assert pve.run("take", NAME, "2001")["kind"] == "snapshot"
    assert any(c.startswith(f"qm snapshot 2001 {NAME}") for c in pve.calls())


def test_odd_arguments_are_refused(pve):
    pve.guest("2013", ROOTFS)
    for argv in (["take", NAME, "2013;id"], ["back", "--force", "2013"], ["drop", "2013", "local:iso/x.iso"], ["drop", "2013", "$(id)"]):
        assert pve.run(*argv, check=False).returncode == 2
    assert pve.calls() == []
