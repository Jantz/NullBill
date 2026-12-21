"""The Debian release of the guests and of the controller (release.py)."""

import json
import os
import re
import shlex
import time

from nullbill import backups, desktop, release, version
from nullbill.apply.core import ApplyError, Context, away_note, card_away, ensure_on, host_out, in_guest
from nullbill.home import REPO_ROOT

CODENAME = '. /etc/os-release && echo "$VERSION_CODENAME"'
COPY_S = 3 * 3600
RESTART_S = 300


def guest_tool(ctx: Context, name: str) -> str:
    return "pct" if ctx.bare["guests"][name]["kind"] == "lxc" else "qm"


def release_copy(ctx: Context, name: str) -> dict:
    """A copy of the guest from before its upgrade: a PVE snapshot, or where
    PVE cannot make one (a bind mount, a storage without snapshots) a
    backup, to PBS when the plan has backups and else to the host's own
    `local`. Without one the guest is not touched."""
    tool, vmid = guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
    snap = release.snapshot(ctx.model["images"]["release"])
    # One left by an earlier try holds a state older than now.
    ctx.reach.host(f"{tool} listsnapshot {vmid} | grep -qw {snap} && {tool} delsnapshot {vmid} {snap}", timeout=900)
    rc, out, err = ctx.reach.host(f"{tool} snapshot {vmid} {snap} --description 'NullBill, before the Debian upgrade'", timeout=900)
    if rc == 0:
        return {"kind": "snapshot", "name": snap}
    why = [f"snapshot: {(err.strip() or out.strip() or f'exit {rc}').splitlines()[-1][:200]}"]
    for storage in ([backups.STORAGE] if backups.enabled(ctx.plan) else []) + ["local"]:
        argv = [
            "vzdump",
            str(vmid),
            "--storage",
            storage,
            "--mode",
            "snapshot",
            "--notes-template",
            "{{guestname}}, before the Debian upgrade",
        ]
        rc, out, err = ctx.reach.host(shlex.join(argv), timeout=COPY_S)
        if rc == 0:
            return {"kind": "backup", "storage": storage}
        why.append(f"backup to {storage}: {(err.strip() or out.strip() or f'exit {rc}').splitlines()[-1][:200]}")
    raise ApplyError("release", f"{name}: no copy could be made before its upgrade ({'; '.join(why)}); it was not changed")


def release_restart(ctx: Context, name: str) -> str:
    """Restart the guest and return the release it then says it runs."""
    tool, vmid = guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
    host_out(ctx, "release", f"{tool} reboot {vmid} --timeout {RESTART_S}", timeout=RESTART_S + 60)
    end = time.monotonic() + RESTART_S
    while True:
        rc, out = in_guest(ctx, name, CODENAME, timeout=15)
        if rc == 0 and out.strip():
            return out.strip()
        if time.monotonic() >= end:
            raise ApplyError("release", f"{name}: no answer within {RESTART_S // 60} minutes of its restart ({out[:200]})")
        time.sleep(5)


def release_back(ctx: Context, name: str, copy: dict) -> str:
    """After a failed upgrade: the guest as its snapshot holds it, started
    again. Returns what to tell the owner."""
    tool, vmid = guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
    if copy["kind"] != "snapshot":
        return f"Its backup from before is on {copy['storage']}; docs/runbooks/debian-upgrade.md says how to put it back"
    rc, out, err = ctx.reach.host(
        f"{{ {tool} stop {vmid} 2>/dev/null || true; }} && {tool} rollback {vmid} {copy['name']} && {tool} start {vmid}", timeout=900
    )
    if rc != 0:
        why = (err.strip() or out.strip())[:200]
        return f"Putting back its snapshot {copy['name']} failed too ({why}); docs/runbooks/debian-upgrade.md says how"
    return "It is back as it was before, from its snapshot"


def upgrade_release(ctx: Context, name: str) -> None:
    """One guest from the earlier release to this one: copy, upgrade as a
    unit inside it, restart, look. A failure puts the guest back and stops
    the run."""
    rel = ctx.model["images"]["release"]
    ctx.say(f"release: {name} runs Debian {rel['from']}; copying it, then upgrading it to {rel['codename']} (Debian {rel['version']})")
    copy = release_copy(ctx, name)
    # After the copy, so a guest put back has its own memory again.
    lent = lend_memory(ctx, name)
    try:
        upgrade_copied(ctx, name, copy)
    finally:
        if lent:
            give_back_memory(ctx, name)


def lend_memory(ctx: Context, name: str) -> bool:
    """A small container gets release.MEMORY_MIB for its upgrade: dpkg alone
    held 200 MiB while it read the new release's packages, and the kernel
    ended it in a container of 256 MiB (the vpn guest, on the first real
    run). A limit is no reservation, and one guest is upgraded at a time.
    A VM's memory cannot be changed while it runs and is left alone."""
    guest = ctx.bare["guests"][name]
    if guest["kind"] != "lxc" or guest["memory_mib"] >= release.MEMORY_MIB:
        return False
    host_out(ctx, "release", f"pct set {guest['vmid']} --memory {release.MEMORY_MIB}")
    ctx.say(f"release: {name} has {release.MEMORY_MIB} MiB of memory for its upgrade instead of {guest['memory_mib']}")
    return True


def give_back_memory(ctx: Context, name: str) -> None:
    """Said and not raised: this runs while a failure may be on its way up."""
    guest = ctx.bare["guests"][name]
    rc, out, err = ctx.reach.host(f"pct set {guest['vmid']} --memory {guest['memory_mib']}", timeout=120)
    if rc != 0:
        why = (err.strip() or out.strip() or f"exit {rc}").splitlines()[-1][:200]
        ctx.say(
            f"release: {name} still has {release.MEMORY_MIB} MiB of memory, not its own {guest['memory_mib']} ({why}); "
            "the next setup run sets it"
        )


def upgrade_copied(ctx: Context, name: str, copy: dict) -> None:
    """The upgrade of a guest that has its copy: the unit inside it,
    restart, look. A failure puts the guest back and stops the run."""
    rel = ctx.model["images"]["release"]
    rc, out = in_guest(ctx, name, release.PLACE, stdin=release.script())
    if rc == 0:
        start = f"systemctl reset-failed {release.UNIT} 2>/dev/null; rm -f {release.RESULT}; "
        start += f"systemd-run --quiet --unit {release.UNIT} {release.SCRIPT} {rel['from']} {rel['codename']}"
        rc, out = in_guest(ctx, name, start)
    state, said, end, last = ("failed", out[:300], 0.0, "") if rc != 0 else ("running", "", time.monotonic() + release.LIMIT_S, "")
    while state == "running":
        time.sleep(release.POLL_S)
        # No answer while systemd or the guest's network restarts under it.
        # Whether the unit runs is asked before the file is read: read the
        # other way round, an upgrade that wrote `done` and ended between the
        # two reads looked like one that ended without a result, and the
        # download client's finished upgrade stopped the first real run.
        rc, out = in_guest(ctx, name, f"systemctl is-active {release.UNIT} || true; cat {release.RESULT} 2>/dev/null", timeout=30)
        lines = out.splitlines() if rc == 0 else []
        state, said = release.result("\n".join(lines[1:])) if lines else ("running", last)
        if state == "running" and lines and lines[0].strip() in ("inactive", "failed"):
            state, said = "failed", f"the upgrade ended without a result (at: {said or 'its start'})"
        if state == "running" and said != last:
            last = said
            ctx.say(f"release: {name}: {said}")
        if state == "running" and time.monotonic() >= end:
            state, said = "failed", f"not finished after {release.LIMIT_S // 60} minutes (at: {last or 'its start'})"
    found = ""
    if state == "done":
        try:
            found = release_restart(ctx, name)
        except ApplyError as stuck:
            # The likeliest way for an upgrade to fail: put back like any other.
            state, said = "failed", str(stuck).split(": ", 2)[-1]
    if state == "done" and found == rel["codename"]:
        release.note(ctx.home, name, found, was=rel["from"], upgraded=time.time(), copy=copy)
        kept = "its snapshot from before is kept for a week"
        if copy["kind"] != "snapshot":
            kept = f"its backup from before is on {copy['storage']}"
        ctx.say(f"release: {name} runs Debian {rel['version']} now; {kept}")
        return
    if state == "refused":
        raise ApplyError("release", f"{name} was not upgraded and not changed: {said}")
    if state == "done":
        said = f"it says it runs {found} after the upgrade"
    rc, log = in_guest(ctx, name, f"tail -n 25 {release.LOG}", timeout=30)
    for line in log.splitlines() if rc == 0 else []:
        ctx.say(f"release: {name}: {line}")
    raise ApplyError("release", f"{name}: the upgrade to Debian {rel['version']} failed: {said}. {release_back(ctx, name, copy)}")


def drop_copies(ctx: Context) -> None:
    """Delete the snapshots from before an upgrade that have had their week."""
    for name, entry in release.expired(ctx.home, time.time()).items():
        if name in ctx.bare["guests"]:
            tool, vmid = guest_tool(ctx, name), ctx.bare["guests"][name]["vmid"]
            rc, out, err = ctx.reach.host(
                f"! {tool} listsnapshot {vmid} | grep -qw {entry['copy']['name']} || {tool} delsnapshot {vmid} {entry['copy']['name']}",
                timeout=900,
            )
            if rc != 0:
                ctx.say(f"release: could not delete {name}'s snapshot from before its upgrade ({(err.strip() or out.strip())[:200]})")
                continue
            ctx.say(f"release: deleted {name}'s snapshot from before its upgrade, a week on")
        record = release.read(ctx.home)
        record[name].pop("copy", None)
        release.write(ctx.home, record)


# The release, then the last line of an upgrade's result file, if one ran here.
LOOK = f"{CODENAME}; tail -n 1 {release.RESULT} 2>/dev/null || true"


def stage_release(ctx: Context) -> None:
    """Every Linux guest NullBill sets up on the release the roles are
    written for (release.py). A guest OpenTofu made is written down as on
    it when it is made (run_tofu); every other is asked once which Debian
    it runs. Those on the release before are upgraded in place, after
    all of them were measured for room (release_room). A
    guest where an upgrade began and was neither finished nor put back
    stops the run: its copy from before is the way on, not a second try
    on top of half a release."""
    rel = ctx.model["images"]["release"]
    record = release.read(ctx.home)
    waiting: list[str] = []
    for name in release.candidates(ctx.bare, ctx.model):
        if record.get(name, {}).get("release") == rel["codename"]:
            continue
        if name in desktop.takes_from(ctx.bare) and name in card_away(ctx):
            away_note(ctx, "release", name)
            continue
        ensure_on(ctx, "release", [name])
        rc, out = in_guest(ctx, name, LOOK)
        lines = [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
        if not lines:
            agent = " (a VM answers through its guest agent)" if ctx.bare["guests"][name]["kind"] == "vm" else ""
            raise ApplyError("release", f"{name}: could not read which Debian it runs{agent}: {out.strip()[:200] or f'exit {rc}'}")
        found, last = lines[0], lines[1] if len(lines) > 1 else ""
        if last and not last.startswith(("done ", release.REFUSED)):
            raise ApplyError(
                "release",
                f"{name}: an upgrade to Debian {rel['version']} began in it and was neither finished nor put back (it stopped at: "
                f"{last[:160]}). Put {name} back from its copy from before, as docs/runbooks/debian-upgrade.md says, then run setup again",
            )
        if found == rel["from"]:
            waiting.append(name)
        elif found == rel["codename"]:
            release.note(ctx.home, name, found)
        else:
            raise ApplyError(
                "release", f"{name} runs Debian {found}, neither {rel['from']} nor {rel['codename']}; NullBill does not upgrade it"
            )
    if waiting:
        release_room(ctx, waiting)
    for name in waiting:
        upgrade_release(ctx, name)
    drop_copies(ctx)


# One guest's measuring: apt reads the new release's lists and works the upgrade out.
ROOM_S = 900


def release_room(ctx: Context, names: list[str]) -> None:
    """Before any guest is touched: is there room for all of it? Each
    guest measures what its upgrade needs on its own disk
    (nb-release-upgrade's `room`), and the guests' storage must hold what
    their snapshots will keep for a week (release.SNAPSHOT_TIMES). Every
    shortfall is said together, and nothing was changed."""
    rel = ctx.model["images"]["release"]
    ctx.say(f"release: measuring the room for Debian {rel['version']} in {len(names)} guests before any is changed")
    short, downloads = [], 0
    for name in names:
        rc, out = in_guest(ctx, name, release.PLACE, stdin=release.script())
        if rc == 0:
            rc, out = in_guest(ctx, name, f"{release.SCRIPT} {rel['from']} {rel['codename']} room", timeout=ROOM_S)
        found = release.room(out) if rc == 0 else None
        if found is None:
            why = next((line for line in reversed(out.splitlines()) if line.strip()), f"exit {rc}")
            short.append(f"{name}: its room could not be measured ({why.strip()[:200]})")
            continue
        need, free, get = found
        downloads += get
        ctx.say(f"release: {name}: needs about {need} MiB free on its disk, has {free} MiB")
        if free < need:
            short.append(f"{name}: needs about {need} MiB free on its disk and has {free} MiB")
    storage = ctx.bare["disk"]["storage"]
    need = downloads * release.SNAPSHOT_TIMES
    rc, out, _ = ctx.reach.host(f"pvesm status --storage {shlex.quote(storage)}", timeout=60)
    # Name Type Status Total Used Available %, in KiB.
    row = next((line.split() for line in out.splitlines() if line.split()[:1] == [storage]), []) if rc == 0 else []
    if len(row) >= 6 and row[5].isdigit():
        free = int(row[5]) // 1024
        ctx.say(f"release: the snapshots from before may take about {need} MiB on {storage} for a week; {free} MiB are free there")
        if free < need:
            short.append(f"the server's storage {storage}: the snapshots may take about {need} MiB for a week and {free} MiB are free")
    else:
        ctx.say(f"release: the free room on {storage} could not be read, so the room for the snapshots was not checked")
    if short:
        raise ApplyError(
            "release",
            f"too little room to upgrade the guests to Debian {rel['version']}; nothing was changed: " + "; ".join(short),
        )


CONTROLLER_UNIT = "nullbill-release"


# The try to upgrade NullBill's own container: which snapshot, and when.
CONTROLLER_TRIED = "controller-release.json"


def drop_controller_copy(ctx: Context) -> None:
    """Delete the snapshot from before the container's own upgrade once it
    has had its week, as drop_copies does for the guests."""
    path = ctx.home / CONTROLLER_TRIED
    try:
        tried = json.loads(path.read_text())
        vmid, snap, at = int(tried["vmid"]), str(tried["snapshot"]), float(tried["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if time.time() - at < release.KEEP_COPY_S or not re.fullmatch(r"[A-Za-z0-9_-]+", snap):
        return
    rc, out, err = ctx.reach.host(f"! pct listsnapshot {vmid} | grep -qw {snap} || pct delsnapshot {vmid} {snap}", timeout=900)
    if rc != 0:
        ctx.say(f"release: could not delete the snapshot from before NullBill's own upgrade ({(err.strip() or out.strip())[:200]})")
        return
    path.unlink(missing_ok=True)
    ctx.say("release: deleted the snapshot from before NullBill's own upgrade, a week on")


def controller_release(ctx: Context) -> None:
    """After a full run that ended well: when the container NullBill itself
    runs in (install.sh's, named in install.json) is still on the release
    before, start tools/upgrade-controller as a unit of its own. The tool
    waits for this run to end and its job to write down how it ended, then
    has the host snapshot the container, so a container put back holds the
    run's result (on the first real run the snapshot was taken before, and
    a container put back held a run that never ended). The page is away
    until the container has restarted."""
    rel = ctx.model["images"]["release"]
    rc, out = ctx.reach.local(["sh", "-c", CODENAME], ctx.home, {}, capture=True)
    if rc == 0 and out.strip() == rel["codename"]:
        drop_controller_copy(ctx)
    if rc != 0 or out.strip() != rel["from"]:
        return
    try:
        vmid = int(json.loads((ctx.home / "install.json").read_text())["vmid"])
    except (OSError, ValueError, KeyError, TypeError):
        ctx.say(f"release: the machine NullBill runs on has Debian {rel['from']} and is no container of install.sh's; it is left as it is")
        return
    snap = release.snapshot(rel)
    tried = ctx.home / CONTROLLER_TRIED
    commit = version.head(REPO_ROOT) or ""
    if tried.exists():
        # Written before the snapshot, so a container put back from it holds
        # it: the last try failed. Not again by itself with the same code;
        # once NullBill was updated, once more, since the update may be the fix.
        try:
            before = str(json.loads(tried.read_text()).get("commit") or "")
        except (OSError, ValueError, AttributeError):
            before = ""
        if before == commit:
            ctx.say(
                f"release: NullBill's own container stays on Debian {rel['from']}: its upgrade failed before and the host put it back. "
                "The log of that try is /root/nullbill/controller-upgrade.log on the host; "
                "docs/runbooks/debian-upgrade.md says how to retry"
            )
            return
        ctx.say("release: NullBill's own upgrade failed before, with an earlier version of NullBill; it is tried once more with this one")
    # Room first, as for the guests: measured by a unit of its own, since
    # the page's own may not write where apt does. No answer is no refusal:
    # the upgrade measures again before it changes anything.
    measure = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", str(REPO_ROOT / "src/nullbill/data/nb-release-upgrade")]
    rc, out = ctx.reach.local([*measure, rel["from"], rel["codename"], "room"], ctx.home, {}, capture=True)
    found = release.room(out) if rc == 0 else None
    if found is not None and found[1] < found[0]:
        ctx.say(
            f"release: NullBill's own container stays on Debian {rel['from']}: its upgrade needs about {found[0]} MiB free "
            f"on its disk and {found[1]} MiB are free. The next full setup run looks again"
        )
        return
    tried.write_text(json.dumps({"snapshot": snap, "vmid": vmid, "at": time.time(), "commit": commit}) + "\n")
    argv = ["systemd-run", "--quiet", "--collect", "--unit", CONTROLLER_UNIT, str(REPO_ROOT / "tools/upgrade-controller")]
    argv += [rel["from"], rel["codename"], ctx.target, str(vmid), snap, str(os.getpid()), str(tried)]
    rc, out = ctx.reach.local(argv, ctx.home, {}, capture=True)
    if rc != 0:
        tried.unlink(missing_ok=True)
        ctx.say(f"release: NullBill's own container stays on Debian {rel['from']}: its upgrade did not start ({out.strip()[:200]})")
        return
    ctx.say(
        f"release: NullBill's own container moves to Debian {rel['version']} once this run has ended. This page is away for about "
        "ten minutes and comes back by itself; if the upgrade fails, the host puts the container back from its snapshot"
    )
