"""What the server does for itself each night, without GitHub (docs/adr/
0022-latest-stable.md, amended 2026-12-05). The page starts each part as a
job of its own, in its nightly window, by the switches on its Updates page:

    nullbill nightly pins [--yes NAME]  each vendor's newest stable release,
        as this server's own pins (localpins.py); a held step only with the
        owner's yes
    nullbill nightly host               Proxmox VE's and Debian's point
        updates on the host (data/nb-host-update)
    nullbill nightly check              every check, with what has started to
        fail said once
    nullbill nightly reboot             the host's reboot, when one is
        wanted and nothing is in use
    nullbill nightly after-reboot       every guest that starts at boot is
        running, then verify

Each part writes what the owner should hear in the morning to
$NULLBILL_HOME/nightly/<part>.json (`installed`, `rolled_back`, `waits`,
`failed`, each a list of short lines; `later`, what puts itself off to
another night, is on the page alone), and what waits for the owner or keeps
failing to the host's metrics (UpdatesWaiting).

A pin moves under a guard: a copy of every guest its stages change (a PVE
snapshot, else a backup), the stages, verify, and on any failure, or a check
that passed before and fails now, the guests and the pin back as they were
and the version marked as failed here, so it is not tried again by itself.
"""

import contextlib
import json
import re
import shlex
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from importlib import resources
from pathlib import Path

from nullbill import applied, apply, backups, games, localpins, pins, power, preview, release, vendors
from nullbill.errors import NullBillError
from nullbill.home import REPO_ROOT, read_record, write_record
from nullbill.results import Result

DIR = "nightly"
PARTS = ("pins", "host", "check", "reboot", "after-reboot")
SNAPSHOT = "nb-before-pins"
# On the host while a part takes guests down and brings them back (at_work).
AT_WORK = "/run/nullbill-nightly"
# Scripts copied to the host before each use.
LIB = "/usr/local/lib/nullbill"
COPY_SCRIPT = "nb-guest-copy"
UPDATE_SCRIPT = "nb-host-update"
HOST_SCRIPT = f"{LIB}/{UPDATE_SCRIPT}"
# The host's own record of tonight's update.
HOST_RESULT = "/var/lib/nullbill/host-update.json"
HOST_UNIT = "nb-host-update"
HOST_RECORD = "host-update.json"
REBOOT_RECORD = "host-reboot.json"
# The step being installed, the copies kept for their week, and what failed
# at the last run of the checks.
TRYING = f"{DIR}/trying.json"
COPIES = f"{DIR}/copies.json"
CHECKED = f"{DIR}/checked.json"
# Pins whose vendor could not be read: since when, and when the owner was told.
UNREAD = f"{DIR}/unread.json"
# pve-cluster restarts while it is upgraded, and root's keys live in
# /etc/pve/priv: SSH is refused for some minutes, so the poll keeps asking.
HOST_LIMIT_S = 3600
POLL_S = 15
BACKUP_MAX_AGE_S = 26 * 3600
BACKUP_WAIT_S = 90 * 60
RECHECK_S = 120
# How long what the checks found stands for what fails before a change.
FRESH_S = 1800
# A guest goes back to its copy from before only within one night: later it
# would lose what people did since.
BACK_S = 4 * 3600
BOOT_LIMIT_S = 1200
GUESTS_LIMIT_S = 900
# nullbill-updates.prom is the updates role's own (nb-update-metrics).
TEXTFILE = "/var/lib/prometheus/node-exporter/nullbill-waiting.prom"
PLANNED = "/var/lib/prometheus/node-exporter/nullbill-restart.prom"
WEEK_D = 7
# A vendor that does not answer for a night or two is no news; one that has
# not for three nights stays that way until somebody looks.
UNREAD_S = 2.5 * 86400
BOOT_ID = "cat /proc/sys/kernel/random/boot_id"


@dataclass
class Report:
    installed: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    waits: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Put off to the next night by itself: on the page, not in the message.
    later: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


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
    _keep(home, f"{DIR}/{part}.json", report.as_dict() | {"at": time.time()})


def load(home: Path, part: str) -> dict | None:
    return _record(home, f"{DIR}/{part}.json") or None


def _record(home: Path, name: str) -> dict:
    return read_record(home / name)


def _keep(home: Path, name: str, data: dict) -> None:
    (home / name).parent.mkdir(mode=0o700, exist_ok=True)
    write_record(home / name, data)


class NoCopy(NullBillError):
    """No copy of a guest could be made, so it stays as it is."""


def place_script(ctx: apply.Context, name: str) -> None:
    text = resources.files("nullbill.data").joinpath(name).read_text()
    path = f"{LIB}/{name}"
    command = f"install -d -m 0755 {LIB} && cat > {path}.new && chmod 0755 {path}.new && mv {path}.new {path}"
    rc, out, err = ctx.reach.host(command, stdin=text, timeout=120)
    if rc != 0:
        raise NullBillError(f"could not place {name} on the host: {(err.strip() or out.strip())[:200]}")


def host_json(ctx: apply.Context, argv: str, timeout: int = 900, script: str = UPDATE_SCRIPT) -> dict:
    rc, out, err = ctx.reach.host(f"{LIB}/{script} {argv}", timeout=timeout)
    if rc != 0:
        raise NullBillError(f"{script} {argv.split()[0]}: {(err.strip() or out.strip() or f'exit {rc}')[-300:]}")
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise NullBillError(f"{script} {argv.split()[0]} answered {out.strip()[:200]!r}") from exc


# --- Pins --------------------------------------------------------------------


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
    """A copy of a guest before its new versions: a PVE snapshot, else a
    backup (data/nb-guest-copy). The snapshot of the night before is
    replaced."""
    storages = ([backups.STORAGE] if backups.enabled(ctx.plan) else []) + ["local"]
    argv = ["take", SNAPSHOT, str(ctx.bare["guests"][name]["vmid"]), *storages]
    try:
        return host_json(ctx, shlex.join(argv), timeout=apply.COPY_S, script=COPY_SCRIPT)
    except NullBillError as exc:
        raise NoCopy(f"{name} could not be copied first ({exc.messages[0]})") from exc


def put_back(ctx: apply.Context, copies: dict[str, dict]) -> list[str]:
    """The guests as their snapshots hold them, together, running again if
    they ran; what the owner should know about any that is not."""
    guests = ctx.bare["guests"]
    notes = [f"{name}'s backup from before is on {c['storage']}" for name, c in copies.items() if c["kind"] != "snapshot"]
    names = {str(guests[n]["vmid"]): n for n, c in copies.items() if c["kind"] == "snapshot"}
    if not names:
        return notes
    ran = [f"{vmid}:on" if copies[name].get("running") else vmid for vmid, name in names.items()]
    try:
        found = host_json(ctx, shlex.join(["back", SNAPSHOT, *ran]), timeout=3600, script=COPY_SCRIPT)
    except NullBillError as exc:
        return [*notes, f"putting {' and '.join(names.values())} back failed ({exc.messages[0]})"]
    return notes + [f"putting {names.get(vmid, vmid)} back failed ({why})" for vmid, why in (found.get("failed") or {}).items()]


def keep_copies(home: Path, copies: dict[str, dict], titles: str, at: float) -> None:
    """Written down, so that each goes after its week (drop_copies)."""
    _keep(home, COPIES, _record(home, COPIES) | {name: copy | {"at": at, "for": titles} for name, copy in copies.items()})


def drop_copies(night: Night, ctx: apply.Context) -> None:
    """Delete the copies from before a new version that have had their week:
    a snapshot grows with all that changes after it. PBS prunes its own."""
    record = _record(night.home, COPIES)
    left = dict(record)
    for name, copy in record.items():
        guest = ctx.bare["guests"].get(name) or {}
        if "vmid" in guest and night.clock() - float(copy.get("at") or 0) < release.KEEP_COPY_S:
            continue
        what = copy.get("name") if copy.get("kind") == "snapshot" else copy.get("volume")
        if what and "vmid" in guest:
            try:
                host_json(ctx, shlex.join(["drop", str(guest["vmid"]), what]), script=COPY_SCRIPT)
            except NullBillError as exc:
                night.say(
                    f"pins: could not delete {name}'s copy from before {copy.get('for')} ({exc.messages[0]}); the next night tries again"
                )
                continue
            night.say(f"pins: deleted {name}'s copy from before {copy.get('for')}, a week on")
        left.pop(name)
    if left != record:
        _keep(night.home, COPIES, left)


def failing(results: list[Result]) -> set[str]:
    return {r.name for r in results if r.status == "FAIL"}


def check(night: Night, ctx: apply.Context, known: set[str] | None = None) -> set[str]:
    """Every check's failures now, written down for the night's own check
    (run_check). known: what failed before; when more fails than that, the
    checks run once more after a pause and only what fails twice counts: of
    some four hundred probes one can miss its moment while a guest has just
    started."""
    found = failing(night.verify(ctx))
    if found - (known or set()):
        night.say(f"checks: {len(found)} failed; asking once more in {RECHECK_S // 60} minutes")
        night.sleep(RECHECK_S)
        found &= failing(night.verify(ctx))
    _keep(night.home, CHECKED, _record(night.home, CHECKED) | {"at": night.clock(), "failing": sorted(found)})
    return found


def checked(night: Night, ctx: apply.Context) -> set[str]:
    """What fails now: the last look when it is fresh. Whatever the night
    changes is followed by a look of its own."""
    last = _record(night.home, CHECKED)
    known = set(last.get("failing") or [])
    if 0 <= night.clock() - float(last.get("at") or 0) < FRESH_S:
        return known
    night.say("checks: running them")
    return check(night, ctx, known)


# --- What is in use ----------------------------------------------------------


# nb-busy's answer for a guest whose service has none of its own: another
# guest's connection to PostgreSQL is no person's.
CONNECTIONS = re.compile(r"\d+ connections?")
# What the download client hands on to strangers is no person's use either,
# and goes on by itself after a restart. On demand it still counts (a stop
# would end it), but a client that shares all day kept the host from ever
# restarting for a new kernel, and its own new versions out.
SHARING = re.compile(r"\d+ finished downloads? (?:is|are) being shared")


def in_use(ctx: apply.Context, names: list[str] | None = None) -> dict[str, str]:
    """The running guests somebody uses now, each with how: a shell or a
    tmux session, a film, players, a CI job, a package being installed. On
    demand ones as nb-power last saw them, the others asked by nb-busy; one
    that cannot be asked counts as used."""
    out: dict[str, str] = {}
    guests = {n: g for n, g in ctx.bare["guests"].items() if names is None or n in names}
    demand = power.on_demand(ctx.bare)
    if demand.keys() & guests.keys():
        found = power.status(ctx.target, lambda _t, command: ctx.reach.host(command))
        for group in (found or {}).get("groups", []):
            for guest in group["guests"]:
                why = [w for w in group.get("busy") or [] if not SHARING.fullmatch(w)]
                if guest["name"] in guests and why:
                    out[guest["name"]] = why[0]
        if found is None:
            out |= dict.fromkeys(sorted(demand.keys() & guests.keys())[:1], "the host does not say what runs on demand")
    ask = {str(g["vmid"]): n for n, g in guests.items() if n not in demand and g["kind"] == "lxc"}
    pools = {n: g["clone_vmids"].split("-") for n, g in guests.items() if n not in demand and g.get("clone_vmids")}
    if ask:
        rc, said, _ = ctx.reach.host(f"{BUSY_LOOK} {shlex.join(ask)}; do {BUSY_ASK}; done", timeout=600)
        if rc != 0:
            out.setdefault(next(iter(ask.values())), "the host does not answer")
        for line in said.splitlines() if rc == 0 else []:
            vmid, _, why = line.partition(" ")
            why = why.strip()
            if vmid in ask and why and not (CONNECTIONS.fullmatch(why) or SHARING.fullmatch(why)):
                out.setdefault(ask[vmid], why[:120])
    if pools:
        rc, said, _ = ctx.reach.host("qm list | awk '$3 == \"running\" { print $1 }'", timeout=60)
        up = [int(v) for v in said.split() if v.isdigit()] if rc == 0 else []
        for name, (first, last) in pools.items():
            jobs = sum(1 for v in up if int(first) <= v <= int(last))
            if jobs:
                out[name] = f"{jobs} CI job{'' if jobs == 1 else 's'} running"
    return out


BUSY_LOOK = "for id in"
BUSY_ASK = (
    'pct status "$id" | grep -q running || continue; '
    'out=$(timeout 60 pct exec "$id" -- /usr/local/sbin/nb-busy 2>/dev/null); rc=$?; '
    'case $rc in 0) printf "%s\\n" "$out" | sed "/^$/d; s/^/$id /";; 126 | 127) ;; *) echo "$id does not answer";; esac'
)


def used(found: dict[str, str]) -> str:
    return ", ".join(f"{name}: {why}" for name, why in found.items())


def wait_for_backup(night: Night, ctx: apply.Context) -> bool:
    """The nightly backup starts at two and holds each guest's lock while it
    copies it: wait for its end, and False when it goes on too long."""
    end, said = night.clock() + BACKUP_WAIT_S, False
    while backup_running(ctx):
        if night.clock() >= end:
            return False
        if not said:
            night.say("a backup is running; waiting for its end")
            said = True
        night.sleep(60)
    return True


BACKUP_WAITS = "a backup was still running"


# --- One new version ----------------------------------------------------------


def released(ctx: apply.Context) -> list[str]:
    """Guests that wait for the Debian upgrade, which a stage alone refuses."""
    return release.unknown(ctx.home, ctx.bare, ctx.model, apply.built_guests(ctx.home, ctx.bare))


def tell_unread(night: Night, ctx: apply.Context, names: list[str], unread: dict[str, str], report: Report) -> None:
    """Vendors that could not be read tonight: on the page the next morning,
    and to the owner's phone once they have not been for three nights, then
    each week. Ten nights once passed with no signed version read and only
    the job's log to say so. Pins of what this server does not run stay in
    the log."""
    table, used, now = pins.table(), pins.in_use(ctx.bare), night.clock()
    # A weekly pin is asked about on Mondays only: its entry stands until then.
    asked = {n for n in names if vendors.monday() or not table[n].get("weekly")}
    kept = {n: e for n, e in _record(night.home, UNREAD).items() if n in table and (n in unread or n not in asked)}
    for name in unread:
        kept.setdefault(name, {"since": now, "told": 0})
    mine = [n for n in unread if not table[n].get("services") or used & set(table[n]["services"])]
    old = [n for n in mine if now - kept[n]["since"] > UNREAD_S]
    tell = bool(old) and now - max(kept[n]["told"] for n in old) >= WEEK_D * 86400
    some = sorted(old if tell else mine, key=lambda n: table[n]["title"])
    if some:
        since = time.strftime("%-d %B", time.localtime(min(kept[n]["since"] for n in some)))
        line = f"No newer version could be looked up since {since} for {first([table[n]['title'] for n in some])}: {unread[some[0]]}"
        (report.failed if tell else report.later).append(line)
    for name in old if tell else []:
        kept[name]["told"] = now
    _keep(night.home, UNREAD, kept)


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
    place_script(ctx, COPY_SCRIPT)
    drop_copies(night, ctx)
    if yes is not None and backup_running(ctx):
        # The owner waits in front of the page: say so now, not in an hour.
        raise NullBillError("a backup is running, and it holds the guests; press Install again when it has ended")
    if not wait_for_backup(night, ctx):
        report.later.append(f"New versions wait for the next night: {BACKUP_WAITS}")
        return report
    finish(night, report)
    data = localpins.read(home)
    offered: dict[str, list[localpins.Edit]] = {}
    if yes is not None:
        # A yes to one pin of a group is a yes to those of it that wait too.
        yes = [*yes, *(n for g in pins.TOGETHER if g & set(yes) for n in sorted(g) if n not in yes and n in data["waiting"])]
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
        tell_unread(night, ctx, names, unread, report)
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
    held |= {s["name"] for s in plan_steps for g in pins.TOGETHER if s["name"] in g and g & held}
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
    for group in pins.groups(list(by_name)):
        install_group(night, [by_name[n] for n in group], steps, built, table, report, asked=yes is not None)
    return report


@dataclass
class Try:
    """One step of new versions on its way in, kept in TRYING until it is
    in or taken back: a night that was stopped half way is finished by the
    next (finish)."""

    titles: str
    versions: dict[str, str]
    edits: dict[str, list[list]]
    was: dict[str, dict | None]
    stages: list[str]
    guests: list[str]
    copies: dict[str, dict]
    before: list[str]
    at: float


def install_group(
    night: Night, group: list[dict], steps: list[apply.Step], built: set[str], table: dict, report: Report, asked: bool = False
) -> None:
    """One step: a copy of every guest it changes, the stages, the checks,
    and back when one fails. Until the copies are made nothing has changed,
    so whatever stands in the way only puts it off to the next night.
    asked: the owner pressed the button now, also over someone's film."""
    home, ctx = night.home, night.context()
    names = [s["name"] for s in group]
    edits = [e for s in group for e in s["edits"]]
    reached = touched(edits, steps, ctx.model)
    stages = {s.stage for s in reached} | {stage for name in names for stage in table[name].get("stages", [])}
    titles = ", ".join(f"{s['title']} {s['to']}" for s in group)
    if not stages:
        night.say(f"pins: {titles}: nothing this server runs uses it yet; setup takes it when something does")
        for s in group:
            localpins.mark_installed(home, s["name"], s["edits"], s["to"])
        return
    # A CI pool's image is baked again by its stage, with the pins from
    # before after a failure; it has no copy.
    planned = ctx.bare["guests"]
    # Those that hold its data first: they are back, and up, before it is.
    data = [g for name in names for g in table[name].get("data", [])]
    guests = [*data, *sorted({s.machine for s in reached if s.machine} - set(data))]
    guests = [g for g in guests if g in built and "vmid" in planned.get(g, {})]
    why = ""
    away = apply.card_away(ctx)
    busy = {} if asked else in_use(ctx, guests)
    if away.keys() & set(guests):
        why = "the desktop has the graphics card"
    elif busy:
        why = f"in use ({used(busy)})"
    if why:
        put_off(night, titles, why, report)
        return
    before = checked(night, ctx)
    copies: dict[str, dict] = {}
    try:
        for name in guests:
            copies[name] = copy_guest(ctx, name)
            night.say(f"pins: copied {name} ({copies[name]['kind']}) before {titles}")
        keep_copies(home, copies, titles, night.clock())
        # On for the stages and for the checks after them, which would skip
        # a guest that is off; off again at the end.
        apply.ensure_on(ctx, "pins", guests)
    except (NullBillError, apply.CardBusy) as exc:
        apply.end_hold(ctx)
        put_off(night, titles, exc.messages[0] if isinstance(exc, NullBillError) else str(exc), report)
        return
    installed = localpins.read(home)["installed"]
    one = Try(
        titles=titles,
        versions={s["name"]: s["to"] for s in group},
        edits={s["name"]: [list(e) for e in s["edits"]] for s in group},
        was={name: installed.get(name) for name in names},
        stages=sorted(stages),
        guests=guests,
        copies=copies,
        before=sorted(before),
        at=night.clock(),
    )
    attempt(night, one, report)


def put_off(night: Night, titles: str, why: str, report: Report) -> None:
    night.say(f"pins: {titles} waits for the next night: {why}")
    report.later.append(f"{titles}: {why}")


def attempt(night: Night, one: Try, report: Report) -> None:
    home = night.home
    _keep(home, TRYING, asdict(one))
    for name, version in one.versions.items():
        localpins.mark_installed(home, name, [tuple(e) for e in one.edits[name]], version)
    ctx, why = night.context(), ""
    night.say(f"pins: installing {one.titles}: stages {', '.join(n for n, _ in apply.STAGES if n in one.stages)}")
    try:
        try:
            apply.run_apply(ctx, only=set(one.stages), hold=True)
            apply.ensure_on(ctx, "pins", one.guests)
            new = check(night, ctx, set(one.before)) - set(one.before)
            if new:
                why = f"checks failed after it: {', '.join(sorted(new)[:3])}"
        finally:
            apply.end_hold(ctx)
    except Exception as exc:
        why = (exc.messages[0] if isinstance(exc, NullBillError) else f"{type(exc).__name__}: {exc}")[:300]
    if not why:
        (home / TRYING).unlink(missing_ok=True)
        report.installed.append(one.titles + stayed(ctx.model, one.versions))
        night.say(f"pins: {one.titles} installed; each guest's copy is kept for a week, or until the next new version")
        return
    if ctx.reach.host("true", timeout=60)[0] != 0:
        # Neither forward nor back without the host: the next night goes on.
        report.failed.append(
            f"{one.titles}: the host stopped answering while it was installed; the next night finishes it or takes it back"
        )
        return
    take_back(night, one, why, report)


def stayed(model: dict, versions: dict[str, str]) -> str:
    """The Minecraft servers a new Minecraft left where they were, since a
    plugin or mod of theirs has no version for it yet (mods.hold)."""
    if "minecraft" not in versions:
        return ""
    left = [
        f"{g['title']} stays on {g['version']} until its plugins or mods have a version for it"
        for g in model["games"].values()
        if g.get("held")
    ]
    return f" ({'; '.join(left)})" if left else ""


def take_back(night: Night, one: Try, why: str, report: Report) -> None:
    home = night.home
    night.say(f"pins: {one.titles} failed: {why}; putting everything back")
    ctx = night.context()
    if night.clock() - one.at < BACK_S:
        notes = put_back(ctx, one.copies)
    else:
        # Found by a later night: people have used the guests since.
        notes = [f"the copies of {' and '.join(one.copies)} from before are kept, not put back, since they are from an earlier night"]
    for name, version in one.versions.items():
        localpins.mark_failed(home, name, version, why, one.was[name], [tuple(e) for e in one.edits[name]])
    # What has no snapshot (the host, a guest copied as a backup, a CI image)
    # is set up again with the versions from before.
    try:
        apply.run_apply(night.context(), only=set(one.stages))
        still = check(night, night.context(), set(one.before)) - set(one.before)
        if still:
            notes.append(f"still failing with the versions from before: {', '.join(sorted(still)[:3])}")
    except Exception as exc:
        notes.append(f"setting up again with the versions from before failed too ({str(exc)[:200]})")
    (home / TRYING).unlink(missing_ok=True)
    said = "; ".join(n for n in notes if n)
    report.rolled_back.append(f"{one.titles}: {why}" + (f". {said}" if said else ""))


def finish(night: Night, report: Report) -> None:
    """A step an earlier night began and did not end (the run was stopped,
    the power went): once more to its end, checks included."""
    found = _record(night.home, TRYING)
    if not found:
        return
    try:
        one = Try(**found)
    except TypeError:
        (night.home / TRYING).unlink(missing_ok=True)
        return
    now = localpins.current(night.home)
    if any(pins.numbers(now.get(name, "")) > pins.numbers(version) for name, version in one.versions.items()):
        # Update NullBill brought a newer one since, and setup ran with it.
        (night.home / TRYING).unlink(missing_ok=True)
        return
    night.say(f"pins: {one.titles} was being installed when an earlier night ended; finishing it")
    attempt(night, one, report)


# --- The host ----------------------------------------------------------------


def host_failed(home: Path, why: str, needs_owner: bool) -> None:
    record = _record(home, HOST_RECORD)
    record |= {"failed": why, "failures": int(record.get("failures") or 0) + 1, "needs_owner": needs_owner, "at": time.time()}
    _keep(home, HOST_RECORD, record)


def run_host(night: Night) -> Report:
    """Proxmox VE's and Debian's point updates on the host."""
    report = Report()
    ctx = night.context()
    if not wait_for_backup(night, ctx):
        report.later.append(f"Proxmox updates wait for the next night: {BACKUP_WAITS}")
        return report
    try:
        update_host(night, ctx, report)
    except NullBillError as exc:
        why = f"Proxmox updates failed: {exc.messages[0]}"
        report.failed.append(why)
        host_failed(night.home, why, needs_owner=False)
    return report


def update_host(night: Night, ctx: apply.Context, report: Report) -> None:
    home = night.home
    place_script(ctx, UPDATE_SCRIPT)
    found = host_json(ctx, "look", timeout=900)
    if found.get("refused"):
        why = f"Proxmox updates wait: {found['refused']}"
        report.waits.append(why)
        host_failed(home, why, needs_owner=True)
        return
    moved = (found.get("upgrades") or []) + (found.get("installs") or [])
    if moved:
        before = checked(night, ctx)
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
            return
        report.installed.append(f"Proxmox and Debian updates on the host ({len(moved)} packages)")
    after_host(night, ctx, report)
    if moved:
        # Nothing of the host's goes back by itself, so the owner hears of it.
        new = check(night, night.context(), before) - before
        if new:
            report.failed.append(f"After the host's updates, {count(new)} that passed before: {first(new)}")
            tell_later(home, new, night.clock())
    record = _record(home, HOST_RECORD)
    for key in ("failed", "failures", "needs_owner"):
        record.pop(key, None)
    _keep(home, HOST_RECORD, record | {"at": time.time()})


def count(names: set[str] | list[str]) -> str:
    return f"{len(names)} check{' fails' if len(names) == 1 else 's fail'}"


def first(names: set[str] | list[str]) -> str:
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(sorted(names)[:3]) + more


def poll_host(night: Night, ctx: apply.Context) -> tuple[str, str]:
    """The unit's end, asked until the host answers: SSH is refused while
    pve-cluster restarts."""
    end, last, quiet = night.clock() + HOST_LIMIT_S, "", False
    while True:
        night.sleep(POLL_S)
        rc, out, _ = ctx.reach.host(f"systemctl is-active {HOST_UNIT} || true; cat {HOST_RESULT} 2>/dev/null || true", timeout=60)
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
    nothing is in use (in_use), no backup runs, and backups are younger than
    26 hours. Otherwise the next night tries again, and the owner hears of
    it once it has waited for a week."""
    report, home = Report(), night.home
    ctx = night.context()
    place_script(ctx, UPDATE_SCRIPT)
    found = host_json(ctx, "reboot", timeout=1800)
    wanted = found.get("reboot") or []
    record = _record(home, HOST_RECORD)
    if not wanted:
        night.say("reboot: nothing waits for a restart of the host")
        if record.pop("reboot_since", None):
            _keep(home, HOST_RECORD, record)
        return report
    since = float(record.get("reboot_since") or night.clock())
    _keep(home, HOST_RECORD, record | {"reboot": wanted, "reboot_since": since})
    why = []
    if found.get("dkms_missing"):
        why.append(f"{', '.join(found['dkms_missing'])} is not built for kernel {found.get('kernel')}")
    busy = in_use(ctx)
    if busy:
        why.append(f"in use: {used(busy)}")
    if backup_running(ctx):
        why.append("a backup is running")
    if backups.enabled(ctx.plan):
        age = backup_age(ctx, night.clock())
        if age is None or age > BACKUP_MAX_AGE_S:
            why.append("the last backup is older than 26 hours" if age is not None else "no backup is known")
    if why:
        line = f"The host's restart for {', '.join(wanted)} waits for another night: {'; '.join(why)}"
        days = int((night.clock() - since) // 86400)
        if days < WEEK_D or days % WEEK_D:
            report.later.append(line)
        else:
            report.waits.append(f"{line}. It has waited for {days} days; restart the host yourself when it suits you")
        return report
    rc, boot, _ = ctx.reach.host(BOOT_ID, timeout=60)
    if rc != 0:
        raise NullBillError("could not read the host's boot id")
    _keep(home, REBOOT_RECORD, {"at": night.clock(), "boot_id": boot.strip(), "for": wanted})
    # Later, so this job ends and says so before the host takes NullBill's
    # own container down with everything else. The alert that names a start
    # of the host leaves out one the night planned (PLANNED).
    planned = f"printf 'nb_pve_restart_planned_timestamp_seconds %s\\n' \"$(date +%s)\" > {PLANNED}.tmp && mv {PLANNED}.tmp {PLANNED}"
    apply.host_out(ctx, "host", f"{planned}; systemd-run --quiet --on-active=60 --unit nb-host-reboot systemctl reboot")
    report.installed.append(f"The host restarts for {', '.join(wanted)}")
    night.say(f"reboot: the host restarts in a minute for {', '.join(wanted)}; NullBill checks everything after")
    return report


def onboot_guests(ctx: apply.Context) -> dict[str, str] | None:
    """Each guest set to start at boot, by VMID, with its state; None when
    the host does not say."""
    command = (
        "for f in $(grep -l '^onboot: 1' /etc/pve/lxc/*.conf /etc/pve/qemu-server/*.conf 2>/dev/null); do "
        'id=$(basename "$f" .conf); case "$f" in */lxc/*) t=pct;; *) t=qm;; esac; '
        'echo "$id $($t status "$id" | sed "s/^status: //")"; done'
    )
    rc, out, _ = ctx.reach.host(command, timeout=120)
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line) if rc == 0 else None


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
        found = onboot_guests(ctx)
        down = {vmid: state for vmid, state in (found or {}).items() if state.strip() != "running"}
        if (found is not None and not down) or night.clock() >= end:
            break
        night.sleep(POLL_S)
    if found is None:
        report.failed.append("After the host's restart, it did not say which guests run")
    if down:
        names = {str(g.get("vmid")): name for name, g in ctx.bare["guests"].items()}
        report.failed.append(f"After the host's restart, these did not start: {', '.join(names.get(v, v) for v in sorted(down))}")
    known = set(_record(home, CHECKED).get("failing") or [])
    failed = check(night, ctx, known)
    if failed - known:
        report.failed.append(f"After the host's restart, {count(failed - known)} that passed before: {first(failed - known)}")
        tell_later(home, failed - known, night.clock())
    if not down and found is not None and not failed - known:
        passed = "every check passed" if not failed else "every check that passed before still does"
        report.installed.append(f"The host restarted for {', '.join(record.get('for') or ['its updates'])}; {passed}")
    _keep(home, REBOOT_RECORD, record | {"checked": night.clock()})
    return report


# --- The night's own check ----------------------------------------------------


def tell_later(home: Path, names: set[str], at: float) -> None:
    """The owner was told of these failing checks now: again in a week."""
    record = _record(home, CHECKED)
    _keep(home, CHECKED, record | {"told": (record.get("told") or {}) | dict.fromkeys(sorted(names), at)})


def run_check(night: Night) -> Report:
    """Every check, each night: without it they run only with a setup run,
    and something that stopped working stayed unsaid until then. The owner
    hears of a check when it starts to fail, and again after a week."""
    report, home, ctx = Report(), night.home, night.context()
    last = _record(home, CHECKED)
    told = last.get("told") or {}
    # Also right after another part's look: this run's log is the page's
    # word for what the checks came to, and when.
    failed = check(night, ctx, set(last.get("failing") or []))
    # As after a setup run: a failing check has the next run do every step
    # in full, in case something in a guest changed by hand.
    flag = home / apply.FULL_NEXT
    if failed:
        flag.touch()
    else:
        flag.unlink(missing_ok=True)
    told = {n: at for n, at in told.items() if n in failed}
    new = {n for n in failed if night.clock() - float(told.get(n) or 0) >= WEEK_D * 86400}
    _keep(home, CHECKED, _record(home, CHECKED) | {"told": told})
    if new:
        report.failed.append(f"{count(new)}: {first(new)}")
        tell_later(home, new, night.clock())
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
    rc, out, err = ctx.reach.host(
        f"cat > {TEXTFILE}.tmp && chmod 0644 {TEXTFILE}.tmp && mv {TEXTFILE}.tmp {TEXTFILE}", stdin=text, timeout=60
    )
    if rc != 0:
        print(f"nullbill: could not write the update metrics on the host: {(err.strip() or out.strip())[:200]}", flush=True)


PART_RUNS = {"pins": run_pins, "host": run_host, "check": run_check, "reboot": run_reboot, "after-reboot": run_after_reboot}


@contextlib.contextmanager
def at_work(night: Night) -> Iterator[None]:
    """The host's word, in /run, that guests go down and come back on
    purpose just now: what watches the way in leaves them alone for that
    long. A restart of the host clears it, and its age says when it was
    left behind."""
    ctx = night.context()
    ctx.reach.host(f"touch {AT_WORK}", timeout=60)
    try:
        yield
    finally:
        ctx.reach.host(f"rm -f {AT_WORK}", timeout=60)


def run(night: Night, part: str, yes: list[str] | None = None) -> Report:
    with at_work(night) if part in ("pins", "host") else contextlib.nullcontext():
        report = run_pins(night, yes) if part == "pins" else PART_RUNS[part](night)
    save(night.home, part, report)
    if yes and report.later:
        # Asked for now, and nothing tries it again by itself.
        raise NullBillError(*(f"not installed: {line}" for line in report.later))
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
# What a part's report holds; `later` is on the page alone.
KINDS = (*HEADINGS, "later")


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


def news(report: dict, told: dict[str, float], now: float) -> tuple[str, dict[str, float]]:
    """The message for this morning, and what it leaves told: a thing that
    waits is said once and then each week, not every night it still waits."""
    told = {line: at for line, at in told.items() if now - at < WEEK_D * 86400}
    waits = [line for line in report.get("waits") or [] if line not in told]
    return summary(report | {"waits": waits}), told | dict.fromkeys(waits, now)
