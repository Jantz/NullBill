"""Kept disks (legacy.py): mounting them on the host, copying them away before
they are erased, and the mount points of the guests that show them."""

import json
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass

from nullbill import legacy, media, torrents
from nullbill.apply import core
from nullbill.apply.core import ApplyError, Context, host_out, see_changes, shut_down
from nullbill.home import write_record
from nullbill.probe import NTFS_CHECK, ntfs_state


def keep_files(ctx: Context, disk_id: str) -> None:
    """Before a disk is wiped: the probe may have missed a kept disk's mount
    (the disk was out); what apply had mounted before this run keeps its data
    from the wipe, unless the plan converts it with a verified copy, or the
    owner discards it."""
    kept_before = kept_disks(ctx) if ctx.kept_before is None else ctx.kept_before
    pin = ctx.model.get("disks", {}).get(disk_id, {})
    if disk_id in kept_before and not pin.get("discard_data"):
        names = [c["name"] for c in (ctx.bare["disks"][disk_id].get("converts") or {}).get("copies", [])]
        copied = {line.split()[0] for line in host_out(ctx, "tofu", f"{COPY} list").splitlines() if line.strip()}
        if not names or not set(names) <= copied:
            raise ApplyError(
                "tofu",
                f"{disk_id} was kept as legacy and has no verified copy; it is not erased. Plug it in and probe again "
                "to copy it (evacuate), or set discard_data: true if you have its files elsewhere",
            )


# Disks kept from a previous OS (legacy.py): the host mounts them before
# OpenTofu, and the files guest gets each as a bind mount point after.
LEGACY = "/usr/local/sbin/nb-legacy-disk"
COPY = "/usr/local/sbin/nb-legacy-copy"
STORAGE_DISK = "/usr/local/sbin/nb-storage-disk"
# A volume no guest config names any more (a moved copy's old place).
PVESM_FREE = "pvesm free"
# A kept disk's copy runs as a transient unit on the host, so a dropped SSH
# connection does not stop it; apply waits for it, at the pace of a slow
# USB 2 disk, then leaves it running and says so.
COPY_POLL_S = 60
COPY_MIB_PER_S = 25
DISKS_FILE = "disks.json"
FILES = "files"


def read_disks(ctx: Context) -> dict:
    """What disks.json says, which keeps disks from a wipe: one that cannot
    be read stops the run, since it may have named the disk that run erases."""
    path = ctx.home / DISKS_FILE
    if not path.exists():
        return {"mounts": []}
    try:
        data = json.loads(path.read_text())
        return data | {"mounts": [m for m in data["mounts"] if m["disk"]]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ApplyError(
            "tofu",
            f"{path} cannot be read ({type(exc).__name__}). It says which disks hold files you keep, so nothing on a disk is "
            "changed without it. Put it back from a backup of that folder, or delete it once no kept disk is set to be erased",
        ) from exc


def kept_disks(ctx: Context) -> set[str]:
    """Disks whose files apply keeps from a wipe ($NULLBILL_HOME/disks.json):
    each disk it last mounted, and each it ever mounted that no conversion
    has taken over since. A disk stays protected when a run stops keeping
    it, so a refused wipe still refuses when the run is repeated."""
    data = read_disks(ctx)
    return {m["disk"] for m in data["mounts"]} | set(data.get("unconverted", []))


def write_disks(ctx: Context, data: dict) -> None:
    write_record(ctx.home / DISKS_FILE, data)


def converted(ctx: Context, disk_id: str) -> None:
    """A conversion keep_files allowed is done: the disk holds no kept files."""
    data = read_disks(ctx)
    if disk_id in data.get("unconverted", []):
        data["unconverted"] = [d for d in data["unconverted"] if d != disk_id]
        write_disks(ctx, data)
    if ctx.kept_before is not None:
        ctx.kept_before.discard(disk_id)


@dataclass(frozen=True)
class Sharer:
    """A guest that kept disks are bind-mounted into. A container keeps its
    own copy of a mount, so it must not run while the host unmounts one, and
    sees a new one only once it has started again. `shows` gives the plan's
    mount points for it, as the host's path and pct's line for it."""

    name: str
    title: str
    seconds: int  # what a clean shutdown and a start may take
    shows: Callable[[Context], list[tuple[str, str]]]

    def vmid(self, ctx: Context) -> int:
        """By the model: the plan may no longer hold the guest."""
        return ctx.model["network"]["vmid_base"] + ctx.model["services"][self.name]["id"]


def _files_shows(ctx: Context) -> list[tuple[str, str]]:
    # backup=0 says so in the config; PVE never backs up a bind mount anyway.
    return [
        (m["mount"], f"{m['mount']},mp={legacy.SHARE_ROOT}/{m['name']},backup=0,ro={'1' if m['mode'] == 'ro' else '0'}")
        for m in legacy.shares(ctx.bare)
    ]


def _media_shows(ctx: Context) -> list[tuple[str, str]]:
    return [(m["mount"], media.mount_point(m)) for m in legacy.shares(ctx.bare)]


def _torrents_shows(ctx: Context) -> list[tuple[str, str]]:
    want = torrents.store(ctx.bare)
    return [(want["path"], torrents.mount_point(want))] if want else []


FILES_GUEST = Sharer(FILES, "the files guest", 60, _files_shows)
SHARERS = (
    FILES_GUEST,
    Sharer(media.JELLYFIN, "the Jellyfin guest", 60, _media_shows),
    # qBittorrent writes what it holds in memory before it ends.
    Sharer(torrents.QBITTORRENT, "the download client's guest", 120, _torrents_shows),
)


@dataclass
class MountPoints:
    """A container's mpN entries: index and value by what they mount."""

    binds: dict[str, tuple[int, str]]  # a kept disk's path on the host, or a folder's below it
    volumes: dict[str, tuple[int, str]]  # a volume of a PVE storage
    used: set[int]

    def by_path(self) -> dict[str, str]:
        """The volumes by their path in the guest."""
        return {_mp_fields(value)[1]: volume for volume, (_, value) in self.volumes.items()}

    def setting(self, now: str | None, line: str) -> str | None:
        """What `pct set` takes for line to be the mount point of what is
        mounted as `now` (keeping its index), or None when it is already."""
        index, value = (self.binds | self.volumes).get(now or "", (None, ""))
        if value and _mp_fields(value) == _mp_fields(line):
            return None
        if index is None:
            index = min(i for i in range(256) if i not in self.used)
            self.used.add(index)
        return f"--mp{index} {shlex.quote(line)}"


def _mp_fields(value: str) -> tuple[str, ...]:
    """What matters in a mount point line, however PVE orders it: what it
    mounts, the path in the guest, read-only and whether it is backed up."""
    head, *rest = value.split(",")
    opts = dict(item.split("=", 1) for item in rest if "=" in item)
    return head, opts.get("mp", ""), opts.get("ro", "0"), opts.get("backup", "0")


def mount_points(ctx: Context, guest: Sharer) -> MountPoints | None:
    """None while no such guest of NullBill's exists (a container of the
    owner's own may hold the VMID)."""
    rc, config, _ = ctx.reach.host(f"pct config {guest.vmid(ctx)}")
    if rc != 0 or f"hostname: {guest.name}" not in config.splitlines():
        return None
    found = MountPoints({}, {}, set())
    for line in config.splitlines():
        key, _, value = line.partition(": ")
        if not (key.startswith("mp") and key[2:].isdigit()):
            continue
        index, head = int(key[2:]), value.split(",", 1)[0]
        found.used.add(index)
        if head.startswith(legacy.LEGACY_ROOT + "/"):
            found.binds[head] = (index, value)
        elif not head.startswith("/"):
            found.volumes[head] = (index, value)
    return found


def running(ctx: Context, guest: Sharer) -> bool:
    rc, out, _ = ctx.reach.host(f"pct status {guest.vmid(ctx)}")
    return rc == 0 and "running" in out


def stop(ctx: Context, guest: Sharer) -> None:
    """Before what is mounted into it changes; attach starts it again."""
    if guest.name not in ctx.disks_change and running(ctx, guest):
        shut_down(ctx, "tofu", guest.name, guest.vmid(ctx), timeout=guest.seconds)
        ctx.say(f"tofu: stopped {guest.title} while its disks change")
    ctx.disks_change.add(guest.name)


def stop_users(ctx: Context, path: str = legacy.LEGACY_ROOT) -> None:
    """Every guest that bind-mounts the kept partition at path, or a folder
    of it, so that nothing changes the files under it."""
    for guest in SHARERS:
        found = mount_points(ctx, guest)
        if found and any(p == path or p.startswith(path + "/") for p in found.binds):
            stop(ctx, guest)


def resume_guests(ctx: Context) -> None:
    """After a run that stopped on the way: start the guests it had shut
    down for their disks, so that a refused change does not leave the shares
    and Jellyfin down. Not while a copy still reads their files."""
    if ctx.copying:
        ctx.say(f"tofu: the guests that use {ctx.copying} stay off until it is copied; the next run starts them")
        return
    for guest in SHARERS:
        if guest.name in ctx.disks_change & ctx.shut_down and mount_points(ctx, guest) is not None and not running(ctx, guest):
            rc, _, _ = ctx.reach.host(f"pct start {guest.vmid(ctx)}")
            ctx.say(f"tofu: {'started' if rc == 0 else 'could not start'} {guest.title} again")


def detach(ctx: Context) -> None:
    """Before the host unmounts anything or OpenTofu removes a guest: take
    off each mount point the plan no longer shows in it."""
    for guest in SHARERS:
        found = mount_points(ctx, guest)
        if found is None:
            continue
        keep = {path for path, _ in guest.shows(ctx)} if guest.name in ctx.bare["guests"] else set()
        stale = [f"mp{found.binds[path][0]}" for path in sorted(set(found.binds) - keep)]
        if stale:
            stop(ctx, guest)
            host_out(ctx, "tofu", f"pct set {guest.vmid(ctx)} --delete {','.join(stale)}")
            ctx.say(f"tofu: took {len(stale)} folder(s) of kept disks off {guest.title}")


def attach(ctx: Context) -> None:
    """Give each guest the kept disks the plan shows in it, set as root
    (PVE refuses bind mounts to API tokens), and have it see them."""
    for guest in SHARERS:
        if guest.name not in ctx.bare["guests"]:
            continue
        vmid = guest.vmid(ctx)
        found = mount_points(ctx, guest)
        if found is None:
            raise ApplyError("tofu", f"container {vmid} is not {guest.title} of NullBill's")
        if guest.name == torrents.QBITTORRENT:
            make_downloads(ctx)
        lines: list[tuple[str | None, str]] = [*guest.shows(ctx)]
        if guest is FILES_GUEST:
            lines += copy_lines(ctx, found)
        if sets := [s for now, line in lines if (s := found.setting(now, line))]:
            stop(ctx, guest)
            host_out(ctx, "tofu", f"pct set {vmid} {' '.join(sets)}")
            ctx.say(f"tofu: gave {guest.title} {len(sets)} folder(s) of kept disks")
        if guest is FILES_GUEST:
            free_moved(ctx)
        # A disk mounted on the host after the guest started shows up in it
        # only once the guest starts again.
        if guest.name in ctx.disks_change or (ctx.legacy_mounted and lines):
            see_changes(ctx, "tofu", guest.name, guest.seconds, wake=False)
            ctx.disks_change.discard(guest.name)


def make_downloads(ctx: Context) -> None:
    """The downloads folder, on the kept disk itself and never under an
    empty mount point: the host script leaves that immutable while the disk
    is away."""
    want = torrents.store(ctx.bare)
    if want is None:
        return
    made = f"findmnt -rno TARGET --mountpoint {shlex.quote(want['mount'])} >/dev/null && mkdir -p {shlex.quote(want['path'])}"
    rc, _, err = ctx.reach.host(made)
    if rc != 0:
        why = (err.strip() or "it is not mounted")[:200]
        raise ApplyError("tofu", f"could not make {want['path']} on the kept disk {want['share']}: {why}")


def copy_lines(ctx: Context, found: MountPoints) -> list[tuple[str | None, str]]:
    """The copies of converted kept disks: volumes the files guest owns,
    backed up with it. apply never takes one off; that is the owner's call.
    Found by their path in the guest: a copy the owner moved in PVE is a new
    volume at the same path, and stays. A copy apply moved (move_copies)
    takes its new volume here."""
    records = copy_records(ctx)
    at, olds = found.by_path(), moved_volumes(ctx) if records else set()
    lines: list[tuple[str | None, str]] = []
    for name, record in sorted(records.items()):
        path = f"{legacy.SHARE_ROOT}/{name}"
        now = at.get(path)
        volume = record["volume"] if now is None or now in olds else now
        lines.append((now, f"{volume},mp={path},backup=1"))
    return lines


def copy_disks(ctx: Context) -> None:
    """Before a kept disk the plan converts is unmounted or wiped: copy each
    of its kept partitions to a volume of the files guest (evacuate), and
    wait until nb-legacy-copy has checked and recorded each copy."""
    todo = [(disk_id, d["converts"]) for disk_id, d in sorted(ctx.bare["disks"].items()) if (d.get("converts") or {}).get("evacuate")]
    if not todo:
        return
    copied = {line.split()[0] for line in host_out(ctx, "tofu", f"{COPY} list").splitlines() if line.strip()}
    vmid = str(FILES_GUEST.vmid(ctx))
    for disk_id, converts in todo:
        for c in converts["copies"]:
            if c["name"] in copied:
                continue
            where = f"{legacy.LEGACY_ROOT}/{c['name']}"
            stop_users(ctx, where)
            unit = f"nb-legacy-copy-{c['name']}"
            run_unit(ctx, unit, [COPY, "copy", c["name"], converts["evacuate"], vmid, str(c["size_gib"]), disk_id])
            ctx.copying = where
            ctx.say(f"tofu: copying {where} ({c['used_gib']} GiB) to {converts['evacuate']} before {disk_id} is converted")
            wait_unit(ctx, unit, c["used_gib"])
            ctx.copying = None
            record = copy_records(ctx).get(c["name"])
            if record is None:
                why = host_out(ctx, "tofu", f"journalctl -q -u {unit} -n 5 -o cat || true").strip()
                raise ApplyError("tofu", f"copying {c['name']} failed; the kept disk is as it was and is not converted: {why}")
            mib = int(record["bytes"]) // 2**20
            ctx.say(f"tofu: {c['name']}: {record['files']} files, {mib} MiB copied to {record['volume']} and checked")


def copy_records(ctx: Context) -> dict[str, dict]:
    """nb-legacy-copy's records: name -> volume, size_gib, files, bytes, disk."""
    out = {}
    for line in host_out(ctx, "tofu", f"{COPY} list").splitlines():
        if line.strip():
            name, volume, size_gib, files, size, disk = line.split()
            out[name] = {"volume": volume, "size_gib": int(size_gib), "files": files, "bytes": size, "disk": disk}
    return out


def run_unit(ctx: Context, unit: str, argv: list[str]) -> None:
    """argv as a transient unit on the host, unless it runs already."""
    if host_out(ctx, "tofu", f"systemctl is-active {unit} || true").strip() not in ("active", "activating"):
        host_out(ctx, "tofu", shlex.join(["systemd-run", f"--unit={unit}", "--collect", "--quiet", "--no-block", *argv]))


def wait_unit(ctx: Context, unit: str, used_gib: int) -> None:
    """Until a copy's unit ends, saying its last line every minute."""
    deadline = time.monotonic() + 1800 + used_gib * 1024 // COPY_MIB_PER_S
    while host_out(ctx, "tofu", f"systemctl is-active {unit} || true").strip() in ("active", "activating"):
        if time.monotonic() > deadline:
            raise ApplyError("tofu", f"{unit} is still copying on the host; run apply again once it is done (journalctl -u {unit})")
        core.sleep(COPY_POLL_S)
        last = host_out(ctx, "tofu", f"journalctl -q -u {unit} -n 1 -o cat || true").strip()
        if last:
            ctx.say(f"tofu: {last}")


def move_copies(ctx: Context) -> None:
    """Copies of a disk that is storage now move onto it (phase 3): each is
    copied again and checked, then the files guest takes the new volume and
    the old one is freed. A copy the owner moved in PVE stays where it is.
    Only the files guest mounts a copy, so only it stops."""
    targets = {disk_id: d["storage"] for disk_id, d in ctx.bare["disks"].items() if d.get("use") == "storage"}
    if not targets or FILES not in ctx.bare["guests"]:
        return
    found = mount_points(ctx, FILES_GUEST)
    at = found.by_path() if found else {}
    olds = moved_volumes(ctx)
    vmid = str(FILES_GUEST.vmid(ctx))
    for name, record in sorted(copy_records(ctx).items()):
        target = targets.get(record["disk"])
        current = at.get(f"{legacy.SHARE_ROOT}/{name}", record["volume"])
        if target is None or record["volume"].split(":", 1)[0] == target:
            continue  # not for a storage disk, or moved already (attach swaps it)
        if current != record["volume"] and current not in olds:
            continue  # the owner moved it in PVE
        stop(ctx, FILES_GUEST)
        unit = f"nb-legacy-copy-{name}"
        run_unit(ctx, unit, [COPY, "move", name, current, target, vmid])
        ctx.copying = f"the copy {name}"
        ctx.say(f"tofu: moving the copy {name} from {current} to {target}")
        wait_unit(ctx, unit, int(record["bytes"]) // 2**30)
        ctx.copying = None
        moved = copy_records(ctx).get(name, {}).get("volume", "")
        if not moved.startswith(f"{target}:"):
            why = host_out(ctx, "tofu", f"journalctl -q -u {unit} -n 5 -o cat || true").strip()
            raise ApplyError("tofu", f"moving the copy {name} to {target} failed; it stays on {current}: {why}")
        ctx.say(f"tofu: {name}: moved to {moved} and checked")


def moved_volumes(ctx: Context) -> set[str]:
    return {line.split()[1] for line in host_out(ctx, "tofu", f"{COPY} moved").splitlines() if line.strip()}


def free_moved(ctx: Context) -> None:
    """Old volumes of moved copies, once the files guest no longer uses them:
    PVE keeps a replaced mount point's volume as unusedN, deleted here."""
    moved = [line.split() for line in host_out(ctx, "tofu", f"{COPY} moved").splitlines() if line.strip()]
    if not moved:
        return
    vmid = FILES_GUEST.vmid(ctx)
    config = host_out(ctx, "tofu", f"pct config {vmid}")
    for _, old in moved:
        holders = [line.split(":", 1)[0] for line in config.splitlines() if line.split(": ", 1)[-1].split(",", 1)[0] == old]
        if any(not h.startswith("unused") for h in holders):
            continue  # still mounted; attach swaps it first
        stop(ctx, FILES_GUEST)
        if holders:
            host_out(ctx, "tofu", f"pct set {vmid} --delete {','.join(holders)}")
        else:
            host_out(ctx, "tofu", f"{PVESM_FREE} {shlex.quote(old)}")
        host_out(ctx, "tofu", shlex.join([COPY, "forget", old]))
        ctx.say(f"tofu: freed {old}, the old place of a moved copy")


def check_writable(ctx: Context, m: dict) -> None:
    """Before anything stops for a partition that is to become read-write:
    read, on the host, how Windows left it (probe.NTFS_CHECK), and stop the
    run here, with the share and Jellyfin still up, when it cannot be."""
    dev = f"/dev/disk/by-id/{m['disk']}-part{m['n']}"
    _, out, _ = ctx.reach.host(f"d=$(readlink -f {shlex.quote(dev)}); {NTFS_CHECK}")
    state, journal = ntfs_state(out)
    confirmed = [m["discard_journal"]] if "discard_journal" in m else []
    problem = legacy.rw_problem(f"disks.{m['disk']}", m["n"], state, journal, confirmed)
    if problem:
        raise ApplyError("tofu", f"{problem} Nothing was changed.")


def legacy_disks(ctx: Context) -> None:
    """Mount each kept partition and unmount those the plan dropped. The
    host script refuses anything unsafe (nb-legacy-disk)."""
    want = {m["name"]: m for m in legacy.mounts(ctx.bare)}
    listed = {}
    for line in host_out(ctx, "tofu", f"{LEGACY} list 2>/dev/null || true").splitlines():
        name, uuid, mode, fstype, state = line.split()
        listed[name] = (uuid, mode, fstype, state)
    gone = sorted(set(listed) - set(want))
    changed = [n for n in want if n in listed and listed[n] != (want[n]["uuid"], want[n]["mode"], want[n]["fstype"], "mounted")]
    for name, m in sorted(want.items()):
        if m["mode"] == "rw" and m["fstype"] == "ntfs" and (name not in listed or name in changed):
            check_writable(ctx, m)
    detach(ctx)
    if gone or changed:
        stop_users(ctx)
    for name in gone:
        host_out(ctx, "tofu", shlex.join([LEGACY, "unmount", name]))
        ctx.say(f"tofu: stopped keeping {legacy.LEGACY_ROOT}/{name}; its disk is left as it is")
    host_id = str(legacy.HOST_ID_OFFSET + legacy.SHARE_UID)
    for name, m in sorted(want.items()):
        argv = [LEGACY, "mount", m["disk"], str(m["n"]), m["uuid"], m["fstype"], m["mode"], name, host_id, host_id]
        # The one journal the owner let apply discard, if Windows left it.
        argv += [m["discard_journal"]] if "discard_journal" in m else []
        out = host_out(ctx, "tofu", shlex.join(argv))
        if out.strip().endswith("mounted"):
            how = "read-write" if m["mode"] == "rw" else "read-only"
            cleared = ", after discarding the journal Windows left" if "discarded" in out else ""
            ctx.say(f"tofu: mounted partition {m['n']} of {m['disk']} {how} at {m['mount']}{cleared}")
            ctx.legacy_mounted = True
    record_disks(ctx, list(want.values()))


def record_disks(ctx: Context, mounts: list[dict]) -> None:
    """disks.json: each kept mount with its used and total bytes, for the page
    and for converting the disk later."""
    out = []
    for m in mounts:
        found = json.loads(host_out(ctx, "tofu", f"findmnt -b -J -o USED,SIZE --mountpoint {shlex.quote(m['mount'])}") or "{}")
        sizes = (found.get("filesystems") or [{}])[0]
        keys = ("disk", "n", "uuid", "fstype", "mode", "name", "mount")
        out.append({k: m[k] for k in keys} | {"used_bytes": sizes.get("used"), "size_bytes": sizes.get("size")})
    mounted = {m["disk"] for m in out}
    write_disks(ctx, {"mounts": out, "unconverted": sorted(kept_disks(ctx) - mounted)})
