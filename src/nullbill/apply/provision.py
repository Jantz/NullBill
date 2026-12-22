"""Running OpenTofu: its credentials, its saved plan, and what apply checks
in that plan before it lets OpenTofu change a guest."""

import json
import os
import re
from pathlib import Path

from nullbill import applied, release
from nullbill.apply import core
from nullbill.apply.certs import pve_ca
from nullbill.apply.core import GUESTS, ApplyError, Context, _and, _on_machine, forget_host_key, host_out, split_target
from nullbill.home import read_record, write_record

DOWNLOAD_RESOURCE = "proxmox_download_file"
GUEST_RESOURCES = ("proxmox_virtual_environment_vm", "proxmox_virtual_environment_container")
# The full apply's saved plan, encrypted like the state (tofu.ENCRYPTION).
PLAN_FILE = "nullbill.tfplan"
# Guests the last apply stopped before deleting, until the owner confirms.
REMOVALS = "removals.json"


TOKEN_ID = "root@pam!nullbill"


def api_token(ctx: Context) -> str:
    """OpenTofu's PVE token: root@pam!nullbill, not privilege-separated, kept in
    the secrets file. Made again if the host no longer has it."""
    listed = json.loads(host_out(ctx, "tofu", "pveum user token list root@pam --output-format json") or "[]")
    stored = ctx.secrets.data.get("pve_api_token")
    if stored and any(t.get("tokenid") == "nullbill" for t in listed):
        return stored
    if any(t.get("tokenid") == "nullbill" for t in listed):
        host_out(ctx, "tofu", "pveum user token remove root@pam nullbill")
    made = json.loads(
        host_out(ctx, "tofu", "pveum user token add root@pam nullbill --privsep 0 --comment 'NullBill apply' --output-format json")
    )
    token = f"{TOKEN_ID}={made['value']}"
    ctx.secrets.set("pve_api_token", token)
    ctx.say("tofu: made PVE API token root@pam!nullbill")
    return token


# Every ISO image on a storage that holds them, as `pvesm list` prints it
# (volume id first). The owner uploads the Windows installer in the web UI.
ISO_LIST = "for s in $(pvesm status --content iso --enabled 1 | awk 'NR > 1 {print $1}'); do pvesm list \"$s\" --content iso; done"


def windows_iso(ctx: Context, stage: str, say: bool = False) -> str | None:
    """The volume the Windows guests install from: TF_VAR_windows_iso when
    set, otherwise the one ISO in Proxmox whose file name holds "win"."""
    variables = json.loads(ctx.files["tofu/main.tf.json"])["variable"]
    if "windows_iso" not in variables:
        return None
    if os.environ.get("TF_VAR_windows_iso"):
        return os.environ["TF_VAR_windows_iso"]
    volumes = [line.split()[0] for line in host_out(ctx, stage, ISO_LIST).splitlines() if ":iso/" in line]
    found = sorted({v for v in volumes if "win" in v.split(":iso/", 1)[1].lower()})
    if not found:
        raise ApplyError(
            stage,
            "Windows guests are planned but Proxmox holds no Windows ISO; upload one in the web UI "
            "(storage local, ISO Images, Upload) or turn off the Windows workloads",
        )
    if len(found) > 1:
        raise ApplyError(stage, f"more than one Windows ISO in Proxmox ({', '.join(found)}); remove all but one")
    if say:
        ctx.say(f"{stage}: Windows guests install from {found[0]}")
    return found[0]


def tofu_env(ctx: Context, stage: str = "tofu") -> dict[str, str]:
    """What OpenTofu needs, all through the environment: nothing is written
    in build/ or the state directory in plaintext."""
    _, host = split_target(ctx.target)
    variables = json.loads(ctx.files["tofu/main.tf.json"])["variable"]
    install = read_record(ctx.home / "install.json")
    iso = windows_iso(ctx, stage)
    keys = [line for line in host_out(ctx, stage, "cat /root/.ssh/authorized_keys").splitlines() if line.startswith("ssh-")]
    ca = ctx.home / "pve-root-ca.pem"
    ca.write_text(pve_ca(ctx, stage))
    key = Path.home() / ".ssh" / "id_ed25519"
    env = {
        "PROXMOX_VE_API_TOKEN": api_token(ctx),
        # The provider reaches the host over SSH for disk imports.
        "PROXMOX_VE_SSH_USERNAME": "root",
        "PROXMOX_VE_SSH_PRIVATE_KEY": key.read_text() if key.exists() else "",
        # The provider reads known_hosts under $HOME and fails without it;
        # systemd gives the page's service none.
        "HOME": str(Path.home()),
        "TF_VAR_pve_ssh_address": host,
        # PVE's certificate is signed by its own CA, or the browser CA once the LAN is closed.
        "SSL_CERT_FILE": str(ca),
        "TF_VAR_pve_endpoint": f"https://{host}:8006/",
        "TF_VAR_node_name": host_out(ctx, stage, "hostname").strip(),
        "TF_VAR_lan_bridge": install.get("bridge", "vmbr0"),
        "TF_VAR_ssh_authorized_keys": json.dumps(keys),
        "TF_VAR_state_passphrase": ctx.secrets.ensure("tofu_state_passphrase"),
        "TF_IN_AUTOMATION": "1",
    }
    if iso:
        env["TF_VAR_windows_iso"] = iso
    # Set by the backups stage once PBS answers; until then the storage and
    # the nightly job wait (tofu.WHEN_PBS_READY).
    for name in PBS_VARS:
        if name in variables and name in ctx.secrets.data:
            env[f"TF_VAR_{name}"] = ctx.secrets.data[name]
    return env


PBS_VARS = ("pbs_fingerprint", "pbs_token_secret", "pbs_encryption_key")
# What the backups stage reads from a pbs VM; a new VM has others.
PBS_FORGET = ("pbs_fingerprint", "pbs_token_secret")
PBS = "pbs"


# Pauses between tries of a download: tofu init's provider and the images
# PVE fetches for OpenTofu. A residential line drops for seconds to minutes;
# a real error still fails after the last try. Tries are idempotent.
DOWNLOAD_RETRY_S = (15, 60, 180)


def run_tofu(ctx: Context, stage: str, init: bool, replace: tuple[str, ...] = (), downloads: bool = False) -> None:
    """init (when asked), then, with downloads, an apply of the image
    downloads alone, both retried; then the full apply, run once."""
    work = ctx.home / "tofu"
    env = tofu_env(ctx, stage)
    # init fetches the provider from the registry, so it keeps the system CAs.
    init_env = {k: v for k, v in env.items() if k != "SSL_CERT_FILE"}
    apply_argv = ["tofu", "apply", "-auto-approve", "-input=false", "-no-color"]
    # readonly: the provider must be the one whose hashes the lock file holds.
    steps = [(["tofu", "init", "-input=false", "-no-color", "-lockfile=readonly"], init_env, True)] if init else []
    if downloads:
        targets = sorted(json.loads(ctx.files["tofu/main.tf.json"])["resource"].get(DOWNLOAD_RESOURCE, {}))
        steps.append(([*apply_argv, *(f"-target={DOWNLOAD_RESOURCE}.{t}" for t in targets)], env, True))
    for argv, extra, retried in steps:
        what = " ".join(argv[:2]) + (" (downloads)" if any(a.startswith("-target=") for a in argv) else "")
        for pause in (*DOWNLOAD_RETRY_S, None) if retried else (None,):
            ctx.say(f"{stage}: {what}")
            rc, _ = ctx.reach.local(argv, work, extra)
            if rc == 0:
                break
            if pause is None:
                raise ApplyError(stage, f"{what} failed (exit {rc})")
            ctx.say(f"{stage}: {what} failed (exit {rc}); trying again in {pause} s")
            core.sleep(pause)
    # The full apply, of a saved plan that deletes no guest the owner did not
    # confirm: an unticked box under What to run must not take a VM's disk with it.
    planned = work / PLAN_FILE
    try:
        changes = tofu_plan(ctx, stage, work, env, replace)
        if PBS in guests_made(changes) and env.get("TF_VAR_pbs_fingerprint"):
            # The storage would be added beside a VM with no PBS on it yet.
            forget_pbs(ctx, stage, "is made anew in this run")
            env = {k: v for k, v in env.items() if k.removeprefix("TF_VAR_") not in PBS_FORGET}
            changes = tofu_plan(ctx, stage, work, env, replace)
        removing = guest_removals(changes, replace)
        half = half_made(ctx, changes)
        if half:
            ctx.say(f"{stage}: making {_and(half)} again: an earlier run stopped before OpenTofu had finished making {_them(half)}")
        removing = [name for name in removing if name not in half]
        check_removals(ctx, stage, removing)
        unknown_guests(ctx, stage, changes)
        shut_down_removed(ctx, stage, changes, removing)
        ctx.say(f"{stage}: tofu apply")
        rc, _ = ctx.reach.local(["tofu", "apply", "-input=false", "-no-color", PLAN_FILE], work, env)
        if rc != 0:
            raise ApplyError(stage, f"tofu apply failed (exit {rc})")
        # What this apply made is on today's release, from today's image. The
        # plan says which those are; no file from an earlier run is believed.
        for name in guests_made(changes):
            if name in release.candidates(ctx.bare, ctx.model):
                release.note(ctx.home, name, ctx.model["images"]["release"]["codename"])
        write_record(ctx.home / GUESTS, {"guests": sorted(ctx.bare["guests"])})
    finally:
        planned.unlink(missing_ok=True)


def tofu_plan(ctx: Context, stage: str, work: Path, env: dict, replace: tuple[str, ...]) -> dict:
    """Save OpenTofu's plan and return it as tofu show -json gives it."""
    ctx.say(f"{stage}: tofu plan")
    argv = ["tofu", "plan", "-input=false", "-no-color", f"-out={PLAN_FILE}", *(f"-replace={a}" for a in replace)]
    rc, _ = ctx.reach.local(argv, work, env)
    if rc != 0:
        raise ApplyError(stage, f"tofu plan failed (exit {rc})")
    rc, shown = ctx.reach.local(["tofu", "show", "-json", PLAN_FILE], work, env, capture=True)
    if rc != 0:
        raise ApplyError(stage, f"tofu show failed (exit {rc})")
    return json.loads(shown or "{}")


# A container's clean shutdown before OpenTofu deletes it: a game server
# saves its world on the way down (Terraria took 57 s), past the provider's
# own wait (tofu.CONTAINER_DELETE_S less 5 s, from the state of the run that
# made the container). Then stopped, as nb-power does.
SHUTDOWN_S = 120


def shut_down_removed(ctx: Context, stage: str, shown: dict, removing: list[str]) -> None:
    """Shut down each container the confirmed plan deletes, so OpenTofu
    finds it stopped and deletes it at once."""
    for change in shown.get("resource_changes") or []:
        if change.get("type") != "proxmox_virtual_environment_container" or change.get("name") not in removing:
            continue
        vmid = int((change.get("change", {}).get("before") or {}).get("vm_id") or 0)
        if not vmid:
            continue
        shutdown = f"pct shutdown {vmid} --timeout {SHUTDOWN_S} --forceStop 1"
        command = f"pct status {vmid} | grep -q 'status: running' || exit 0; {shutdown}"
        ctx.say(f"{stage}: shutting {change['name']} down before it is deleted")
        host_out(ctx, stage, command, timeout=SHUTDOWN_S + 90)


def guests_made(shown: dict) -> list[str]:
    """Guests a saved plan (tofu show -json) creates, also in place of one it deletes."""
    return sorted(
        {
            change["name"]
            for change in shown.get("resource_changes") or []
            if change.get("type") in GUEST_RESOURCES and "create" in change.get("change", {}).get("actions", [])
        }
    )


def guest_removals(shown: dict, replace: tuple[str, ...] = ()) -> list[str]:
    """Guests a saved plan (tofu show -json) deletes, made again or not,
    besides those apply replaces on purpose (a CI pool's golden image)."""
    return sorted(
        {
            change["name"]
            for change in shown.get("resource_changes") or []
            if change.get("type") in GUEST_RESOURCES
            and "delete" in change.get("change", {}).get("actions", [])
            and change.get("address") not in replace
        }
    )


def _them(names: list[str]) -> str:
    return "it" if len(names) == 1 else "them"


def ever_built(ctx: Context, name: str) -> bool:
    """Whether a run ever finished OpenTofu with this guest, or began to set
    it up: from then on it may hold something of the owner's."""
    if name in (read_record(ctx.home / GUESTS).get("guests") or []):
        return True
    return any(key.partition("/")[0] == name for key in applied.record(ctx.home))


def half_made(ctx: Context, shown: dict) -> list[str]:
    """Guests a saved plan makes again only because making them failed half
    way (OpenTofu calls them tainted), and that no run has finished or set
    up since: they hold nothing, so nobody has to confirm deleting them. A
    playbook's mark inside one says otherwise, whatever the records here say."""
    out = []
    for change in shown.get("resource_changes") or []:
        name = change.get("name")
        if (
            change.get("type") in GUEST_RESOURCES
            and change.get("action_reason") == "replace_because_tainted"
            and name in ctx.bare["guests"]
            and not ever_built(ctx, name)
            and _on_machine(ctx, name, f"test -d {applied.DIR}")[0] != 0
        ):
            out.append(name)
    return sorted(out)


def unknown_guests(ctx: Context, stage: str, shown: dict) -> None:
    """Stop when a guest OpenTofu is about to make is on the server already.
    It then fails on the taken VMID, in words of its own, at every run: a
    run killed while it made the guest left it out of the state, or
    $NULLBILL_HOME is an older copy."""
    vmids = {}
    for change in shown.get("resource_changes") or []:
        guest = ctx.bare["guests"].get(change.get("name"))
        if change.get("type") in GUEST_RESOURCES and guest and change.get("change", {}).get("actions") == ["create"]:
            vmids[str(guest.get("vmid") or guest["template_vmid"])] = change["name"]
    if not vmids:
        return
    look = "for v in {}; do for f in /etc/pve/qemu-server/$v.conf /etc/pve/lxc/$v.conf; do [ -e $f ] && echo $v; done; done; true"
    rc, out, _ = ctx.reach.host(look.format(" ".join(sorted(vmids))))
    there = [v for v in out.split() if v in vmids] if rc == 0 else []
    if there:
        found = _and([f"{vmids[v]} ({v})" for v in there])
        raise ApplyError(
            stage,
            f"{found} {'is' if len(there) == 1 else 'are'} on the server already, but OpenTofu has no record of {_them(there)}, so nothing "
            f"was changed. If a run was cut off while making {_them(there)}, {'it holds' if len(there) == 1 else 'they hold'} nothing yet: "
            f"remove {_them(there)} in Proxmox (More, Remove) and run setup again. If you put NullBill's own folder back from an older "
            "copy, put the newest one back instead",
        )


def check_removals(ctx: Context, stage: str, removing: list[str]) -> None:
    """Stop before OpenTofu deletes a guest, unless the owner confirmed
    deleting exactly those (the page's Delete them, apply --remove-guests).
    The names wait in REMOVALS for that confirmation."""
    path = ctx.home / REMOVALS
    confirmed = set(read_record(path).get("guests") or []) if ctx.remove_guests else set()
    if not removing:
        path.unlink(missing_ok=True)
        return
    disks = "its disk" if len(removing) == 1 else "their disks"
    if set(removing) <= confirmed:
        ctx.say(f"{stage}: deleting {_and(removing)} with everything on {disks}, as you confirmed")
        path.unlink()
        return
    planned = ctx.bare["guests"]
    gone = [n for n in removing if n not in planned]
    remade = [n for n in removing if n in planned]
    why = []
    if gone:
        why.append(f"{_and(gone)} {'is' if len(gone) == 1 else 'are'} no longer in the plan (a box under What to run is not ticked)")
    if remade:
        why.append(f"OpenTofu would have to make {_and(remade)} again")
    # gone: the page stops showing those once a saved plan has them again.
    write_record(path, {"guests": removing, "gone": gone})
    raise ApplyError(
        stage,
        f"setup would delete {_and(removing)} with everything on {disks}, "
        f"because {' and '.join(why)}; nothing was deleted. "
        "To keep it, tick it again under Setup, What to run and press Save and plan; "
        "to delete it, press Delete and run setup on the Setup page, under Build",
    )


def tofu_output(ctx: Context, stage: str, name: str) -> str:
    rc, out = ctx.reach.local(["tofu", "output", "-raw", name], ctx.home / "tofu", tofu_env(ctx, stage), capture=True)
    if rc != 0:
        raise ApplyError(stage, f"tofu output {name} failed (exit {rc})")
    return out


def forget_remade_vms(ctx: Context) -> None:
    """Forget the pinned host key of each VM OpenTofu made, or made again,
    since this was last looked at: its creation time (PVE's meta ctime)
    changed. Run before OpenTofu and after it, also when it failed: a VM it
    made again before failing boots with new keys, and a fresh cloud image
    has no guest agent for pin_host_key to ask. A VM the host does not show
    (not made yet, or no answer) keeps what was recorded for it."""
    path = ctx.home / "vm-ctimes.json"
    known = read_record(path)
    now = dict(known)
    for name, guest in ctx.bare["guests"].items():
        if guest["kind"] != "vm":
            continue
        rc, config, _ = ctx.reach.host(f"qm config {guest['vmid']}")
        if rc != 0:
            continue
        now[name] = next((m.split("=", 1)[1] for m in re.findall(r"ctime=\d+", config)), "")
        if now[name] != known.get(name):
            for address in guest.get("ips", {}).values() if "ips" in guest else [guest.get("ip")]:
                if address:
                    forget_host_key(ctx, address)
            if name == PBS and name in known:
                forget_pbs(ctx, "tofu", "was made again")
    write_record(path, now)


def forget_pbs(ctx: Context, stage: str, why: str) -> None:
    """A new pbs VM has no PBS on it until the backups stage installs it,
    and another certificate and token after. While the secrets hold the old
    VM's, OpenTofu adds the host's PBS storage at once and fails ("Can't
    connect to ...:8007"); without them the storage and the nightly job wait
    (tofu.WHEN_PBS_READY). The encryption key stays: older backups need it."""
    if not any(ctx.secrets.data.get(name) for name in PBS_FORGET):
        return
    for name in PBS_FORGET:
        ctx.secrets.drop(name)
    ctx.say(f"{stage}: the pbs VM {why}; its storage and nightly job wait until the backups stage set PBS up on it")
