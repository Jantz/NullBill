import contextlib
import copy
import hashlib
import json
import shlex
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from conftest import HOME_PUBLIC, ROUTER_CLOCK, FakeTailnet, fixture_config, guest_exec, portmap_state, tailscale_status
from fixturedata import games_config
from pinned import FACTORIO, MINECRAFT, TERRARIA

from nullbill import (
    applied,
    apply,
    backups,
    browserca,
    ci,
    desktop,
    direct,
    flows,
    games,
    hostroot,
    lan,
    lifeline,
    llm,
    mods,
    names,
    owner,
    power,
    probe,
    release,
    sizes,
    torrents,
)
from nullbill.apply import ApplyError, Context, connection, run_apply
from nullbill.apply.host import host_inputs
from nullbill.artifacts import render_all
from nullbill.errors import NullBillError
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.results import Result
from nullbill.secretfile import Secrets
from nullbill.tailnet import routes
from nullbill.web import progress

TARGET = "root@pve.internal"


class MemoryCodec:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.saves = 0

    def load(self):
        return dict(self.data)

    def save(self, data):
        self.data = dict(data)
        self.saves += 1

    alone = staticmethod(contextlib.nullcontext)


class FakeReach:
    """Records every call; the PVE host's files live in self.files and its
    API tokens in self.tokens."""

    def __init__(self, fail_playbook=None, fail_local=None, flaky=None):
        self.calls = []
        # A local command, by the start of its command line (or all of it,
        # ending in $), and how often it fails before it works.
        self.flaky = dict(flaky or {})
        self.files = {}
        self.agent_root = []
        self.tokens = []
        self.envs = []
        self.fail_playbook = fail_playbook
        self.fail_local = fail_local
        self.fresh = True
        self.templates = set()
        self.there = []  # VMIDs on the host that OpenTofu's plan would make
        self.tofu_changes = []  # resource_changes the next tofu show reports
        self.replacing = False
        self.agent_keys = {}  # vmid -> the host key its guest agent reads
        self.nets = {0: "name=eth0,bridge=vmbr0,hwaddr=02:4E:42:00:00:99,ip=dhcp,type=veth"}
        self.nullbill = []
        self.tailnet = "NeedsLogin"
        # What nb-portmap on the router last heard from the home router, and
        # the addresses Tailscale offers for the vpn guest, one list per
        # reading (the last one stays).
        self.portmap = portmap_state()
        self.offered = [None]
        self.backup_disk = None
        self.pbs_fingerprint = "aa:bb:cc"
        self.backed_up = set()
        # The pbs VM's datastore volume, once there is one: (storage, GiB).
        self.datastore = None
        self.revert = None  # the LAN revert timer: None, "armed" or "gone"
        self.timeouts = []
        self.dispatcher_stopped = False
        # Kept disks on the host (nb-legacy-disk): name -> (uuid, mode, fstype, state).
        self.legacy = {}
        # What probe.NTFS_CHECK prints for a kept NTFS partition, and the
        # journals nb-legacy-disk was told it may discard.
        self.ntfs = CLEAN_NTFS
        self.journals = []
        # OpenTofu makes the files guest (VMID 2023) on its first apply.
        self.files_ct = {"exists": False, "status": "running", "mps": {}, "reboots": 0}
        # nb-legacy-copy: its records, the runs started, polls left per unit, and whether the next copy fails.
        self.copies = {}
        self.copy_runs = []
        self.copy_active = {}
        self.copy_fails = False
        # Old volumes of moved copies (nb-legacy-copy moved), volumes freed, storage disks made.
        self.moved = []
        self.freed = []
        self.storage_disks = {}
        # Game servers, by VMID: their admins and what nb-game typed on each
        # console. no_such_player: names the games do not know.
        self.game_servers = {}
        # Terraria's game.json names no list of admins, so nb-game admins fails there.
        self.no_admin_list = {"2026"}
        self.no_such_player = set()
        # VMs as /cluster/resources lists them, for retiring CI clones.
        self.vms = []
        self.isos = []
        # NVIDIA's driver: each card's device minor, and cards it does not list.
        self.gpu_minors = {}
        self.unlisted_gpus = set()
        # The inference container (VMID 2020): its devN entries, memory limits set, restarts.
        self.inference_ct = {"devs": {}, "status": "running", "memory": [], "restarts": 0}
        # Containers that were given step-ca's root.
        self.trusted = []
        # The Jellyfin guest (VMID 2024), which OpenTofu makes, and the host's
        # render nodes by PCI address. nb-jellyfin's runs.
        self.media_ct = {"exists": False, "status": "running", "mps": {}, "devs": {}, "restarts": 0}
        self.torrents_asked = []
        self.torrents_ct = {"exists": False, "status": "running", "mps": {}, "restarts": 0, "memory": []}
        self.render_nodes = {"0000:00:02.0": "/dev/dri/renderD128"}
        self.jellyfin = []
        # nb-forgejo-owner's runs, and the keys given to the workspace, with what each read on stdin.
        self.forgejo_owner = []
        self.workspace_keys = []
        # Each machine's digests of its playbooks' last good runs (applied.py),
        # by machine ("host", a VMID, or a VM's address) and playbook. Kept
        # out of self.calls, which then reads as the work itself.
        self.marks = {}
        # Guests tls-cert.yml gave a certificate, by VMID, and those whose ran out since.
        self.certs = set()
        self.expired = set()
        # nb-power: the on-demand guests that run, those it started for
        # setup, and what the host really has free for one more.
        self.power_on = set()
        self.power_started = []
        self.power_room = 2
        # Guests' root disks as `pct config` or `qm config` list them, by
        # VMID: (config key, GiB, running); none is read as no disk known.
        self.root_disks = {}
        self.grown_inside = []
        # The desktop (VMID 2029): what nb-power status says (None: it does
        # not answer), whether the card's holder is in use now, the guests
        # nb-power stop was told to stop, and the qm set calls for its USB.
        self.power_status = None
        self.card_busy = False
        self.power_stopped = []
        self.usb_set = []

    def mark(self, machine, command):
        """apply's reads and writes of the marks on one machine."""
        marks = self.marks.setdefault(machine, {})
        if command.startswith("test -d "):
            return 0 if marks else 1, ""
        if command.startswith("cat "):
            return 0, marks.get(command.split()[1].rsplit("/", 1)[1], "") + "\n"
        if command.startswith("rm -f "):
            marks.pop(command.split()[2].rsplit("/", 1)[1], None)
            return 0, ""
        _, digest, _, path = command.split(" && ")[1].split()
        marks[path.rsplit("/", 1)[1]] = digest
        return 0, ""

    def host(self, command, stdin=None, timeout=900):
        if command.startswith("pct exec ") and "openssl x509 -checkend 3600" in command:
            vmid = int(command.split()[2])
            return 0, "valid\n" if vmid in self.certs - self.expired else "", ""
        if applied.DIR in command:
            if command.startswith("pct exec "):
                vmid, inner = command.split()[2], shlex.split(command)[6]
                return (*self.mark(int(vmid), inner), "")
            return (*self.mark("host", command), "")
        if apply.LOOK in command:
            # The release stage asks each guest once; these are on today's.
            return 0, guest_exec("trixie\n") if "qm guest exec " in command else "trixie\n", ""
        self.calls.append(("host", command))
        if command.startswith("for v in ") and "/etc/pve/lxc/$v.conf" in command:
            return 0, "".join(f"{v}\n" for v in self.there), ""
        if command.startswith(power.COMMAND + " "):
            return self.nb_power(shlex.split(command)[1:])
        if command == "uname -r":
            return 0, "6.12.40-1-pve\n", ""
        if command == apply.CLUSTER_VMS:
            return 0, json.dumps(self.vms), ""
        if direct.ROUTER_STATE in command:
            if self.portmap is None:
                return 0, guest_exec("", 1, f"cat: {direct.ROUTER_STATE}: No such file or directory\n"), ""
            return 0, guest_exec(f"{json.dumps(self.portmap)}\n{ROUTER_CLOCK}\n"), ""
        if "qm guest exec " in command and "growpart" in command:
            self.grown_inside.append(int(command.split("qm guest exec ")[1].split()[0]))
            return 0, guest_exec(""), ""
        if "qm guest exec " in command:
            vmid = int(command.split("qm guest exec ")[1].split()[0])
            key = self.agent_keys.get(vmid)
            return 0, json.dumps({"exitcode": 0, "exited": 1, "out-data": f"{key} root@guest\n"}) if key else "", ""
        if command.startswith("qm stop ") and "qm destroy " in command:
            vmid = int(command.split()[2])
            self.vms = [vm for vm in self.vms if vm["vmid"] != vmid]
            return 0, "", ""
        if command.startswith((apply.COPY, "systemd-run ", "systemctl is-active nb-legacy-copy-", "journalctl -q -u nb-legacy-copy-")):
            return self.copy(command)
        if command == f"ls -1 {ci.TEXTFILE_DIR} 2>/dev/null || true":
            return 0, "".join(f"{path.rsplit('/', 1)[1]}\n" for path in sorted(self.files) if path.startswith(ci.TEXTFILE_DIR + "/")), ""
        if command.startswith(f"rm -f -- {ci.TEXTFILE_DIR}/"):
            for path in shlex.split(command)[3:]:
                self.files.pop(path, None)
            return 0, "", ""
        if "if cmp -s" in command:
            path = command.split('if cmp -s "$t" ')[1].split(";")[0]
            if self.files.get(path) == stdin:
                return 0, "same\n", ""
            self.files[path] = stdin
            return 0, "changed\n", ""
        if command == "pveum user token list root@pam --output-format json":
            return 0, json.dumps([{"tokenid": t} for t in self.tokens]), ""
        if command.startswith("pveum user token add root@pam nullbill"):
            self.tokens.append("nullbill")
            return 0, json.dumps({"full-tokenid": "root@pam!nullbill", "value": f"uuid-{len(self.calls)}"}), ""
        if command == "pveum user token remove root@pam nullbill":
            self.tokens.remove("nullbill")
            return 0, "", ""
        answers = {
            "cat /root/.ssh/authorized_keys": "ssh-ed25519 AAAAexample nullbill@nullbill\n# comment\n",
            "cat /etc/pve/pve-root-ca.pem": "-----BEGIN CERTIFICATE-----\nexample\n-----END CERTIFICATE-----\n",
            "hostname": "pve\n",
        }
        if command in answers:
            return 0, answers[command], ""
        if command == apply.ISO_LIST:
            return 0, "".join(f"Volid Format Type Size VMID\n{v} iso iso 5819484160\n" for v in self.isos), ""
        if command == lan.ARMED:
            return 0, ("armed" if self.revert == "armed" else "gone") + "\n", ""
        if command == lan.arm_command():
            self.revert = "armed"
            return 0, "", ""
        if command.startswith(lan.DISARM):
            self.revert = None
            return 0, "", ""
        if command == lan.KEEP_CLOSED:
            kept, self.revert = self.revert == "armed", None
            return 0, "closed\n" if kept else "reopened\n", ""
        if command == "cat /etc/ssh/ssh_host_ed25519_key.pub":
            return 0, "ssh-ed25519 AAAAhostkey root@pve\n", ""
        if command.startswith(f"set -e; f={hostroot.KEYS}; "):
            self.agent_root.append(command)
            return 0, "", ""
        if command.startswith(("systemctl ", "mkdir -p ")):
            return 0, "", ""
        if command.startswith("rm -f "):
            self.files.pop(command.split()[2], None)
            return 0, "", ""
        if probe.NTFS_CHECK in command:
            return 0, self.ntfs, ""
        if command.startswith(apply.LEGACY) or command.startswith(("findmnt ", "pct status 2023", "pct shutdown 2023", "pct start 2023")):
            return self.kept(command)
        if command.startswith(("pct reboot 2023", "pct set 2023 ")) or command == "pct config 2023":
            return self.kept(command)
        if command.startswith("awk '/^Device Minor:/"):
            pci = command.split("/proc/driver/nvidia/gpus/")[1].split("/")[0]
            if pci in self.unlisted_gpus:
                return 0, "", ""
            return 0, f"{self.gpu_minors.setdefault(pci, len(self.gpu_minors))}\n", ""
        if command.split()[:3] in (["pct", c, "2020"] for c in ("config", "set", "status", "reboot", "start", "shutdown")):
            return self.inference(command)
        if command.split()[:3] in (["pct", c, "2024"] for c in ("config", "set", "status", "reboot", "start", "shutdown")):
            return self.media(command)
        if command.split()[:3] in (["pct", c, "2028"] for c in ("config", "set", "status", "reboot", "start", "shutdown")):
            return self.downloads(command)
        if command.startswith("readlink -e /dev/dri/by-path/pci-"):
            pci = command.split("pci-", 1)[1].split("-render")[0]
            return 0, self.render_nodes.get(pci, "") + "\n", ""
        if command.startswith("pct config "):
            return 0, "hostname: nullbill\n" + "".join(f"net{n}: {v}\n" for n, v in sorted(self.nets.items())), ""
        if command.startswith("pct set 2002 --net1 "):
            self.nets[1] = shlex.split(command)[4]
            return 0, "", ""
        if command.startswith("cat ") and command.endswith(" 2>/dev/null || true"):
            return 0, self.files.get(command.split()[1], ""), ""
        if command.startswith("bash -c ") and "qm status" in command:
            self.timeouts.append(timeout)
            return 0, "", ""
        if command.startswith(apply.DISKS_LOOK):
            out = ""
            for item in command.split(" for v in ")[1].split("; do ")[0].split():
                vmid = int(item.split(":")[0])
                out += f"== {vmid}\n"
                if vmid in self.root_disks:
                    key, size, running = self.root_disks[vmid]
                    out += f"{key}: local-lvm:vm-{vmid}-disk-0,size={size}G\nstatus: {'running' if running else 'stopped'}\n"
            return 0, out, ""
        if command.startswith(("pct resize ", "qm disk resize ")) and not command.startswith("qm disk resize 2015 virtio1 "):
            words = command.split()
            vmid, key, size = (int(words[2]), words[3], words[4]) if words[0] == "pct" else (int(words[3]), words[4], words[5])
            assert self.root_disks[vmid][0] == key
            self.root_disks[vmid] = (key, int(size.removesuffix("G")), self.root_disks[vmid][2])
            return 0, "", ""
        if command.startswith("qm config 2015 ") and self.datastore:
            storage, size = self.datastore
            return 0, f"name: pbs\nvirtio1: {storage}:vm-2015-disk-1,backup=0,serial=nb-backups,size={size}G\n", ""
        if command.startswith("qm disk move 2015 virtio1 "):
            self.timeouts.append(timeout)
            self.datastore = (shlex.split(command)[5], self.datastore[1])
            return 0, "", ""
        if command.startswith("qm disk resize 2015 virtio1 "):
            self.datastore = (self.datastore[0], int(command.split()[5].removesuffix("G")))
            return 0, "", ""
        if command.startswith("qm config "):
            vmid = command.split()[2]
            disk = self.root_disks.get(int(vmid))
            disk_line = f"{disk[0]}: local-lvm:base-{vmid}-disk-0,size={disk[1]}G\n" if disk else ""
            return 0, ("template: 1\n" if vmid in self.templates else "name: x\n") + disk_line, ""
        if command.startswith("qm set 2029 "):
            self.usb_set.append(shlex.split(command)[3:])
            return 0, "", ""
        if command.startswith("qm shutdown "):
            self.templates.add(command.split()[2])
            return 0, "", ""
        if command.startswith(("qm status ", "timeout 600 bash -c ")):
            return 0, "", ""
        if command.startswith(apply.STORAGE_DISK + " "):
            _, disk, wipe, name = shlex.split(command)
            made = disk not in self.storage_disks
            self.storage_disks[disk] = (wipe, name)
            return 0, "made\n" if made else "kept\n", ""
        if command.startswith(apply.PVESM_FREE + " "):
            self.freed.append(shlex.split(command)[2])
            return 0, "", ""
        if command.startswith("/usr/local/sbin/nb-backup-disk "):
            made = self.backup_disk is None
            self.backup_disk = shlex.split(command)[1:]
            return 0, "made\n" if made else "kept\n", ""
        if command.startswith("pvesh get /nodes/localhost/storage/nb-pbs/content "):
            return 0, json.dumps([{"vmid": v} for v in sorted(self.backed_up)]), ""
        if command.startswith("vzdump "):
            self.timeouts.append(timeout)
            self.backed_up |= {int(a) for a in shlex.split(command)[1:] if a.isdigit()}
            return 0, "", ""
        if command == backups.METRICS:
            return 0, "14 guests, 14 with a backup\n", ""
        if "proxmox-backup-client key create --kdf none" in command:
            return 0, json.dumps({"kdf": None, "data": f"key-{len(self.calls)}"}) + "\n", ""
        if command.startswith("pct exec "):
            return self.guest(shlex.split(command)[2], shlex.split(command)[4:], stdin)
        return 127, "", f"fake host: unexpected {command}"

    def nb_power(self, argv):
        """nb-power for apply: ensure starts what is off, making room with
        what it started before; setup end stops those again."""
        if argv == ["status", "--json"]:
            return (0, json.dumps(self.power_status), "") if self.power_status else (1, "", "")
        if argv[0] == "stop":
            self.power_stopped.append(argv[1:])
            self.power_on.discard(argv[1])
            if argv[1] in self.power_started:
                self.power_started.remove(argv[1])
            return 0, f"stopped {argv[1]}\n", ""
        if argv == ["setup", "end"]:
            said = "".join(f"{name} is off again, as it was before setup\n" for name in self.power_started)
            self.power_on -= set(self.power_started)
            self.power_started = []
            return 0, said, ""
        assert argv[0] == "ensure"
        if "desktop" in argv[1:] and "desktop" not in self.power_on and self.card_busy:
            return power.GPU_BUSY, "", "nb-power: the graphics card is in use: Local AI models answered a request 2 minutes ago\n"
        said = ""
        new = [name for name in argv[1:] if name not in self.power_on]
        if len(new) > self.power_room:
            return (
                1,
                "",
                f"nb-power: setup has to start {' and '.join(new)} to configure it, and the host has 100 MiB really free; stop one\n",
            )
        for name in new:
            while len(self.power_on) >= self.power_room:
                gone = next(n for n in self.power_started if n not in argv[1:])
                self.power_started.remove(gone)
                self.power_on.discard(gone)
                said += f"stopped {gone}\n"
            self.power_on.add(name)
            self.power_started.append(name)
            said += f"started {name}\n"
        return 0, said, ""

    def copy(self, command):
        """nb-legacy-copy, run as a transient unit that stays active for two polls."""
        argv = shlex.split(command)
        if command == f"{apply.COPY} list":
            return 0, "".join(line + "\n" for _, line in sorted(self.copies.items())), ""
        if command == f"{apply.COPY} moved":
            return 0, "".join(f"{n} {v}\n" for n, v in self.moved), ""
        if argv[:2] == [apply.COPY, "forget"]:
            self.moved = [(n, v) for n, v in self.moved if v != argv[2]]
            return 0, "", ""
        if argv[0] == "systemd-run":
            unit = argv[1].removeprefix("--unit=")
            assert self.files_ct["status"] != "running" or not self.files_ct["exists"], "the files guest runs during a copy"
            what, *args = argv[argv.index(apply.COPY) + 1 :]
            self.copy_runs.append((unit, what, *args) if what == "move" else (unit, *args))
            self.copy_active[unit] = 2
            return 0, "", ""
        unit = argv[2]
        if argv[:2] == ["systemctl", "is-active"]:
            if self.copy_active.get(unit, 0) == 0:
                return 0, "inactive\n", ""  # the command ends in || true
            self.copy_active[unit] -= 1
            if self.copy_active[unit] == 0 and not self.copy_fails:
                run = [r for r in self.copy_runs if r[0] == unit][-1]
                if run[1] == "move":
                    _, _, name, old, storage, vmid = run
                    fields = self.copies[name].split()
                    fields[1] = f"{storage}:vm-{vmid}-disk-0"
                    self.copies[name] = " ".join(fields)
                    self.moved.append((name, old))
                else:
                    n = len(self.copies)
                    self.copies[run[1]] = f"{run[1]} {run[2]}:vm-{run[3]}-disk-{n} {run[4]} 1200 107374182400 {run[5]}"
            return 0, "active\n", ""
        if self.copy_fails:
            return 0, "nb-legacy-copy: the copy differs: missing ['IMG_7.jpg']\n", ""
        return 0, "nb-legacy-copy: 51200 MiB copied\n", ""

    def inference(self, command):
        """pct for the inference container (VMID 2020)."""
        argv = shlex.split(command)
        ct = self.inference_ct
        if argv[1] == "config":
            return 0, "hostname: inference\n" + "".join(f"dev{n}: {v}\n" for n, v in sorted(ct["devs"].items())), ""
        if argv[1] == "status":
            return 0, f"status: {ct['status']}\n", ""
        if argv[1] in ("start", "reboot"):
            ct["status"] = "running"
            ct["restarts"] += 1
            return 0, "", ""
        if argv[1] == "shutdown":
            ct["status"] = "stopped"
            return 0, "", ""
        args = argv[3:]
        for flag, value in zip(args[::2], args[1::2], strict=True):
            if flag == "--delete":
                for key in value.split(","):
                    del ct["devs"][int(key.removeprefix("dev"))]
            elif flag == "--memory":
                ct["memory"].append(int(value))
            else:
                ct["devs"][int(flag.removeprefix("--dev"))] = value
        return 0, "", ""

    def media(self, command):
        """pct for the Jellyfin guest (VMID 2024)."""
        argv = shlex.split(command)
        ct = self.media_ct
        if argv[1] == "config":
            if not ct["exists"]:
                return 2, "", "Configuration file 'nodes/pve/lxc/2024.conf' does not exist\n"
            lines = [f"{k}: {v}" for k, v in sorted(ct["mps"].items())] + [f"dev{n}: {v}" for n, v in sorted(ct["devs"].items())]
            return 0, "hostname: jellyfin\n" + "".join(line + "\n" for line in lines), ""
        if argv[1] == "status":
            return 0, f"status: {ct['status']}\n", ""
        if argv[1] in ("start", "reboot"):
            ct["status"] = "running"
            ct["restarts"] += 1
            return 0, "", ""
        if argv[1] == "shutdown":
            ct["status"] = "stopped"
            return 0, "", ""
        args = argv[3:]
        for flag, value in zip(args[::2], args[1::2], strict=True):
            if flag == "--delete":
                for key in value.split(","):
                    if key.startswith("mp"):
                        assert ct["status"] == "stopped", "mount points change only while the Jellyfin guest is stopped"
                        del ct["mps"][key]
                    else:
                        del ct["devs"][int(key.removeprefix("dev"))]
            elif flag.startswith("--mp"):
                assert ct["status"] == "stopped", "mount points change only while the Jellyfin guest is stopped"
                ct["mps"][flag[2:]] = value
            else:
                ct["devs"][int(flag.removeprefix("--dev"))] = value
        return 0, "", ""

    def downloads(self, command):
        """pct for the download client's guest (VMID 2028)."""
        argv = shlex.split(command)
        ct = self.torrents_ct
        if argv[1] == "config":
            if not ct["exists"]:
                return 2, "", "Configuration file 'nodes/pve/lxc/2028.conf' does not exist\n"
            return 0, "hostname: qbittorrent\n" + "".join(f"{k}: {v}\n" for k, v in sorted(ct["mps"].items())), ""
        if argv[1] == "status":
            return 0, f"status: {ct['status']}\n", ""
        if argv[1] in ("start", "reboot"):
            ct["status"] = "running"
            ct["restarts"] += 1
            return 0, "", ""
        if argv[1] == "shutdown":
            ct["status"] = "stopped"
            return 0, "", ""
        args = argv[3:]
        for flag, value in zip(args[::2], args[1::2], strict=True):
            if flag == "--memory":
                # Lent while the role builds qBittorrent, then given back.
                ct["memory"].append(int(value))
                continue
            assert ct["status"] == "stopped", "mount points change only while the download client's guest is stopped"
            if flag == "--delete":
                for key in value.split(","):
                    del ct["mps"][key]
            else:
                ct["mps"][flag[2:]] = value
        return 0, "", ""

    def kept(self, command):
        """nb-legacy-disk, findmnt and pct for the files guest (VMID 2023)."""
        argv = shlex.split(command)
        if command.startswith(f"{apply.LEGACY} list"):
            return 0, "".join(f"{n} {' '.join(v)}\n" for n, v in sorted(self.legacy.items())), ""
        if argv[:2] == [apply.LEGACY, "mount"]:
            _, _, disk, n, uuid, fstype, mode, name, uid, gid, *journal = argv
            assert (uid, gid) == ("101000", "101000")
            want = (uuid, mode, fstype, "mounted")
            known = self.legacy.get(name) == want
            self.legacy[name] = want
            self.journals += journal if not known else []
            return 0, "kept\n" if known else "discarded\nmounted\n" if journal else "mounted\n", ""
        if argv[:2] == [apply.LEGACY, "unmount"]:
            self.legacy.pop(argv[2], None)
            return 0, "removed\n", ""
        if argv[0] == "findmnt":
            return 0, json.dumps({"filesystems": [{"used": 3000000000000, "size": 4000000000000}]}), ""
        if command == "pct status 2023":
            return 0, f"status: {self.files_ct['status']}\n", ""
        if argv[:2] == ["pct", "shutdown"]:
            self.files_ct["status"] = "stopped"
            return 0, "", ""
        if argv[:2] == ["pct", "start"]:
            self.files_ct["status"] = "running"
            return 0, "", ""
        if argv[:2] == ["pct", "reboot"]:
            self.files_ct["reboots"] += 1
            return 0, "", ""
        if command == "pct config 2023":
            if not self.files_ct["exists"]:
                return 2, "", "Configuration file 'nodes/pve/lxc/2023.conf' does not exist\n"
            return 0, "hostname: files\n" + "".join(f"{k}: {v}\n" for k, v in sorted(self.files_ct["mps"].items())), ""
        if argv[:3] == ["pct", "set", "2023"]:
            assert self.files_ct["status"] == "stopped", "mount points change only while the files guest is stopped"
            args = argv[3:]
            for flag, value in zip(args[::2], args[1::2], strict=True):
                if flag == "--delete":
                    for key in value.split(","):
                        old = self.files_ct["mps"].pop(key)
                        if key.startswith("unused"):
                            self.freed.append(old)
                else:
                    # PVE keeps a replaced volume as unusedN; a bind mount it just drops.
                    old = self.files_ct["mps"].get(flag[2:], "").split(",")[0]
                    if old and not old.startswith("/") and old != value.split(",")[0]:
                        n = min(i for i in range(256) if f"unused{i}" not in self.files_ct["mps"])
                        self.files_ct["mps"][f"unused{n}"] = old
                    self.files_ct["mps"][flag[2:]] = value
            return 0, "", ""
        return 127, "", f"fake host: unexpected {command}"

    def guest(self, vmid, argv, stdin=None):
        """Containers, reached with pct exec: step-ca answers for its CA."""
        if argv[0] == apply.NB_FORGEJO_OWNER:
            self.forgejo_owner.append((argv[1:], stdin))
            return 0, "changed\n" if len(self.forgejo_owner) == 1 else "same\n", ""
        if argv == ["sh", "-c", "cat /etc/forgejo/owner-password 2>/dev/null || true"]:
            return 0, "owner-password\n", ""
        if argv[:2] == ["python3", "-c"] and argv[2] == apply.OWNER_KEYS:
            self.workspace_keys.append((vmid, stdin))
            return 0, "changed\n", ""
        if argv == ["sh", "-c", "systemctl stop nb-dispatcher 2>/dev/null || true"]:
            self.dispatcher_stopped = True
            return 0, "", ""
        if argv[:2] == ["sh", "-c"] and "update-ca-certificates" in argv[2]:
            self.trusted.append(vmid)
            return 0, "", ""
        if vmid == "2002" and argv[:2] == ["sh", "-c"]:
            self.nullbill.append(argv[2])
            return 0, "", ""
        if argv == ["cat", "/etc/step-ca/certs/root_ca.crt"]:
            return 0, "-----BEGIN CERTIFICATE-----\nroot\n-----END CERTIFICATE-----\n", ""
        if argv[:5] == ["env", "STEPPATH=/etc/step-ca", "step", "ca", "token"]:
            return 0, f"token-for-{argv[5]}\n", ""
        if argv in (["cat", "/etc/grafana/admin-password"], ["cat", "/etc/forgejo/admin-password"]):
            return 0, f"password-of-{vmid}\n", ""
        if argv == ["cat", "/home/agent/.ssh/nb-host.pub"]:
            return 0, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIagent nullbill-agent-root\n", ""
        if argv == ["cat", "/etc/step-ca/secrets/agent-password"]:
            return 0, "agent-password\n", ""
        if argv == ["cat", "/etc/step-ca/certs/ssh_user_ca_key.pub"]:
            return 0, "ecdsa-sha2-nistp256 AAAAuserca\n", ""
        if argv[:5] == ["/usr/local/sbin/nb-forgejo", "admin", "user", "generate-access-token", "--username"]:
            return 0, f"forgejo-token-{argv[7]}\n", ""
        if vmid == "2024" and argv[0] == apply.NB_JELLYFIN:
            self.jellyfin.append(argv[1:])
            first = argv[1] == "setup" and sum(a[0] == "setup" for a in self.jellyfin) == 1
            return 0, ("changed\n" if first or argv[1] == "encoding" else "same\n") if argv[1] != "wait" else "", ""
        if vmid == "2024" and argv == ["cat", "/etc/nullbill/jellyfin-admin-password"]:
            return 0, "jellyfin-password\n", ""
        if vmid == "2028" and argv[0] == torrents.NB_TORRENTS:
            self.torrents_asked.append(argv[1:])
            if argv[1:] == ["paths"]:
                return 0, "inside\n", ""
            return 0, "changed\n" if argv[1:] == ["settings"] and self.torrents_asked.count(["settings"]) == 1 else "", ""
        if argv[0] == games.NB_GAME:
            server = self.game_servers.setdefault(vmid, {"admins": [], "typed": [], "asked": []})
            server["asked"].append(argv[1])
            if argv[1] == "admins" and vmid in self.no_admin_list:
                return 1, "", "nb-game: no list of admins: 'admins'\n"
            if argv[1] == "admins":
                return 0, "".join(f"{name}\n" for name in sorted(server["admins"])), ""
            if argv[1] == "console":
                server["typed"].append(argv[2])
                if argv[2].split()[-1] not in self.no_such_player:
                    server["admins"].append(argv[2].split()[-1].lower())
            return 0, "", ""
        if argv == ["tailscale", "status", "--json"]:
            addrs = self.offered.pop(0) if len(self.offered) > 1 else self.offered[0]
            return 0, tailscale_status(addrs, self.tailnet), ""
        return 127, "", f"fake guest {vmid}: unexpected {argv}"

    def local(self, argv, cwd, env, capture=False):
        if argv[0] == "ssh" and applied.DIR in argv[-1]:
            return self.mark(argv[-2].split("@")[1], shlex.split(argv[-1])[3])
        self.calls.append(("local", argv, cwd))
        self.envs.append(env)
        if argv[0] == "openssl":
            return self.openssl(argv[1:], cwd)
        if argv[0] == "ssh":
            return self.vm(argv[-2], argv[-1])
        if argv[:2] == ["tofu", "plan"]:
            self.replacing = any(a.startswith("-replace=") for a in argv)
        if argv[:2] == ["tofu", "show"]:
            return 0, json.dumps({"format_version": "1.2", "resource_changes": self.tofu_changes})
        if argv[:2] == ["tofu", "apply"] and not any(a.startswith("-target=") for a in argv):
            self.files_ct["exists"] = True
            self.media_ct["exists"] = True
            self.torrents_ct["exists"] = True
            if self.replacing:
                self.templates.clear()  # OpenTofu made a fresh, plain VM
        for start, left in self.flaky.items():
            line = " ".join(argv)
            if left and (line == start[:-1] if start.endswith("$") else line.startswith(start)):
                self.flaky[start] = left - 1
                return 1, ""
        return (2 if argv[:2] == self.fail_local else 0), ("secret-token" if capture else "")

    def vm(self, login, command):
        """VMs, reached over SSH from the controller: PBS answers for its token."""
        if login == "nullbill@10.42.11.29" and command in (desktop.PREPARE, desktop.first_install()):
            return 0, ""
        if login != "nullbill@10.42.1.15":
            return 255, ""
        answers = {
            "sudo cat /root/nullbill/pbs-token.json": '{"tokenid": "nb-pve@pbs!pve", "value": "pbs-token-secret"}',
            "sudo proxmox-backup-manager cert info": f"Subject: CN=pbs\nFingerprint (sha256): {self.pbs_fingerprint}\n",
        }
        return (0, answers[command]) if command in answers else (255, "")

    def openssl(self, args, cwd):
        """Writes what -keyout and -out name; -checkend passes while self.fresh."""
        if "-checkend" in args:
            return (0 if self.fresh else 1), ""
        for flag in ("-keyout", "-out"):
            if flag in args:
                name = args[args.index(flag) + 1]
                (cwd / name).write_text(f"{flag[1:]} {name} #{len(self.calls)}\n")
        return 0, ""

    def playbook(self, playbook, hosts, variables):
        self.calls.append(("playbook", playbook, hosts, variables))
        if playbook == self.fail_playbook:
            return 2
        if playbook == "tls-cert.yml":
            self.certs |= {h["proxmox_vmid"] for h in hosts.values()}
            self.expired -= {h["proxmox_vmid"] for h in hosts.values()}
        if playbook == "vpn.yml" and variables["vpn_auth_key"].startswith("tskey-auth-"):
            self.tailnet = "Running"
        return 0


@pytest.fixture
def ctx(facts, tmp_path):
    def make(fixture="mid", reach=None, config=None, probed=None, **kw):
        model = build_model(config or fixture_config(fixture))
        plan = build_plan(model, probed or facts(fixture))
        files = render_all(plan, model)
        return Context(plan, model, tmp_path, TARGET, reach or FakeReach(), Secrets(MemoryCodec()), files, **kw)

    return make


def test_secrets_are_made_once_and_saved_before_use():
    codec = MemoryCodec()
    secrets = Secrets(codec)
    first = secrets.ensure("forgejo_db_password")
    assert len(first) >= 40 and codec.data == {"forgejo_db_password": first}
    assert Secrets(codec).ensure("forgejo_db_password") == first
    assert codec.saves == 1
    secrets.set("forgejo_db_password", first)
    assert codec.saves == 1


def test_a_secret_the_page_saves_during_a_run_survives_the_run():
    """A run reads the secrets at its start and makes more for minutes."""
    codec = MemoryCodec()
    run, page = Secrets(codec), Secrets(codec)
    held = run.data
    page.set("healthchecks_url", "https://hc.example.internal/x")
    page.ensure("ntfy_topic", lambda: "the page's")
    run.set("forgejo_db_password", "made")
    assert run.ensure("ntfy_topic", lambda: "the run's") == "the page's"
    run.drop("forgejo_db_password")
    assert codec.data == {"healthchecks_url": "https://hc.example.internal/x", "ntfy_topic": "the page's"} == run.data
    # A Context handed the mapping on (the preview) sees the same.
    assert held is run.data


def test_missing_owner_secret_names_the_file():
    with pytest.raises(NullBillError, match="anthropic_api_key.*secrets.sops.yaml"):
        Secrets(MemoryCodec()).get("anthropic_api_key")


def test_containers_are_reached_through_the_host_and_vms_by_jump(ctx):
    c = ctx()
    host = {"ansible_host": "pve.internal", "ansible_user": "root", "ansible_python_interpreter": "/usr/bin/python3"}
    assert connection(c, None) == host
    forgejo = connection(c, "forgejo")
    assert forgejo["ansible_connection"] == "nb_pct"
    assert (forgejo["ansible_host"], forgejo["proxmox_vmid"]) == ("pve.internal", 2017)
    pbs = connection(c, "pbs")
    assert (pbs["ansible_host"], pbs["ansible_user"], pbs["ansible_become"]) == ("10.42.1.15", "nullbill", True)
    assert f"-o ProxyJump={TARGET} " in pbs["ansible_ssh_common_args"]
    assert f"UserKnownHostsFile={c.home / 'known_hosts'}" in pbs["ansible_ssh_common_args"]
    assert connection(c, "router")["ansible_host"] == "10.42.1.1"


def test_host_stage_runs_the_baseline_then_installs_the_lan_open_firewall(ctx):
    c = ctx()
    apply.stage_host(c)
    reach = c.reach
    assert reach.calls[0][:2] == ("playbook", "host-baseline.yml")
    # Guests reach the API by its mgmt name and address; its certificate names both.
    assert reach.calls[0][3] == {
        "host_baseline_api_name": "pve.nullbill.internal",
        "host_baseline_api_address": "10.42.1.254",
        # ntfs-3g only when the plan keeps an NTFS disk.
        "host_baseline_ntfs": False,
        # Nothing runs on demand, so nb-power has no rules.
        "host_baseline_power": '{\n  "groups": {},\n  "headroom_mib": 0\n}\n',
        # What the host watches of the way in, and no phone to tell yet.
        "host_baseline_lifeline": lifeline.render(c.plan, c.model),
        "host_baseline_ntfy_url": "",
    }
    assert reach.calls[0][2] == {"pve": connection(c, None)}
    expected = {f"/etc/pve/firewall/{rel.removeprefix('firewall/')}" for rel in c.files if rel.startswith("firewall/")}
    expected -= {"/etc/pve/firewall/cluster-lan-open.fw", "/etc/pve/firewall/host.fw"}
    # PVE reads the host's rules from the node's own directory only.
    expected.add("/etc/pve/local/host.fw")
    # The open variant, kept on the host for the timer that undoes a close.
    expected.add(lan.SAVED_OPEN)
    # The unit that opens the LAN at boot after a restart during a close.
    expected.add(f"/etc/systemd/system/{lan.BOOT_UNIT}")
    assert set(reach.files) == expected
    assert reach.files["/etc/pve/local/host.fw"] == c.files["firewall/host.fw"]
    assert reach.files["/etc/pve/firewall/cluster.fw"] == c.files["firewall/cluster-lan-open.fw"]
    assert reach.files["/etc/pve/firewall/2017.fw"] == c.files["firewall/2017.fw"]


def test_the_host_tells_the_owners_phone_at_the_same_topic_as_the_alerts(ctx):
    c = ctx()
    c.secrets.data["ntfy_topic"] = "nullbill-notarealtopic"
    assert host_inputs(c)["host_baseline_ntfy_url"] == "https://ntfy.sh/nullbill-notarealtopic"


def test_router_stage_hands_the_router_its_rendered_files(ctx):
    c = ctx("small")
    apply.stage_router(c)
    (kind, playbook, hosts, variables), *rest = c.reach.calls
    assert (kind, playbook, rest) == ("playbook", "router.yml", [])
    assert hosts == {"router": connection(c, "router")}
    files = variables["router_files"]
    assert files["/etc/nftables.conf"] == c.files["router/etc/nftables.conf"]
    assert set(files) == {"/" + rel.removeprefix("router/") for rel in c.files if rel.startswith("router/")}


def test_proxy_stage_hands_squid_its_config(ctx):
    c = ctx("small")
    apply.stage_proxy(c)
    (_, playbook, hosts, variables), *rest = c.reach.calls
    assert (playbook, list(hosts), rest) == ("egress-proxy.yml", ["egress-proxy"], [])
    assert variables == {"egress_proxy_files": {"/etc/squid/squid.conf": c.files["egress-proxy/etc/squid/squid.conf"]}}


def test_updates_stage_sets_up_every_linux_guest_once(ctx):
    c = ctx("large")
    apply.stage_updates(c)
    (_, playbook, hosts, variables), *rest = c.reach.calls
    assert (playbook, variables, rest) == ("updates.yml", {}, [])
    # Pool clones are short-lived and Windows has no apt; the installed
    # NullBill container is a guest like any other.
    assert "linux-runner" not in hosts and "windows-dev" not in hosts and "windows-runner" not in hosts
    assert {"router", "nullbill", "egress-proxy", "workspace"} <= set(hosts)
    proxy = "http://10.42.2.10:3128"
    assert hosts["nullbill"]["updates_apt_proxy"] == proxy  # mgmt: proxied
    assert hosts["forgejo"]["updates_apt_proxy"] == ""  # services: direct
    assert hosts["router"]["updates_apt_proxy"] == ""  # its own uplink
    assert hosts["forgejo"]["updates_auto_reboot"] and hosts["forgejo"]["updates_reboot_time"] == "04:30"
    assert not hosts["workspace"]["updates_auto_reboot"]  # agents' long jobs
    assert hosts["forgejo"]["ansible_connection"] == "nb_pct"


def ran(c, playbook):
    """The machines each run of playbook went to, in order."""
    return [sorted(call[2]) for call in c.reach.calls if call[:2] == ("playbook", playbook)]


def test_a_rerun_leaves_out_each_machine_whose_inputs_are_unchanged(ctx):
    c = ctx("large")
    apply.stage_updates(c)
    everyone = ran(c, "updates.yml")[0]
    assert len(everyone) > 5
    # Each machine holds a digest of its run, which names no secret.
    marks = c.reach.marks
    assert len({m["updates.yml"] for m in marks.values() if "updates.yml" in m}) == len(everyone)

    c.reach.calls.clear()
    apply.stage_updates(c)
    assert ran(c, "updates.yml") == []
    assert "updates: updates.yml on forgejo is unchanged since its last run" in c.log

    # A guest OpenTofu made afresh has no marks, and one whose settings
    # change runs again; the others stay left out.
    del marks[c.bare["guests"]["forgejo"]["vmid"]]
    c.plan["updates"]["owner_reboots"] = [*c.bare["updates"]["owner_reboots"], "postgres"]
    c.reach.calls.clear()
    apply.stage_updates(c)
    assert ran(c, "updates.yml") == [["forgejo", "postgres"]]


def test_a_full_run_or_one_after_failed_checks_runs_everything_and_failure_leaves_no_mark(ctx):
    c = ctx("small")
    apply.stage_postgres(c)
    c.reach.calls.clear()
    apply.stage_postgres(c)
    assert ran(c, "postgres.yml") == []

    c.full = True
    apply.stage_postgres(c)
    assert ran(c, "postgres.yml") == [["postgres"]]

    c.full = False
    c.reach.calls.clear()
    (c.home / apply.FULL_NEXT).touch()
    apply.stage_postgres(c)
    assert ran(c, "postgres.yml") == [["postgres"]]
    (c.home / apply.FULL_NEXT).unlink()

    # A run that fails takes the old mark with it, so the next one runs whole.
    vmid = c.bare["guests"]["postgres"]["vmid"]
    c.reach.fail_playbook = "postgres.yml"
    with pytest.raises(ApplyError):
        apply.run_playbook(c, "postgres", "postgres.yml", "postgres", playbook_vars(c, "postgres.yml") | {"changed": 1})
    assert "postgres.yml" not in c.reach.marks[vmid]


def test_a_certificate_that_ran_out_gets_a_token_and_its_role_whatever_the_inputs(ctx):
    c = ctx("small")
    apply.stage_ca(c)
    c.reach.calls.clear()
    apply.stage_ca(c)
    assert ran(c, "step-ca.yml") == ran(c, "tls-cert.yml") == []
    assert not [call for call in c.reach.calls if call[0] == "host" and " token " in call[1]]

    # The server was off for a day: postgres's ran out.
    c.reach.expired = {c.bare["guests"]["postgres"]["vmid"]}
    c.reach.calls.clear()
    apply.stage_ca(c)
    ((_, _, hosts, _),) = [call for call in c.reach.calls if call[:2] == ("playbook", "tls-cert.yml")]
    assert list(hosts) == ["postgres"] and hosts["postgres"]["tls_cert_token"] == "token-for-postgres.nullbill.internal"


def test_a_playbook_depends_on_its_roles_and_the_connection_plugin_not_their_checks():
    names = {str(p.relative_to(applied.ANSIBLE)) for p in applied.sources("tls-cert.yml")}
    assert {"tls-cert.yml", "roles/tls_cert/tasks/main.yml", "roles/step_ca/tasks/repo.yml"} <= names
    assert "roles/downloads/tasks/fetch.yml" in names  # a dependency of step_ca's
    assert "connection_plugins/nb_pct.py" in names
    assert not [n for n in names if n.startswith(("roles/postgres/", "roles/forgejo/")) or "/tests/" in n]
    assert applied.digest("k", "tls-cert.yml", {}, {"a": 1}) != applied.digest("k", "tls-cert.yml", {}, {"a": 2})
    assert applied.digest("k", "tls-cert.yml", {}, {}) != applied.digest("other", "tls-cert.yml", {}, {})


def test_host_stage_switches_the_on_site_screen_off_by_default(ctx):
    c = ctx("small")
    apply.stage_host(c)
    console = [call for call in c.reach.calls if call[:2] == ("playbook", "console.yml")]
    assert console == [("playbook", "console.yml", {"pve": connection(c, None)}, {"console_enabled": False})]


def test_host_stage_points_the_on_site_screen_at_the_page_with_its_key(ctx):
    c = ctx("small")
    c.model["host"]["console"]["enabled"] = True
    apply.stage_host(c)
    (variables,) = [call[3] for call in c.reach.calls if call[:2] == ("playbook", "console.yml")]
    assert variables == {"console_enabled": True, "console_url": "https://10.42.1.2:8443/", "console_page_spki": "secret-token"}
    (spki,) = [call for call in c.reach.calls if call[0] == "local"]
    assert spki[1][:3] == ["sh", "-c", apply.SPKI] and spki[1][4] == str(c.home / "web" / "cert.pem")


def test_ca_stage_issues_each_tls_service_a_certificate_from_a_one_time_token(ctx):
    c = ctx("small")
    apply.stage_ca(c)
    playbooks = [call[1:] for call in c.reach.calls if call[0] == "playbook"]
    assert playbooks[0] == ("step-ca.yml", {"step-ca": connection(c, "step-ca")}, {"step_ca_domain": "nullbill.internal"})
    # One run for all of them, each guest's own values as host vars.
    ((_, hosts, shared),) = [p for p in playbooks[1:] if p[0] == "tls-cert.yml"]
    assert set(hosts) == {"postgres", "monitoring", "forgejo", "runner-dispatcher"}
    certs = {name: {k: v for k, v in hostvars.items() if k.startswith("tls_")} | shared for name, hostvars in hosts.items()}
    assert hosts["postgres"]["ansible_connection"] == "nb_pct"
    assert certs["postgres"] == {
        "tls_cert_name": "postgres.nullbill.internal",
        "tls_cert_ca_url": "https://step-ca.nullbill.internal",
        "tls_cert_ca_root": "-----BEGIN CERTIFICATE-----\nroot\n-----END CERTIFICATE-----\n",
        "tls_cert_token": "token-for-postgres.nullbill.internal",
        "tls_cert_group": "postgres",
        "tls_cert_reload": "systemctl reload postgresql",
    }
    # Tokens are made on the CA guest, by pct exec through the host.
    tokens = [call[1] for call in c.reach.calls if call[0] == "host" and " token " in call[1]]
    assert all(t.startswith("pct exec 2012 -- env STEPPATH=/etc/step-ca step ca token ") for t in tokens) and len(tokens) == 4


def test_ca_stage_signs_the_pages_own_key_with_the_browser_ca(ctx):
    from nullbill.web.server import ensure_certificate

    c = ctx("small")
    cert, key = ensure_certificate(c.home)
    # The on-site screen and the agents pin the key, not the certificate.
    before = subprocess.run(["sh", "-c", apply.SPKI, "sh", str(cert)], capture_output=True, text=True).stdout
    apply.stage_ca(c)
    root = c.home / browserca.DIR / "ca.crt"
    wanted = browserca.sans(["nullbill.nullbill.internal"], ["10.42.1.2"])
    assert browserca.current(root, cert, wanted)
    assert subprocess.run(["sh", "-c", apply.SPKI, "sh", str(cert)], capture_output=True, text=True).stdout == before
    assert "ca: gave the page a certificate from the browser CA" in c.log
    signed = cert.read_text()
    apply.stage_ca(c)
    assert cert.read_text() == signed


def test_browsers_get_certificates_for_grafana_and_forgejo_by_address(ctx):
    c = ctx("small")
    apply.stage_monitoring(c)
    apply.stage_forgejo(c)
    root = c.home / browserca.DIR / "ca.crt"
    for name, ip in (("monitoring", "10.42.1.14"), ("forgejo", "10.42.2.17")):
        variables = playbook_vars(c, f"{name}.yml")
        crt = c.home / browserca.DIR / f"{name}.crt"
        assert variables[f"{name}_browser_cert"] == crt.read_text()
        assert variables[f"{name}_browser_key"] == (c.home / browserca.DIR / f"{name}.key").read_text()
        assert browserca.current(root, crt, browserca.sans([f"{name}.nullbill.internal"], [ip]))


def test_proxmox_gets_the_browser_cas_certificate_only_while_the_lan_is_closed(ctx, tmp_path):
    def host_vars(**kw):
        c = ctx(**kw)
        c.reach.calls.clear()
        apply.stage_host(c)
        return playbook_vars(c, "host-baseline.yml")

    # Open: apply and the owner reach Proxmox at its LAN address, which the
    # browser CA cannot name, so PVE's own CA signs it.
    assert "host_baseline_api_cert" not in host_vars()
    lan.write(tmp_path, lan.CLOSED)
    closed = host_vars()
    crt = tmp_path / browserca.DIR / "pve.crt"
    assert closed["host_baseline_api_cert"] == crt.read_text()
    assert closed["host_baseline_api_key"] == (tmp_path / browserca.DIR / "pve.key").read_text()
    assert browserca.current(tmp_path / browserca.DIR / "ca.crt", crt, browserca.sans(["pve.nullbill.internal"], ["10.42.1.254"]))
    assert "host_baseline_api_cert" not in host_vars(open_lan=True)


def test_pve_api_clients_trust_pves_ca_and_the_browser_ca(ctx):
    c = ctx("small")
    bundle = apply.pve_ca(c, "agents")
    root = (c.home / browserca.DIR / "ca.crt").read_text()
    assert bundle == "-----BEGIN CERTIFICATE-----\nexample\n-----END CERTIFICATE-----\n" + root
    c.secrets.set("anthropic_api_key", "sk-ant-credential")
    apply.stage_agents(c)
    assert playbook_vars(c, "operator.yml")["operator_pve_ca"] == bundle


def playbook_vars(c, playbook):
    (variables,) = [call[3] for call in c.reach.calls if call[0] == "playbook" and call[1] == playbook]
    return variables


def test_postgres_stage_gives_each_client_its_database_and_a_kept_password(ctx):
    c = ctx("small")
    apply.stage_postgres(c)
    variables = playbook_vars(c, "postgres.yml")
    password = c.secrets.data["postgres_forgejo"]
    assert variables == {
        "postgres_listen": ["10.42.2.13"],
        "postgres_tls_name": "postgres.nullbill.internal",
        "postgres_databases": [{"name": "forgejo", "client": "10.42.2.17", "password": password}],
    }
    apply.stage_forgejo(c)
    assert playbook_vars(c, "forgejo.yml")["forgejo_db_password"] == password
    assert c.secrets.data["forgejo_admin_password"] == "password-of-2017"


def test_monitoring_stage_watches_every_guest_and_alerts_the_owner(ctx):
    c = ctx("small")
    c.secrets.set("ntfy_topic", "nullbill-topic")
    c.secrets.set("healthchecks_url", "https://hc-ping.com/example-check")
    apply.stage_monitoring(c)
    variables = playbook_vars(c, "monitoring.yml")
    nodes = variables["monitoring_node_targets"]
    assert "forgejo.nullbill.internal:9100" in nodes and "nullbill.nullbill.internal:9100" in nodes
    assert not [n for n in nodes if n.startswith("linux-runner")]
    assert variables["monitoring_host_target"] == "pve.nullbill.internal:9100"
    assert variables["monitoring_tls_targets"] == [
        "step-ca.nullbill.internal:443",
        "monitoring.nullbill.internal:3100",
        "forgejo.nullbill.internal:443",
        "runner-dispatcher.nullbill.internal:8443",
    ]
    # Forgejo's name has the browser CA's certificate, the other targets step-ca's.
    assert variables["monitoring_probe_ca"] == apply.both_roots(c, "monitoring")
    assert apply.browser_root(c).read_text().strip() in variables["monitoring_probe_ca"]
    assert apply.ca_root(c, "monitoring").strip() in variables["monitoring_probe_ca"]
    assert variables["monitoring_ntfy_url"] == "https://ntfy.sh/nullbill-topic"
    assert variables["monitoring_healthchecks_url"] == "https://hc-ping.com/example-check"
    assert variables["monitoring_page_url"] == f"https://{c.bare['guests']['nullbill']['ip']}:8443/#alerts"
    assert variables["monitoring_https_proxy"] == "http://10.42.2.10:3128"
    assert variables["monitoring_shipper_ca"] == (c.home / "shipper-ca" / "ca.crt").read_text()
    # Every zone may push to Loki's gate; only the operator may read through it.
    assert variables["monitoring_loki_readers"] == [c.bare["guests"]["operator"]["ip"]]
    # Whose lines Loki takes is who gets a shipper and its certificate.
    named = {s.machine or "pve" for s in apply.platform.foresee_logs(c)}
    assert set(variables["monitoring_loki_tenants"]) == named and {"operator", "pve"} <= named
    assert c.secrets.data["grafana_admin_password"] == "password-of-2014"


@pytest.mark.parametrize("cls", ["small", "mid", "large"])
def test_monitoring_may_reach_every_tls_target_it_probes(ctx, cls):
    # A probe the firewall drops reads as a failed TLS handshake.
    c = ctx(cls)
    allowed = {(f.dest, f.port) for f in flows.resolve_flows(c.bare, c.model) if "monitoring" in f.sources and f.proto == "tcp"}
    for target in apply.tls_targets(c):
        host, port = target.rsplit(":", 1)
        assert (host.split(".")[0], int(port)) in allowed, target


def test_monitoring_stage_runs_without_a_topic_and_says_so(ctx):
    c = ctx("small")
    apply.stage_monitoring(c)
    assert playbook_vars(c, "monitoring.yml")["monitoring_ntfy_url"] == ""
    assert any("no ntfy topic yet" in line for line in c.log)


def test_shipper_certificates_are_kept_until_they_near_expiry(ctx):
    c = ctx("small")
    first = apply.shipper_cert(c, "logs", "operator")
    ca = (c.home / "shipper-ca" / "ca.crt").read_text()
    assert apply.shipper_cert(c, "logs", "operator") == first
    c.reach.fresh = False
    renewed = apply.shipper_cert(c, "logs", "operator")
    assert renewed != first and (c.home / "shipper-ca" / "ca.crt").read_text() == ca
    assert (c.home / "shipper-ca").stat().st_mode & 0o777 == 0o700


def hashed(address, key):
    import base64
    import hashlib
    import hmac

    salt = b"0123456789abcdefghij"
    digest = hmac.new(salt, address.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()} ssh-ed25519 {key}\n"


def test_a_vm_opentofu_made_again_has_its_old_host_key_forgotten(ctx):
    c = ctx("small")
    ctimes = {"2001": "ctime=1700000000"}

    def host(command, stdin=None, timeout=900):
        if command.startswith("qm config "):
            return 0, f"name: x\nmeta: creation-qemu=10.0.2,{ctimes.get(command.split()[2], 'ctime=1')}\n", ""
        return 0, "", ""

    c.reach.host = host
    known = c.home / "known_hosts"
    # Hashed, as Debian's ssh_config makes them, and plain.
    pinned = hashed("10.42.1.1", "AAAArouter") + "10.42.2.10 ssh-ed25519 AAAAother\n"
    known.write_text(pinned)
    apply.forget_remade_vms(c)  # first seen: forgotten, then pinned afresh on first sight
    assert known.read_text() == "10.42.2.10 ssh-ed25519 AAAAother\n"
    known.write_text(pinned)
    apply.forget_remade_vms(c)  # the same VM: kept
    assert known.read_text() == pinned
    ctimes["2001"] = "ctime=1700000999"  # made again
    apply.forget_remade_vms(c)
    assert known.read_text() == "10.42.2.10 ssh-ed25519 AAAAother\n"


def with_ctimes(c, ctimes):
    """qm config shows each VM's creation time as PVE's meta line does."""
    real = c.reach.host

    def host(command, stdin=None, timeout=900):
        rc, out, err = real(command, stdin, timeout)
        vmid = command.split()[2] if command.startswith("qm config ") else None
        if vmid in ctimes:
            return 0, out + f"meta: creation-qemu=10.0.2,ctime={ctimes[vmid]}\n", err
        return rc, out, err

    c.reach.host = host


def full_apply_fails(c):
    real = c.reach.local

    def local(argv, cwd, env, capture=False):
        if argv == ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"]:
            real(argv, cwd, env, capture)
            return 1, ""
        return real(argv, cwd, env, capture)

    c.reach.local = local


def test_a_vm_made_again_by_a_failed_tofu_run_has_its_old_key_forgotten(ctx):
    """OpenTofu made the router again and then failed: the old key was still
    pinned, a fresh image has no guest agent to read the new one from, and
    every later stage failed with REMOTE HOST IDENTIFICATION HAS CHANGED."""
    c = ctx("small")
    ctimes = {"2001": "1700000000", "2015": "1700000000"}
    with_ctimes(c, ctimes)
    apply.stage_tofu(c)
    known = c.home / "known_hosts"
    known.write_text(hashed("10.42.1.1", "AAAArouter") + "10.42.2.10 ssh-ed25519 AAAAother\n")
    full_apply_fails(c)
    real = c.reach.local

    def remake(argv, cwd, env, capture=False):
        if argv[:2] == ["tofu", "apply"] and "nullbill.tfplan" in argv:
            ctimes["2001"] = "1700000999"
        return real(argv, cwd, env, capture)

    c.reach.local = remake
    with pytest.raises(ApplyError, match="tofu apply failed"):
        apply.stage_tofu(c)
    assert known.read_text() == "10.42.2.10 ssh-ed25519 AAAAother\n"
    assert json.loads((c.home / "vm-ctimes.json").read_text())["router"] == "1700000999"


def test_a_vm_the_host_does_not_show_keeps_its_record(ctx):
    c = ctx("small")
    (c.home / "vm-ctimes.json").write_text('{"router": "1700000000"}\n')
    real = c.reach.host
    c.reach.host = lambda command, stdin=None, timeout=900: (
        (2, "", "Configuration file 'nodes/pve/qemu-server/2001.conf' does not exist\n")
        if command.startswith("qm config 2001")
        else real(command, stdin, timeout)
    )
    known = c.home / "known_hosts"
    known.write_text("10.42.1.1 ssh-ed25519 AAAArouter\n")
    apply.forget_remade_vms(c)
    assert known.read_text() == "10.42.1.1 ssh-ed25519 AAAArouter\n"
    assert json.loads((c.home / "vm-ctimes.json").read_text())["router"] == "1700000000"


def local_runs(c):
    """Each local command with the environment it ran with."""
    return list(zip((call[1] for call in c.reach.calls if call[0] == "local"), c.reach.envs, strict=True))


PBS_SECRETS = {"pbs_fingerprint": "aa:bb:cc", "pbs_token_secret": "old-token", "pbs_encryption_key": "{}"}


def test_a_pbs_vm_made_again_waits_for_the_backups_stage(ctx):
    """OpenTofu made the pbs VM again while the secrets held the old VM's
    fingerprint and token, so the same run added the host's PBS storage
    and failed: Can't connect to 10.42.1.15:8007. The two are forgotten and
    the plan made again without them; the encryption key stays."""
    c = ctx("small")
    for name, value in PBS_SECRETS.items():
        c.secrets.set(name, value)
    c.reach.tofu_changes = [removal("pbs", actions=("create",))]
    apply.stage_tofu(c)
    assert c.secrets.data.get("pbs_encryption_key") == "{}"
    assert "pbs_fingerprint" not in c.secrets.data and "pbs_token_secret" not in c.secrets.data
    ran = local_runs(c)
    plans = [env for argv, env in ran if argv[:2] == ["tofu", "plan"]]
    assert len(plans) == 2 and plans[0]["TF_VAR_pbs_fingerprint"] == "aa:bb:cc"
    applied_env = next(env for argv, env in ran if argv[1:2] == ["apply"] and argv[-1] == "nullbill.tfplan")
    assert "TF_VAR_pbs_fingerprint" not in applied_env and "TF_VAR_pbs_token_secret" not in applied_env
    assert applied_env["TF_VAR_pbs_encryption_key"] == "{}"
    assert "tofu: the pbs VM is made anew in this run; its storage and nightly job wait until the backups stage set PBS up on it" in c.log


def test_a_pbs_vm_made_again_by_an_earlier_run_waits_too(ctx):
    """The run that made it again failed before anything was written down:
    its new creation time says so before OpenTofu plans."""
    c = ctx("small")
    ctimes = {"2001": "1700000000", "2015": "1700000000"}
    with_ctimes(c, ctimes)
    apply.stage_tofu(c)
    for name, value in PBS_SECRETS.items():
        c.secrets.set(name, value)
    apply.stage_tofu(c)  # the same VM: kept
    assert c.secrets.data["pbs_fingerprint"] == "aa:bb:cc"
    ctimes["2015"] = "1700000999"
    c.reach.calls.clear()
    c.reach.envs.clear()
    apply.stage_tofu(c)
    assert set(c.secrets.data) >= {"pbs_encryption_key"} and "pbs_fingerprint" not in c.secrets.data
    first_plan = next(env for argv, env in local_runs(c) if argv[:2] == ["tofu", "plan"])
    assert "TF_VAR_pbs_fingerprint" not in first_plan


def test_a_container_is_shut_down_before_opentofu_deletes_it(ctx):
    """Deleting the Terraria container timed out in the provider's 60 s
    shutdown, though it stopped cleanly after 57 s."""
    c = ctx("small")
    c.remove_guests = True
    (c.home / "removals.json").write_text('{"guests": ["terraria"]}\n')
    gone = removal("terraria", kind="container")
    gone["change"]["before"] = {"vm_id": 2026}
    c.reach.tofu_changes = [gone]
    real = c.reach.host

    def host(command, stdin=None, timeout=900):
        if command.startswith("pct status 2026 "):
            c.reach.calls.append(("host", command))
            return 0, "", ""
        return real(command, stdin, timeout)

    c.reach.host = host
    apply.stage_tofu(c)
    shutdown = [call for call in c.reach.calls if call[0] == "host" and "pct shutdown 2026" in call[1]]
    assert shutdown and "--timeout 120 --forceStop 1" in shutdown[0][1]
    deletes = ["local", ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"]]
    order = [call for call in c.reach.calls if call in shutdown or list(call[:2]) == deletes]
    assert order[0] in shutdown and len(order) == 2, "shut down before the apply that deletes it"


PLAN = ["tofu", "plan", "-input=false", "-no-color", "-out=nullbill.tfplan"]
ROUTER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRouterNewKeyFromInsideTheVMxxxxxxxxxxxx"


def test_a_vm_with_new_host_keys_is_pinned_afresh_through_its_guest_agent(ctx):
    """cloud-init made the router new keys (its NICs changed, so PVE gave it a
    new instance): the key its guest agent reads inside the VM replaces the
    pin, and an impostor's key never would."""
    c = ctx("small")
    known = c.home / "known_hosts"
    known.write_text(hashed("10.42.1.1", "AAAAold") + "10.42.2.10 ssh-ed25519 AAAAother\n")
    c.reach.agent_keys[2001] = ROUTER_KEY
    apply.run_playbook(c, "router", "router.yml", "router")
    assert known.read_text() == f"10.42.2.10 ssh-ed25519 AAAAother\n10.42.1.1 {ROUTER_KEY}\n"
    assert "router: router has a new SSH host key; pinned the one its guest agent reads inside the VM" in c.log
    command = next(call[1] for call in c.reach.calls if call[0] == "host" and "qm guest exec" in call[1])
    assert command.startswith("qm status 2001 | grep -q 'status: running' || exit 0;")
    assert "qm guest exec 2001 --timeout 15 -- cat /etc/ssh/ssh_host_ed25519_key.pub" in command
    # Once a run, and the same key again changes nothing.
    calls = len(c.reach.calls)
    apply.run_playbook(c, "router", "router.yml", "router")
    assert not [call for call in c.reach.calls[calls:] if call[0] == "host"]
    c.pinned.clear()
    apply.run_playbook(c, "router", "router.yml", "router")
    assert known.read_text().count("10.42.1.1") == 1 and len([line for line in c.log if "new SSH host key" in line]) == 1


def test_a_host_key_is_left_to_ssh_without_a_pin_or_an_answering_agent(ctx):
    c = ctx("small")
    known = c.home / "known_hosts"
    apply.run_playbook(c, "router", "router.yml", "router")
    assert not [call for call in c.reach.calls if call[0] == "host"]  # first sight: accept-new pins it
    known.write_text("10.42.1.1 ssh-ed25519 AAAAold\n")
    c.pinned.clear()
    apply.run_playbook(c, "router", "router.yml", "router")  # no agent yet: the pin stays
    assert known.read_text() == "10.42.1.1 ssh-ed25519 AAAAold\n"
    # Containers are reached through pct, without host keys.
    c.pinned.clear()
    calls = len(c.reach.calls)
    apply.run_playbook(c, "proxy", "egress-proxy.yml", "egress-proxy")
    assert not [call for call in c.reach.calls[calls:] if call[0] == "host"]


def test_updates_keep_host_keys_in_vms_only(ctx):
    c = ctx("small")
    guests = apply.update_guests(c)
    assert guests["router"]["updates_keep_host_keys"] is True
    assert guests["egress-proxy"]["updates_keep_host_keys"] is False


def removal(name, kind="vm", actions=("delete",)):
    return {
        "address": f"proxmox_virtual_environment_{kind}.{name}",
        "type": f"proxmox_virtual_environment_{kind}",
        "name": name,
        "change": {"actions": list(actions)},
    }


def test_tofu_stops_before_deleting_a_guest_until_the_owner_confirms(ctx):
    """A box unticked under What to run took the Windows desktop and its disk with it:
    now setup stops, deletes nothing, and waits for Delete and run setup."""
    c = ctx("small")
    bridge = {
        "address": "proxmox_network_linux_bridge.vmbr105",
        "type": "proxmox_network_linux_bridge",
        "name": "vmbr105",
        "change": {"actions": ["delete"]},
    }
    c.reach.tofu_changes = [removal("windows-dev"), bridge, removal("router", actions=("update",))]
    with pytest.raises(ApplyError) as stopped:
        apply.stage_tofu(c)
    message = str(stopped.value)
    assert message == (
        "apply stopped at tofu: setup would delete windows-dev with everything on its disk, because windows-dev is no longer "
        "in the plan (a box under What to run is not ticked); nothing was deleted. To keep it, tick it again under Setup, "
        "What to run and press Save and plan; to delete it, press Delete and run setup on the Setup page, under Build"
    )
    assert progress.advice(message).startswith("Nothing was deleted.")
    local = [call[1] for call in c.reach.calls if call[0] == "local"]
    assert ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"] not in local
    assert json.loads((c.home / "removals.json").read_text()) == {"guests": ["windows-dev"], "gone": ["windows-dev"]}
    assert not (c.home / "tofu" / "nullbill.tfplan").exists()
    assert not (c.home / "guests.json").exists()
    # Run setup again without confirming: still nothing.
    with pytest.raises(ApplyError, match="setup would delete windows-dev"):
        apply.stage_tofu(c)
    # Confirmed, but the plan now deletes more than the owner saw: refused.
    c.remove_guests = True
    c.reach.tofu_changes = [removal("windows-dev"), removal("forgejo", kind="container", actions=("delete", "create"))]
    with pytest.raises(
        ApplyError,
        match="setup would delete forgejo and windows-dev with everything on their disks, because "
        r"windows-dev is no longer in the plan \(.*\) and OpenTofu would have to make forgejo again",
    ):
        apply.stage_tofu(c)
    # Confirmed for exactly what it deletes: applied, and the list is done.
    c.reach.tofu_changes = [removal("windows-dev")]
    c.reach.calls.clear()
    apply.stage_tofu(c)
    assert "tofu: deleting windows-dev with everything on its disk, as you confirmed" in c.log
    assert ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"] in [call[1] for call in c.reach.calls if call[0] == "local"]
    assert not (c.home / "removals.json").exists()
    # What the server now has, for the page to say what a changed choice would delete.
    assert json.loads((c.home / "guests.json").read_text()) == {"guests": sorted(c.bare["guests"])}


def tainted(name, kind="container"):
    return removal(name, kind, ("delete", "create")) | {"action_reason": "replace_because_tainted"}


def test_a_guest_made_half_way_is_made_again_without_asking(ctx):
    """OpenTofu failed while it made two guests (a flaky line, a full disk).
    They hold nothing, so the next run goes on by itself. Asking to confirm
    a deletion there told the owner to tick what was ticked."""
    c = ctx("small")
    c.reach.tofu_changes = [tainted("forgejo"), tainted("pbs", "vm")]
    apply.stage_tofu(c)
    assert "tofu: making forgejo and pbs again: an earlier run stopped before OpenTofu had finished making them" in c.log
    # The backups' VM is protected in OpenTofu only once it was finished.
    config = json.loads((c.home / "tofu/main.tf.json").read_text())
    assert "prevent_destroy" not in config["resource"]["proxmox_virtual_environment_vm"]["pbs"]["lifecycle"]
    # That run finished: from now on both may hold something, and a guest OpenTofu wants to make again asks.
    with pytest.raises(ApplyError, match="setup would delete forgejo and pbs"):
        apply.stage_tofu(c)
    config = json.loads((c.home / "tofu/main.tf.json").read_text())
    assert config["resource"]["proxmox_virtual_environment_vm"]["pbs"]["lifecycle"]["prevent_destroy"] is True


def test_a_guest_a_playbook_ran_in_is_never_taken_for_half_made(ctx):
    c = ctx("small")
    c.reach.tofu_changes = [tainted("forgejo")]
    applied.note(c.home, "forgejo", "updates.yml", at=1)
    with pytest.raises(ApplyError, match="setup would delete forgejo"):
        apply.stage_tofu(c)
    # The records are gone (an older copy put back); the guest itself knows.
    (c.home / applied.RECORD).unlink()
    vmid = c.bare["guests"]["forgejo"]["vmid"]
    c.reach.marks[vmid] = {"forgejo.yml": "digest"}
    with pytest.raises(ApplyError, match="setup would delete forgejo"):
        apply.stage_tofu(c)


def test_a_guest_opentofu_does_not_know_stops_the_run_in_plain_words(ctx):
    c = ctx("small")
    vmid = c.bare["guests"]["forgejo"]["vmid"]
    c.reach.tofu_changes = [removal("forgejo", "container", ("create",)), removal("postgres", "container", ("create",))]
    apply.stage_tofu(c)
    c.reach.there = [vmid]
    c.reach.calls.clear()
    with pytest.raises(ApplyError) as stopped:
        apply.stage_tofu(c)
    assert f"forgejo ({vmid}) is on the server already, but OpenTofu has no record of it, so nothing was changed" in str(stopped.value)
    assert ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"] not in [x[1] for x in c.reach.calls if x[0] == "local"]


def test_a_plan_that_deletes_no_guest_clears_a_waiting_removal(ctx):
    c = ctx("small")
    (c.home / "removals.json").write_text('{"guests": ["windows-dev"]}\n')
    apply.stage_tofu(c)  # the owner ticked it again
    assert not (c.home / "removals.json").exists()


def test_a_guest_opentofu_makes_is_written_down_as_on_todays_debian(ctx):
    c = ctx("small")
    made = [removal("forgejo", kind="container", actions=("create",)), removal("router", actions=("update",))]
    c.reach.tofu_changes = [*made, removal("windows-dev", actions=("create",))]
    apply.stage_tofu(c)
    # Only what the release stage would otherwise ask; a changed guest and Windows are not it.
    assert {name: entry["release"] for name, entry in release.read(c.home).items()} == {"forgejo": "trixie"}


def test_a_golden_image_apply_replaces_on_purpose_is_no_removal():
    shown = {"resource_changes": [removal("linux-runner", actions=("delete", "create")), removal("windows-dev")]}
    assert apply.guest_removals(shown, ("proxmox_virtual_environment_vm.linux-runner",)) == ["windows-dev"]
    assert apply.guest_removals(shown) == ["linux-runner", "windows-dev"]
    assert apply.guest_removals({"resource_changes": None}) == []


def test_ci_stage_bakes_each_golden_image_once_then_runs_the_dispatcher(ctx):
    c = ctx("small")
    (c.home / "known_hosts").write_text("10.42.3.129 ssh-ed25519 AAAAold\n10.42.1.1 ssh-ed25519 AAAArouter\n")
    apply.stage_ci(c)
    playbooks = [call[1:] for call in c.reach.calls if call[0] == "playbook"]
    assert [p[0] for p in playbooks] == ["ci-runner.yml", "agent-ssh.yml", "ci-runner-seal.yml", "runner-dispatcher.yml"]
    # Baked at its reserved lease, through the host, as a new machine.
    assert playbooks[0][1]["linux-runner"]["ansible_host"] == "10.42.3.129"
    assert (c.home / "known_hosts").read_text() == "10.42.1.1 ssh-ed25519 AAAArouter\n"
    runner = playbooks[0][2]
    assert runner["ci_runner_proxy_url"] == "http://10.42.2.10:3128"
    assert runner["ci_runner_dispatcher_url"] == "https://runner-dispatcher.nullbill.internal:8443"
    assert runner["ci_runner_ca_root"].startswith("-----BEGIN CERTIFICATE-----")
    # Forgejo's name has the browser CA's certificate: clones and the dispatcher trust its root too.
    browser = (c.home / browserca.DIR / "ca.crt").read_text()
    assert runner["ci_runner_browser_root"] == browser
    assert playbooks[1][2] == {"agent_ssh_user_ca_key": "ecdsa-sha2-nistp256 AAAAuserca"}
    host = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert host.index("qm status 2030 | grep -q running || qm start 2030") < host.index(
        "qm shutdown 2030 --timeout 180 && qm template 2030"
    )
    dispatcher = playbooks[3][2]
    token = c.secrets.data["forgejo_dispatcher_token"]
    assert token.startswith("forgejo-token-dispatcher-") and dispatcher["runner_dispatcher_forgejo_token"] == token
    assert dispatcher["runner_dispatcher_pve_url"] == "https://pve.nullbill.internal:8006"
    assert dispatcher["runner_dispatcher_node"] == "pve"
    assert dispatcher["runner_dispatcher_pve_token"] == "secret-token"
    assert dispatcher["runner_dispatcher_forgejo_ca"] == runner["ci_runner_ca_root"].strip() + "\n" + browser
    assert dispatcher["runner_dispatcher_pools"] == [
        {
            "name": "linux-runner",
            "template": 2030,
            "vmids": [6000, 6001],
            "clone_range": "10.42.3.128/26",
            "labels": ["linux"],
            "runner_labels": ["linux:host"],
            "max_job_seconds": 21600,
        }
    ]

    # The host's textfile collector learns when it was baked.
    metric = f"{ci.TEXTFILE_DIR}/{ci.baked_file('linux-runner')}"
    assert time.time() - ci.baked_time(c.reach.files[metric]) < 60

    # Again: the template is kept and so is the Forgejo token, and the
    # dispatcher, with nothing new, is left alone.
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"] == []
    assert "ci: runner-dispatcher.yml on runner-dispatcher is unchanged since its last run" in c.log
    assert c.secrets.data["forgejo_dispatcher_token"] == token
    assert "ci: linux-runner's golden image is baked" in c.log
    assert not c.reach.dispatcher_stopped

    # A week on, the dispatcher stops taking jobs, the old image's clones
    # finish, OpenTofu makes a fresh VM and it is baked again.
    c.reach.files[metric] = ci.baked_metric("linux-runner", time.time() - ci.REBAKE_AFTER_S - 60)
    c.reach.vms = [{"vmid": 6000, "type": "qemu", "pool": ci.POOL, "status": "running"}]
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert c.reach.dispatcher_stopped
    host = [call[1] for call in c.reach.calls if call[0] == "host"]
    drain = next(h for h in host if "qm status" in h)
    assert "for v in 6000;" in drain and c.reach.timeouts[-1] > ci.MAX_JOB_S
    assert "qm stop 6000 2>/dev/null; qm destroy 6000 --purge" in host and c.reach.vms == []
    tofu = [call[1] for call in c.reach.calls if call[0] == "local" and call[1][:2] == ["tofu", "plan"]]
    assert tofu == [[*PLAN, "-replace=proxmox_virtual_environment_vm.linux-runner"]]
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"] == [
        "ci-runner.yml",
        "agent-ssh.yml",
        "ci-runner-seal.yml",
        "runner-dispatcher.yml",
    ]
    order = [i for i, call in enumerate(c.reach.calls) if call[0] in ("local", "playbook") and call[1] in (tofu[0], "ci-runner.yml")]
    assert len(order) == 2 and c.reach.calls[order[0]][1] == tofu[0]
    assert time.time() - ci.baked_time(c.reach.files[metric]) < 60

    # An image baked with other settings (before the browser CA's root, say)
    # is baked again however new it is.
    c.reach.files[f"{apply.BAKING_DIR}/linux-runner.inputs"] = "0" * 64 + "\n"
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert "ci: linux-runner's golden image was baked with other settings; baking it again" in c.log
    assert "ci-runner.yml" in [call[1] for call in c.reach.calls if call[0] == "playbook"]
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"] == []

    # OpenTofu leaves a disk's size alone: an image whose disk is not the
    # job VMs' size is made again, and then kept.
    c.reach.root_disks[2030] = ("scsi0", 16, False)
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert "ci: linux-runner's golden image has a 16 GiB disk and its job VMs get 32 GiB now; baking it again" in c.log
    assert [call[1] for call in c.reach.calls if call[0] == "local" and call[1][:2] == ["tofu", "plan"]] == [tofu[0]]
    c.reach.root_disks[2030] = ("scsi0", 32, False)
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"] == []


def test_retiring_a_golden_image_destroys_only_its_pool_clones(ctx, monkeypatch):
    """A VM of the owner's inside the clone range, or a template, is never a
    clone; only VMs in the nb-ci pool and the range are stopped and destroyed."""
    monkeypatch.setattr(apply.forge, "run_tofu", lambda *a, **kw: None)
    c = ctx("mid")
    guest = c.bare["guests"]["linux-runner"] | {"clone_vmids": "6000-6010"}
    c.reach.vms = [
        {"vmid": 6001, "type": "qemu", "status": "stopped", "name": "owner-data"},
        {"vmid": 6002, "type": "qemu", "pool": ci.POOL, "status": "running"},
        {"vmid": 6003, "type": "lxc", "pool": ci.POOL, "status": "running"},
        {"vmid": 6004, "type": "qemu", "pool": ci.POOL, "status": "stopped", "template": 1},
        {"vmid": 6020, "type": "qemu", "pool": ci.POOL, "status": "stopped"},
    ]
    apply.retire(c, "linux-runner", guest)
    host = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert next(h for h in host if "qm status" in h).count("for v in 6002;") == 1
    assert [h for h in host if "qm destroy" in h] == ["qm stop 6002 2>/dev/null; qm destroy 6002 --purge"]
    assert sorted(vm["vmid"] for vm in c.reach.vms) == [6001, 6003, 6004, 6020]


def test_a_bake_that_stopped_partway_starts_again_from_a_fresh_vm(ctx):
    c = ctx("small")
    c.reach.fail_playbook = "ci-runner-seal.yml"
    with pytest.raises(ApplyError):
        apply.stage_ci(c)
    assert "/root/nullbill/linux-runner.baking" in c.reach.files
    # Fixed and run again: the sealed, half-baked VM is replaced, then baked.
    c.reach.fail_playbook = None
    c.reach.calls.clear()
    apply.stage_ci(c)
    tofu = [call[1] for call in c.reach.calls if call[0] == "local" and call[1][:2] == ["tofu", "plan"]]
    assert tofu == [[*PLAN, "-replace=proxmox_virtual_environment_vm.linux-runner"]]
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"][0] == "ci-runner.yml"
    assert "/root/nullbill/linux-runner.baking" not in c.reach.files
    assert any("stopped partway" in line for line in c.log)
    # A clean bake leaves no mark, so the next run replaces nothing.
    c.reach.calls.clear()
    apply.stage_ci(c)
    assert not [call for call in c.reach.calls if call[0] == "local" and call[1][:2] in (["tofu", "plan"], ["tofu", "apply"])]


def test_agents_stage_waits_for_a_credential(ctx):
    c = ctx("small")
    apply.stage_agents(c)
    ((_, playbook, hosts, workspace),) = [call for call in c.reach.calls if call[0] == "playbook"]
    assert any("paste one on the page" in line for line in c.log)
    # The workspace is set up without one: its way out, and Forgejo's certificate trusted.
    assert (playbook, list(hosts)) == ("workspace.yml", ["workspace"])
    assert workspace["workspace_proxy_url"] == "http://10.42.2.10:3128"
    assert workspace["workspace_no_proxy"] == ".nullbill.internal,10.42.0.0/16,localhost,127.0.0.1"
    assert workspace["workspace_browser_root"].startswith("-----BEGIN CERTIFICATE-----")


@pytest.mark.parametrize("stored", ["anthropic_api_key", "claude_oauth_token"])
def test_agents_stage_signs_in_the_operator_and_opens_agent_guests(ctx, stored):
    c = ctx("small")
    c.secrets.set(stored, "sk-ant-credential")
    apply.stage_agents(c)
    playbooks = [call[1:] for call in c.reach.calls if call[0] == "playbook"]
    assert [(p[0], next(iter(p[1]))) for p in playbooks] == [
        ("workspace.yml", "workspace"),
        ("operator.yml", "operator"),
        ("agent-ssh.yml", "workspace"),
    ]
    operator = playbooks[1][2]
    kinds = {"anthropic_api_key": "operator_anthropic_api_key", "claude_oauth_token": "operator_claude_oauth_token"}
    assert operator[kinds[stored]] == "sk-ant-credential" and not [
        v for k, v in operator.items() if k in kinds.values() and k != kinds[stored] and v
    ]
    assert operator["operator_proxy_url"] == "http://10.42.2.10:3128"
    assert operator["operator_pve_token"] == "secret-token"
    assert operator["operator_step_password"] == "agent-password"
    assert operator["operator_ca_url"] == "https://step-ca.nullbill.internal"
    assert playbooks[2][2] == {"agent_ssh_user_ca_key": "ecdsa-sha2-nistp256 AAAAuserca"}
    # verify through the page: a token whose hash only the page keeps, and the page's key to pin.
    token = c.secrets.data["agent_page_token"]
    assert operator["operator_page_token"] == token and operator["operator_page_url"] == "https://10.42.1.2:8443/"
    assert operator["operator_page_spki"] == "secret-token"
    digest = (c.home / "web" / "agent-token.sha256").read_text().strip()
    assert digest == hashlib.sha256(token.encode()).hexdigest() and token not in digest
    # Its rules list the guests and which ones it may act on.
    guests = {g["name"]: g for g in operator["operator_guests"]}
    assert guests["workspace"]["agent_managed"] and not guests["router"]["agent_managed"]
    assert guests["router"]["ip"] == "10.42.1.1" and guests["monitoring"]["fqdn"] == "monitoring.nullbill.internal"
    # `ssh pve`: the host's mgmt address and its own key, pinned.
    assert operator["operator_host_ip"] == c.bare["zones"]["mgmt"]["host_ip"]
    assert operator["operator_host_key"] == "ssh-ed25519 AAAAhostkey"
    # The agent's key is kept for the page's switch, which is off: the host is not touched.
    assert hostroot.public_key(c.home) == "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIagent"
    assert c.reach.agent_root == []
    # No GitHub token yet: the agent can clone but not push.
    assert operator["operator_github_token"] == "" and "operator_git_email" not in operator
    assert "owner-a@example.internal" in operator["operator_denylist"]


def test_agents_stage_keeps_the_agents_root_key_on_the_host_while_the_switch_is_on(ctx):
    c = ctx("small")
    c.secrets.set("anthropic_api_key", "sk-ant-credential")
    for name, value in {"agent_github_token": "github_pat_x", "agent_github_login": "owner-a", "agent_github_id": "1000"}.items():
        c.secrets.set(name, value)
    (c.home / "denylist.txt").write_text("# mine\nserial-AB12CD\nab\n")
    (c.home / hostroot.SWITCH).parent.mkdir(parents=True, exist_ok=True)
    (c.home / hostroot.SWITCH).write_text('{"enabled": true}\n')
    apply.stage_agents(c)
    operator = next(call[3] for call in c.reach.calls if call[0] == "playbook" and call[1] == "operator.yml")
    assert operator["operator_github_token"] == "github_pat_x"
    assert operator["operator_git_email"] == "1000+owner-a@users.noreply.github.com"
    # The owner's own entries join, except ones too short to mean anything.
    assert "serial-AB12CD" in operator["operator_denylist"] and "ab" not in operator["operator_denylist"]
    want = hostroot.command(hostroot.line("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIagent", c.bare["guests"]["operator"]["ip"]))
    assert c.reach.agent_root == [want]


def test_logs_stage_gives_each_shipper_its_own_certificate(ctx):
    c = ctx("small")
    apply.stage_logs(c)
    playbooks = [call[1:] for call in c.reach.calls if call[0] == "playbook"]
    names = [next(iter(p[1])) for p in playbooks]
    assert names == ["router", "pbs", "operator", "workspace", "pve"]
    certs = {p[2]["log_shipper_cert"] for p in playbooks}
    assert len(certs) == 5
    # The host ships its own SSH logins, and learns the gate's address,
    # which its LAN resolver cannot give it.
    host = playbooks[4]
    assert host[1]["pve"] == apply.connection(c, None)
    assert host[2]["log_shipper_host"] == "pve"
    assert host[2]["log_shipper_resolve"] == {"monitoring.nullbill.internal": c.bare["guests"]["monitoring"]["ip"]}
    assert "log_shipper_resolve" not in playbooks[3][2]
    workspace = playbooks[3][2]
    assert workspace["log_shipper_url"] == "https://monitoring.nullbill.internal:3100/loki/api/v1/push"
    assert workspace["log_shipper_host"] == "workspace"
    assert workspace["log_shipper_key"] == (c.home / "shipper-ca" / "workspace.key").read_text()


def test_tofu_stage_makes_the_backup_disk_before_tofu_and_respects_wipe(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("mid")
    apply.stage_tofu(c)
    assert c.reach.backup_disk == ["ata-SYNTHETIC_HDD_0002", "0"]
    disk = next(i for i, call in enumerate(c.reach.calls) if "nb-backup-disk" in call[1])
    first_tofu = next(i for i, call in enumerate(c.reach.calls) if call[0] == "local" and call[1][0] == "tofu")
    assert disk < first_tofu
    assert "tofu: ata-SYNTHETIC_HDD_0002 is now the nb-pbs-disk storage for PBS" in c.log
    c.model["disks"] = {"ata-SYNTHETIC_HDD_0002": {"use": "pbs", "wipe": True}}
    apply.stage_tofu(c)
    assert c.reach.backup_disk == ["ata-SYNTHETIC_HDD_0002", "1"]
    # Without a disk of its own there is no PBS storage to make.
    s = ctx("small")
    apply.stage_tofu(s)
    assert s.reach.backup_disk is None


def test_the_backups_volume_moves_to_a_disk_plugged_in_later_and_grows(ctx):
    """One disk at first: the datastore is 64 GiB on local-lvm. Then a blank
    disk: PVE moves the volume there while the VM runs and it grows to the
    disk's size, before OpenTofu compares; nothing is made anew."""
    c = ctx("mid")
    apply.place_datastore(c)  # no pbs VM yet: OpenTofu makes it
    assert not [call for call in c.reach.calls if call[1].startswith("qm disk")]
    c.reach.datastore = ("local-lvm", 64)
    apply.place_datastore(c)
    disk = [call[1] for call in c.reach.calls if call[0] == "host" and call[1].startswith("qm disk")]
    assert disk == ["qm disk move 2015 virtio1 nb-pbs-disk --delete 1", "qm disk resize 2015 virtio1 1862G"]
    assert c.reach.datastore == ("nb-pbs-disk", 1862) and c.reach.timeouts == [apply.MOVE_BACKUPS_S]
    assert any("moving the backups from local-lvm to nb-pbs-disk" in line for line in c.log)
    apply.place_datastore(c)  # in place: nothing more
    assert [call[1] for call in c.reach.calls if call[0] == "host" and call[1].startswith("qm disk")] == disk


def test_each_guests_disk_grows_to_its_size_with_its_file_system_and_never_shrinks(ctx):
    """OpenTofu leaves a disk's size alone; after it, apply grows each disk
    the plan gives more: a container's with pct (its file system grows with
    it), a running Linux VM's partition and file system inside it, a VM
    that is off at its next start, Windows' by the owner. A larger disk
    stays, and what each has is written down for the page."""
    config = fixture_config("mid")
    config["overrides"] = {"workspace": {"disk_gib": 80}, "router": {"disk_gib": 10}, "windows-dev": {"disk_gib": 120}}
    c = ctx("mid", config=config)
    c.reach.root_disks = {
        2019: ("rootfs", 32, True),  # workspace
        2001: ("scsi0", 4, True),  # router, running
        2015: ("scsi0", 8, False),  # pbs, as planned
        2022: ("sata0", 96, True),  # windows-dev
        2011: ("rootfs", 6, True),  # vpn, grown by hand past its plan
        2014: ("rootfs", 20, False),  # monitoring, off and smaller than its plan
    }
    apply.grow_disks(c)
    resized = [call[1] for call in c.reach.calls if call[1].startswith(("pct resize", "qm disk resize"))]
    assert resized == [
        "qm disk resize 2001 scsi0 10G",
        "pct resize 2014 rootfs 32G",
        "pct resize 2019 rootfs 80G",
        "qm disk resize 2022 sata0 120G",
    ]
    assert c.reach.grown_inside == [2001]
    log = "\n".join(c.log)
    assert "tofu: router's disk grows from 4 GiB to 10 GiB, its file system with it" in log
    assert "tofu: workspace's disk grows from 32 GiB to 80 GiB" in log
    assert "tofu: windows-dev's disk grows from 96 GiB to 120 GiB; Windows uses the room once you extend drive C:" in log
    assert "tofu: vpn keeps its 6 GiB disk; a disk never shrinks, and the plan asks for 4 GiB" in log
    recorded = json.loads((c.home / sizes.DISKS).read_text())["disks"]
    assert recorded == {"router": 10, "vpn": 6, "monitoring": 32, "pbs": 8, "workspace": 80, "windows-dev": 120}
    assert sizes.measured(c.home) == recorded
    # Again: nothing more to grow.
    before = len(c.reach.calls)
    apply.grow_disks(c)
    assert not [call for call in c.reach.calls[before:] if call[1].startswith(("pct resize", "qm disk resize"))]


def test_a_vm_that_is_off_grows_its_file_system_at_its_next_start_and_a_failure_inside_stops_nothing(ctx):
    config = fixture_config("mid")
    config["overrides"] = {"router": {"disk_gib": 10}, "pbs": {"disk_gib": 12}}
    c = ctx("mid", config=config)
    c.reach.root_disks = {2001: ("scsi0", 4, False), 2015: ("scsi0", 8, True)}
    real = c.reach.host

    def host(command, stdin=None, timeout=900):
        if "growpart" in command:
            return 0, guest_exec("", 1, "resize2fs: Permission denied\n"), ""
        return real(command, stdin, timeout)

    c.reach.host = host
    apply.grow_disks(c)
    log = "\n".join(c.log)
    assert "tofu: router's disk grows from 4 GiB to 10 GiB; its file system grows at its next start" in log
    assert "tofu: pbs's disk grows from 8 GiB to 12 GiB; its file system grows at its next start (growing it now failed: " in log


def test_opentofu_leaves_each_disks_size_to_apply(ctx):
    c = ctx("mid")
    resources = json.loads(c.files["tofu/main.tf.json"])["resource"]
    for kind in ("proxmox_virtual_environment_container", "proxmox_virtual_environment_vm"):
        for name, guest in resources[kind].items():
            assert "disk[0].size" in guest["lifecycle"]["ignore_changes"], name


def test_the_backups_volume_grows_with_its_pin_and_never_shrinks(ctx):
    c = ctx("small", config=fixture_config("small") | {"backups": {"size_gib": 96}})
    c.reach.datastore = ("local-lvm", 64)
    apply.place_datastore(c)
    assert c.reach.datastore == ("local-lvm", 96)
    assert [call[1] for call in c.reach.calls if call[1].startswith("qm disk")] == ["qm disk resize 2015 virtio1 96G"]
    c = ctx("small")
    c.reach.datastore = ("local-lvm", 96)
    with pytest.raises(ApplyError, match="cannot shrink. Set backups.size_gib to 96 or more"):
        apply.place_datastore(c)
    assert not [call for call in c.reach.calls if call[1].startswith("qm disk")]


def test_backups_stage_hands_tofu_the_pbs_token_fingerprint_and_a_kept_key(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("mid")
    apply.stage_backups(c)
    playbooks = [call for call in c.reach.calls if call[0] == "playbook"]
    assert [(p[1], list(p[2])) for p in playbooks] == [("pbs.yml", ["pbs"])]
    assert playbooks[0][3] == {"pbs_disk": "/dev/disk/by-id/virtio-nb-backups", "pbs_proxy_url": "http://10.42.2.10:3128"}
    ssh = [call[1] for call in c.reach.calls if call[0] == "local" and call[1][0] == "ssh"]
    assert all(f"ProxyJump={TARGET}" in argv and argv[-2] == "nullbill@10.42.1.15" for argv in ssh)
    assert c.secrets.data["pbs_token_secret"] == "pbs-token-secret"
    assert c.secrets.data["pbs_fingerprint"] == "aa:bb:cc"
    key = c.secrets.data["pbs_encryption_key"]
    assert json.loads(key)["kdf"] is None
    assert any("paper copy" in line for line in c.log)
    local = [call for call in c.reach.calls if call[0] == "local"]
    applies = [env for env, call in zip(c.reach.envs, local, strict=True) if call[1][:2] == ["tofu", "apply"]]
    assert len(applies) == 1
    env = applies[0]
    passed = (env["TF_VAR_pbs_fingerprint"], env["TF_VAR_pbs_token_secret"], env["TF_VAR_pbs_encryption_key"])
    assert passed == ("aa:bb:cc", "pbs-token-secret", key)

    # Each guest the job covers is backed up once, right away, with time to spare.
    vzdump = [call[1] for call in c.reach.calls if call[0] == "host" and call[1].startswith("vzdump ")]
    assert len(vzdump) == 1 and " --storage nb-pbs --mode snapshot " in vzdump[0]
    assert c.reach.backed_up == {g["vmid"] for g in backups.guests(c.plan).values()}
    assert c.reach.timeouts == [apply.FIRST_BACKUP_S]
    # Then monitoring learns of the job and the backups at once.
    hosts = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert hosts.index(backups.METRICS) > hosts.index(vzdump[0])

    # Nothing new: no second tofu run or backup, and the key stays.
    c.reach.calls.clear()
    apply.stage_backups(c)
    assert not [call for call in c.reach.calls if call[0] == "local" and call[1][0] == "tofu"]
    assert not [call for call in c.reach.calls if call[0] == "host" and call[1].startswith("vzdump ")]
    assert c.secrets.data["pbs_encryption_key"] == key
    # A new PBS certificate reaches the host's storage.
    c.reach.pbs_fingerprint = "dd:ee:ff"
    apply.stage_backups(c)
    assert [call for call in c.reach.calls if call[0] == "local" and call[1][:2] == ["tofu", "apply"]]
    # The tofu stage passes what the backups stage learned, so the storage stays.
    c.reach.envs.clear()
    apply.stage_tofu(c)
    assert c.reach.envs[-1]["TF_VAR_pbs_fingerprint"] == "dd:ee:ff"


def test_backups_stage_does_nothing_with_backups_off(ctx):
    c = ctx("small", config=fixture_config("small") | {"services": {"pbs": {"enabled": False}}})
    apply.stage_backups(c)
    assert c.reach.calls == []


@pytest.fixture
def tailnet(monkeypatch):
    fake = FakeTailnet()

    def make(client_id, client_secret):
        fake.credential = (client_id, client_secret)
        return fake

    monkeypatch.setattr(apply.network, "Tailnet", make)
    return fake


def with_client(c):
    c.secrets.set("tailscale_client_id", "democlientid")
    c.secrets.set("tailscale_client_secret", "tskey-client-notarealsecret")
    return c


def test_tailnet_stage_waits_for_an_oauth_client_and_then_pushes_the_policy(ctx, tailnet):
    c = ctx("small")
    apply.stage_tailnet(c)
    assert c.log == ["tailnet: no Tailscale OAuth client saved; the vpn guest stays off the tailnet until one is pasted on the page"]
    assert tailnet.pushes == [] and c.reach.calls == []

    with_client(c)
    apply.stage_tailnet(c)
    want = json.loads(c.files["tailnet/policy.json"])
    assert tailnet.credential == ("democlientid", "tskey-client-notarealsecret")
    assert tailnet.pushes == [want] and tailnet.live == want
    assert c.log[-2] == "tailnet: pushed the tailnet policy; Tailscale ran its tests (1 of 50 tagged devices)"
    # Names: the domain goes to the router's leg in the access zone; other domains stay.
    assert c.log[-1] == "tailnet: your devices now look up nullbill.internal names at the router (10.42.6.1)"
    assert tailnet.dns == {"example.com": ["192.0.2.53"], "nullbill.internal": ["10.42.6.1"]}
    assert names.active(c.home)
    # In place: not pushed again.
    apply.stage_tailnet(c)
    assert len(tailnet.pushes) == 1 and c.log[-2] == "tailnet: the tailnet policy is in place (1 of 50 tagged devices)"
    assert len(tailnet.dns_sets) == 1 and c.log[-1] == "tailnet: your devices look up nullbill.internal names at the router (10.42.6.1)"
    assert c.reach.calls == []


def test_an_oauth_client_without_dns_leaves_names_off_and_says_how_to_fix_it(ctx, tailnet):
    c = with_client(ctx("small"))
    names.record(c.home, "nullbill.internal", "10.42.6.1")
    tailnet.dns_scope = False
    apply.stage_tailnet(c)
    assert tailnet.pushes and tailnet.dns_sets == []
    assert c.log[-1].startswith(
        "tailnet: the Tailscale OAuth client cannot change DNS, so your devices reach the services by address only;"
    )
    assert "DNS write as well as Policy file" in c.log[-1]
    assert not names.active(c.home)


def test_split_dns_read_back_must_match(ctx, tailnet, monkeypatch):
    c = with_client(ctx("small"))
    monkeypatch.setattr(tailnet, "set_split_dns", lambda domain, servers: None)
    with pytest.raises(ApplyError, match=r"split DNS for nullbill.internal reads back as None, not \[10.42.6.1\]"):
        apply.stage_tailnet(c)


def test_tailnet_stage_stops_apply_before_the_host_when_tailscale_refuses(ctx, tailnet):
    c = with_client(ctx("small"))
    tailnet.refuse = "test(s) failed | member@example.internal: address 10.42.1.254:22: want: Drop, got: Accept"
    with pytest.raises(ApplyError, match="apply stopped at tailnet: Tailscale refused the policy: test.s. failed"):
        run_apply(c)
    assert tailnet.pushes == [] and c.reach.calls == []


def test_tailnet_policy_read_back_must_match(ctx, tailnet):
    c = with_client(ctx("small"))
    tailnet.mangle = True
    with pytest.raises(ApplyError, match="read back differs"):
        apply.stage_tailnet(c)


def test_tagged_devices_are_counted_from_the_tailnet(ctx, tailnet):
    c = with_client(ctx("small"))
    tailnet.devices_list = [{"id": str(n), "tags": ["tag:other"]} for n in range(50)]
    with pytest.raises(ApplyError, match="51 tagged devices with the vpn guest; Tailscale's free plan allows 50"):
        apply.stage_tailnet(c)
    assert tailnet.pushes == []
    # The vpn guest already on it counts once.
    tailnet.devices_list[0]["tags"] = ["tag:nb-vpn"]
    apply.stage_tailnet(c)
    assert c.log[-2].endswith("(50 of 50 tagged devices)")


def test_vpn_stage_waits_for_the_policy_then_a_key_then_logs_in_once_and_forgets_it(ctx, tailnet):
    c = ctx("small")
    c.secrets.set("tailscale_auth_key", "tskey-auth-example")
    apply.stage_vpn(c)
    # Tailscale's default policy lets everyone reach every route: no login before ours.
    assert c.reach.calls == [] and c.log[-1].startswith("vpn: waiting for a Tailscale OAuth client")
    c.secrets.drop("tailscale_auth_key")

    with_client(c)
    apply.stage_vpn(c)
    assert tailnet.live == json.loads(c.files["tailnet/policy.json"])
    (_, playbook, hosts, variables), _ = c.reach.calls
    assert (playbook, hosts) == ("vpn.yml", {"vpn": connection(c, "vpn")})
    assert variables["vpn_tag"] == "tag:nb-vpn" and variables["vpn_auth_key"] == ""
    # The owner reaches every zone that holds a service, mgmt included; of
    # access, only the router's leg there, which answers the names.
    assert variables["vpn_routes"] == [z["subnet"] for n, z in c.bare["zones"].items() if n != "access"] + ["10.42.6.1/32"]
    assert c.log[-1].startswith("vpn: waiting for a Tailscale auth key")

    def last_vars():
        return [call[3] for call in c.reach.calls if call[:2] == ("playbook", "vpn.yml")][-1]

    c.secrets.set("tailscale_auth_key", "tskey-auth-example")
    apply.stage_vpn(c)
    assert last_vars()["vpn_auth_key"] == "tskey-auth-example"
    assert c.log[-3].startswith("vpn: on the tailnet as nullbill.example-tailnet.ts.net, advertising 10.42.1.0/24")
    assert c.log[-2] == f"vpn: from your devices on the tailnet the page is https://{c.bare['guests']['nullbill']['ip']}:8443"
    assert "tailscale_auth_key" not in c.secrets.data
    names.record(c.home, "nullbill.internal", "10.42.6.1")
    c.secrets.set("tailscale_auth_key", "tskey-auth-example")
    apply.stage_vpn(c)
    assert c.log[-2] == "vpn: from your devices on the tailnet the page is https://nullbill.nullbill.internal:8443"

    apply.stage_vpn(c)
    assert last_vars()["vpn_auth_key"] == ""
    assert c.log[-3].startswith("vpn: on the tailnet")


def test_vpn_stage_runs_tailscale_on_the_port_the_firewalls_name_and_says_how_devices_reach_it(ctx, tailnet, monkeypatch):
    pauses = []
    monkeypatch.setattr(apply.core, "sleep", pauses.append)
    c = with_client(ctx("small"))
    c.reach.tailnet = "Running"
    apply.stage_vpn(c)
    assert playbook_vars(c, "vpn.yml")["vpn_port"] == flows.TAILSCALE_PORT == 41642
    # The home router opened the port and Tailscale offers it: nothing to wait for.
    assert c.log[-1] == "vpn: devices on any network reach the server directly: the home router sends UDP 41642 here (UPnP)"
    assert pauses == [] and direct.recorded(c.home)["kind"] == direct.DIRECT
    # The public address stays out of the run's log and the record.
    assert HOME_PUBLIC not in "".join(c.log) + (c.home / direct.STATE).read_text()

    # tailscaled, restarted on the new port, learns where it is seen a little later.
    # (The stage's own look at the login state comes first.)
    c.reach.offered = [None, [], [], None]
    apply.stage_vpn(c)
    assert pauses == [5, 10] and c.log[-1].startswith("vpn: devices on any network reach the server directly")

    # A home router that does not answer: setup goes on, and says what to do.
    pauses.clear()
    c.reach.portmap = portmap_state(method=None, external=None, why={"NAT-PMP": "no answer", "UPnP": "no answer"})
    apply.stage_vpn(c)
    assert pauses == [] and "turn on UPnP or NAT-PMP; or forward UDP 41642 to 192.168.1.57 there yourself" in c.log[-1]
    assert direct.recorded(c.home)["kind"] == direct.CLOSED

    # It never learns: four looks, then the line says so.
    c.reach.portmap, c.reach.offered = portmap_state(), [[]]
    apply.stage_vpn(c)
    assert pauses == [5, 10, 15] and direct.recorded(c.home)["kind"] == direct.UNSEEN

    c.reach.portmap = None
    apply.stage_vpn(c)
    assert c.log[-1].startswith("vpn: nothing to read on the router: cat: /var/lib/nullbill-portmap/state.json")


def test_vpn_routes_cover_only_zones_people_reach(ctx):
    c = ctx("small")
    c.model["roles"]["owner"]["reach"] = ["service:forgejo"]
    c.model["host"]["ports"] = []
    for name, svc in c.model["services"].items():
        for port in svc.get("ports", []):
            port["from"] = [r for r in port["from"] if not flows.from_people(r) or (r == "role:owner" and name == "forgejo")]
    forgejo = c.bare["zones"][c.bare["guests"]["forgejo"]["zone"]]["subnet"]
    assert routes(c.plan, c.model) == [forgejo, "10.42.6.1/32"]
    # A port that can be given to a person has its zone advertised whoever
    # holds it, so giving it to someone changes the policy and no route.
    jellyfin = c.model["services"]["jellyfin"]
    jellyfin["ports"][0]["from"].append("shared")
    assert routes(c.plan, c.model) == [forgejo, c.bare["zones"][jellyfin["zone"]]["subnet"], "10.42.6.1/32"]


def test_host_stage_rewrites_only_what_changed(ctx):
    c = ctx()
    apply.stage_host(c)
    written = [line for line in c.log if "wrote" in line]
    c.log.clear()
    apply.stage_host(c)
    assert written and not [line for line in c.log if "wrote" in line]


def test_close_lan_arms_the_undo_before_closing_and_stays_closed_once_kept(ctx, tmp_path):
    reach = FakeReach()
    known = tmp_path / "ssh" / "known_hosts"
    apply.stage_host(ctx(reach=reach))
    assert lan.state(tmp_path) == lan.OPEN and reach.revert is None
    c = ctx(reach=reach, close_lan=True, known_hosts=known)
    apply.stage_host(c)
    cluster = "/etc/pve/firewall/cluster.fw"
    assert reach.files[cluster] == c.files["firewall/cluster.fw"]
    assert "[IPSET management]" in reach.files[cluster]
    assert reach.files[lan.SAVED_OPEN] == c.files["firewall/cluster-lan-open.fw"]
    host = [call[1] for call in reach.calls if call[0] == "host"]
    arm = host.index(lan.arm_command())
    closing = max(i for i, cmd in enumerate(host) if "/etc/pve/firewall/cluster.fw" in cmd)
    assert arm < closing, "the undo must be armed before the LAN closes"
    # A restart before "Keep it closed" opens it at boot: the unit is enabled before arming.
    assert reach.files[f"/etc/systemd/system/{lan.BOOT_UNIT}"] == lan.boot_unit()
    assert host.index(f"systemctl enable -q {lan.BOOT_UNIT}") < arm
    # The controller can reach the host at its mgmt address from now on.
    assert known.read_text() == "10.42.1.254 ssh-ed25519 AAAAhostkey\n"
    assert lan.state(tmp_path) == lan.CLOSING
    assert "open https://10.42.1.2:8443 over Tailscale" in "\n".join(c.log)
    # Another run, without --close-lan, keeps it closed while the timer runs.
    again = ctx(reach=reach)
    apply.stage_host(again)
    assert reach.files[cluster] == c.files["firewall/cluster.fw"]
    # Kept closed: the timer stops, and later runs keep it closed.
    apply.confirm_lan(again)
    assert reach.revert is None and lan.state(tmp_path) == lan.CLOSED
    apply.stage_host(ctx(reach=reach))
    assert reach.files[cluster] == c.files["firewall/cluster.fw"]
    # --open-lan gives the LAN its access back.
    apply.stage_host(ctx(reach=reach, open_lan=True))
    assert reach.files[cluster] == c.files["firewall/cluster-lan-open.fw"]
    assert lan.state(tmp_path) == lan.OPEN


def test_a_restart_during_a_close_opens_the_lan_at_boot():
    """The timer is transient and gone after a restart; the marker on the
    host's disk is not, and the boot unit opens the LAN while it is there."""
    arm = lan.arm_command()
    assert arm.index(f"touch {lan.MARKER}") < arm.index("systemd-run")
    assert f"/bin/sh -c '{lan.REOPEN}'" in arm
    assert lan.REOPEN == f"/bin/cp {lan.SAVED_OPEN} {lan.CLUSTER_FW} && /bin/rm -f {lan.MARKER}"
    unit = lan.boot_unit()
    assert f"ConditionPathExists={lan.MARKER}\n" in unit and f"ExecStart=/bin/sh -c '{lan.REOPEN}'\n" in unit
    assert "After=pve-cluster.service" in unit and "WantedBy=multi-user.target" in unit
    # Keeping it closed removes the marker, so the next boot leaves it closed.
    assert lan.DISARM.startswith(f"rm -f {lan.MARKER} && ")


def test_a_close_nobody_keeps_is_undone_and_the_controller_follows(ctx, tmp_path):
    reach = FakeReach()
    apply.stage_host(ctx(reach=reach, close_lan=True, known_hosts=tmp_path / "known_hosts"))
    reach.revert = "gone"  # the host restored the open file by itself
    deadline = lan.read(tmp_path)["deadline"]
    # The page counts the time down, and past it asks the host before it says anything.
    assert not lan.overdue(tmp_path) and lan.overdue(tmp_path, deadline + lan.GRACE_S + 1)
    assert lan.settle(tmp_path, lambda command: "gone\n") == lan.CLOSING
    with pytest.raises(NullBillError, match="too late"):
        apply.confirm_lan(ctx(reach=reach))
    # Open again, with the time the close ran out: the page says so until the next close.
    assert lan.read(tmp_path) == {"state": lan.OPEN, "lapsed": deadline}
    lan.write(tmp_path, lan.CLOSING, 0)
    assert lan.settle(tmp_path, lambda command: "armed\n") == lan.CLOSING and lan.settle(tmp_path, lambda command: "") == lan.CLOSING
    asked = []
    assert lan.settle(tmp_path, lambda command: asked.append(command) or "gone\n") == lan.OPEN
    assert asked == [lan.ARMED] and lan.read(tmp_path) == {"state": lan.OPEN, "lapsed": 0}
    c = ctx(reach=reach)
    apply.stage_host(c)
    assert reach.files["/etc/pve/firewall/cluster.fw"] == c.files["firewall/cluster-lan-open.fw"]


LAN_FAKE_SYSTEMCTL = """#!/bin/sh
# systemctl for lan.KEEP_CLOSED: stop, and is-active for the timer and the
# reopen it may have started; a reopen in progress finishes after $NB/runs
# questions, doing what the timer's service does.
case "$1 $3" in
  "stop "*) touch "$NB/stopped"; [ -e "$NB/stuck" ] && exit 1; exit 0 ;;
esac
case "$3" in
  *.timer) [ -e "$NB/armed" ] && { [ ! -e "$NB/stopped" ] || [ -e "$NB/stuck" ]; } ;;
  *.service)
    [ -e "$NB/runs" ] || exit 3
    n=$(cat "$NB/runs"); [ "$n" -gt 0 ] || exit 3
    echo $((n - 1)) >"$NB/runs"
    [ "$n" -gt 1 ] || { cp "$NB/open.fw" "$NB/cluster.fw"; rm -f "$NB/marker"; }
    exit 0 ;;
esac
"""


@pytest.mark.parametrize(
    ("before", "said"),
    [
        # Armed and never fired: closed, and the marker goes.
        ({"armed": "", "marker": ""}, "closed"),
        # Fired before anyone asked: the open file is back and the marker gone.
        ({"fired": ""}, "reopened"),
        # Fired just before the stop: its reopen is still running, and is waited out.
        ({"armed": "", "marker": "", "runs": "3"}, "reopened"),
        # A marker but the open file in place (copied, not yet unmarked).
        ({"marker": "", "fired": ""}, "reopened"),
    ],
)
def test_keep_closed_asks_the_host_only_after_the_timer_stopped(tmp_path, before, said):
    nb = tmp_path
    (nb / "bin").mkdir()
    (nb / "bin/systemctl").write_text(LAN_FAKE_SYSTEMCTL)
    (nb / "bin/systemctl").chmod(0o755)
    (nb / "open.fw").write_text("open\n")
    (nb / "cluster.fw").write_text("open\n" if "fired" in before else "closed\n")
    for name, text in before.items():
        if name != "fired":
            (nb / name).write_text(text)
    command = lan.KEEP_CLOSED.replace(lan.MARKER, str(nb / "marker"))
    command = command.replace(lan.SAVED_OPEN, str(nb / "open.fw")).replace(lan.CLUSTER_FW, str(nb / "cluster.fw"))
    env = {"PATH": f"{nb / 'bin'}:/usr/bin:/bin", "NB": str(nb)}
    done = subprocess.run(["sh", "-c", command.replace("sleep 1", "true")], capture_output=True, text=True, env=env, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, said), done.stderr
    assert (nb / "stopped").exists()
    assert not (nb / "marker").exists() or said == "reopened"
    if said == "closed":
        assert (nb / "cluster.fw").read_text() == "closed\n"


def test_keep_closed_fails_when_the_timer_does_not_stop(tmp_path):
    nb = tmp_path
    (nb / "bin").mkdir()
    (nb / "bin/systemctl").write_text(LAN_FAKE_SYSTEMCTL)
    (nb / "bin/systemctl").chmod(0o755)
    for name in ("armed", "marker", "stuck"):
        (nb / name).write_text("")
    command = lan.KEEP_CLOSED.replace(lan.MARKER, str(nb / "marker"))
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env={"PATH": f"{nb / 'bin'}:/usr/bin:/bin", "NB": str(nb)})
    assert done.returncode == 1 and "did not stop" in done.stderr and (nb / "marker").exists()


def test_a_reopen_during_keep_it_closed_is_recorded_open(ctx, tmp_path):
    """The timer fires between the page's press and the stop: the host says
    reopened, and the controller records open with when the close lapsed."""
    reach = FakeReach()
    apply.stage_host(ctx(reach=reach, close_lan=True, known_hosts=tmp_path / "known_hosts"))
    deadline = lan.read(tmp_path)["deadline"]
    reach.revert = "fired-meanwhile"
    with pytest.raises(NullBillError, match="too late"):
        apply.confirm_lan(ctx(reach=reach))
    assert lan.read(tmp_path) == {"state": lan.OPEN, "lapsed": deadline}


def test_confirm_needs_a_close_first(ctx):
    with pytest.raises(NullBillError, match="not being closed"):
        apply.confirm_lan(ctx())


def test_verify_reports_an_open_lan_as_degraded_not_failed(ctx, monkeypatch):
    seen = {}
    monkeypatch.setattr(apply.run, "run_verify", lambda *a, **kw: seen.update(kw) or [Result("PASS", "x")])
    c = ctx()
    apply.stage_verify(c)
    assert seen.pop("say") and seen.pop("browser_root") == c.home / "browser-ca" / "ca.crt"
    # The policy check asks Tailscale with the owner's client, once there is one.
    assert seen.pop("tailnet")() is None
    # home: where the check of direct connections leaves its finding for the page.
    assert seen == {"lan_state": "open", "lan_host": "pve.internal", "home": c.home}


def test_a_failed_playbook_stops_apply_before_later_stages(ctx):
    c = ctx(reach=FakeReach(fail_playbook="host-baseline.yml"))
    with pytest.raises(ApplyError, match="apply stopped at host: host-baseline.yml failed on PVE host"):
        run_apply(c)
    assert (c.home / "build" / "tofu").is_dir()
    assert c.reach.files == {}


def test_verify_stage_fails_on_any_fail(ctx, monkeypatch):
    def run_verify(*a, say, **kw):
        found = [Result("PASS", "a"), Result("FAIL", "b", "closed")]
        for result in found:
            say(result)
        return found

    monkeypatch.setattr(apply.run, "run_verify", run_verify)
    c = ctx()
    with pytest.raises(ApplyError, match="apply stopped at verify: 1 checks failed"):
        run_apply(c, only="verify")
    assert c.log == ["PASS     a", "FAIL     b: closed", "verify: the next setup runs every step in full, not only what changed"]
    assert c.reach.calls == [] and (c.home / apply.FULL_NEXT).exists()


def test_only_runs_one_stage(ctx):
    c = ctx()
    run_apply(c, only="render")
    assert c.reach.calls == [] and (c.home / "build" / "firewall" / "cluster.fw").is_file()
    with pytest.raises(NullBillError, match="unknown stage 'nope'"):
        run_apply(c, only="nope")


def test_secrets_never_reach_build(ctx):
    c = ctx()
    secret = c.secrets.ensure("forgejo_db_password")
    run_apply(c, only="render")
    for path in (c.home / "build").rglob("*"):
        if path.is_file():
            assert secret not in path.read_text()
    assert secret not in json.dumps(c.files)


def test_tofu_stage_runs_init_and_apply_with_everything_in_the_environment(ctx):
    c = ctx("small")
    apply.stage_tofu(c)
    local = [call for call in c.reach.calls if call[0] == "local"]
    assert [call[1][:2] for call in local] == [["tofu", "init"], ["tofu", "apply"], ["tofu", "plan"], ["tofu", "show"], ["tofu", "apply"]]
    # The image downloads first, on their own, then everything, from a saved plan.
    downloads = json.loads(c.files["tofu/main.tf.json"])["resource"]["proxmox_download_file"]
    assert local[1][1][5:] == [f"-target=proxmox_download_file.{name}" for name in sorted(downloads)]
    assert local[2][1] == ["tofu", "plan", "-input=false", "-no-color", "-out=nullbill.tfplan"]
    assert local[3][1] == ["tofu", "show", "-json", "nullbill.tfplan"]
    assert local[4][1] == ["tofu", "apply", "-input=false", "-no-color", "nullbill.tfplan"]
    assert all(call[2] == c.home / "tofu" for call in local)
    # As rendered, but for the pbs VM's protection, which waits until the VM was made whole once.
    rendered = json.loads(c.files["tofu/main.tf.json"])
    del rendered["resource"]["proxmox_virtual_environment_vm"]["pbs"]["lifecycle"]["prevent_destroy"]
    assert json.loads((c.home / "tofu" / "main.tf.json").read_text()) == rendered
    # The provider is held to the hashes the repository pins for it.
    assert local[0][1] == ["tofu", "init", "-input=false", "-no-color", "-lockfile=readonly"]
    assert (c.home / "tofu" / ".terraform.lock.hcl").read_text() == c.files["tofu/.terraform.lock.hcl"]
    init_env, _, env, _, _ = c.reach.envs
    assert "SSL_CERT_FILE" not in init_env
    assert env["SSL_CERT_FILE"] == str(c.home / "pve-root-ca.pem")
    assert env["PROXMOX_VE_API_TOKEN"].startswith("root@pam!nullbill=uuid-")
    assert env["PROXMOX_VE_API_TOKEN"] == c.secrets.get("pve_api_token")
    assert env["TF_VAR_state_passphrase"] == c.secrets.get("tofu_state_passphrase")
    assert env["TF_VAR_pve_endpoint"] == "https://pve.internal:8006/"
    assert env["TF_VAR_node_name"] == "pve"
    # Disk imports: SSH to the host apply reaches, known_hosts under a real home.
    assert env["TF_VAR_pve_ssh_address"] == "pve.internal"
    assert env["HOME"] == str(Path.home())
    assert json.loads(env["TF_VAR_ssh_authorized_keys"]) == ["ssh-ed25519 AAAAexample nullbill@nullbill"]
    # No secret lands in the state directory or build/.
    for path in (c.home / "tofu").rglob("*"):
        assert env["PROXMOX_VE_API_TOKEN"] not in path.read_text()
    unit = c.reach.files["/etc/systemd/system/nullbill-routes.service"]
    assert "ExecStart=/sbin/ip route replace 10.42.0.0/16 via 10.42.1.1" in unit


def test_tofu_stage_gives_the_nullbill_container_its_mgmt_leg_once(ctx):
    c = ctx("small")
    apply.stage_tofu(c)
    assert c.reach.nets[1] == "name=eth1,bridge=vmbr101,firewall=1,hwaddr=02:4e:42:00:01:02,ip=10.42.1.2/24,type=veth"
    assert c.reach.nets[0].startswith("name=eth0,bridge=vmbr0,")
    assert "systemctl restart nullbill-routes.service" in c.reach.nullbill[0]
    # PVE prints the MAC in capitals; the leg is kept.
    c.reach.nets[1] = c.reach.nets[1].replace("02:4e:42:00:01:02", "02:4E:42:00:01:02")
    c.reach.calls.clear()
    apply.stage_tofu(c)
    assert not [call for call in c.reach.calls if call[0] == "host" and call[1].startswith("pct set")]


def test_tofu_token_is_kept_and_remade_when_the_host_lost_it(ctx):
    c = ctx("small")
    first = apply.api_token(c)
    assert apply.api_token(c) == first
    adds = [call for call in c.reach.calls if call[1].startswith("pveum user token add")]
    assert len(adds) == 1
    c.reach.tokens.clear()
    assert apply.api_token(c) != first


def test_tofu_downloads_are_retried_with_growing_pauses_and_then_give_up(ctx, monkeypatch):
    pauses = []
    monkeypatch.setattr(apply.core, "sleep", pauses.append)
    c = ctx("small", reach=FakeReach(flaky={"tofu init": 1, "tofu apply -auto-approve -input=false -no-color -target=": 2}))
    apply.stage_tofu(c)
    assert pauses == [15, 15, 60]
    assert "tofu: tofu apply (downloads) failed (exit 1); trying again in 60 s" in c.log
    assert "/etc/systemd/system/nullbill-routes.service" in c.reach.files

    pauses.clear()
    c = ctx("small", reach=FakeReach(flaky={"tofu init": 9}))
    with pytest.raises(ApplyError, match="tofu init failed"):
        apply.stage_tofu(c)
    assert pauses == list(apply.DOWNLOAD_RETRY_S)
    assert not [call for call in c.reach.calls if call[0] == "local" and call[1][:2] == ["tofu", "apply"]]


def test_full_tofu_apply_is_not_retried(ctx, monkeypatch):
    monkeypatch.setattr(apply.core, "sleep", lambda s: pytest.fail("slept"))
    c = ctx("small", reach=FakeReach(flaky={"tofu apply -input=false -no-color nullbill.tfplan$": 1}))
    with pytest.raises(ApplyError, match=r"tofu: tofu apply failed \(exit 1\)"):
        apply.stage_tofu(c)


def test_tofu_failure_stops_apply(ctx, monkeypatch):
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = ctx("small", reach=FakeReach(fail_local=["tofu", "apply"]))
    with pytest.raises(ApplyError, match=r"apply stopped at tofu: tofu apply \(downloads\) failed"):
        apply.stage_tofu(c)
    assert "/etc/systemd/system/nullbill-routes.service" not in c.reach.files


def test_windows_needs_an_iso_before_tofu(ctx, monkeypatch):
    monkeypatch.delenv("TF_VAR_windows_iso", raising=False)
    c = ctx("mid")
    c.reach.isos = ["local:iso/debian-13.iso"]
    with pytest.raises(ApplyError, match="Proxmox holds no Windows ISO; upload one"):
        apply.stage_tofu(c)
    assert [call for call in c.reach.calls if call[0] == "local"] == []
    c.reach.isos += ["local:iso/Win11_English_x64.iso", "nb-data:iso/windows-server.iso"]
    with pytest.raises(ApplyError, match=r"more than one Windows ISO in Proxmox \(local:iso/Win11_English_x64.iso, nb-data"):
        apply.stage_tofu(c)


def test_tofu_finds_the_windows_iso_the_owner_uploaded(ctx, monkeypatch):
    monkeypatch.delenv("TF_VAR_windows_iso", raising=False)
    c = ctx("mid")
    c.reach.isos = ["local:iso/debian-13.iso", "local:iso/Win11_English_x64.iso"]
    apply.stage_tofu(c)
    assert "tofu: Windows guests install from local:iso/Win11_English_x64.iso" in c.log
    local = [call for call in c.reach.calls if call[0] == "local"]
    envs = [env for call, env in zip(local, c.reach.envs, strict=True) if call[1][0] == "tofu"]
    assert envs and all(env["TF_VAR_windows_iso"] == "local:iso/Win11_English_x64.iso" for env in envs)
    # Without Windows in the plan, Proxmox is not asked.
    s = ctx("small")
    apply.stage_tofu(s)
    assert ("host", apply.ISO_LIST) not in s.reach.calls


def passing_verify(*_args, say, **_kw) -> list[Result]:
    say(Result("PASS", "everything"))
    return [Result("PASS", "everything")]


def test_a_full_apply_runs_every_stage_against_the_stand_ins(ctx, monkeypatch, tailnet):
    monkeypatch.setattr(apply.run, "run_verify", passing_verify)
    c = with_client(ctx("small"))
    c.secrets.set("ntfy_topic", "nullbill-topic")
    c.secrets.set("claude_oauth_token", "sk-ant-oat-notarealtoken")
    (c.home / "web").mkdir()
    run_apply(c)
    ran = [call[1] for call in c.reach.calls if call[0] == "playbook"]
    for playbook in (
        "host-baseline.yml",
        "console.yml",
        "router.yml",
        "egress-proxy.yml",
        "updates.yml",
        "step-ca.yml",
        "tls-cert.yml",
        "postgres.yml",
        "monitoring.yml",
        "forgejo.yml",
        "ci-runner.yml",
        "ci-runner-seal.yml",
        "runner-dispatcher.yml",
        "operator.yml",
        "agent-ssh.yml",
        "log-shipper.yml",
        "vpn.yml",
    ):
        assert playbook in ran, playbook
    assert ran.index("forgejo.yml") < ran.index("runner-dispatcher.yml") and ran.index("postgres.yml") < ran.index("forgejo.yml")
    assert c.log[-1] == "PASS     everything"
    # Again: nothing is baked or made twice, and with nothing changed no
    # playbook runs.
    secrets = dict(c.secrets.data)
    c.reach.calls.clear()
    run_apply(c)
    assert [call[1] for call in c.reach.calls if call[0] == "playbook"] == []
    assert c.secrets.data == secrets


def inference_runs(c):
    return [(call[1], call[2], call[3]) for call in c.reach.calls if call[0] == "playbook"]


def test_inference_stage_gives_the_container_the_card_once_and_room_to_build(ctx):
    c = ctx("mid")
    apply.stage_inference(c)
    runs = inference_runs(c)
    assert [r[0] for r in runs] == ["nvidia-host.yml", "inference.yml", "model-gateway.yml"]
    assert list(runs[0][1]) == ["pve"] and list(runs[1][1]) == ["inference"] and list(runs[2][1]) == ["model-gateway"]
    ct = c.reach.inference_ct
    want = ["/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm", "/dev/nvidia-uvm-tools"]
    assert [v.split(",")[0] for _, v in sorted(ct["devs"].items())] == want
    assert all(v.endswith(",gid=44,mode=0660") for v in ct["devs"].values())
    assert ct["restarts"] == 1
    memory = c.bare["guests"]["inference"]["memory_mib"]
    assert ct["memory"] == ([apply.BUILD_MEMORY_MIB, memory] if memory < apply.BUILD_MEMORY_MIB else [])
    version, sha256 = llm.nvidia_pin()
    model = c.model["models"][c.bare["inference"]["model"]]
    inference, gateway = runs[1][2], runs[2][2]
    assert inference["inference_nvidia_version"] == version and inference["inference_nvidia_sha256"] == sha256
    assert (inference["inference_model_url"], inference["inference_model_sha256"]) == (model["url"], model["sha256"])
    # The model card's settings, not llama.cpp's defaults for every model.
    assert inference["inference_sampling"] == model["sampling"] and inference["inference_sampling"]["top_k"] == 20
    assert inference["inference_reasoning"] == model.get("reasoning", "auto")
    assert inference["inference_cache_type"] == model.get("cache_type", "f16")
    assert inference["inference_listen"] == c.bare["guests"]["inference"]["ip"]
    assert inference["inference_api_key"] == gateway["model_gateway_backend_key"] == c.secrets.data["inference_key"]
    assert gateway["model_gateway_key"] == c.secrets.data["model_gateway_key"] and gateway["model_gateway_key"].startswith("sk-")
    assert gateway["model_gateway_backend"] == "http://inference.nullbill.internal:8080/v1"
    # Browsers and extensions open it by address, with the browser CA's certificate.
    crt = c.home / browserca.DIR / "model-gateway.crt"
    assert gateway["model_gateway_browser_cert"] == crt.read_text()
    want = browserca.sans(["model-gateway.nullbill.internal"], [c.bare["guests"]["model-gateway"]["ip"]])
    assert browserca.current(c.home / browserca.DIR / "ca.crt", crt, want)
    assert gateway["model_gateway_model"] == c.bare["inference"]["model"]
    # Clients in the build zone check the gateway's certificate.
    assert c.reach.trusted == ["2019"]
    # Again: the card is in place, nothing restarts, the keys stay.
    secrets = dict(c.secrets.data)
    c.reach.calls.clear()
    apply.stage_inference(c)
    assert ct["restarts"] == 1
    assert not [x for x in host_calls(c) if isinstance(x, str) and x.startswith("pct set 2020 --dev")]
    assert c.secrets.data == secrets


def test_a_new_driver_stops_the_inference_container_before_the_host_installs_it(ctx):
    c = ctx("mid")
    c.reach.files["/sys/module/nvidia/version"] = "580.95.05\n"
    apply.stage_inference(c)
    calls = [call[1] for call in c.reach.calls if call[0] in ("host", "playbook")]
    assert calls.index("pct shutdown 2020 --timeout 120 --forceStop 1") < calls.index("nvidia-host.yml")
    assert c.reach.inference_ct["status"] == "running"


def test_a_card_the_driver_does_not_list_stops_apply_with_where_to_look(ctx):
    c = ctx("mid")
    c.reach.unlisted_gpus.add("0000:01:00.0")
    with pytest.raises(ApplyError, match="does not list the card at 0000:01:00.0; nvidia-smi"):
        apply.stage_inference(c)
    assert "inference.yml" not in [r[0] for r in inference_runs(c)]


def test_inference_stage_does_nothing_without_local_models(ctx):
    c = ctx("small")
    apply.stage_inference(c)
    assert c.reach.calls == []


def test_a_host_that_stops_answering_fails_the_stage_instead_of_crashing(monkeypatch, tmp_path):
    def hang(argv, **kwargs):
        raise apply.reach.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(apply.reach.subprocess, "run", hang)
    reach = apply.SshReach("root@192.0.2.10", tmp_path)
    assert reach.host("vzdump 2010", timeout=5) == (124, "", "no answer from the host within 5 s")


@pytest.mark.parametrize(
    ("said", "tries"),
    [
        ("ssh: connect to host 192.0.2.10 port 22: Connection refused\n", 4),
        ("kex_exchange_identification: read: Connection reset by peer\n", 4),
        # The command may have run: sending it again could do it twice.
        ("client_loop: send disconnect: Broken pipe\n", 1),
        ("Connection to 192.0.2.10 closed by remote host.\n", 1),
    ],
)
def test_a_command_is_sent_again_only_when_ssh_never_reached_the_host(monkeypatch, tmp_path, said, tries):
    sent, slept = [], []

    def refused(argv, **kwargs):
        sent.append(argv)
        return apply.reach.subprocess.CompletedProcess(argv, 255, "", said)

    monkeypatch.setattr(apply.reach.subprocess, "run", refused)
    monkeypatch.setattr(apply.reach.time, "sleep", slept.append)
    assert apply.SshReach("root@192.0.2.10", tmp_path).host("pct start 2010") == (255, "", said)
    assert len(sent) == tries and slept == list(apply.reach.CONNECT_AGAIN_S[: tries - 1])


def test_ansible_waits_for_a_vm_that_is_still_booting(monkeypatch, tmp_path):
    seen = {}

    def run(argv, env, check):
        seen.update(env)
        return apply.reach.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(apply.reach.subprocess, "run", run)
    assert apply.SshReach("root@192.0.2.10", tmp_path).playbook("router.yml", {}, {}) == 0
    assert seen["ANSIBLE_SSH_RETRIES"] == "12"


# Disks kept from a previous OS (docs/adr/0007-legacy-disks.md).
OLD = "ata-SYNTHETIC_HDD_0002"


def legacy_config(**pin):
    return {**fixture_config("large"), "disks": {OLD: {"use": "legacy", **pin}}}


# probe.NTFS_CHECK's output, as the real tools print it (tools/host-check).
CLEAN_NTFS = "== /dev/sda2\nprobe=0\n\tVolume Flags: 0x0000\njournal=j7d2c7ac4888b\n"
OPEN_JOURNAL = (
    "== /dev/sda2\nThe disk contains an unclean file system (0, 0).\nMetadata kept in Windows cache, refused to mount.\n"
    "probe=14\n\tVolume Flags: 0x0000\njournal=jb95e30db0b42\n"
)


def replan(c, config, ntfs=None):
    """The same host, planned again from a changed config.yaml; ntfs is what
    the probe read of the old disk's NTFS partition, if it read anything."""
    from conftest import write_raw

    from nullbill.probe import parse

    c.model = build_model(config)
    raw = write_raw(c.home / "raw", "large")
    if ntfs:
        (raw / "ntfs.out").write_text(ntfs)
        (raw / "ntfs.rc").write_text("0\n")
    c.plan = build_plan(c.model, parse(raw))
    c.files = render_all(c.plan, c.model)


def host_calls(c):
    return [call[1] for call in c.reach.calls if call[0] in ("host", "local")]


def index_of(calls, start):
    found = [i for i, call in enumerate(calls) if (call if isinstance(call, str) else " ".join(call)).startswith(start)]
    assert found, start
    return found[0]


def test_a_kept_disk_is_mounted_before_tofu_then_shared_and_left_alone_next_time(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_host(c)
    assert c.reach.calls[0][3]["host_baseline_ntfs"] is True
    c.reach.calls.clear()
    apply.stage_tofu(c)
    apply.stage_files(c)
    calls = host_calls(c)
    mount = index_of(calls, f"{apply.LEGACY} mount {OLD} 2 0123456789ABCDEF ntfs ro data 101000 101000")
    tofu = index_of(calls, "tofu init")
    attach = index_of(calls, "pct set 2023 --mp0 ")
    assert mount < index_of(calls, "/usr/local/sbin/nb-backup-disk") < tofu < attach
    assert c.reach.files_ct["mps"] == {"mp0": "/mnt/nb-legacy/data,mp=/srv/share/data,backup=0,ro=1"}
    assert c.reach.files_ct["status"] == "running"
    files = [call for call in c.reach.calls if call[0] == "playbook" and call[1] == "files.yml"]
    (play,) = files
    assert play[2] == {"files": connection(c, "files")}
    assert play[3]["files_shares"] == [{"name": "data", "read_only": True}]
    assert play[3]["files_password"] == c.secrets.data["files_share_password"] and len(play[3]["files_password"]) >= 24
    assert json.loads((c.home / "disks.json").read_text())["mounts"] == [
        {
            "disk": OLD,
            "n": 2,
            "uuid": "0123456789ABCDEF",
            "fstype": "ntfs",
            "mode": "ro",
            "name": "data",
            "mount": "/mnt/nb-legacy/data",
            "used_bytes": 3000000000000,
            "size_bytes": 4000000000000,
        }
    ]
    assert "files" in apply.shippers(c)
    # Nothing changed: the disk is kept, the guest keeps running, the password stays.
    password = c.secrets.data["files_share_password"]
    c.reach.calls.clear()
    apply.stage_tofu(c)
    apply.stage_files(c)
    calls = host_calls(c)
    restarts = ("pct set 2023", "pct shutdown 2023", "pct reboot 2023", "pct start 2023")
    assert not [x for x in calls if isinstance(x, str) and x.startswith(restarts)]
    assert not [line for line in c.log[-3:] if "mounted partition" in line]
    assert c.secrets.data["files_share_password"] == password


def test_switching_to_read_write_stops_the_guest_before_the_host_remounts(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    replan(c, legacy_config(mode="rw"))
    c.reach.calls.clear()
    apply.stage_tofu(c)
    calls = host_calls(c)
    assert index_of(calls, "pct shutdown 2023") < index_of(calls, f"{apply.LEGACY} mount {OLD} 2 0123456789ABCDEF ntfs rw data")
    assert c.reach.files_ct["mps"]["mp0"].endswith(",ro=0")
    assert c.reach.files_ct["status"] == "running"


def test_read_write_is_checked_before_the_share_stops(ctx, monkeypatch):
    """Windows did not shut the disk down fully: the run stops with the disk
    still mounted read-only and its guest running, not after the unmount."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    replan(c, legacy_config(mode="rw"))
    c.reach.ntfs = OPEN_JOURNAL
    c.reach.calls.clear()
    with pytest.raises(
        ApplyError,
        match=r"partition 2 stays read-only: Windows did not shut it down fully.*discard_journal: \[jb95e30db0b42\].*Nothing was changed",
    ):
        apply.stage_tofu(c)
    changing = ("pct shutdown", "pct set", f"{apply.LEGACY} mount", f"{apply.LEGACY} unmount", "tofu")
    assert not [x for x in host_calls(c) if (x if isinstance(x, str) else " ".join(x)).startswith(changing)]
    assert c.reach.files_ct["status"] == "running" and c.reach.legacy["data"][1] == "ro"


def test_the_journal_the_owner_named_is_the_one_the_host_may_discard(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    named = legacy_config(mode="rw", discard_journal=["jb95e30db0b42"])
    replan(c, named, ntfs=OPEN_JOURNAL)
    # Windows has used the disk since the owner confirmed: another journal.
    c.reach.ntfs = OPEN_JOURNAL.replace("jb95e30db0b42", "j1f63daad72c7")
    with pytest.raises(ApplyError, match="The journal you confirmed is not the one on the disk now"):
        apply.stage_tofu(c)
    assert c.reach.journals == [] and c.reach.files_ct["status"] == "running" and c.reach.legacy["data"][1] == "ro"
    c.reach.ntfs = OPEN_JOURNAL
    apply.stage_tofu(c)
    assert c.reach.journals == ["jb95e30db0b42"] and c.reach.legacy["data"][1] == "rw"
    assert [line for line in c.log if "read-write at /mnt/nb-legacy/data, after discarding the journal Windows left" in line]
    assert c.reach.files_ct["status"] == "running"
    # The next run, the probe still as old as before: mounted already, nothing is checked or discarded again.
    c.reach.calls.clear()
    apply.stage_tofu(c)
    assert c.reach.journals == ["jb95e30db0b42"]
    assert not [x for x in host_calls(c) if isinstance(x, str) and probe.NTFS_CHECK in x]


def test_a_disk_mounted_without_the_safe_flags_is_mounted_again_with_its_guests_stopped(ctx, monkeypatch):
    """An older nb-legacy-disk mounted it without nodev, nosuid and
    nosymfollow (its list says unflagged): the next run stops the guests
    that hold a copy of the mount, mounts it again and starts them."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    uuid, mode, fstype, _ = c.reach.legacy["data"]
    c.reach.legacy["data"] = (uuid, mode, fstype, "unflagged")
    c.reach.calls.clear()
    apply.stage_tofu(c)
    calls = host_calls(c)
    assert index_of(calls, "pct shutdown 2023") < index_of(calls, f"{apply.LEGACY} mount {OLD} 2 {uuid} ntfs ro data")
    assert c.reach.legacy["data"][3] == "mounted" and c.reach.files_ct["status"] == "running"


def test_a_mount_refused_after_the_share_stopped_starts_it_again(ctx, monkeypatch):
    """The early check could not tell (no ntfs-3g answer), the host script
    refuses at the mount: the files guest, stopped for it, runs again."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    replan(c, legacy_config(mode="rw"))
    c.reach.ntfs = ""
    real = c.reach.kept

    def refuse(command):
        if command.startswith(f"{apply.LEGACY} mount") and " rw " in command:
            return 1, "", "nb-legacy-disk: /dev/disk/by-id/x cannot be read-write: Windows did not shut it down fully\n"
        return real(command)

    c.reach.kept = refuse
    with pytest.raises(ApplyError, match="Windows did not shut it down fully"):
        apply.stage_tofu(c)
    assert c.reach.files_ct["status"] == "running"
    assert [line for line in c.log if "started the files guest again" in line]


def test_dropping_a_kept_disk_detaches_it_then_unmounts_it_and_wipes_nothing(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    replan(c, fixture_config("large"))
    assert "files" not in c.bare["guests"]
    c.reach.calls.clear()
    apply.stage_tofu(c)
    calls = host_calls(c)
    detach = index_of(calls, "pct set 2023 --delete mp0")
    assert index_of(calls, "pct shutdown 2023") < detach < index_of(calls, f"{apply.LEGACY} unmount data") < index_of(calls, "tofu init")
    assert c.reach.legacy == {} and c.reach.files_ct["mps"] == {}
    assert not [x for x in calls if "wipefs" in " ".join(x if isinstance(x, list) else [x])]
    # No longer mounted, but still kept from a wipe until a conversion with a copy or discard_data.
    assert json.loads((c.home / "disks.json").read_text()) == {"mounts": [], "unconverted": ["ata-SYNTHETIC_HDD_0002"]}


def test_share_false_keeps_the_mount_but_no_guest(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config(share=False))
    apply.stage_tofu(c)
    assert "data" in c.reach.legacy
    assert not [x for x in host_calls(c) if isinstance(x, str) and x.startswith("pct set 2023")]
    apply.stage_files(c)
    assert "files.yml" not in [call[1] for call in c.reach.calls if call[0] == "playbook"]


def test_a_refused_mount_stops_apply_before_tofu(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config(mode="rw"))
    real = c.reach.kept

    def refuse(command):
        if command.startswith(f"{apply.LEGACY} mount"):
            return 1, "", "nb-legacy-disk: /dev/disk/by-id/x cannot be read-write: it holds a hibernated Windows\n"
        return real(command)

    c.reach.kept = refuse
    with pytest.raises(ApplyError, match="it holds a hibernated Windows"):
        apply.stage_tofu(c)
    assert not [call for call in c.reach.calls if call[0] == "local" and call[1][0] == "tofu"]


def test_the_pbs_disk_is_never_one_apply_kept(ctx, monkeypatch, tmp_path):
    """Safety rule 2 at apply: even if the probe missed the mount, a disk that
    disks.json records as kept is not handed to nb-backup-disk, however often
    the refused run is repeated."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("mid")
    kept = json.dumps({"mounts": [{"disk": "ata-SYNTHETIC_HDD_0002", "name": "data"}]})
    (c.home / "disks.json").write_text(kept)
    c.reach.legacy = {"data": ("AB", "ro", "ntfs", "unmounted")}
    # Through the whole stage: unmounting the dropped disk rewrites disks.json first.
    with pytest.raises(ApplyError, match="was kept as legacy and has no verified copy; it is not erased"):
        apply.stage_tofu(c)
    assert json.loads((c.home / "disks.json").read_text())["unconverted"] == ["ata-SYNTHETIC_HDD_0002"]
    # The same run again, and again from a fresh context, refuses too.
    with pytest.raises(ApplyError, match="it is not erased"):
        apply.stage_tofu(c)
    with pytest.raises(ApplyError, match="it is not erased"):
        apply.stage_tofu(ctx("mid", reach=c.reach))
    assert c.reach.backup_disk is None
    # The owner's word that the files are elsewhere lets it go, and the disk
    # is no longer protected once it is converted.
    config = fixture_config("mid") | {"disks": {"ata-SYNTHETIC_HDD_0002": {"use": "pbs", "wipe": True, "discard_data": True}}}
    c2 = ctx("mid", config=config, reach=c.reach)
    apply.stage_tofu(c2)
    assert c.reach.backup_disk == ["ata-SYNTHETIC_HDD_0002", "1"]
    assert json.loads((c.home / "disks.json").read_text())["unconverted"] == []


def test_a_full_apply_with_a_kept_disk(ctx, monkeypatch, tailnet):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.run, "run_verify", passing_verify)
    c = with_client(ctx("large", config=legacy_config()))
    c.secrets.set("ntfy_topic", "nullbill-topic")
    (c.home / "web").mkdir()
    run_apply(c)
    ran = [call[1] for call in c.reach.calls if call[0] == "playbook"]
    assert "files.yml" in ran and ran.index("updates.yml") < ran.index("files.yml")
    shipped = [call[2] for call in c.reach.calls if call[0] == "playbook" and call[1] == "log-shipper.yml"]
    assert any("files" in hosts for hosts in shipped)


def converting(facts, ctx, evacuate=True, use="pbs"):
    """The large host after a first apply kept its old disk: mounted, shared, recorded."""
    probed = copy.deepcopy(facts("large"))
    disk = next(d for d in probed["disks"] if d["id"] == OLD)
    disk["partitions"][1] |= {"mounts": ["/mnt/nb-legacy/data"], "used_bytes": 100 * 2**30}
    how = {"evacuate": "local-lvm"} if evacuate else {"discard_data": True}
    config = fixture_config("large") | {"disks": {OLD: {"use": use, "wipe": True, **how}}}
    c = ctx("large", config=config, probed=probed)
    c.reach.legacy = {"data": ("0123456789ABCDEF", "ro", "ntfs", "mounted")}
    c.reach.files_ct |= {"exists": True, "mps": {"mp0": "/mnt/nb-legacy/data,mp=/srv/share/data,backup=0,ro=1"}}
    (c.home / "disks.json").write_text(json.dumps({"mounts": [{"disk": OLD, "name": "data", "mount": "/mnt/nb-legacy/data"}]}))
    return c


def test_converting_a_kept_disk_copies_it_first_then_wipes_and_shares_the_copy(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx)
    apply.stage_tofu(c)
    apply.stage_files(c)
    calls = host_calls(c)
    stop = index_of(calls, "pct shutdown 2023")
    run = index_of(calls, "systemd-run --unit=nb-legacy-copy-data")
    unmount = index_of(calls, f"{apply.LEGACY} unmount data")
    wipe = index_of(calls, "/usr/local/sbin/nb-backup-disk")
    assert stop < run < unmount < wipe < index_of(calls, "tofu init")
    assert c.reach.copy_runs == [("nb-legacy-copy-data", "data", "local-lvm", "2023", "106", OLD)]
    assert c.reach.backup_disk == [OLD, "1"]
    assert c.reach.files_ct["mps"] == {"mp0": "local-lvm:vm-2023-disk-0,mp=/srv/share/data,backup=1"}
    assert c.reach.files_ct["status"] == "running" and c.reach.legacy == {}
    (play,) = [call for call in c.reach.calls if call[0] == "playbook" and call[1] == "files.yml"]
    assert play[3]["files_shares"] == [{"name": "data", "read_only": False}]
    assert "tofu: data: 1200 files, 102400 MiB copied to local-lvm:vm-2023-disk-0 and checked" in c.log
    assert "tofu: nb-legacy-copy: 51200 MiB copied" in c.log
    # The next run, before a new probe: the copy is recorded, nothing is copied or changed again.
    c.reach.calls.clear()
    apply.stage_tofu(c)
    host = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert len(c.reach.copy_runs) == 1 and not [x for x in host if x.startswith(("pct set", "pct shutdown"))]


def test_a_kept_disk_made_storage_takes_its_copy_back_checked(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx, use="storage")
    apply.stage_tofu(c)
    calls = host_calls(c)
    run = index_of(calls, "systemd-run --unit=nb-legacy-copy-data")
    wipe = index_of(calls, apply.STORAGE_DISK)
    move = next(i for i, x in enumerate(calls) if isinstance(x, str) and x.startswith("systemd-run") and " move " in x)
    assert run < index_of(calls, f"{apply.LEGACY} unmount data") < wipe < index_of(calls, "tofu init") < move
    assert c.reach.storage_disks == {OLD: ("1", "nb-data")}
    assert c.reach.copy_runs[1] == ("nb-legacy-copy-data", "move", "data", "local-lvm:vm-2023-disk-0", "nb-data", "2023")
    # The guest takes the copy on the storage disk; the first copy is freed.
    assert c.reach.files_ct["mps"] == {"mp0": "nb-data:vm-2023-disk-0,mp=/srv/share/data,backup=1"}
    assert c.reach.freed == ["local-lvm:vm-2023-disk-0"] and c.reach.moved == []
    assert c.reach.files_ct["status"] == "running"
    assert "tofu: data: moved to nb-data:vm-2023-disk-0 and checked" in c.log
    # The next run changes nothing.
    c.reach.calls.clear()
    apply.stage_tofu(c)
    host = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert len(c.reach.copy_runs) == 2 and not [x for x in host if x.startswith(("pct set", "pct shutdown", "pvesm free"))]


def test_a_move_that_fails_keeps_the_first_copy(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx, use="storage")
    real = c.reach.copy

    def copy_then_fail(command):
        if " move " in command:
            c.reach.copy_fails = True
        return real(command)

    c.reach.copy = copy_then_fail
    with pytest.raises(ApplyError, match="moving the copy data to nb-data failed; it stays on local-lvm:vm-2023-disk-0"):
        apply.stage_tofu(c)
    assert c.reach.copies["data"].split()[1] == "local-lvm:vm-2023-disk-0" and c.reach.freed == []


def test_a_moved_copy_waits_for_the_guest_before_its_old_volume_is_freed(ctx, facts, monkeypatch):
    """apply stopped after the move: the record names the new volume, the guest the old one."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    probed = copy.deepcopy(facts("large"))
    record = "data nb-data:vm-2023-disk-1 106 1200 107374182400 " + OLD
    record_fields = {"size_gib": 106, "files": 1200, "bytes": 107374182400, "disk": OLD}
    probed["copies"] = [{"name": "data", "volume": "nb-data:vm-2023-disk-1", **record_fields}]
    config = fixture_config("large") | {"disks": {OLD: {"use": "storage", "wipe": True, "evacuate": "local-lvm"}}}
    c = ctx("large", config=config, probed=probed)
    c.reach.copies = {"data": record}
    c.reach.moved = [("data", "local-lvm:vm-2023-disk-0")]
    c.reach.storage_disks = {OLD: ("1", "nb-data")}
    c.reach.files_ct |= {"exists": True, "status": "running", "mps": {"mp0": "local-lvm:vm-2023-disk-0,mp=/srv/share/data,backup=1"}}
    apply.stage_tofu(c)
    assert c.reach.files_ct["mps"] == {"mp0": "nb-data:vm-2023-disk-1,mp=/srv/share/data,backup=1"}
    assert c.reach.freed == ["local-lvm:vm-2023-disk-0"] and c.reach.moved == []
    assert len(c.reach.copy_runs) == 0


def test_a_copy_the_owner_moved_in_pve_stays_where_it_is(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    probed = copy.deepcopy(facts("large"))
    record_fields = {"size_gib": 106, "files": 1200, "bytes": 107374182400, "disk": OLD}
    probed["copies"] = [{"name": "data", "volume": "local-lvm:vm-2023-disk-0", **record_fields}]
    config = fixture_config("large") | {"disks": {OLD: {"use": "storage", "wipe": True}}}
    c = ctx("large", config=config, probed=probed)
    c.reach.copies = {"data": "data local-lvm:vm-2023-disk-0 106 1200 107374182400 " + OLD}
    c.reach.storage_disks = {OLD: ("1", "nb-data")}
    mps = {"mp0": "tank:subvol-2023-disk-0,mp=/srv/share/data,backup=1"}
    c.reach.files_ct |= {"exists": True, "status": "running", "mps": dict(mps)}
    apply.stage_tofu(c)
    assert c.reach.files_ct["mps"] == mps and c.reach.copy_runs == [] and c.reach.freed == []


def test_a_copy_that_fails_leaves_the_kept_disk_as_it_was(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx)
    c.reach.copy_fails = True
    with pytest.raises(ApplyError, match="copying data failed; the kept disk is as it was and is not converted: .*IMG_7"):
        apply.stage_tofu(c)
    calls = [call[1] for call in c.reach.calls if call[0] == "host"]
    assert not [x for x in calls if x.startswith((f"{apply.LEGACY} unmount", "/usr/local/sbin/nb-backup-disk"))]
    assert c.reach.legacy == {"data": ("0123456789ABCDEF", "ro", "ntfs", "mounted")} and c.reach.backup_disk is None


def users_of_the_disk(c):
    """Jellyfin shows the kept partition, the download client writes to a folder of it."""
    c.reach.media_ct |= {"exists": True, "status": "running", "mps": {"mp0": "/mnt/nb-legacy/data,mp=/media/data,ro=1"}}
    c.reach.torrents_ct |= {"exists": True, "status": "running", "mps": {"mp0": "/mnt/nb-legacy/data/Downloads,mp=/downloads"}}
    seen = []
    real = c.reach.copy

    def copy(command):
        if command.startswith("systemd-run") and " copy " in command:
            seen.append((c.reach.files_ct["status"], c.reach.media_ct["status"], c.reach.torrents_ct["status"]))
        return real(command)

    c.reach.copy = copy
    return seen


def test_every_guest_that_mounts_the_disk_is_stopped_while_it_is_copied(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx)
    seen = users_of_the_disk(c)
    apply.copy_disks(c)
    assert seen == [("stopped", "stopped", "stopped")]
    assert c.disks_change == c.shut_down == {"files", "jellyfin", "qbittorrent"}


def test_a_copy_that_fails_starts_again_what_it_stopped(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx)
    seen = users_of_the_disk(c)
    c.reach.copy_fails = True
    with pytest.raises(ApplyError, match="copying data failed"):
        apply.stage_tofu(c)
    assert seen == [("stopped", "stopped", "stopped")]
    assert (c.reach.files_ct["status"], c.reach.media_ct["status"], c.reach.torrents_ct["status"]) == ("running",) * 3


def test_a_run_that_fails_after_the_disks_leaves_the_shares_up(ctx, monkeypatch):
    """OpenTofu refuses: the guests stopped to unmount a disk run again."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=legacy_config())
    apply.stage_tofu(c)
    replan(c, legacy_config(mode="rw"))

    def refuses(*args, **kwargs):
        assert c.reach.files_ct["status"] == "stopped"
        raise ApplyError("tofu", "no")

    monkeypatch.setattr(apply.guests, "run_tofu", refuses)
    with pytest.raises(ApplyError, match="no"):
        apply.stage_tofu(c)
    assert c.reach.files_ct["status"] == "running"


def test_guests_stay_off_while_a_copy_reads_their_files(ctx, facts, monkeypatch):
    """The page's Stop this run, or a copy slower than its deadline, ends
    apply and not the copy, whose files must not change under it."""
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = converting(facts, ctx)
    users_of_the_disk(c)

    def stopped(seconds):
        raise SystemExit(143)

    monkeypatch.setattr(apply.core, "sleep", stopped)
    with pytest.raises(SystemExit):
        apply.stage_tofu(c)
    assert (c.reach.files_ct["status"], c.reach.media_ct["status"], c.reach.torrents_ct["status"]) == ("stopped",) * 3
    assert any("stay off until it is copied" in line for line in c.log)


def test_a_copy_still_running_is_waited_for_not_started_twice(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    c = converting(facts, ctx)
    c.reach.copy_runs.append(("nb-legacy-copy-data", "data", "local-lvm", "2023", "106", OLD))
    c.reach.copy_active["nb-legacy-copy-data"] = 3
    apply.stage_tofu(c)
    assert len(c.reach.copy_runs) == 1 and "data" in c.reach.copies


def test_discarding_a_kept_disk_copies_nothing_and_wipes_it(ctx, facts, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = converting(facts, ctx, evacuate=False)
    apply.stage_tofu(c)
    assert c.reach.copy_runs == [] and c.reach.backup_disk == [OLD, "1"] and c.reach.legacy == {}
    assert "files" not in c.bare["guests"]


def test_guests_in_proxied_zones_fetch_pinned_downloads_through_the_proxy(ctx):
    # A proxied zone resolves no outside names; get_url must go through Squid.
    c = ctx("mid")
    proxy = "http://10.42.2.10:3128"
    for name in ("step-ca", "monitoring", "operator", "pbs", "workspace"):
        assert connection(c, name)["downloads_proxy"] == proxy, name
    for name in ("router", "forgejo", "postgres", "vpn"):
        assert "downloads_proxy" not in connection(c, name), name
    apply.stage_ca(c)
    (hosts,) = [call[2] for call in c.reach.calls if call[0] == "playbook" and call[1] == "step-ca.yml"]
    assert hosts["step-ca"]["downloads_proxy"] == proxy


# Jellyfin (docs/adr/0009-media-server.md).
def media_config(**media):
    config = fixture_config("small")
    return {**config, "media": media} if media else config


def made_by_tofu(c):
    c.reach.media_ct["exists"] = True
    return c


def test_media_stage_gives_jellyfin_the_integrated_graphics_once_and_keeps_its_password(ctx):
    c = made_by_tofu(ctx("small"))
    apply.stage_media(c)
    ct = c.reach.media_ct
    assert ct["devs"] == {0: "/dev/dri/renderD128,gid=1000,mode=0660"} and ct["restarts"] == 1
    (play,) = [call for call in c.reach.calls if call[0] == "playbook"]
    assert play[1] == "jellyfin.yml" and list(play[2]) == ["jellyfin"]
    assert play[3] == {"jellyfin_proxy": "http://10.42.2.10:3128"}
    # No kept disk, so no library and no scan.
    assert c.reach.jellyfin == [["wait"], ["setup", "nullbill-admin"], ["encoding", "qsv", "/dev/dri/renderD128"]]
    calls = host_calls(c)
    # The device first, so Jellyfin starts with it; setup right after the role starts it.
    assert index_of(calls, "pct set 2024 --dev0 ") < index_of(calls, "pct exec 2024 -- /usr/local/sbin/nb-jellyfin wait")
    assert c.secrets.data["jellyfin_admin_password"] == "jellyfin-password"
    assert "media: finished Jellyfin's first-run setup; its admin is nullbill-admin" in c.log
    assert c.log[-1].startswith("media: from your devices on the tailnet Jellyfin is http://10.42.7.24:8096")
    # Again: the device is in place, nothing restarts.
    c.reach.calls.clear()
    apply.stage_media(c)
    assert ct["restarts"] == 1
    assert not [x for x in host_calls(c) if isinstance(x, str) and x.startswith(("pct set 2024", "pct reboot 2024"))]


def test_media_pinned_to_the_cpu_takes_the_graphics_off(ctx, facts):
    c = made_by_tofu(ctx("small"))
    apply.stage_media(c)
    c.model = build_model(media_config(transcode="cpu"))
    c.plan = build_plan(c.model, facts("small"))
    assert c.bare["media"]["transcode"] == "cpu"
    apply.stage_media(c)
    assert c.reach.media_ct["devs"] == {} and c.reach.media_ct["restarts"] == 2
    assert c.reach.jellyfin[-1] == ["encoding", "none"]


def test_media_stage_stops_when_the_host_shows_no_render_node(ctx):
    c = made_by_tofu(ctx("small"))
    c.reach.render_nodes = {}
    with pytest.raises(apply.ApplyError, match="no render node for the integrated graphics at 0000:00:02.0.*media.transcode: cpu"):
        apply.stage_media(c)
    assert not [call for call in c.reach.calls if call[0] == "playbook"]


def test_media_stage_does_nothing_without_the_media_workload(ctx):
    c = ctx("mid")
    apply.stage_media(c)
    assert c.reach.calls == []


def media_legacy_config(**pin):
    config = legacy_config(**pin)
    return {**config, "intent": {"workloads": [*config["intent"]["workloads"], "media"]}}


def test_jellyfin_gets_each_kept_disk_read_only_and_lets_go_before_the_host_unmounts_it(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = ctx("large", config=media_legacy_config(mode="rw"))
    apply.stage_tofu(c)
    ct = c.reach.media_ct
    # Read-write for the files guest, read-only for Jellyfin.
    assert c.reach.files_ct["mps"] == {"mp0": "/mnt/nb-legacy/data,mp=/srv/share/data,backup=0,ro=0"}
    assert ct["mps"] == {"mp0": "/mnt/nb-legacy/data,mp=/media/data,backup=0,ro=1"}
    assert ct["status"] == "running" and ct["restarts"] == 1
    calls = host_calls(c)
    assert index_of(calls, "tofu init") < index_of(calls, "pct shutdown 2024") < index_of(calls, "pct set 2024 --mp0 ")
    # Nothing changed: Jellyfin keeps running.
    c.reach.calls.clear()
    apply.stage_tofu(c)
    assert ct["restarts"] == 1
    assert not [x for x in host_calls(c) if isinstance(x, str) and x.startswith(("pct set 2024", "pct shutdown 2024"))]
    # The disk is no longer kept: Jellyfin lets go of it before the host unmounts it.
    replan(c, media_legacy_config(use="ignore"))
    c.reach.calls.clear()
    apply.stage_tofu(c)
    calls = host_calls(c)
    unmount = index_of(calls, f"{apply.LEGACY} unmount data")
    assert index_of(calls, "pct shutdown 2024") < index_of(calls, "pct set 2024 --delete mp0") < unmount
    assert ct["mps"] == {} and ct["status"] == "running"


def test_media_stage_adds_each_kept_disk_as_a_library(ctx):
    c = made_by_tofu(ctx("large", config=media_legacy_config()))
    apply.stage_media(c)
    # One scan, after the last library: Jellyfin starts none for a library
    # that is added while it scans (#91).
    assert c.reach.jellyfin[-2:] == [["library", "data", "/media/data"], ["scan"]]
    assert c.reach.jellyfin.count(["scan"]) == 1


# The owner's own accounts (owner.py).
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOwnerKeyForTestsOnlyNotARealKey00000000 laptop"


def owner_config(fixture="small", keys=(KEY,)):
    config = fixture_config(fixture)
    (name,) = [n for n, p in config["people"].items() if p["role"] == "owner"]
    config["people"][name] = {**config["people"][name], **({"ssh_keys": list(keys)} if keys else {})}
    return config


def test_forgejo_stage_makes_the_owners_user_with_the_keys_from_the_page(ctx):
    c = ctx("small", config=owner_config())
    login = owner.person(c.model)["login"]
    apply.stage_forgejo(c)
    user = owner.forgejo_user(login)
    assert c.reach.forgejo_owner == [([user, f"{user}@nullbill.internal"], KEY + "\n")]
    assert (c.secrets.data["forgejo_owner_user"], c.secrets.data["forgejo_owner_password"]) == (user, "owner-password")
    assert f"forgejo: your own user {user} has 1 SSH key(s) from the page" in c.log
    # A later login change keeps the user setup made.
    owner.person(c.model)["login"] = "someone-else@example.internal"
    apply.stage_forgejo(c)
    assert c.reach.forgejo_owner[-1][0][0] == user


def test_agents_stage_gives_the_workspace_the_owners_keys_even_without_an_agent_credential(ctx):
    c = ctx("small", config=owner_config())
    apply.stage_agents(c)
    assert c.reach.workspace_keys == [("2019", KEY + "\n")]
    assert "agents: the workspace takes 1 SSH key(s) of yours for root" in c.log
    # No keys on the page: the block goes, so a key taken off the page stops working.
    c = ctx("small", config=owner_config(keys=()))
    apply.stage_agents(c)
    assert c.reach.workspace_keys == [("2019", "")]


@pytest.mark.parametrize(
    ("login", "user"),
    [("dev-b@example.internal", "dev-b"), ("First.Last+tag@example.internal", "first.last-tag"), ("admin@example.internal", "owner"),
     ("__@example.internal", "owner"), ("a..b@github", "a-b")],
)  # fmt: skip
def test_the_owners_forgejo_user_is_named_from_the_login(login, user):
    assert owner.forgejo_user(login) == user


# Game servers (games.py).


def test_games_stage_runs_each_role_waits_and_makes_the_admins(ctx):
    c = ctx("large", config=games_config())
    apply.stage_games(c)
    plays = [call for call in c.reach.calls if call[0] == "playbook"]
    assert [(p[1], list(p[2])) for p in plays] == [
        ("game-minecraft.yml", ["minecraft"]),
        ("game-terraria.yml", ["terraria"]),
        ("game-factorio.yml", ["factorio"]),
    ]
    for play in plays:
        (name,) = play[2]
        assert play[3] == games.variables(c.bare, c.model, name)
        # The downloads go through the proxy, as everything else the guest fetches.
        assert play[2][name]["downloads_proxy"] == "http://10.42.2.10:3128"
    servers = c.reach.game_servers
    assert servers["2025"]["typed"] == ["op owner_a"] and servers["2027"]["typed"] == ["/promote owner_a"]
    # Terraria has no admins; every server is waited for before anything is typed.
    assert servers["2026"]["typed"] == [] and servers["2026"]["asked"] == ["wait"]
    assert servers["2025"]["asked"][:3] == ["wait", "admins", "console"]
    calls = host_calls(c)
    assert index_of(calls, f"pct exec 2025 -- {games.NB_GAME} wait {games.START_WAIT_S}") < index_of(
        calls, f"pct exec 2025 -- {games.NB_GAME} console"
    )
    assert f"games: Minecraft {MINECRAFT} answers at 10.42.8.25:25565" in c.log
    assert f"games: Terraria {TERRARIA} answers at 10.42.8.26:7777" in c.log
    assert f"games: Factorio {FACTORIO} answers at 10.42.8.27:34197" in c.log
    # The Minecraft it was set up with, for when the catalog has moved on and its mods have not.
    kept = json.loads((c.home / mods.KEPT).read_text())
    assert list(kept) == ["minecraft"] and kept["minecraft"]["version"] == MINECRAFT
    # Again: the admins are there, and nothing is typed.
    apply.stage_games(c)
    assert servers["2025"]["typed"] == ["op owner_a"] and servers["2027"]["typed"] == ["/promote owner_a"]


def test_games_stage_says_which_admin_the_game_does_not_know(ctx, monkeypatch):
    monkeypatch.setattr(apply.core, "sleep", lambda s: None)
    monkeypatch.setattr(games, "ADMIN_WAIT_S", 0.05)
    c = ctx("large", config=games_config())
    c.reach.no_such_player = {"owner_a"}
    apply.stage_games(c)
    assert "games: Minecraft did not make owner_a an admin; is the name spelled as in the game?" in c.log
    # The server runs all the same.
    assert f"games: Minecraft {MINECRAFT} answers at 10.42.8.25:25565" in c.log


def test_games_stage_stops_when_a_server_does_not_answer(ctx):
    c = ctx("large", config=games_config())
    answer = c.reach.guest

    def guest(vmid, argv, stdin=None):
        if argv[:2] == [games.NB_GAME, "wait"]:
            return 1, "", "nb-game: Minecraft did not answer within 600 s: [Errno 111] Connection refused\n"
        return answer(vmid, argv, stdin)

    c.reach.guest = guest
    with pytest.raises(ApplyError, match="minecraft: /usr/local/sbin/nb-game wait failed: nb-game: Minecraft did not answer within 600 s"):
        apply.stage_games(c)


def test_games_stage_does_nothing_without_a_game(ctx):
    c = ctx("large")
    apply.stage_games(c)
    assert c.reach.calls == []


# On demand (power.py).


def on_demand(ctx, *workloads, fixture="mid", config=None, **kw):
    """A context whose plan runs these workloads on demand."""
    config = copy.deepcopy(config or fixture_config(fixture))
    config["power"] = {name: {"run": "on-demand"} for name in workloads}
    return ctx(fixture, config=config, **kw)


def power_calls(c):
    return [x.removeprefix(power.COMMAND + " ") for x in host_calls(c) if isinstance(x, str) and x.startswith(power.COMMAND + " ")]


def test_host_stage_hands_nb_power_the_plans_rules(ctx):
    c = on_demand(ctx, "inference")
    apply.stage_host(c)
    rules = json.loads(c.reach.calls[0][3]["host_baseline_power"])
    assert rules == power.policy(c.plan) and list(rules["groups"]) == ["inference"]
    group = rules["groups"]["inference"]
    assert (group["title"], group["stop"], group["idle_minutes"]) == ("Local AI models", "auto", 30)
    assert [(g["name"], g["vmid"], g["kind"]) for g in group["guests"]] == [("inference", 2020, "lxc"), ("model-gateway", 2021, "lxc")]
    # Its certificate lasts a day and runs out while the guest is off.
    assert group["guests"][1]["certs"] == ["model-gateway.nullbill.internal"] and "certs" not in group["guests"][0]
    assert rules["ca"] == {"vmid": 2012, "url": "https://step-ca.nullbill.internal"}
    assert rules["headroom_mib"] == c.bare["power"]["headroom_mib"] > group["memory_mib"]


def test_certificates_nb_power_renews_are_those_apply_issues():
    assert set(power.CERT_GUESTS) == set(apply.TLS)


def test_setup_has_nb_power_start_what_runs_on_demand_and_stop_it_when_the_run_ends(ctx):
    c = on_demand(ctx, "inference")
    c.reach.inference_ct["status"] = "stopped"
    run_apply(c, only="inference")
    asked = power_calls(c)
    # The card first, which needs no running container; then through
    # nb-power, never pct start, so its memory is found first.
    assert asked[0] == "ensure inference" and "ensure model-gateway" in asked and asked[-1] == "setup end"
    assert asked.count("setup end") == 1 and "pct start 2020" not in host_calls(c)
    assert host_calls(c)[-1] == f"{power.COMMAND} setup end"
    said = [line for line in c.log if "on demand" in line]
    assert said == [
        "inference: started inference, which runs on demand, to set it up",
        "inference: started model-gateway, which runs on demand, to set it up",
        "on demand: inference is off again, as it was before setup",
        "on demand: model-gateway is off again, as it was before setup",
    ]
    # Guests that always run are never asked about.
    assert not [a for a in asked if "workspace" in a or "step-ca" in a]


def test_a_run_that_fails_still_stops_what_it_started(ctx):
    c = on_demand(ctx, "inference", reach=FakeReach(fail_playbook="model-gateway.yml"))
    with pytest.raises(ApplyError, match="model-gateway.yml failed"):
        run_apply(c, only="inference")
    assert power_calls(c)[-1] == "setup end" and c.reach.power_on == set()


def test_no_memory_for_a_guest_setup_must_start_stops_the_run_with_what_to_do(ctx):
    c = on_demand(ctx, "inference")
    c.reach.inference_ct["status"] = "stopped"
    c.reach.power_room = 0
    with pytest.raises(ApplyError, match="apply stopped at inference: setup has to start inference to configure it") as e:
        run_apply(c, only="inference")
    assert "on demand" in progress.advice(str(e.value), "inference")
    # The run still ends its hold: a start that failed part way may have left a guest on.
    assert power_calls(c) == ["ensure inference", "setup end"]


def test_a_host_without_nb_power_yet_says_to_run_setup_in_full(ctx, monkeypatch):
    c = on_demand(ctx, "inference")
    monkeypatch.setattr(c.reach, "nb_power", lambda argv: (127, "", "bash: nb-power: command not found"))
    with pytest.raises(ApplyError, match="the host has no nb-power yet; run setup in full once"):
        apply.guest_out(c, "inference", "inference", ["true"])


def test_what_does_not_fit_at_once_is_set_up_one_workload_at_a_time(ctx):
    c = on_demand(ctx, "inference", "agents", "linux-ci")
    c.reach.power_room = 4
    apply.stage_updates(c)
    runs = [sorted(call[2]) for call in c.reach.calls if call[0] == "playbook"]
    # Everything fits at once: one run on every guest.
    assert len(runs) == 1 and {"workspace", "inference", "model-gateway", "runner-dispatcher", "forgejo"} <= set(runs[0])
    assert power_calls(c) == ["ensure runner-dispatcher workspace inference model-gateway"]
    # It does not: the guests that always run, then each workload by itself.
    c = on_demand(ctx, "inference", "agents", "linux-ci")
    c.plan["power"].value["together"] = False
    apply.stage_updates(c)
    runs = [sorted(call[2]) for call in c.reach.calls if call[0] == "playbook"]
    assert runs[1:] == [["workspace"], ["inference", "model-gateway"], ["runner-dispatcher"]]
    assert "forgejo" in runs[0] and not set(runs[0]) & {"workspace", "inference", "model-gateway", "runner-dispatcher"}
    assert power_calls(c) == ["ensure workspace", "ensure inference model-gateway", "ensure runner-dispatcher"]
    assert "updates: stopped workspace again to make room; this run is done with it" in c.log
    # Each guest's playbook is marked done where it ran, as in one run.
    c.reach.calls.clear()
    apply.stage_updates(c)
    assert [call for call in c.reach.calls if call[0] == "playbook"] == []


def test_each_guest_reports_use_of_its_own_ports(ctx):
    c = ctx("mid")
    guests = apply.update_guests(c)
    # Not node_exporter's port, which monitoring scrapes, nor SSH: nb-busy counts sessions.
    assert guests["model-gateway"]["updates_busy_ports"] == [4000]
    assert guests["workspace"]["updates_busy_ports"] == []
    assert guests["forgejo"]["updates_busy_ports"] == [443]


def test_the_backup_server_gets_proxmoxs_fixes_too(ctx):
    guests = apply.update_guests(ctx("mid"))
    defaults = Path(__file__).parents[1] / "ansible/roles/updates/defaults/main.yml"
    own = yaml.safe_load(defaults.read_text())["updates_origins"]
    assert guests["pbs"]["updates_origins"] == [*own, "origin=Proxmox,codename=${distro_codename}"]
    assert not [n for n, g in guests.items() if n != "pbs" and "updates_origins" in g]


def test_what_a_run_started_stays_on_until_the_caller_ends_it(ctx):
    # The nightly checks the guests before they go off again.
    c = on_demand(ctx, "inference")
    apply.run_apply(c, only="updates", hold=True)
    assert power_calls(c)[-1].startswith("ensure ") and "setup end" not in power_calls(c)
    apply.end_hold(c)
    assert power_calls(c)[-1] == "setup end"


def test_a_guest_on_demand_that_is_off_stays_off_when_its_disks_change(ctx, monkeypatch):
    monkeypatch.setenv("TF_VAR_windows_iso", "local:iso/windows.iso")
    c = on_demand(ctx, "files", fixture="large", config=legacy_config())
    c.reach.files_ct["status"] = "stopped"
    apply.stage_tofu(c)
    # Its mount point is set; it sees the disk when it is next started.
    assert c.reach.files_ct["mps"] == {"mp0": "/mnt/nb-legacy/data,mp=/srv/share/data,backup=0,ro=1"}
    assert c.reach.files_ct["status"] == "stopped" and power_calls(c) == []
    apply.stage_files(c)
    assert power_calls(c) == ["ensure files"]
    # One that ran, and that apply stopped for the change, runs again after.
    c.reach.files_ct["status"] = "running"
    replan(c, {**legacy_config(mode="rw"), "power": {"files": {"run": "on-demand"}}})
    apply.stage_tofu(c)
    assert c.reach.files_ct["mps"]["mp0"].endswith(",ro=0") and c.reach.files_ct["status"] == "running"


def test_ansible_gives_up_on_a_vm_that_no_longer_answers(tmp_path, monkeypatch):
    # The first real desktop run sat silent for an hour and a half on one
    # task: through the host, a VM that stops answering sends nothing back.
    seen = {}

    def run(argv, env, check):
        seen["env"] = env
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(apply.reach.subprocess, "run", run)
    assert apply.SshReach(TARGET, tmp_path).playbook("desktop.yml", {"desktop": {}}, {}) == 0
    args = seen["env"]["ANSIBLE_SSH_ARGS"].split()
    # Ansible's own defaults stay, keepalives join them.
    assert args[:5] == ["-C", "-o", "ControlMaster=auto", "-o", "ControlPersist=60s"]
    assert "ServerAliveInterval=30" in args and "ServerAliveCountMax=10" in args


def test_a_ci_pool_no_longer_planned_leaves_no_bake_time_behind(ctx):
    """The host kept nullbill-ci-<pool>.prom after the pool was unticked,
    and CiImageOld paged for an image that was gone."""
    c = ctx("small")
    kept = f"{ci.TEXTFILE_DIR}/{ci.baked_file('linux-runner')}"
    gone = f"{ci.TEXTFILE_DIR}/{ci.baked_file('old-runner')}"
    other = f"{ci.TEXTFILE_DIR}/nullbill-updates.prom"
    for path in (kept, gone, other):
        c.reach.files[path] = ci.baked_metric("x", time.time())
    apply.forget_bakes(c)
    assert sorted(c.reach.files) == sorted([kept, other])
    assert "ci: forgot when old-runner was baked; it is no longer planned, so no alert asks for its image" in c.log
    # Without the dispatcher no pool is served, so none keeps its bake time.
    c = ctx("small", config=fixture_config("small") | {"services": {"runner-dispatcher": {"enabled": False}}})
    c.reach.files[kept] = "x"
    apply.stage_ci(c)
    assert kept not in c.reach.files
