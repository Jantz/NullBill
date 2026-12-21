"""What every stage of apply works with: the run's Context, how it reaches the
host and the guests, and running a playbook only where its inputs changed.

Everything that leaves the controller goes through a Reach; the checks pass
a stand-in. Ansible reaches the host over SSH as target.ssh, containers
through the host with `pct exec` (community.proxmox's proxmox_pct_remote
connection, pipelined: ansible/connection_plugins/nb_pct.py), and VMs over
SSH as `nullbill` with the host as jump host. A playbook whose inputs are the
same as at its last good run on a machine is not run there again
(applied.py)."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from nullbill import applied, desktop, localpins, power, release
from nullbill.errors import NullBillError
from nullbill.flows import PROXIED
from nullbill.probe import Runner
from nullbill.proxy import PROXY, proxy_port
from nullbill.render import strip_notes
from nullbill.secretfile import Secrets

# community.proxmox's proxmox_pct_remote with pipelining (ansible/connection_plugins).
PCT_CONNECTION = "nb_pct"
PVE_FIREWALL = "/etc/pve/firewall"
# The node's host firewall; PVE reads /etc/pve/nodes/<node>/host.fw, which
# /etc/pve/local points to on every node.
PVE_HOST_FIREWALL = "/etc/pve/local"
# Alerts go to a ntfy.sh topic named by a random string NullBill makes (no
# account needed); the page makes the topic, apply hands it to monitoring.
NTFY = "https://ntfy.sh/"
# The guests the last OpenTofu apply that finished left on the server, so
# the page can say what a changed choice would delete before setup runs.
GUESTS = "guests.json"


class Reach(Protocol):
    def host(self, command: str, stdin: str | None = None, timeout: int = 900) -> tuple[int, str, str]:
        """Run a shell command on the PVE host as target.ssh, for at most timeout seconds."""

    def playbook(self, playbook: str, hosts: dict[str, dict], variables: dict) -> int:
        """Run ansible/<playbook> against `hosts` (name -> host vars)."""

    def local(self, argv: list[str], cwd: Path, env: dict[str, str], capture: bool = False) -> tuple[int, str]:
        """Run a program on the controller; output goes to the log unless captured."""


class ApplyError(NullBillError):
    def __init__(self, stage: str, message: str):
        super().__init__(f"apply stopped at {stage}: {message}")


@dataclass
class Context:
    plan: dict  # with notes, as plan.yaml has it
    model: dict
    home: Path
    target: str
    reach: Reach
    secrets: Secrets
    files: dict[str, str]  # render_all output, by build/ path
    close_lan: bool = False
    open_lan: bool = False
    lan_host: str | None = None  # the host's LAN address, which verify checks is closed
    known_hosts: Path | None = None  # the controller's own, ~/.ssh/known_hosts
    run: Runner | None = None  # verify's runner; the real one is ssh_run
    log: list[str] = field(default_factory=list)
    files_stopped: bool = False  # apply stopped the files guest for a disk change
    media_stopped: bool = False  # likewise the Jellyfin guest
    torrents_stopped: bool = False  # and the download client's
    legacy_mounted: bool = False  # a kept disk was mounted in this run
    kept_before: set[str] | None = None  # disks disks.json protects, as this run found it
    full: bool = False  # run every playbook, even where its inputs are unchanged (applied.py)
    remove_guests: bool = False  # the owner confirmed deleting the guests REMOVALS names
    pinned: set[str] = field(default_factory=set)  # VMs whose host key this run checked through PVE
    held: bool = False  # this run had nb-power start a guest that runs on demand (ensure_on)
    shut_down: set[str] = field(default_factory=set)  # guests this run shut down itself, to start again
    ran: set[tuple[str | None, str]] = field(default_factory=set)  # (machine, playbook) this run did run, not left out
    away: dict[str, str] | None = None  # guests off while the desktop has their graphics card (card_away), once read
    started: set[str] = field(default_factory=set)  # on-demand guests nb-power started for this run

    @property
    def bare(self) -> dict:
        return strip_notes(self.plan)

    def say(self, line: str) -> None:
        self.log.append(line)
        print(line, flush=True)


def split_target(target: str) -> tuple[str, str]:
    user, _, host = target.rpartition("@")
    return user or "root", host


def connection(ctx: Context, name: str | None) -> dict:
    """Ansible host vars that reach the host (name None) or a guest."""
    user, host = split_target(ctx.target)
    if name is None:
        return {"ansible_host": host, "ansible_user": user, "ansible_python_interpreter": "/usr/bin/python3"}
    guest = ctx.bare["guests"][name]
    if guest["kind"] == "lxc":
        return {
            "ansible_connection": PCT_CONNECTION,
            "ansible_host": host,
            "ansible_user": user,
            "proxmox_vmid": guest["vmid"],
            "ansible_python_interpreter": "/usr/bin/python3",
        } | _download_proxy(ctx, name)
    # A pool is reached at its golden image's reserved lease while apply bakes it.
    address = vm_address(guest)
    # VM host keys are new on first boot; pin each on first sight in a file
    # of NullBill's own, not the owner's known_hosts (pin_host_key).
    known = shlex.quote(str(ctx.home / "known_hosts"))
    return (
        {
            "ansible_host": address,
            "ansible_user": "nullbill",
            "ansible_become": True,
            "ansible_ssh_common_args": f"-o ProxyJump={ctx.target} -o UserKnownHostsFile={known} -o StrictHostKeyChecking=accept-new",
            "ansible_python_interpreter": desktop.PYTHON if name == desktop.NAME else "/usr/bin/python3",
        }
        | (DESKTOP_SSH if name == desktop.NAME else {})
        | _download_proxy(ctx, name)
    )


SSH_ARGS = "-C -o ControlMaster=auto -o ControlPersist=60s -o ServerAliveInterval=30 -o ServerAliveCountMax=10"


# Fedora's pam_systemd marks a session on a terminal with OSC 3008
# sequences, which followed every module's answer ("junk after the JSON
# data"). sudo there needs no terminal.
DESKTOP_SSH = {"ansible_ssh_use_tty": False}


def vm_address(guest: dict) -> str:
    """Where the controller reaches a VM over SSH. A pool is reached at its
    golden image's reserved lease while apply bakes it."""
    return guest["ips"][guest["zone"]] if "ips" in guest else guest.get("ip") or guest["template_ip"]


HOST_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}")
AGENT_WAIT_S = 120


def agent_host_key(vmid: int) -> str:
    """Host command printing the VM's ed25519 host key as the VM's own guest
    agent reads it, the channel PVE has into the VM, or nothing when the
    agent does not answer (not installed yet, or the VM is still booting)."""
    ping = f"qm guest cmd {vmid} ping >/dev/null 2>&1"
    wait = f"end=$((SECONDS + {AGENT_WAIT_S})); until {ping} || [ $SECONDS -ge $end ]; do sleep 5; done"
    read = f"{ping} && qm guest exec {vmid} --timeout 15 -- cat /etc/ssh/ssh_host_ed25519_key.pub"
    return f"qm status {vmid} | grep -q 'status: running' || exit 0; {wait}; {read} || true"


def pin_host_key(ctx: Context, stage: str, name: str) -> None:
    """Before reaching a VM over SSH: when the key pinned for it is not the
    one the VM itself holds, pin the VM's. A VM's host keys change without
    OpenTofu making it again when cloud-init sees a new instance (PVE derives
    the instance from the cloud-init settings, such as the router's NICs, and
    VMs from before the updates role kept their keys regenerate them). The
    key comes over the guest agent, through the host apply already trusts,
    so an impostor on the zone's network is still refused. Without an
    answering agent the pin stays, and ssh decides."""
    guest = ctx.bare["guests"][name]
    if guest["kind"] != "vm" or name in ctx.pinned:
        return
    ctx.pinned.add(name)
    address = vm_address(guest)
    known = ctx.home / "known_hosts"
    lines = known.read_text().splitlines() if known.exists() else []
    pinned = [line for line in lines if line.strip() and _names(line.split(" ", 1)[0], address)]
    if not pinned:
        return  # first sight: ssh pins it (StrictHostKeyChecking=accept-new)
    rc, out, _ = ctx.reach.host(agent_host_key(guest["vmid"]))
    try:
        found = HOST_KEY.search(json.loads(out).get("out-data", "")) if rc == 0 and out.strip() else None
    except (ValueError, AttributeError):
        found = None
    if found is None:
        return
    key = found.group(0)
    if any(" ".join(line.split()[1:3]) == key for line in pinned):
        return
    forget_host_key(ctx, address)
    with known.open("a") as out_file:
        out_file.write(f"{address} {key}\n")
    ctx.say(f"{stage}: {name} has a new SSH host key; pinned the one its guest agent reads inside the VM")


def _download_proxy(ctx: Context, name: str) -> dict:
    """downloads_proxy for a guest in a proxied zone: its pinned downloads
    (the downloads role's fetch) go through egress-proxy, which resolves the
    names; such a guest cannot resolve outside names itself. A role that
    passes its own downloads_proxy still wins."""
    proxy = proxy_url(ctx, name)
    return {"downloads_proxy": proxy} if proxy else {}


def ensure_on(ctx: Context, stage: str, guests: list[str]) -> None:
    """Before apply reaches guests that run on demand (power.py): the host's
    nb-power starts those that are off, together, if the host has the
    memory, stopping first what this run started before and nobody uses.
    It holds them until the run ends (end_hold). Guests that always run are
    passed over."""
    demand = power.on_demand(ctx.bare)
    wanted = [g for g in guests if g in demand and ctx.bare["guests"][g]["kind"] != "vm-pool"]
    if not wanted:
        return
    rc, out, err = ctx.reach.host(shlex.join([power.COMMAND, "ensure", *wanted]), timeout=900)
    if rc == 127:
        raise ApplyError(stage, f"{wanted[0]} runs on demand and the host has no nb-power yet; run setup in full once")
    # Also when it failed part way: what it did start is stopped again.
    ctx.held = True
    if rc != 0:
        why = (err.strip().removeprefix("nb-power: ") or out.strip() or f"nb-power ensure: exit {rc}")[:500]
        raise (CardBusy if rc == power.GPU_BUSY else ApplyError)(stage, why)
    for line in out.splitlines():
        what, _, name = line.partition(" ")
        if what == "started":
            ctx.started.add(name)
            ctx.say(f"{stage}: started {name}, which runs on demand, to set it up")
        elif what == "stopped":
            ctx.say(f"{stage}: stopped {name} again to make room; this run is done with it")
        elif what == "yielded":
            ctx.away = None
            ctx.say(f"{stage}: stopped {name} while the desktop has the graphics card; it starts again when the desktop stops")


class CardBusy(Exception):
    """nb-power would not hand the graphics card to the desktop for setup:
    what has it now is in use."""

    def __init__(self, stage: str, why: str):
        super().__init__(why)
        self.stage = stage


def card_away(ctx: Context) -> dict[str, str]:
    """The host's guests that are off while the desktop has the graphics
    card they use, by name with their workload's title, as nb-power says;
    read once a run, and again after the card changed hands. Setup leaves
    them as they are: starting one would take the card from the desktop."""
    if ctx.away is None:
        ctx.away = {}
        if desktop.takes_from(ctx.bare):
            found = power.status(ctx.target, lambda _t, command: ctx.reach.host(command)) or {}
            gpu = found.get("gpu") or {}
            if gpu.get("lent"):
                ctx.away = {y["name"]: y["title"] for y in gpu.get("yields", [])}
    return ctx.away


def away_note(ctx: Context, stage: str, name: str) -> None:
    ctx.say(
        f"{stage}: left {name} as it is: it is off while the desktop has the graphics card; "
        "the next setup run after the desktop stops sets it up"
    )


def end_hold(ctx: Context) -> None:
    """When the run ends, however it ends: nb-power stops again what was
    off before it and nobody took up meanwhile."""
    if not ctx.held:
        return
    ctx.held = False
    rc, out, err = ctx.reach.host(f"{power.COMMAND} setup end", timeout=900)
    if rc != 0:
        why = (err.strip() or out.strip() or f"exit {rc}")[:200]
        ctx.say(f"on demand: could not stop again what setup started ({why}); the host does so within {power.HOLD_S // 3600} h")
        return
    for line in out.splitlines():
        ctx.say(f"on demand: {line}")


def batches(ctx: Context, guests: list[str | None]) -> list[list[str | None]]:
    """A playbook for several machines runs on them at once, which needs
    them all up. Where the plan says not everything on demand fits at once,
    it runs on the machines that always run first, then on each on-demand
    workload's by itself."""
    found = ctx.bare.get("power") or {}
    if found.get("together", True):
        return [guests]
    demand = power.on_demand(ctx.bare)
    parts: dict[str | None, list[str | None]] = {}
    for name in guests:
        parts.setdefault(demand.get(name) if name else None, []).append(name)
    return [parts[key] for key in sorted(parts, key=lambda k: (k is not None, k or ""))]


def run_playbook(
    ctx: Context, stage: str, playbook: str, name: str | None, variables: dict | None = None, facts: str = "", always: bool = False
) -> None:
    """playbook on the host (name None) or a guest, unless it ran there
    before with the same inputs (applied.py). facts: what the run also
    depends on that is read from the machine. always: run it regardless,
    for a playbook whose work depends on time, as a certificate's does."""
    run_playbooks(ctx, stage, playbook, {name: {}}, variables or {}, facts={name: facts}, always=always)


def run_playbooks(
    ctx: Context,
    stage: str,
    playbook: str,
    targets: dict[str | None, dict],
    variables: dict,
    facts: dict[str | None, str] | None = None,
    always: bool = False,
    force: set[str | None] | None = None,
    fresh: dict[str | None, dict] | None = None,
) -> None:
    """One playbook run on several machines at once, each with its own
    host vars on top of its connection. A machine where the playbook's last
    good run had the same inputs is left out, unless it is in force.
    fresh: host vars made anew for each run (a one-time token), passed on
    but not part of the inputs."""
    # This server's own pins stand over the checkout's (localpins.py).
    variables = variables | localpins.variables(ctx.home, playbook)
    away = card_away(ctx) if any(name in desktop.takes_from(ctx.bare) for name in targets) else {}
    for name in [n for n in targets if n in away]:
        away_note(ctx, stage, name)
    targets = {name: extra for name, extra in targets.items() if name not in away}
    if not targets:
        return
    parts = batches(ctx, list(targets))
    if len(parts) > 1:
        for part in parts:
            some = {name: targets[name] for name in part}
            new = {name: extra for name, extra in (fresh or {}).items() if name in some}
            run_playbooks(ctx, stage, playbook, some, variables, facts, always, force, new)
        return
    ensure_on(ctx, stage, [name for name in targets if name is not None])
    for name in targets:
        if name is not None:
            pin_host_key(ctx, stage, name)  # before any SSH to it, marks included
    hosts = {name or "pve": connection(ctx, name) | extra for name, extra in targets.items()}
    names = {name or "pve": name for name in targets}
    full = always or ctx.full or (ctx.home / FULL_NEXT).exists()
    key = ctx.secrets.ensure("applied_key", lambda: secrets.token_hex(32))
    digests = {h: applied.digest(key, playbook, hosts[h], variables, (facts or {}).get(names[h], "")) for h in hosts}
    # The same inputs one by one, for the controller's own record (applied.RECORD).
    prints = {h: applied.prints(key, hosts[h], variables, (facts or {}).get(names[h], "")) for h in hosts}
    for name, extra in (fresh or {}).items():
        hosts[name or "pve"] |= extra
    # A pool's golden image is baked from a fresh VM each time, then sealed.
    marked = {h for h in hosts if names[h] is None or ctx.bare["guests"][names[h]]["kind"] != "vm-pool"}
    forced = {name or "pve" for name in force or ()}
    same = set() if full else {h for h in sorted(marked - forced) if applied_mark(ctx, names[h], playbook) == digests[h]}
    for h in sorted(same):
        ctx.say(f"{stage}: {playbook} on {names[h] or 'PVE host'} is unchanged since its last run")
        applied.ran(ctx.home, names[h], playbook, stage, digests[h], prints[h], None)
    run = {h: v for h, v in hosts.items() if h not in same}
    if not run:
        return
    label = ", ".join(names[h] or "PVE host" for h in run)
    for h in sorted(run.keys() & marked):
        # Gone while it runs: one that stops part way runs whole next time.
        set_mark(ctx, names[h], playbook, None)
        applied.note(ctx.home, names[h], playbook, digest=None)
    ctx.say(f"{stage}: {playbook} on {label}")
    began = time.monotonic()
    rc = ctx.reach.playbook(playbook, run, variables)
    if rc != 0:
        raise ApplyError(stage, f"{playbook} failed on {label} (exit {rc})")
    took = time.monotonic() - began
    for h in sorted(run.keys() & marked):
        set_mark(ctx, names[h], playbook, digests[h])
        applied.ran(ctx.home, names[h], playbook, stage, digests[h], prints[h], took)
    ctx.ran |= {(names[h], playbook) for h in run}


# Left by a run whose checks failed: the next runs every playbook in full,
# in case something on a guest changed under unchanged inputs.
FULL_NEXT = "apply-full-next"


def _on_machine(ctx: Context, name: str | None, command: str) -> tuple[int, str]:
    """A root shell command on the host, a container or a VM. The exit
    status is returned, not raised: a guest that does not answer yet just
    has no marks, and its playbook runs and reports."""
    if name is None:
        rc, out, _ = ctx.reach.host(command)
        return rc, out
    guest = ctx.bare["guests"][name]
    if guest["kind"] == "lxc":
        rc, out, _ = ctx.reach.host(shlex.join(["pct", "exec", str(guest["vmid"]), "--", "sh", "-c", command]))
        return rc, out
    conn = connection(ctx, name)
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *shlex.split(conn["ansible_ssh_common_args"])]
    argv += [f"nullbill@{conn['ansible_host']}", shlex.join(["sudo", "sh", "-c", command])]
    return ctx.reach.local(argv, ctx.home, {}, capture=True)


def applied_mark(ctx: Context, name: str | None, playbook: str) -> str:
    """The digest of playbook's last good run on a machine, or ""."""
    rc, out = _on_machine(ctx, name, f"cat {shlex.quote(f'{applied.DIR}/{Path(playbook).name}')} 2>/dev/null || true")
    return out.strip() if rc == 0 else ""


def set_mark(ctx: Context, name: str | None, playbook: str, digest: str | None) -> None:
    """Leave digest for playbook on a machine, or take it away (None)."""
    path = shlex.quote(f"{applied.DIR}/{Path(playbook).name}")
    _on_machine(ctx, name, f"rm -f {path}" if digest is None else f"mkdir -p -m 0700 {applied.DIR} && echo {digest} > {path}")


def host_files(ctx: Context, stage: str, directory: str, files: dict[str, str]) -> None:
    """Write files under `directory` on the host, rewriting only those that differ."""
    for rel, text in files.items():
        path = shlex.quote(f"{directory}/{rel}")
        swap = f'then echo same; else cat "$t" > {path} && echo changed; fi'
        command = f't=$(mktemp) && cat > "$t" && if cmp -s "$t" {path}; {swap}; rm -f "$t"'
        rc, out, err = ctx.reach.host(command, stdin=text)
        if rc != 0:
            raise ApplyError(stage, f"writing {directory}/{rel}: {(err.strip() or f'exit {rc}')[:200]}")
        if out.strip() == "changed":
            ctx.say(f"{stage}: wrote {directory}/{rel}")


def host_out(ctx: Context, stage: str, command: str, timeout: int = 900) -> str:
    rc, out, err = ctx.reach.host(command, timeout=timeout)
    if rc != 0:
        raise ApplyError(stage, f"{command.split()[0]} on the host: {(err.strip() or f'exit {rc}')[:200]}")
    return out


sleep = time.sleep


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def built_guests(home: Path, plan: dict) -> list[str] | None:
    """The guests that are on the server as far as this controller knows:
    those the last OpenTofu apply recorded; every planned one when a run
    wrote something down but that record is missing (a server built by a
    version without it); None when nothing was ever built."""
    try:
        return [str(name) for name in json.loads((home / GUESTS).read_text())["guests"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if any((home / known).exists() for known in (applied.RECORD, release.RECORD, "tofu/main.tf.json")):
        return sorted(plan["guests"])
    return None


def in_guest(ctx: Context, name: str, command: str, stdin: str | None = None, timeout: int = 60) -> tuple[int, str]:
    """Run a shell command as root in a container (pct) or a Linux VM (its
    guest agent), both through the host, and return its exit code with
    what it printed, or with why it could not run."""
    guest = ctx.bare["guests"][name]
    if guest["kind"] == "lxc":
        rc, out, err = ctx.reach.host(
            shlex.join(["pct", "exec", str(guest["vmid"]), "--", "sh", "-c", command]), stdin=stdin, timeout=timeout + 30
        )
        return rc, out if rc == 0 else (err.strip() or out.strip())
    argv = ["qm", "guest", "exec", str(guest["vmid"]), "--timeout", str(timeout)]
    argv += (["--pass-stdin", "1"] if stdin is not None else []) + ["--", "sh", "-c", command]
    rc, out, err = ctx.reach.host(shlex.join(argv), stdin=stdin, timeout=timeout + 30)
    if rc != 0:
        return rc, err.strip() or out.strip()
    try:
        answer = json.loads(out)
        code = int(answer.get("exitcode", 1))
    except (ValueError, TypeError, AttributeError):
        return 1, out.strip()
    return code, answer.get("out-data", "") if code == 0 else (answer.get("err-data") or answer.get("out-data") or "").strip()


def rendered(ctx: Context, machine: str) -> dict[str, str]:
    """A machine's rendered files, by the path each has there."""
    prefix = f"{machine}/"
    return {"/" + rel.removeprefix(prefix): text for rel, text in ctx.files.items() if rel.startswith(prefix)}


def guest_out(ctx: Context, stage: str, name: str, argv: list[str], stdin: str | None = None) -> str:
    """Run a command in a container through the host's pct and return its output."""
    if name in desktop.takes_from(ctx.bare) and name in card_away(ctx):
        raise ApplyError(
            stage, f"{name} is off while the desktop has the graphics card; stop the desktop on the page (Services) and run setup again"
        )
    ensure_on(ctx, stage, [name])
    vmid = ctx.bare["guests"][name]["vmid"]
    rc, out, err = ctx.reach.host(shlex.join(["pct", "exec", str(vmid), "--", *argv]), stdin=stdin)
    if rc != 0:
        raise ApplyError(stage, f"{name}: {argv[0]} {argv[1] if len(argv) > 1 else ''} failed: {(err.strip() or f'exit {rc}')[:200]}")
    return out


def shut_down(ctx: Context, stage: str, name: str, vmid: int, timeout: int = 60) -> None:
    """A clean shutdown of a container this run starts again (see_changes).
    vmid: the plan may no longer hold the guest."""
    host_out(ctx, stage, f"pct shutdown {vmid} --timeout {timeout} --forceStop 1")
    ctx.shut_down.add(name)


def start(ctx: Context, stage: str, name: str) -> None:
    """Start a container that is off: through nb-power when it runs on
    demand, so its memory is found first and it is stopped again when the
    run ends."""
    if name in power.on_demand(ctx.bare) and name not in ctx.shut_down:
        ensure_on(ctx, stage, [name])
    else:
        host_out(ctx, stage, f"pct start {ctx.bare['guests'][name]['vmid']}")
    ctx.shut_down.discard(name)


def see_changes(ctx: Context, stage: str, name: str, timeout: int, wake: bool = True) -> None:
    """Have a container see what was set for it on the host (a device, a
    mount point): restarted when it runs, started when it does not. wake
    False: one that runs on demand and was off before this run stays off;
    it sees the change when it is next started."""
    vmid = ctx.bare["guests"][name]["vmid"]
    if "status: running" in host_out(ctx, stage, f"pct status {vmid}"):
        host_out(ctx, stage, f"pct reboot {vmid} --timeout {timeout}")
    elif wake or name not in power.on_demand(ctx.bare) or name in ctx.shut_down:
        start(ctx, stage, name)


def planned(ctx: Context, name: str) -> bool:
    return name in ctx.bare["guests"]


def fqdn(ctx: Context, name: str) -> str:
    return f"{name}.{ctx.bare['domain']}"


def _names(field: str, address: str) -> bool:
    """Does a known_hosts host field name this address? ssh may have hashed
    it (HashKnownHosts, on in Debian's ssh_config): |1|salt|HMAC-SHA1."""
    for name in field.split(","):
        if name.startswith("|1|"):
            try:
                salt, digest = (base64.b64decode(p) for p in name[3:].split("|", 1))
            except ValueError:
                continue
            if hmac.compare_digest(hmac.new(salt, address.encode(), hashlib.sha1).digest(), digest):
                return True
        elif name == address:
            return True
    return False


def forget_host_key(ctx: Context, address: str) -> None:
    """A golden image is a new machine each time it is baked, and a VM
    OpenTofu makes again boots with new host keys."""
    known = ctx.home / "known_hosts"
    if known.exists():
        lines = known.read_text().splitlines(keepends=True)
        known.write_text("".join(line for line in lines if not _names(line.split(" ", 1)[0], address)))


def proxy_url(ctx: Context, name: str) -> str:
    """The egress proxy for a guest in a proxied zone, or "" where egress is
    direct. The router, which is the zones' way out, has its own uplink."""
    if name == "router" or ctx.bare["zones"][ctx.bare["guests"][name]["zone"]]["egress"] not in PROXIED:
        return ""
    return f"http://{ctx.bare['guests'][PROXY]['ip']}:{proxy_port(ctx.model)}"


def agent_guests(ctx: Context) -> list[str]:
    """Agent-managed guests that live on; pool images get agent SSH when baked."""
    return [n for n, g in ctx.bare["guests"].items() if g.get("agent_managed") and g["kind"] != "vm-pool"]


def vm_said(ctx: Context, stage: str, name: str, command: str) -> int:
    """Run a command on a VM as vm_out does, its output going straight into
    the run's log as it comes, for work that takes long and says how far
    it is; its exit code."""
    ensure_on(ctx, stage, [name])
    pin_host_key(ctx, stage, name)
    conn = connection(ctx, name)
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ServerAliveInterval=30",
        *shlex.split(conn["ansible_ssh_common_args"]),
        f"nullbill@{conn['ansible_host']}",
        command,
    ]
    sys.stdout.flush()
    rc, _ = ctx.reach.local(argv, ctx.home, {}, capture=False)
    return rc


def vm_out(ctx: Context, stage: str, name: str, command: str) -> str:
    """Run a command on a VM as nullbill over SSH, through the host as
    Ansible reaches it, and return its output."""
    ensure_on(ctx, stage, [name])
    pin_host_key(ctx, stage, name)
    conn = connection(ctx, name)
    argv = ["ssh", "-o", "BatchMode=yes", *shlex.split(conn["ansible_ssh_common_args"]), f"nullbill@{conn['ansible_host']}", command]
    rc, out = ctx.reach.local(argv, ctx.home, {}, capture=True)
    if rc != 0:
        raise ApplyError(stage, f"{name}: {command.split()[0]} {command.split()[1]} failed (exit {rc})")
    return out


@dataclass(frozen=True)
class Step:
    """One playbook on one machine as a setup run of this plan runs it: the
    inputs that follow from the plan, the choices and the saved secrets, and
    the names of those only the run itself reads (a certificate it signs, a
    token a guest holds)."""

    stage: str
    playbook: str
    machine: str | None  # None: the PVE host
    inputs: dict
    read: tuple[str, ...] = ()


def step(ctx: Context, stage: str, playbook: str, machine: str | None, inputs: dict, read: tuple[str, ...] = ()) -> Step:
    reached = {k: v for k, v in connection(ctx, machine).items() if not k.startswith("ansible_")}
    # As run_playbooks passes them: this server's own pins over the checkout's.
    return Step(stage, playbook, machine, reached | inputs | localpins.variables(ctx.home, playbook), read)
