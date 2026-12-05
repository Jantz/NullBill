"""What the server does for itself each night, without GitHub (docs/adr/
0022-latest-stable.md, amended 2026-12-05). The page starts each part as a
job of its own, in its nightly window, by the switches on its Updates page:

    nullbill nightly pins [--yes NAME]  each vendor's newest stable release,
        as this server's own pins (localpins.py); a held step only with the
        owner's yes
    nullbill nightly host               Proxmox VE's and Debian's point
        updates on the host (data/nb-host-update)
    nullbill nightly reboot             the host's reboot, when one is
        wanted and nothing is in use
    nullbill nightly after-reboot       every guest that starts at boot is
        running, then verify

Each part writes what the owner should hear in the morning to
$NULLBILL_HOME/nightly/<part>.json (`installed`, `rolled_back`, `waits`,
`failed`, each a list of short lines), and what waits for the owner or keeps
failing to the host's metrics (UpdatesWaiting).

A pin moves under a guard: a copy of every guest its stages change (a PVE
snapshot, else a backup), the stages, verify, and on any failure, or a check
that passed before and fails now, the guests and the pin back as they were
and the version marked as failed here, so it is not tried again by itself.
"""

import json
import os
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from nullbill import applied, apply, backups, games, localpins, pins, preview, release, vendors
from nullbill.errors import NullBillError
from nullbill.home import REPO_ROOT
from nullbill.results import Result

DIR = "nightly"
PARTS = ("pins", "host", "reboot", "after-reboot")
# Pins that move together: one server's pins (a test holds Paper and Fabric
# to one Minecraft), and Jellyfin with the ffmpeg its package names.
TOGETHER = ({"minecraft", "paper", "fabric"}, {"jellyfin", "jellyfin-ffmpeg"})
SNAPSHOT = "nb-before-pins"
# The host's own record of tonight's update, and the script that makes it.
HOST_SCRIPT = "/usr/local/lib/nullbill/nb-host-update"
HOST_RESULT = "/var/lib/nullbill/host-update.json"
HOST_UNIT = "nb-host-update"
HOST_RECORD = "host-update.json"
REBOOT_RECORD = "host-reboot.json"
# pve-cluster restarts while it is upgraded, and root's keys live in
# /etc/pve/priv: SSH is refused for some minutes, so the poll keeps asking.
HOST_LIMIT_S = 3600
POLL_S = 15
BACKUP_MAX_AGE_S = 26 * 3600
BOOT_LIMIT_S = 1200
GUESTS_LIMIT_S = 900
TEXTFILE = "/var/lib/prometheus/node-exporter/nullbill-updates.prom"
BOOT_ID = "cat /proc/sys/kernel/random/boot_id"


@dataclass
class Report:
    installed: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    waits: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"installed": self.installed, "rolled_back": self.rolled_back, "waits": self.waits, "failed": self.failed}


@dataclass
class Night:
    home: Path
    # A fresh apply Context: the plan and the model are built again each
    # time, since the local pins change what they hold.
    context: Callable[[], apply.Context]
    verify: Callable[[apply.Context], list[Result]]
    say: Callable[[str], None] = print
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time


def save(home: Path, part: str, report: Report) -> None:
    folder = home / DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    tmp = folder / f"{part}.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(report.as_dict() | {"at": time.time()}) + "\n")
    tmp.replace(folder / f"{part}.json")


def load(home: Path, part: str) -> dict | None:
    try:
        found = json.loads((home / DIR / f"{part}.json").read_text())
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _record(home: Path, name: str) -> dict:
    try:
        found = json.loads((home / name).read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _keep(home: Path, name: str, data: dict) -> None:
    tmp = home / f"{name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data) + "\n")
    tmp.replace(home / name)


# --- Pins --------------------------------------------------------------------


def groups(names: list[str]) -> list[list[str]]:
    """The pins to install, those that move together as one."""
    out: list[list[str]] = []
    left = list(names)
    for together in TOGETHER:
        found = [n for n in left if n in together]
        if found:
            out.append(found)
            left = [n for n in left if n not in together]
    return out + [[n] for n in left]


def touched(edits: list[localpins.Edit], steps: list[apply.Step], model: dict) -> list[apply.Step]:
    """The playbook runs a pin's values reach: those whose roles' defaults
    hold it, and for a game's pin each server of that game."""
    files = {file for file, _, _ in edits}
    kinds = {key.split(".")[1] for file, key, _ in edits if file == pins.CATALOG and key.startswith("games.")}
    out = []
    for s in steps:
        reached = {str(p.relative_to(REPO_ROOT)) for p in applied.sources(s.playbook) if p.is_relative_to(REPO_ROOT)}
        if files & reached or (s.stage == "games" and s.machine in model.get("games", {}) and games.kind(model, s.machine) in kinds):
            out.append(s)
    return out


def foreseen(ctx: apply.Context) -> list[apply.Step]:
    """Every playbook run a setup run would make; a stage the preview cannot
    work out is an error, since its guests would go without a copy."""
    quiet = preview.context(ctx.plan, ctx.model, ctx.home, ctx.secrets.data, ctx.files, ctx.lan_host)
    found, unknown = preview.steps(quiet)
    if unknown:
        stage, why = next(iter(unknown.items()))
        raise NullBillError(f"could not work out what the {stage} stage changes ({why})")
    return found


def copy_guest(ctx: apply.Context, name: str) -> dict:
    """A copy of a guest before its new versions, as for the Debian upgrade
    (apply.release_copy): a PVE snapshot, else a backup. The snapshot of the
    night before is replaced."""
    tool, vmid = apply.guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
    rc, out, _ = ctx.reach.host(f"{tool} status {vmid}", timeout=60)
    running = rc == 0 and "running" in out
    ctx.reach.host(f"{tool} listsnapshot {vmid} | grep -qw {SNAPSHOT} && {tool} delsnapshot {vmid} {SNAPSHOT}", timeout=900)
    rc, out, err = ctx.reach.host(f"{tool} snapshot {vmid} {SNAPSHOT} --description 'NullBill, before new versions'", timeout=900)
    if rc == 0:
        return {"kind": "snapshot", "name": SNAPSHOT, "running": running}
    why = [f"snapshot: {(err.strip() or out.strip() or f'exit {rc}').splitlines()[-1][:200]}"]
    for storage in ([backups.STORAGE] if backups.enabled(ctx.plan) else []) + ["local"]:
        argv = ["vzdump", str(vmid), "--storage", storage, "--mode", "snapshot", "--notes-template", "{{guestname}}, before new versions"]
        rc, out, err = ctx.reach.host(shlex.join(argv), timeout=apply.COPY_S)
        if rc == 0:
            return {"kind": "backup", "storage": storage, "running": running}
        why.append(f"backup to {storage}: {(err.strip() or out.strip() or f'exit {rc}').splitlines()[-1][:200]}")
    raise NullBillError(f"{name}: no copy could be made ({'; '.join(why)})")


def put_back(ctx: apply.Context, name: str, copy: dict) -> str:
    """A guest as its snapshot holds it, running again only if it was."""
    if copy["kind"] != "snapshot":
        return f"{name}'s backup from before is on {copy['storage']}"
    tool, vmid = apply.guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
    start = f" && {tool} start {vmid}" if copy.get("running") else ""
    rc, out, err = ctx.reach.host(f"{{ {tool} stop {vmid} 2>/dev/null || true; }} && {tool} rollback {vmid} {SNAPSHOT}{start}", timeout=900)
    if rc != 0:
        return f"putting {name} back from its snapshot failed ({(err.strip() or out.strip())[:200]})"
    return ""


def failing(results: list[Result]) -> set[str]:
    return {r.name for r in results if r.status == "FAIL"}


def released(ctx: apply.Context) -> list[str]:
    """Guests that wait for the Debian upgrade, which a stage alone refuses."""
    return release.unknown(ctx.home, ctx.bare, ctx.model, apply.built_guests(ctx.home, ctx.bare))


def run_pins(night: Night, yes: list[str] | None = None) -> Report:
    """Tonight's new versions, or with yes the held steps the owner said yes
    to. Never a version that failed here, unless the owner says yes to it."""
    report, home = Report(), night.home
    localpins.prune(home)
    table, now = pins.table(), localpins.current(home)
    ctx = night.context()
    if apply.built_guests(home, ctx.bare) is None:
        night.say("pins: nothing is built yet; new versions come with the first setup run")
        return report
    waiting = released(ctx)
    if waiting:
        report.waits.append("New versions wait until setup has upgraded Debian in every guest")
        return report
    data = localpins.read(home)
    offered: dict[str, list[localpins.Edit]] = {}
    if yes is not None:
        # A yes to one pin of a group is a yes to those of it that wait too.
        yes = [*yes, *(n for g in TOGETHER if g & set(yes) for n in sorted(g) if n not in yes and n in data["waiting"])]
        for name in yes:
            found = data["waiting"].get(name) or data["failed"].get(name)
            if not found or not found.get("edits"):
                raise NullBillError(f"{name}: no step waits for your yes")
            offered[name] = localpins.as_edits(found)
    else:
        names = [n for n, pin in table.items() if not pin.get("by_hand") and n not in localpins.NOT_HERE]
        names.sort(key=lambda n: n in vendors.FOLLOW_MINECRAFT)
        unread: dict[str, str] = {}
        offered = vendors.offered(names, vendors.monday(), unread, now)
        for name, why in unread.items():
            night.say(f"pins: {name} stays at {now.get(name)}: {why}")
    plan_steps = []
    for name, edits in offered.items():
        pin = table[name]
        version = str(next(v for f, k, v in edits if (f, k) == (pin["file"], pin["key"])))
        failed = data["failed"].get(name) or {}
        if yes is None and str(failed.get("version")) == version:
            night.say(f"pins: {pin['title']} {version} failed here before; it waits for your yes")
            continue
        plan_steps.append({"name": name, "title": pin["title"], "from": now.get(name), "to": version, "edits": edits})
    asked = [
        s | {"held": pins.held(table[s["name"]], s["from"] or "", s["to"]), "services": table[s["name"]].get("services", [])}
        for s in plan_steps
    ]
    held = {s["name"] for s in pins.asks(asked, ctx.bare)}
    # One held pin of a group holds the rest of it: a Paper for a Minecraft
    # that waits would run on the Minecraft before.
    held |= {s["name"] for s in plan_steps for g in TOGETHER if s["name"] in g and g & held}
    go = []
    for s in plan_steps:
        if s["name"] in held and yes is None:
            localpins.mark_waiting(home, s["name"], s["edits"], s["to"])
            report.waits.append(f"{s['title']} {s['from']} to {s['to']} waits for your yes on the Updates page")
        else:
            go.append(s)
    if not go:
        return report
    by_name = {s["name"]: s for s in go}
    try:
        steps = foreseen(ctx)
    except NullBillError as exc:
        report.waits.append(f"New versions wait: {exc.messages[0]}")
        return report
    built = set(apply.built_guests(home, ctx.bare) or [])
    night.say("pins: running the checks before anything changes")
    before = failing(night.verify(ctx))
    for group in groups(list(by_name)):
        install_group(night, [by_name[n] for n in group], steps, built, before, table, report)
    return report


def install_group(
    night: Night, group: list[dict], steps: list[apply.Step], built: set[str], before: set[str], table: dict, report: Report
) -> None:
    home = night.home
    ctx = night.context()
    edits = [e for s in group for e in s["edits"]]
    reached = touched(edits, steps, ctx.model)
    stages = {s.stage for s in reached} | {stage for s in group for stage in table[s["name"]].get("stages", [])}
    titles = ", ".join(f"{s['title']} {s['to']}" for s in group)
    was = {s["name"]: localpins.read(home)["installed"].get(s["name"]) for s in group}
    for s in group:
        localpins.mark_installed(home, s["name"], s["edits"], s["to"])
    if not stages:
        night.say(f"pins: {titles}: nothing this server runs uses it yet; setup takes it when something does")
        report.installed.append(f"{titles} (for what setup makes next)")
        return
    # A CI pool's image is baked again by its stage, with the pins from
    # before after a failure; it has no copy.
    planned = ctx.bare["guests"]
    guests = sorted({s.machine for s in reached if s.machine in built and "vmid" in planned.get(s.machine, {})})
    copies: dict[str, dict] = {}
    why = ""
    try:
        for name in guests:
            copies[name] = copy_guest(ctx, name)
            night.say(f"pins: copied {name} ({copies[name]['kind']}) before {titles}")
    except NullBillError as exc:
        why = exc.messages[0]
    if not why:
        night.say(f"pins: installing {titles}: stages {', '.join(n for n, _ in apply.STAGES if n in stages)}")
        try:
            run = night.context()
            apply.run_apply(run, only=stages)
            new = failing(night.verify(run)) - before
            if new:
                why = f"checks failed after it: {', '.join(sorted(new)[:3])}"
        except Exception as exc:
            why = (exc.messages[0] if isinstance(exc, NullBillError) else f"{type(exc).__name__}: {exc}")[:300]
    if not why:
        report.installed.append(titles)
        night.say(f"pins: {titles} installed; each guest's copy is kept until the next new version")
        return
    night.say(f"pins: {titles} failed: {why}; putting everything back")
    notes = [put_back(ctx, name, copy) for name, copy in copies.items()]
    for s in group:
        localpins.mark_failed(home, s["name"], s["to"], why, was[s["name"]], s["edits"])
    # What has no snapshot (the host, a guest copied as a backup, a CI image)
    # is set up again with the versions from before.
    try:
        apply.run_apply(night.context(), only=stages)
    except Exception as exc:
        notes.append(f"setting up again with the versions from before failed too ({str(exc)[:200]})")
    said = "; ".join(n for n in notes if n)
    report.rolled_back.append(f"{titles}: {why}" + (f". {said}" if said else ""))


# --- The host ----------------------------------------------------------------


def script() -> str:
    return resources.files("nullbill.data").joinpath("nb-host-update").read_text()


def place_script(ctx: apply.Context) -> None:
    command = f"install -d -m 0755 {os.path.dirname(HOST_SCRIPT)} && cat > {HOST_SCRIPT}.new && chmod 0755 {HOST_SCRIPT}.new"
    rc, out, err = ctx.reach.host(f"{command} && mv {HOST_SCRIPT}.new {HOST_SCRIPT}", stdin=script(), timeout=120)
    if rc != 0:
        raise NullBillError(f"could not place nb-host-update on the host: {(err.strip() or out.strip())[:200]}")


def host_json(ctx: apply.Context, argv: str, timeout: int = 900) -> dict:
    rc, out, err = ctx.reach.host(f"{HOST_SCRIPT} {argv}", timeout=timeout)
    if rc != 0:
        raise NullBillError(f"nb-host-update {argv} failed: {(err.strip() or out.strip())[-300:]}")
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise NullBillError(f"nb-host-update {argv} answered {out.strip()[:200]!r}") from exc


def host_failed(home: Path, why: str, needs_owner: bool) -> None:
    record = _record(home, HOST_RECORD)
    record |= {"failed": why, "failures": int(record.get("failures") or 0) + 1, "needs_owner": needs_owner, "at": time.time()}
    _keep(home, HOST_RECORD, record)


def run_host(night: Night) -> Report:
    """Proxmox VE's and Debian's point updates on the host."""
    report, home = Report(), night.home
    ctx = night.context()
    place_script(ctx)
    found = host_json(ctx, "look", timeout=900)
    if found.get("refused"):
        why = f"Proxmox updates wait: {found['refused']}"
        report.waits.append(why)
        host_failed(home, why, needs_owner=True)
        return report
    moved = (found.get("upgrades") or []) + (found.get("installs") or [])
    if moved:
        night.say(f"host: installing {len(moved)} packages")
        start = f"systemctl reset-failed {HOST_UNIT} 2>/dev/null; rm -f {HOST_RESULT}; "
        start += f"systemd-run --quiet --unit {HOST_UNIT} {HOST_SCRIPT} install"
        apply.host_out(ctx, "host", start)
        state, said = poll_host(night, ctx)
        if state != "done":
            why = f"Proxmox updates {'were refused' if state == 'refused' else 'failed'}: {said}"
            report.failed.append(why)
            host_failed(home, why, needs_owner=state == "refused")
            after_host(night, ctx, report)
            return report
        report.installed.append(f"Proxmox and Debian updates on the host ({len(moved)} packages)")
    after_host(night, ctx, report)
    record = _record(home, HOST_RECORD)
    for key in ("failed", "failures", "needs_owner"):
        record.pop(key, None)
    _keep(home, HOST_RECORD, record | {"at": time.time()})
    return report


def poll_host(night: Night, ctx: apply.Context) -> tuple[str, str]:
    """The unit's end, asked until the host answers: SSH is refused while
    pve-cluster restarts."""
    end, last, quiet = night.clock() + HOST_LIMIT_S, "", False
    while True:
        night.sleep(POLL_S)
        rc, out, _ = ctx.reach.host(f"systemctl is-active {HOST_UNIT} || true; cat {HOST_RESULT} 2>/dev/null", timeout=60)
        if rc != 0:
            if not quiet:
                night.say("host: no answer over SSH while Proxmox restarts its services; asking again")
                quiet = True
        else:
            quiet = False
            lines = out.splitlines()
            try:
                result = json.loads("\n".join(lines[1:])) if len(lines) > 1 else {}
            except ValueError:
                result = {}
            state, said = result.get("state", "running"), str(result.get("said", ""))
            if state in ("done", "failed", "refused"):
                return state, said
            if lines and lines[0].strip() in ("inactive", "failed"):
                return "failed", f"the update ended without a result (at: {said or 'its start'})"
            if said != last:
                last = said
                night.say(f"host: {said}")
        if night.clock() >= end:
            return "failed", f"not finished after {HOST_LIMIT_S // 60} minutes (at: {last or 'its start'})"


def after_host(night: Night, ctx: apply.Context, report: Report) -> None:
    """Dead PVE daemons restarted, DKMS for the next kernel, what a reboot
    is wanted for: kept in HOST_RECORD for the reboot."""
    found = host_json(ctx, "after", timeout=1800)
    if found.get("restarted"):
        night.say(f"host: restarted {', '.join(found['restarted'])}, which the update left stopped")
    if found.get("dead"):
        report.failed.append(f"Proxmox services stopped after the update and did not start again: {', '.join(found['dead'])}")
    if found.get("dkms_missing"):
        report.waits.append(f"The host's restart waits: {', '.join(found['dkms_missing'])} is not built for kernel {found.get('kernel')}")
    record = _record(night.home, HOST_RECORD)
    _keep(
        night.home,
        HOST_RECORD,
        record | {"reboot": found.get("reboot") or [], "dkms_missing": found.get("dkms_missing") or [], "kernel": found.get("kernel")},
    )


# --- The host's reboot -------------------------------------------------------


def players(ctx: apply.Context) -> list[str]:
    """The game servers with players on them now."""
    out = []
    for name in games.planned(ctx.bare, ctx.model):
        vmid = ctx.bare["guests"][name]["vmid"]
        rc, said, _ = ctx.reach.host(f"pct status {vmid}", timeout=60)
        if rc != 0 or "running" not in said:
            continue
        rc, said, _ = ctx.reach.host(f"pct exec {vmid} -- nb-game players", timeout=60)
        try:
            count = int(said.strip()) if rc == 0 else -1
        except ValueError:
            count = -1
        # A server that does not answer may have players: it counts.
        if count != 0:
            out.append(name)
    return out


def backup_running(ctx: apply.Context) -> bool:
    rc, out, _ = ctx.reach.host("pvesh get /nodes/localhost/tasks --source active --output-format json", timeout=60)
    try:
        tasks = json.loads(out) if rc == 0 else None
    except ValueError:
        tasks = None
    if not isinstance(tasks, list):
        return True  # not known: as if one ran
    return any(isinstance(t, dict) and t.get("type") == "vzdump" for t in tasks)


def backup_age(ctx: apply.Context, now: float) -> float | None:
    """Seconds since the oldest of each guest's newest backup, from the
    host's backup metrics; None when none is known."""
    rc, out, _ = ctx.reach.host("cat /var/lib/prometheus/node-exporter/nullbill-backups.prom 2>/dev/null || true", timeout=60)
    stamps = []
    for line in out.splitlines() if rc == 0 else []:
        if line.startswith("nb_backup_last_success_timestamp_seconds{"):
            try:
                stamps.append(float(line.rsplit(" ", 1)[1]))
            except ValueError:
                continue
    return now - min(stamps) if stamps else None


def run_reboot(night: Night) -> Report:
    """Reboot the host when a new kernel or microcode waits, and only when
    nothing is in use: no players, no backup running, and backups younger
    than 26 hours. Otherwise the next night tries again."""
    report, home = Report(), night.home
    ctx = night.context()
    place_script(ctx)
    found = host_json(ctx, "reboot", timeout=1800)
    wanted = found.get("reboot") or []
    if not wanted:
        night.say("reboot: nothing waits for a restart of the host")
        return report
    why = []
    if found.get("dkms_missing"):
        why.append(f"{', '.join(found['dkms_missing'])} is not built for kernel {found.get('kernel')}")
    busy = players(ctx)
    if busy:
        why.append(f"players are on {', '.join(busy)}")
    if backup_running(ctx):
        why.append("a backup is running")
    if backups.enabled(ctx.plan):
        age = backup_age(ctx, night.clock())
        if age is None or age > BACKUP_MAX_AGE_S:
            why.append("the last backup is older than 26 hours" if age is not None else "no backup is known")
    if why:
        report.waits.append(f"The host's restart for {', '.join(wanted)} waits for another night: {'; '.join(why)}")
        return report
    rc, boot, _ = ctx.reach.host(BOOT_ID, timeout=60)
    if rc != 0:
        raise NullBillError("could not read the host's boot id")
    _keep(home, REBOOT_RECORD, {"at": night.clock(), "boot_id": boot.strip(), "for": wanted})
    # Later, so this job ends and says so before the host takes NullBill's
    # own container down with everything else.
    apply.host_out(ctx, "host", "systemd-run --quiet --on-active=60 --unit nb-host-reboot systemctl reboot")
    report.installed.append(f"The host restarts for {', '.join(wanted)}")
    night.say(f"reboot: the host restarts in a minute for {', '.join(wanted)}; NullBill checks everything after")
    return report


def onboot_guests(ctx: apply.Context) -> dict[str, str]:
    """Each guest set to start at boot, by VMID, with its state."""
    command = (
        "for f in $(grep -l '^onboot: 1' /etc/pve/lxc/*.conf /etc/pve/qemu-server/*.conf 2>/dev/null); do "
        'id=$(basename "$f" .conf); case "$f" in */lxc/*) t=pct;; *) t=qm;; esac; '
        'echo "$id $($t status "$id" | sed "s/^status: //")"; done'
    )
    rc, out, _ = ctx.reach.host(command, timeout=120)
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line) if rc == 0 else {}


def run_after_reboot(night: Night) -> Report:
    """After the host's restart: wait for it, for every guest that starts
    at boot, then run verify."""
    report, home = Report(), night.home
    record = _record(home, REBOOT_RECORD)
    ctx = night.context()
    end = night.clock() + BOOT_LIMIT_S
    while True:
        rc, boot, _ = ctx.reach.host(BOOT_ID, timeout=30)
        if rc == 0 and boot.strip() and boot.strip() != record.get("boot_id"):
            break
        if night.clock() >= end:
            report.failed.append("The host did not come back with a new boot within 20 minutes of its restart")
            return report
        night.sleep(POLL_S)
    end = night.clock() + GUESTS_LIMIT_S
    while True:
        down = {vmid: state for vmid, state in onboot_guests(ctx).items() if state.strip() != "running"}
        if not down or night.clock() >= end:
            break
        night.sleep(POLL_S)
    if down:
        names = {str(g.get("vmid")): name for name, g in ctx.bare["guests"].items()}
        report.failed.append(f"After the host's restart, these did not start: {', '.join(names.get(v, v) for v in sorted(down))}")
    failed = sorted(failing(night.verify(ctx)))
    if failed:
        report.failed.append(f"After the host's restart, {len(failed)} checks failed: {', '.join(failed[:3])}")
    else:
        report.installed.append(f"The host restarted for {', '.join(record.get('for') or ['its updates'])}; every check passed")
    _keep(home, REBOOT_RECORD, record | {"checked": night.clock()})
    return report


# --- What waits ---------------------------------------------------------------


def _label(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:120]


def waiting(home: Path) -> list[dict]:
    """What waits for the owner's yes or keeps failing: held steps, versions
    that failed here, and host updates refused or failing two nights in a row."""
    out = [
        {"name": name, "title": step["title"], "step": f"{step['from']} to {step['to']}", "why": step["why"]}
        for name, step in sorted(localpins.pending(home).items())
    ]
    host = _record(home, HOST_RECORD)
    if host.get("failed") and (host.get("needs_owner") or int(host.get("failures") or 0) >= 2):
        out.append(
            {"name": "proxmox", "title": "Proxmox updates", "step": "on the host", "why": "yes" if host.get("needs_owner") else "failed"}
        )
    return out


def metrics(home: Path) -> str:
    lines = [
        "# HELP nb_updates_waiting An update that waits for the owner's yes or keeps failing (nullbill/nightly.py).",
        "# TYPE nb_updates_waiting gauge",
    ]
    for w in waiting(home):
        labels = ",".join(f'{k}="{_label(w[k])}"' for k in ("name", "title", "step", "why"))
        lines.append(f"nb_updates_waiting{{{labels}}} 1")
    return "\n".join(lines) + "\n"


def write_metrics(ctx: apply.Context, home: Path) -> None:
    """On the host, which alone writes nb_* metrics the rules trust."""
    text = metrics(home)
    rc, out, err = ctx.reach.host(f"cat > {TEXTFILE}.tmp && mv {TEXTFILE}.tmp {TEXTFILE}", stdin=text, timeout=60)
    if rc != 0:
        print(f"nullbill: could not write the update metrics on the host: {(err.strip() or out.strip())[:200]}", flush=True)


PART_RUNS = {"pins": run_pins, "host": run_host, "reboot": run_reboot, "after-reboot": run_after_reboot}


def run(night: Night, part: str, yes: list[str] | None = None) -> Report:
    report = run_pins(night, yes) if part == "pins" else PART_RUNS[part](night)
    save(night.home, part, report)
    for kind, lines in report.as_dict().items():
        for line in lines:
            night.say(f"{part}: {kind.replace('_', ' ')}: {line}")
    try:
        write_metrics(night.context(), night.home)
    except NullBillError as exc:
        night.say(f"{part}: could not write the update metrics: {exc.messages[0]}")
    return report


def host_record(home: Path) -> dict:
    """The last host update's record: what a reboot is wanted for, and a failure."""
    return _record(home, HOST_RECORD)


def reboot_record(home: Path) -> dict:
    return _record(home, REBOOT_RECORD)


HEADINGS = {"installed": "Installed", "rolled_back": "Rolled back", "waits": "Waits for you", "failed": "Failed"}


def summary(report: dict) -> str:
    """The morning's message: one line per thing, under what it is; a
    night with one thing to say says just that."""
    lines = [line for kind in HEADINGS for line in report.get(kind) or []]
    if len(lines) == 1:
        return lines[0]
    out = []
    for kind, heading in HEADINGS.items():
        lines = report.get(kind) or []
        if lines:
            out.append(f"{heading}:")
            out += [f"- {line}" for line in lines]
    return "\n".join(out)
