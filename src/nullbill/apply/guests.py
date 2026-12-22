"""The tofu stage: the host's disks, OpenTofu, and what OpenTofu leaves to
apply (mount points, disk sizes, USB ports, the controller's own leg)."""

import json
import shlex
import time

from nullbill import backups, desktop
from nullbill import sizes as sizing
from nullbill.apply.core import ApplyError, Context, guest_out, host_files, host_out, in_guest
from nullbill.apply.kept import (
    STORAGE_DISK,
    attach,
    converted,
    copy_disks,
    keep_files,
    kept_disks,
    legacy_disks,
    move_copies,
    resume_guests,
)
from nullbill.apply.provision import PBS, ever_built, forget_remade_vms, run_tofu, windows_iso
from nullbill.flows import mac
from nullbill.home import write_record
from nullbill.render import strip_notes
from nullbill.tofu import LOCK_FILE

ROUTES_UNIT = "nullbill-routes.service"
# PVE copying the backups' volume to another storage, as long.
MOVE_BACKUPS_S = 3 * 3600


def backup_disk(ctx: Context) -> None:
    """The disk the plan pins for PBS, as the LVM storage the pbs VM's
    datastore disk is made on; before OpenTofu makes that VM."""
    disk_id = backups.disk(ctx.plan) if backups.enabled(ctx.plan) else None
    if disk_id is None:
        return
    keep_files(ctx, disk_id)
    wipe = "1" if ctx.model.get("disks", {}).get(disk_id, {}).get("wipe") else "0"
    out = host_out(ctx, "tofu", shlex.join(["/usr/local/sbin/nb-backup-disk", disk_id, wipe])).strip()
    converted(ctx, disk_id)
    if out == "made":
        ctx.say(f"tofu: {disk_id} is now the {backups.DISK_STORAGE} storage for PBS")


def place_datastore(ctx: Context) -> None:
    """The datastore volume of a pbs VM that exists, put where the plan has
    it and grown to the plan's size, before OpenTofu compares: a blank disk
    plugged in later takes the backups over from the system disk with their
    history, by PVE's own move of a running VM's disk. The volume never
    shrinks; the pbs role grows the filesystem into it."""
    if not backups.enabled(ctx.plan):
        return
    vmid = strip_notes(ctx.plan)["guests"]["pbs"]["vmid"]
    rc, out, _ = ctx.reach.host(f"qm config {vmid} --current")
    found = backups.datastore_disk(out) if rc == 0 else None
    if found is None:
        return  # No pbs VM yet, or one from before it had a datastore: OpenTofu makes it.
    key, storage, size = found
    want_storage, want_size = backups.store(ctx.plan)
    if size > want_size:
        raise ApplyError(
            "tofu",
            f"the backups are in a {size} GiB volume on {storage}, and the plan asks for {want_size} GiB on {want_storage}; "
            f"a volume with backups in it cannot shrink. Set backups.size_gib to {size} or more",
        )
    if storage != want_storage:
        ctx.say(f"tofu: moving the backups from {storage} to {want_storage}; the backup server keeps running")
        host_out(ctx, "tofu", f"qm disk move {vmid} {key} {shlex.quote(want_storage)} --delete 1", timeout=MOVE_BACKUPS_S)
    if size < want_size:
        host_out(ctx, "tofu", f"qm disk resize {vmid} {key} {want_size}G")
        ctx.say(f"tofu: the backups' volume grows from {size} to {want_size} GiB")


# Asks the host for each guest's config and state in one go (grow_disks).
DISKS_LOOK = ": nb-disks;"
# Inside a Linux VM after its disk grew: the kernel reads the disk's new
# size, growpart (Debian's cloud images carry it) grows the root partition
# and resize2fs the file system on it, while it runs. growpart says 1 when
# there is nothing to grow.
# ext4 in Debian's images, btrfs (a subvolume, SOURCE /dev/sda4[/root])
# in Fedora's (the desktop).
GROW_ROOT = (
    'set -e; src=$(findmnt -no SOURCE / | sed "s/\\[.*//"); fs=$(findmnt -no FSTYPE /); '
    'case "$fs" in ext4|btrfs) ;; *) exit 1 ;; esac; '
    'part=$(basename "$src"); disk=$(lsblk -no PKNAME "$src"); '
    'echo 1 > "/sys/class/block/$disk/device/rescan"; '
    'growpart "/dev/$disk" "$(cat "/sys/class/block/$part/partition")" || [ $? -eq 1 ]; '
    'if [ "$fs" = btrfs ]; then btrfs filesystem resize max /; else resize2fs "$src"; fi'
)


def disk_key(guest: dict) -> str:
    """The root disk in a guest's PVE config, as tofu.py makes it."""
    return "rootfs" if guest["kind"] == "lxc" else "sata0" if guest["zone"] == "windows" else "scsi0"


def disk_mib(config: str, key: str) -> int | None:
    """The size of a guest's disk `key` in `pct config` or `qm config`, in MiB."""
    for line in config.splitlines():
        name, _, value = line.partition(": ")
        if name != key:
            continue
        size = next((f.removeprefix("size=") for f in value.split(",") if f.startswith("size=")), "")
        units = {"M": 1, "G": 1024, "T": 1024 * 1024}
        if size[-1:] not in units or not size[:-1].replace(".", "", 1).isdigit():
            return None
        return int(float(size[:-1]) * units[size[-1]])
    return None


def grow_disks(ctx: Context) -> None:
    """Each guest's disk grown to the plan's size, once OpenTofu made what
    was missing; OpenTofu leaves the size of a disk that exists alone. A
    container's file system grows with it (pct resize); a Linux VM grows
    its partition and file system while it runs, or at its next start by
    cloud-init. A disk never shrinks: a larger one, grown by hand or for a
    size set before, stays as it is. Records what each guest has for the
    page (sizes.DISKS), which refuses less. A pool's golden image is made
    again at its size by the ci stage (bake)."""
    guests = {n: g for n, g in ctx.bare["guests"].items() if g["kind"] != "vm-pool" and not g.get("installed")}
    if not guests:
        return
    items = " ".join(f"{g['vmid']}:{'pct' if g['kind'] == 'lxc' else 'qm'}" for g in guests.values())
    out = host_out(
        ctx,
        "tofu",
        f'{DISKS_LOOK} for v in {items}; do echo "== ${{v%%:*}}"; '
        '${v#*:} config "${v%%:*}" --current 2>/dev/null; ${v#*:} status "${v%%:*}" 2>/dev/null; done; true',
    )
    found: dict[str, str] = {}
    for section in out.split("== ")[1:]:
        vmid, _, rest = section.partition("\n")
        found[vmid.strip()] = rest
    has: dict[str, int] = {}
    for name, guest in guests.items():
        config = found.get(str(guest["vmid"]), "")
        mib = disk_mib(config, disk_key(guest))
        if mib is None:
            continue
        want = guest["disk_gib"]
        has[name] = -(-mib // 1024)
        if mib > want * 1024:
            ctx.say(f"tofu: {name} keeps its {has[name]} GiB disk; a disk never shrinks, and the plan asks for {want} GiB")
            continue
        if mib == want * 1024:
            continue
        if guest["kind"] == "lxc":
            host_out(ctx, "tofu", f"pct resize {guest['vmid']} rootfs {want}G")
            ctx.say(f"tofu: {name}'s disk grows from {sizes_gib(mib)} to {want} GiB")
        else:
            host_out(ctx, "tofu", f"qm disk resize {guest['vmid']} {disk_key(guest)} {want}G")
            ctx.say(f"tofu: {name}'s disk grows from {sizes_gib(mib)} to {want} GiB" + grow_inside(ctx, name, guest, config))
        has[name] = want
    write_record(ctx.home / sizing.DISKS, {"disks": has, "at": int(time.time())})


def sizes_gib(mib: int) -> str:
    return f"{round(mib / 1024, 2):g} GiB"


def grow_inside(ctx: Context, name: str, guest: dict, state: str) -> str:
    """What a VM's grown disk takes inside it, said after the growth."""
    if guest["zone"] == "windows":
        return "; Windows uses the room once you extend drive C: in its Disk Management"
    if "status: running" not in state:
        return "; its file system grows at its next start"
    rc, said = in_guest(ctx, name, GROW_ROOT, timeout=120)
    if rc != 0:
        return f"; its file system grows at its next start (growing it now failed: {said.strip()[-200:]})"
    return ", its file system with it"


def storage_disks(ctx: Context) -> None:
    """Each disk the plan pins as storage, as an LVM-thin PVE storage of its
    own (nb-storage-disk); before OpenTofu, like the backup disk."""
    for disk_id, disk in sorted(ctx.bare["disks"].items()):
        if disk.get("use") != "storage":
            continue
        keep_files(ctx, disk_id)
        wipe = "1" if ctx.model.get("disks", {}).get(disk_id, {}).get("wipe") else "0"
        out = host_out(ctx, "tofu", shlex.join([STORAGE_DISK, disk_id, wipe, disk["storage"]])).strip()
        converted(ctx, disk_id)
        if out == "made":
            ctx.say(f"tofu: {disk_id} is now the LVM-thin storage {disk['storage']}")


def stage_tofu(ctx: Context) -> None:
    work = ctx.home / "tofu"
    work.mkdir(mode=0o700, exist_ok=True)
    (work / "main.tf.json").write_text(unprotected(ctx, ctx.files["tofu/main.tf.json"]))
    (work / LOCK_FILE).write_text(ctx.files[f"tofu/{LOCK_FILE}"])
    windows_iso(ctx, "tofu", say=True)
    ctx.legacy_mounted, ctx.copying, ctx.kept_before = False, None, kept_disks(ctx)
    ctx.disks_change.clear()
    try:
        make_guests(ctx)
    except (ApplyError, SystemExit):  # SystemExit: the page's Stop this run
        resume_guests(ctx)
        raise
    # The host reaches the zones through the router, not its LAN gateway.
    host_files(ctx, "tofu", "/etc/systemd/system", {ROUTES_UNIT: routes_unit(ctx)})
    host_out(ctx, "tofu", f"systemctl daemon-reload && systemctl enable -q {ROUTES_UNIT} && systemctl restart {ROUTES_UNIT}")
    mgmt_leg(ctx)


def make_guests(ctx: Context) -> None:
    """Disks first, then the guests, then what only root may give a guest."""
    copy_disks(ctx)
    legacy_disks(ctx)
    backup_disk(ctx)
    place_datastore(ctx)
    storage_disks(ctx)
    forget_remade_vms(ctx)
    try:
        run_tofu(ctx, "tofu", init=True, downloads=True)
    finally:
        forget_remade_vms(ctx)
    grow_disks(ctx)
    move_copies(ctx)
    attach(ctx)
    give_usb(ctx)


def unprotected(ctx: Context, text: str) -> str:
    """The configuration without `prevent_destroy` on the pbs VM until a run
    has finished making it. Made half way it holds no backups, and OpenTofu
    refuses its whole plan rather than make a protected guest again."""
    config = json.loads(text)
    pbs = config["resource"].get("proxmox_virtual_environment_vm", {}).get(PBS, {})
    if not pbs.get("lifecycle", {}).get("prevent_destroy") or ever_built(ctx, PBS):
        return text
    del pbs["lifecycle"]["prevent_destroy"]
    return json.dumps(config, indent=2) + "\n"


def give_usb(ctx: Context) -> None:
    """The USB ports the plan gives the desktop, as the VM's usbN entries,
    set as root (PVE gives host USB to root@pam alone; OpenTofu ignores
    them). Whatever is plugged into such a port is the VM's while it runs."""
    if not desktop.planned(ctx.bare):
        return
    vmid = ctx.bare["guests"][desktop.NAME]["vmid"]
    ports = desktop.section(ctx.bare).get("usb") or []
    delete, add = desktop.usb_changes(host_out(ctx, "tofu", f"qm config {vmid}"), ports)
    if delete:
        host_out(ctx, "tofu", f"qm set {vmid} --delete {','.join(f'usb{n}' for n in delete)}")
    if add:
        host_out(ctx, "tofu", f"qm set {vmid} " + " ".join(f"--usb{n} host={shlex.quote(p)}" for n, p in sorted(add.items())))
    if delete or add:
        ctx.say(f"tofu: the desktop has the USB ports {', '.join(ports) or 'none'}")


def routes_unit(ctx: Context) -> str:
    route = f"{ctx.model['network']['base']} via {ctx.bare['zones']['mgmt']['gateway']}"
    return (
        "[Unit]\nDescription=NullBill zone route via the router\nAfter=network-online.target\nWants=network-online.target\n\n"
        f"[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/sbin/ip route replace {route}\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


def mgmt_leg(ctx: Context) -> None:
    """install.sh gives the nullbill container a LAN leg only. Its mgmt leg
    (net1, behind the PVE firewall) reaches monitoring for the status view
    and serves the page to the on-site screen and over the VPN; its LAN
    default route stays, and the zones route through the router."""
    guest = ctx.bare["guests"]["nullbill"]
    vmid, ip = guest["vmid"], guest["ip"]
    mgmt = ctx.bare["zones"]["mgmt"]
    config = host_out(ctx, "tofu", f"pct config {vmid}")
    if "hostname: nullbill" not in config:
        raise ApplyError("tofu", f"container {vmid} is not NullBill's; the plan expects install.sh's container there")
    hwaddr = mac(ctx.model["zones"]["mgmt"]["index"], ctx.model["services"]["nullbill"]["id"])
    want = f"name=eth1,bridge={mgmt['bridge']},firewall=1,hwaddr={hwaddr},ip={ip}/{mgmt['subnet'].split('/')[1]},type=veth"
    current = next((line.split(": ", 1)[1] for line in config.splitlines() if line.startswith("net1: ")), "")
    if set(current.lower().split(",")) != set(want.lower().split(",")):
        host_out(ctx, "tofu", f"pct set {vmid} --net1 {shlex.quote(want)}")
        ctx.say(f"tofu: gave the nullbill container its mgmt leg at {ip}")
    install = f"cat > /etc/systemd/system/{ROUTES_UNIT} && systemctl daemon-reload && systemctl enable -q {ROUTES_UNIT}"
    guest_out(ctx, "tofu", "nullbill", ["sh", "-c", f"{install} && systemctl restart {ROUTES_UNIT}"], stdin=routes_unit(ctx))
