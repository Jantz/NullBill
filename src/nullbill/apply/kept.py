"""Kept disks (legacy.py): mounting them on the host, copying them away before
they are erased, and the mount points of the guests that show them."""

import json
import shlex
import time

from nullbill import legacy, media, power, torrents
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


def files_vmid(ctx: Context) -> int:
    return ctx.model["network"]["vmid_base"] + ctx.model["services"][FILES]["id"]


def files_running(ctx: Context) -> bool:
    rc, out, _ = ctx.reach.host(f"pct status {files_vmid(ctx)}")
    return rc == 0 and "running" in out


def stop_files(ctx: Context) -> None:
    """Before a kept mount changes under it: a container keeps its own copy of
    the mount, so it must not run while the host unmounts."""
    if not ctx.files_stopped and files_mount_points(ctx) is not None and files_running(ctx):
        shut_down(ctx, "tofu", FILES, files_vmid(ctx))
        ctx.say("tofu: stopped the files guest while its disks change")
    ctx.files_stopped = True


def stop_users(ctx: Context, path: str) -> None:
    """Every guest that bind-mounts the kept partition at path, or a folder
    of it: the files guest, Jellyfin and the download client (which writes
    there), so that nothing changes the files while they are copied."""
    stop_files(ctx)
    for found, stop in ((media_mount_points, stop_media), (torrents_mount_points, stop_torrents)):
        mounts = found(ctx)
        if mounts is not None and any(p == path or p.startswith(path + "/") for p in mounts[0]):
            stop(ctx)


def copy_disks(ctx: Context) -> None:
    """Before a kept disk the plan converts is unmounted or wiped: copy each
    of its kept partitions to a volume of the files guest (evacuate), and
    wait until nb-legacy-copy has checked and recorded each copy. A copy
    that fails starts again what it stopped: the disk is as it was."""
    try:
        _copy_disks(ctx)
    except ApplyError:
        resume_guests(ctx)
        raise


def _copy_disks(ctx: Context) -> None:
    todo = [(disk_id, d["converts"]) for disk_id, d in sorted(ctx.bare["disks"].items()) if (d.get("converts") or {}).get("evacuate")]
    if not todo:
        return
    copied = {line.split()[0] for line in host_out(ctx, "tofu", f"{COPY} list").splitlines() if line.strip()}
    vmid = str(files_vmid(ctx))
    for disk_id, converts in todo:
        for c in converts["copies"]:
            if c["name"] in copied:
                continue
            # Nothing may change the files while they are copied.
            stop_users(ctx, f"{legacy.LEGACY_ROOT}/{c['name']}")
            unit = f"nb-legacy-copy-{c['name']}"
            argv = [COPY, "copy", c["name"], converts["evacuate"], vmid, str(c["size_gib"]), disk_id]
            run_unit(ctx, unit, argv)
            where = f"{legacy.LEGACY_ROOT}/{c['name']} ({c['used_gib']} GiB)"
            ctx.say(f"tofu: copying {where} to {converts['evacuate']} before {disk_id} is converted")
            wait_unit(ctx, unit, c["used_gib"])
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
    Only the files guest mounts a copy (Jellyfin and the download client
    bind-mount kept partitions on the host alone), so only it stops."""
    targets = {disk_id: d["storage"] for disk_id, d in ctx.bare["disks"].items() if d.get("use") == "storage"}
    if not targets or FILES not in ctx.bare["guests"]:
        return
    found = files_mount_points(ctx)
    at = volume_paths(found[2]) if found else {}
    olds = moved_volumes(ctx)
    vmid = str(files_vmid(ctx))
    for name, record in sorted(copy_records(ctx).items()):
        target = targets.get(record["disk"])
        current = at.get(f"{legacy.SHARE_ROOT}/{name}", record["volume"])
        if target is None or record["volume"].split(":", 1)[0] == target:
            continue  # not for a storage disk, or moved already (attach_shares swaps it)
        if current != record["volume"] and current not in olds:
            continue  # the owner moved it in PVE
        stop_files(ctx)
        unit = f"nb-legacy-copy-{name}"
        run_unit(ctx, unit, [COPY, "move", name, current, target, vmid])
        ctx.say(f"tofu: moving the copy {name} from {current} to {target}")
        wait_unit(ctx, unit, int(record["bytes"]) // 2**30)
        moved = copy_records(ctx).get(name, {}).get("volume", "")
        if not moved.startswith(f"{target}:"):
            why = host_out(ctx, "tofu", f"journalctl -q -u {unit} -n 5 -o cat || true").strip()
            raise ApplyError("tofu", f"moving the copy {name} to {target} failed; it stays on {current}: {why}")
        ctx.say(f"tofu: {name}: moved to {moved} and checked")


def volume_paths(volumes: "MountPoints") -> dict[str, str]:
    """The files guest's volume mount points: path in the guest -> volume."""
    return {_mp_fields(value)[1]: volume for volume, (_, value) in volumes.items()}


def moved_volumes(ctx: Context) -> set[str]:
    return {line.split()[1] for line in host_out(ctx, "tofu", f"{COPY} moved").splitlines() if line.strip()}


def free_moved(ctx: Context) -> None:
    """Old volumes of moved copies, once the files guest no longer uses them:
    PVE keeps a replaced mount point's volume as unusedN, deleted here."""
    moved = [line.split() for line in host_out(ctx, "tofu", f"{COPY} moved").splitlines() if line.strip()]
    if not moved:
        return
    vmid = files_vmid(ctx)
    config = host_out(ctx, "tofu", f"pct config {vmid}")
    for _, old in moved:
        holders = [line.split(":", 1)[0] for line in config.splitlines() if line.split(": ", 1)[-1].split(",", 1)[0] == old]
        if any(not h.startswith("unused") for h in holders):
            continue  # still mounted; attach_shares swaps it first
        stop_files(ctx)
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


def resume_guests(ctx: Context) -> None:
    """After a mount or a copy was refused: start the guests this run stopped
    for it, so a refused change does not leave the share and Jellyfin down."""
    for name, stopped, exists, running, vmid in (
        (FILES, ctx.files_stopped, files_mount_points, files_running, files_vmid),
        (media.JELLYFIN, ctx.media_stopped, media_mount_points, media_running, media_vmid),
        (torrents.QBITTORRENT, ctx.torrents_stopped, torrents_mount_points, torrents_running, torrents_vmid),
    ):
        # One that runs on demand and was off before the run stays off.
        was_off = name in power.on_demand(ctx.bare) and name not in ctx.shut_down
        if stopped and not was_off and exists(ctx) is not None and not running(ctx):
            rc, _, _ = ctx.reach.host(f"pct start {vmid(ctx)}")
            ctx.say(f"tofu: {'started' if rc == 0 else 'could not start'} guest {vmid(ctx)} again after the refused mount")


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
    detach_stale(ctx)
    detach_media(ctx)
    detach_torrents(ctx)
    if gone or changed:
        stop_files(ctx)
        stop_media(ctx)
        stop_torrents(ctx)
    for name in gone:
        host_out(ctx, "tofu", shlex.join([LEGACY, "unmount", name]))
        ctx.say(f"tofu: stopped keeping {legacy.LEGACY_ROOT}/{name}; its disk is left as it is")
    host_id = str(legacy.HOST_ID_OFFSET + legacy.SHARE_UID)
    for name, m in sorted(want.items()):
        argv = [LEGACY, "mount", m["disk"], str(m["n"]), m["uuid"], m["fstype"], m["mode"], name, host_id, host_id]
        # The one journal the owner let apply discard, if Windows left it.
        argv += [m["discard_journal"]] if "discard_journal" in m else []
        try:
            out = host_out(ctx, "tofu", shlex.join(argv))
        except ApplyError:
            resume_guests(ctx)
            raise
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


def media_vmid(ctx: Context) -> int:
    return ctx.model["network"]["vmid_base"] + ctx.model["services"][media.JELLYFIN]["id"]


def media_mount_points(ctx: Context) -> tuple["MountPoints", set[int]] | None:
    """The Jellyfin guest's kept-disk bind mount points (host path -> index,
    value) and every mpN index in use; None while no Jellyfin guest of
    NullBill's exists."""
    rc, config, _ = ctx.reach.host(f"pct config {media_vmid(ctx)}")
    if rc != 0 or f"hostname: {media.JELLYFIN}" not in config.splitlines():
        return None
    current, used = {}, set()
    for line in config.splitlines():
        key, _, value = line.partition(": ")
        if key.startswith("mp") and key[2:].isdigit():
            used.add(int(key[2:]))
            if value.startswith(legacy.LEGACY_ROOT + "/"):
                current[value.split(",", 1)[0]] = (int(key[2:]), value)
    return current, used


def media_running(ctx: Context) -> bool:
    rc, out, _ = ctx.reach.host(f"pct status {media_vmid(ctx)}")
    return rc == 0 and "running" in out


def stop_media(ctx: Context) -> None:
    """Like stop_files, for Jellyfin, which bind-mounts the same kept disks."""
    if ctx.media_stopped:
        return
    found = media_mount_points(ctx)
    if found is None or not found[0]:
        return
    if media_running(ctx):
        shut_down(ctx, "tofu", media.JELLYFIN, media_vmid(ctx))
        ctx.say("tofu: stopped the Jellyfin guest while its disks change")
    ctx.media_stopped = True


def detach_media(ctx: Context) -> None:
    """Before the host unmounts anything or OpenTofu removes the guest: take
    each kept disk the plan no longer shares off the Jellyfin guest."""
    found = media_mount_points(ctx)
    if found is None:
        return
    current, _ = found
    keep = {m["mount"] for m in legacy.shares(ctx.bare)} if media.enabled(ctx.bare) else set()
    stale = [f"mp{current[path][0]}" for path in sorted(set(current) - keep)]
    if stale:
        stop_media(ctx)
        host_out(ctx, "tofu", f"pct set {media_vmid(ctx)} --delete {','.join(stale)}")
        ctx.say(f"tofu: took {len(stale)} kept disk(s) off the Jellyfin guest")


def attach_media(ctx: Context) -> None:
    """Each shared kept disk as a read-only bind mount point of the Jellyfin
    guest, set as root like the files guest's, then a start so it sees them."""
    if not media.enabled(ctx.bare):
        return
    vmid = media_vmid(ctx)
    found = media_mount_points(ctx)
    if found is None:
        raise ApplyError("tofu", f"container {vmid} is not NullBill's Jellyfin guest")
    current, used = found
    sets = []
    for m in legacy.shares(ctx.bare):
        if m["mount"] in current:
            index, value = current[m["mount"]]
        else:
            index = min(i for i in range(256) if i not in used)
            used.add(index)
            value = ""
        line = media.mount_point(m)
        if not value or _mp_fields(value) != _mp_fields(line):
            sets.append(f"--mp{index} {shlex.quote(line)}")
    if sets:
        if not ctx.media_stopped and media_running(ctx):
            shut_down(ctx, "tofu", media.JELLYFIN, vmid)
        ctx.media_stopped = True
        host_out(ctx, "tofu", f"pct set {vmid} {' '.join(sets)}")
        ctx.say(f"tofu: gave the Jellyfin guest {len(sets)} kept disk(s), read-only")
    # A disk mounted on the host after the guest started shows up in it only
    # once the guest starts again.
    if not ctx.media_stopped and not (ctx.legacy_mounted and legacy.shares(ctx.bare)):
        return
    see_changes(ctx, "tofu", media.JELLYFIN, 60, wake=False)
    ctx.media_stopped = False


def torrents_vmid(ctx: Context) -> int:
    return ctx.model["network"]["vmid_base"] + ctx.model["services"][torrents.QBITTORRENT]["id"]


def torrents_mount_points(ctx: Context) -> tuple["MountPoints", set[int]] | None:
    """The download client's guest: its bind mount points of kept disks
    (host path -> index, value) and every mpN index in use; None while no
    such guest of NullBill's exists."""
    rc, config, _ = ctx.reach.host(f"pct config {torrents_vmid(ctx)}")
    if rc != 0 or f"hostname: {torrents.QBITTORRENT}" not in config.splitlines():
        return None
    current, used = {}, set()
    for line in config.splitlines():
        key, _, value = line.partition(": ")
        if key.startswith("mp") and key[2:].isdigit():
            used.add(int(key[2:]))
            if value.startswith(legacy.LEGACY_ROOT + "/"):
                current[value.split(",", 1)[0]] = (int(key[2:]), value)
    return current, used


def torrents_running(ctx: Context) -> bool:
    rc, out, _ = ctx.reach.host(f"pct status {torrents_vmid(ctx)}")
    return rc == 0 and "running" in out


def stop_torrents(ctx: Context) -> None:
    """Like stop_files, for the download client, which writes to a folder
    of a kept disk."""
    if ctx.torrents_stopped:
        return
    found = torrents_mount_points(ctx)
    if found is None or not found[0]:
        return
    if torrents_running(ctx):
        # qBittorrent writes what it holds in memory before it ends.
        shut_down(ctx, "tofu", torrents.QBITTORRENT, torrents_vmid(ctx), timeout=120)
        ctx.say("tofu: stopped the download client's guest while its disk changes")
    ctx.torrents_stopped = True


def detach_torrents(ctx: Context) -> None:
    """Before the host unmounts anything or OpenTofu removes the guest: take
    off the downloads folder when the plan puts it elsewhere or nowhere."""
    found = torrents_mount_points(ctx)
    if found is None:
        return
    current, _ = found
    want = torrents.store(ctx.bare) if torrents.enabled(ctx.bare) else None
    stale = [f"mp{current[path][0]}" for path in sorted(current) if want is None or path != want["path"]]
    if stale:
        stop_torrents(ctx)
        host_out(ctx, "tofu", f"pct set {torrents_vmid(ctx)} --delete {','.join(stale)}")
        ctx.say("tofu: took the downloads folder off the download client's guest")


def attach_torrents(ctx: Context) -> None:
    """The downloads folder of the kept disk, made if it is missing, as the
    one bind mount point of the download client's guest, read-write."""
    want = torrents.store(ctx.bare) if torrents.enabled(ctx.bare) else None
    if want is None:
        return
    vmid = torrents_vmid(ctx)
    found = torrents_mount_points(ctx)
    if found is None:
        raise ApplyError("tofu", f"container {vmid} is not NullBill's download client")
    current, used = found
    # On the kept disk itself, never under an empty mount point: the host
    # script leaves that immutable while the disk is away.
    made = f"findmnt -rno TARGET --mountpoint {shlex.quote(want['mount'])} >/dev/null && mkdir -p {shlex.quote(want['path'])}"
    rc, _, err = ctx.reach.host(made)
    if rc != 0:
        raise ApplyError(
            "tofu", f"could not make {want['path']} on the kept disk {want['share']}: {(err.strip() or 'it is not mounted')[:200]}"
        )
    line = torrents.mount_point(want)
    index, value = current.get(want["path"], (None, ""))
    if index is None:
        index = min(i for i in range(256) if i not in used)
    if not value or _mp_fields(value) != _mp_fields(line):
        if not ctx.torrents_stopped and torrents_running(ctx):
            shut_down(ctx, "tofu", torrents.QBITTORRENT, vmid, timeout=120)
        ctx.torrents_stopped = True
        host_out(ctx, "tofu", f"pct set {vmid} --mp{index} {shlex.quote(line)}")
        ctx.say(f"tofu: gave the download client the folder {want['folder']} of the kept disk {want['share']}")
    # A disk mounted on the host after the guest started shows up in it only
    # once the guest starts again.
    if not ctx.torrents_stopped and not ctx.legacy_mounted:
        return
    see_changes(ctx, "tofu", torrents.QBITTORRENT, 120, wake=False)
    ctx.torrents_stopped = False


def mount_point(m: dict) -> str:
    ro = "1" if m["mode"] == "ro" else "0"
    # backup=0 says so in the config; PVE never backs up a bind mount anyway.
    return f"{m['mount']},mp={legacy.SHARE_ROOT}/{m['name']},backup=0,ro={ro}"


def _mp_fields(value: str) -> tuple[str, str, str]:
    """What matters in a mount point line, however PVE orders it: the host
    path, the path in the guest and read-only."""
    head, *rest = value.split(",")
    opts = dict(item.split("=", 1) for item in rest if "=" in item)
    return head, opts.get("mp", ""), opts.get("ro", "0")


MountPoints = dict[str, tuple[int, str]]


def files_mount_points(ctx: Context) -> tuple[MountPoints, set[int], MountPoints] | None:
    """The files guest's kept-disk bind mount points (host path -> index,
    value), every mpN index in use, and its volume mount points (volume ->
    index, value); None while no files guest of NullBill's exists (a
    container of the owner's own may hold the VMID)."""
    vmid = files_vmid(ctx)
    rc, config, _ = ctx.reach.host(f"pct config {vmid}")
    if rc != 0 or "hostname: files" not in config.splitlines():
        return None
    current, volumes = {}, {}
    used = set()
    for line in config.splitlines():
        key, _, value = line.partition(": ")
        if key.startswith("mp") and key[2:].isdigit():
            used.add(int(key[2:]))
            head = value.split(",", 1)[0]
            if value.startswith(legacy.LEGACY_ROOT + "/"):
                current[head] = (int(key[2:]), value)
            elif not head.startswith("/"):
                volumes[head] = (int(key[2:]), value)
    return current, used, volumes


def detach_stale(ctx: Context) -> None:
    """Before the host unmounts anything or OpenTofu removes the guest: take
    off each mount point the plan no longer shares."""
    found = files_mount_points(ctx)
    if found is None:
        return
    current, _, _ = found
    keep = {m["mount"] for m in legacy.shares(ctx.bare)} if FILES in ctx.bare["guests"] else set()
    stale = [f"mp{current[path][0]}" for path in sorted(set(current) - keep)]
    if stale:
        stop_files(ctx)
        host_out(ctx, "tofu", f"pct set {files_vmid(ctx)} --delete {','.join(stale)}")
        ctx.say(f"tofu: took {len(stale)} kept disk(s) off the files guest")


def attach_shares(ctx: Context) -> None:
    """Each shared mount as a bind mount point of the files guest, set as
    root (PVE refuses bind mounts to API tokens), keeping each mpN index."""
    if FILES not in ctx.bare["guests"]:
        return
    vmid = files_vmid(ctx)
    found = files_mount_points(ctx)
    if found is None:
        raise ApplyError("tofu", f"container {vmid} is not NullBill's files guest")
    current, used, volumes = found
    want = legacy.shares(ctx.bare)
    sets = []
    for m in want:
        if m["mount"] in current:
            index, value = current[m["mount"]]
        else:
            index = min(i for i in range(256) if i not in used)
            used.add(index)
            value = ""
        line = mount_point(m)
        if not value or _mp_fields(value) != _mp_fields(line):
            sets.append(f"--mp{index} {shlex.quote(line)}")
    # Copies of converted kept disks: volumes the files guest owns, backed
    # up with it. apply never takes one off; that is the owner's call. Found
    # by their path in the guest: a copy the owner moved in PVE is a new
    # volume at the same path, and stays. A copy apply moved (move_copies)
    # takes its new volume here.
    at = volume_paths(volumes)
    olds = moved_volumes(ctx) if copy_records(ctx) else set()
    for name, record in sorted(copy_records(ctx).items()):
        path = f"{legacy.SHARE_ROOT}/{name}"
        current = at.get(path)
        volume = record["volume"] if current is None or current in olds else current
        line = f"{volume},mp={path},backup=1"
        index, value = volumes.get(current, (None, "")) if current else (None, "")
        if index is None:
            index = min(i for i in range(256) if i not in used)
        used.add(index)
        if not value or _mp_fields(value) != _mp_fields(line) or "backup=1" not in value.split(","):
            sets.append(f"--mp{index} {shlex.quote(line)}")
    if sets:
        stop_files(ctx)
        host_out(ctx, "tofu", f"pct set {vmid} {' '.join(sets)}")
        ctx.say(f"tofu: gave the files guest {len(sets)} mount point(s) for kept disks and their copies")
    free_moved(ctx)
    if not ctx.files_stopped and not ctx.legacy_mounted:
        return
    # A disk mounted on the host after the guest started shows up in it
    # only once the guest starts again.
    see_changes(ctx, "tofu", FILES, 60, wake=False)
    ctx.files_stopped = False
