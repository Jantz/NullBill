"""The stages for Forgejo and its CI runners."""

import hashlib
import json
import os
import re
import shlex
import time

from nullbill import applied, ci, localpins, owner
from nullbill.apply.certs import BROWSER_CERT, both_roots, browser_cert, browser_root, ca_root, pve_ca, ssh_user_ca
from nullbill.apply.core import (
    Context,
    Step,
    _and,
    ensure_on,
    forget_host_key,
    fqdn,
    guest_out,
    host_files,
    host_out,
    planned,
    proxy_url,
    run_playbook,
    step,
)
from nullbill.apply.guests import disk_key, disk_mib, sizes_gib
from nullbill.apply.provision import run_tofu, tofu_output


def forgejo_inputs(ctx: Context) -> dict:
    return {
        "forgejo_domain": fqdn(ctx, "forgejo"),
        "forgejo_db_host": fqdn(ctx, "postgres"),
        "forgejo_db_password": ctx.secrets.ensure("postgres_forgejo"),
        "forgejo_admin_email": f"admin@{ctx.bare['domain']}",
    }


def stage_forgejo(ctx: Context) -> None:
    if not planned(ctx, "forgejo"):
        return
    variables = forgejo_inputs(ctx)
    cert, key = browser_cert(ctx, "forgejo", "forgejo", ctx.bare["guests"]["forgejo"]["ip"])
    variables |= {"forgejo_browser_cert": cert, "forgejo_browser_key": key, "forgejo_browser_root": browser_root(ctx).read_text()}
    run_playbook(ctx, "forgejo", "forgejo.yml", "forgejo", variables)
    # Changed at first login; kept so the owner has it for that login.
    password = guest_out(ctx, "forgejo", "forgejo", ["cat", "/etc/forgejo/admin-password"]).strip()
    ctx.secrets.set("forgejo_admin_password", password)
    forgejo_owner(ctx)


def foresee_forgejo(ctx: Context) -> list[Step]:
    if not planned(ctx, "forgejo"):
        return []
    return [step(ctx, "forgejo", "forgejo.yml", "forgejo", forgejo_inputs(ctx), BROWSER_CERT["forgejo"])]


NB_FORGEJO_OWNER = "/usr/local/sbin/nb-forgejo-owner"


def forgejo_owner(ctx: Context) -> None:
    """The owner's own Forgejo user with the SSH keys from the page. Its name
    comes from the owner's Tailscale login once and is kept in the secrets."""
    person = owner.person(ctx.model)
    if not person:
        return
    user = ctx.secrets.ensure("forgejo_owner_user", lambda: owner.forgejo_user(person["login"]))
    keys = owner.keys(ctx.model)
    argv = [NB_FORGEJO_OWNER, user, f"{user}@{ctx.bare['domain']}"]
    lines = guest_out(ctx, "forgejo", "forgejo", argv, stdin="".join(k + "\n" for k in keys)).strip().splitlines()
    for line in lines[:-1]:
        ctx.say(f"forgejo: Forgejo {line.replace('refused: ', 'refused your SSH key ', 1)}")
    if lines[-1:] == ["changed"]:
        ctx.say(f"forgejo: your own user {user} has {len(keys)} SSH key(s) from the page")
    # Written when setup made the user; absent if the owner made it by hand.
    kept = guest_out(ctx, "forgejo", "forgejo", ["sh", "-c", "cat /etc/forgejo/owner-password 2>/dev/null || true"]).strip()
    if kept:
        ctx.secrets.set("forgejo_owner_password", kept)


def linux_pools(ctx: Context) -> dict[str, dict]:
    """Pools the dispatcher serves; Windows pools wait on their own image (#22)."""
    return {n: g for n, g in ctx.bare["guests"].items() if g["kind"] == "vm-pool" and g["zone"] != "windows"}


CLUSTER_VMS = "pvesh get /cluster/resources --type vm --output-format json"


def ci_clones(ctx: Context, first: int, last: int) -> list[int]:
    """The CI clones in first..last: VMs in the nb-ci pool only, so a VM of
    the owner's that happens to sit in that range is never touched."""
    vms = json.loads(host_out(ctx, "ci", CLUSTER_VMS) or "[]")
    return sorted(
        int(vm["vmid"])
        for vm in vms
        if vm.get("type") == "qemu" and vm.get("pool") == ci.POOL and not vm.get("template") and first <= int(vm["vmid"]) <= last
    )


def drain_clones(vmids: list[int], limit_s: int) -> str:
    """A host script: wait up to limit_s for these clones to finish their
    jobs, then stop any still running."""
    listed = " ".join(str(v) for v in vmids)
    return (
        f'running() {{ for v in {listed}; do qm status "$v" 2>/dev/null | grep -q "status: running" && echo "$v"; done; true; }}; '
        f"end=$((SECONDS + {limit_s})); "
        'while [ -n "$(running)" ] && [ "$SECONDS" -lt "$end" ]; do sleep 30; done; '
        'for v in $(running); do qm stop "$v"; done'
    )


def retire(ctx: Context, name: str, guest: dict) -> None:
    """Make way for a new golden image: the dispatcher stops taking jobs
    (the stage's dispatcher run starts it again), the old image's clones
    finish, and OpenTofu replaces the template with a fresh VM from the
    pinned image. Jobs queue in Forgejo meanwhile."""
    guest_out(ctx, "ci", "runner-dispatcher", ["sh", "-c", "systemctl stop nb-dispatcher 2>/dev/null || true"])
    first, last = (int(v) for v in guest["clone_vmids"].split("-"))
    vmids = ci_clones(ctx, first, last)
    if vmids:
        ctx.say(f"ci: waiting for {name}'s running jobs to finish, at most {ci.MAX_JOB_S // 3600} h")
        host_out(ctx, "ci", f"bash -c {shlex.quote(drain_clones(vmids, ci.MAX_JOB_S))}", timeout=ci.MAX_JOB_S + 900)
    # Asked again: only what is still a clone in the pool is destroyed.
    for vmid in ci_clones(ctx, first, last):
        host_out(ctx, "ci", f"qm stop {vmid} 2>/dev/null; qm destroy {vmid} --purge")
    run_tofu(ctx, "ci", init=False, replace=(f"proxmox_virtual_environment_vm.{name}",))


# Where the host keeps a mark while a golden image is being baked.
BAKING_DIR = "/root/nullbill"


def image_settings(ctx: Context, name: str) -> dict:
    """What a pool's golden image is baked with that the plan alone says; the
    two roots it trusts are read when it bakes."""
    return {
        "ci_runner_dispatcher_url": f"https://{fqdn(ctx, 'runner-dispatcher')}:8443",
        "ci_runner_proxy_url": proxy_url(ctx, name),
        "ci_runner_no_proxy": f".{ctx.bare['domain']},localhost,127.0.0.1",
    }


def image_print(ctx: Context, name: str) -> str:
    """image_settings as the controller's record keeps them (applied.IMAGE),
    for the page's preview of when an image is baked again."""
    return hashlib.sha256(json.dumps(image_settings(ctx, name), sort_keys=True).encode()).hexdigest()[:32]


def bake(ctx: Context, name: str, guest: dict) -> bool:
    """Boot the pool's template VM, make it a one-job runner, seal it and
    convert it to a template. A template is kept until it is
    ci.REBAKE_AFTER_S old, then replaced and baked again. True if it baked."""
    vmid = guest["template_vmid"]
    runner = {
        "ci_runner_ca_root": ca_root(ctx, "ci"),
        "ci_runner_browser_root": browser_root(ctx).read_text(),
        **image_settings(ctx, name),
    }
    # What the image was baked with; clones of an image baked before a
    # change (a new root, say) would fail their jobs until the weekly bake.
    # And the Debian it was made from: OpenTofu keeps a VM's image, so an
    # image from the release before is made again here, not upgraded.
    made_from = {"release": ctx.model["images"]["release"]["codename"]}
    # A runner this server moved itself (localpins.py) is baked in too.
    own = localpins.variables(ctx.home, "ci-runner.yml")
    inputs = hashlib.sha256(json.dumps(runner | made_from | ({"pins": own} if own else {}), sort_keys=True).encode()).hexdigest()
    inputs_file = f"{BAKING_DIR}/{name}.inputs"
    config = host_out(ctx, "ci", f"qm config {vmid}")
    if "template: 1" in config:
        recorded = host_out(ctx, "ci", f"cat {ci.TEXTFILE_DIR}/{ci.baked_file(name)} 2>/dev/null || true")
        baked = ci.baked_time(recorded)
        same = host_out(ctx, "ci", f"cat {inputs_file} 2>/dev/null || true").strip() == inputs
        # OpenTofu leaves a disk's size alone (tofu.py): a job VM's disk is
        # the image's, so a new size makes the image again.
        mib = disk_mib(config, disk_key(guest))
        sized = mib is None or mib == guest["disk_gib"] * 1024
        if baked is not None and time.time() - baked < ci.REBAKE_AFTER_S and same and sized:
            ctx.say(f"ci: {name}'s golden image is baked")
            applied.note(ctx.home, name, applied.IMAGE, stage="ci", baked=baked, settings=image_print(ctx, name))
            return False
        if not sized:
            now = f"{guest['disk_gib']} GiB"
            ctx.say(f"ci: {name}'s golden image has a {sizes_gib(mib or 0)} disk and its job VMs get {now} now; baking it again")
        elif same:
            ctx.say(f"ci: {name}'s golden image is over {ci.REBAKE_AFTER_S // 86400} days old; baking it again")
        else:
            ctx.say(f"ci: {name}'s golden image was baked with other settings; baking it again")
        retire(ctx, name, guest)
    # A bake that stopped partway may have sealed the VM (no SSH host keys)
    # or left it half set up, so it starts again from a fresh VM.
    marker = f"{BAKING_DIR}/{name}.baking"
    if host_out(ctx, "ci", f"cat {marker} 2>/dev/null || true").strip():
        ctx.say(f"ci: an earlier bake of {name} stopped partway; OpenTofu makes its VM afresh first")
        run_tofu(ctx, "ci", init=False, replace=(f"proxmox_virtual_environment_vm.{name}",))
    host_out(ctx, "ci", f"mkdir -p -m 0700 {BAKING_DIR}")
    host_files(ctx, "ci", BAKING_DIR, {f"{name}.baking": "started\n"})
    ctx.say(f"ci: baking {name}'s golden image (VM {vmid})")
    started = time.monotonic()
    host_out(ctx, "ci", f"qm status {vmid} | grep -q running || qm start {vmid}")
    address = guest["template_ip"]
    wait = f"until (exec 3<>/dev/tcp/{address}/22) 2>/dev/null; do sleep 5; done"
    host_out(ctx, "ci", f"timeout 600 bash -c {shlex.quote(wait)}")
    forget_host_key(ctx, address)
    run_playbook(ctx, "ci", "ci-runner.yml", name, runner)
    if guest.get("agent_managed"):
        run_playbook(ctx, "ci", "agent-ssh.yml", name, {"agent_ssh_user_ca_key": ssh_user_ca(ctx, "ci")})
    run_playbook(ctx, "ci", "ci-runner-seal.yml", name)
    host_out(ctx, "ci", f"qm shutdown {vmid} --timeout 180 && qm template {vmid}")
    host_files(ctx, "ci", ci.TEXTFILE_DIR, {ci.baked_file(name): ci.baked_metric(name, time.time())})
    host_files(ctx, "ci", BAKING_DIR, {f"{name}.inputs": inputs + "\n"})
    host_out(ctx, "ci", f"rm -f {marker}")
    took = round(time.monotonic() - started, 1)
    applied.note(ctx.home, name, applied.IMAGE, stage="ci", baked=time.time(), settings=image_print(ctx, name), took_s=took)
    ctx.say(f"ci: {name}'s golden image is a template")
    return True


def forgejo_token(ctx: Context) -> str:
    """write:admin, for Forgejo's runner endpoints; made once and kept."""

    def make() -> str:
        argv = ["/usr/local/sbin/nb-forgejo", "admin", "user", "generate-access-token", "--username", "nullbill-admin"]
        # A unique name, so a token made again after a lost secrets file never clashes.
        argv += ["--token-name", f"dispatcher-{os.urandom(4).hex()}", "--scopes", "write:admin", "--raw"]
        return guest_out(ctx, "ci", "forgejo", argv).strip()

    return ctx.secrets.ensure("forgejo_dispatcher_token", make)


def dispatcher_inputs(ctx: Context) -> dict:
    pools = []
    for name, guest in linux_pools(ctx).items():
        first, last = (int(v) for v in guest["clone_vmids"].split("-"))
        labels = ctx.model["services"][name]["runs_on"]
        pools.append(
            {
                "name": name,
                "template": guest["template_vmid"],
                "vmids": [first, last],
                "clone_range": guest["clone_range"],
                "labels": labels,
                "runner_labels": [f"{label}:host" for label in labels],
                "max_job_seconds": ci.MAX_JOB_S,
            }
        )
    return {
        "runner_dispatcher_tls_name": fqdn(ctx, "runner-dispatcher"),
        "runner_dispatcher_forgejo_url": f"https://{fqdn(ctx, 'forgejo')}",
        "runner_dispatcher_pve_url": f"https://pve.{ctx.bare['domain']}:8006",
        "runner_dispatcher_pools": pools,
    }


# What the dispatcher is also given, as the server holds it when the run gets there.
DISPATCHER_READ = (
    "runner_dispatcher_forgejo_ca",
    "runner_dispatcher_forgejo_token",
    "runner_dispatcher_node",
    "runner_dispatcher_pve_token",
    "runner_dispatcher_pve_ca",
)


def dispatcher_vars(ctx: Context) -> dict:
    return dispatcher_inputs(ctx) | {
        "runner_dispatcher_forgejo_ca": both_roots(ctx, "ci"),
        "runner_dispatcher_forgejo_token": forgejo_token(ctx),
        "runner_dispatcher_node": host_out(ctx, "ci", "hostname").strip(),
        "runner_dispatcher_pve_token": tofu_output(ctx, "ci", "dispatcher_token").strip(),
        "runner_dispatcher_pve_ca": pve_ca(ctx, "ci"),
    }


def stage_ci(ctx: Context) -> None:
    """Each Linux pool's golden image, then the dispatcher that clones it per job."""
    forget_bakes(ctx)
    if not planned(ctx, "runner-dispatcher") or not linux_pools(ctx):
        return
    # On demand, the workload is on while an image bakes: a bake takes the
    # memory of one of its clones.
    ensure_on(ctx, "ci", ["runner-dispatcher"])
    baked = [bake(ctx, name, guest) for name, guest in linux_pools(ctx).items()]
    # Making way for a new image stopped the dispatcher; its run starts it again.
    run_playbook(ctx, "ci", "runner-dispatcher.yml", "runner-dispatcher", dispatcher_vars(ctx), always=any(baked))


def foresee_ci(ctx: Context) -> list[Step]:
    """The dispatcher only: a pool's golden image keeps no mark. When it is
    baked again (a week old, or baked with other settings) the preview reads
    from the record's applied.IMAGE entry."""
    if not planned(ctx, "runner-dispatcher") or not linux_pools(ctx):
        return []
    return [step(ctx, "ci", "runner-dispatcher.yml", "runner-dispatcher", dispatcher_inputs(ctx), DISPATCHER_READ)]


def forget_bakes(ctx: Context) -> None:
    """Remove the bake time of each pool the plan no longer has (bake
    writes one per pool for monitoring): left behind, CiImageOld kept
    paging for an image that was gone."""
    keep = {ci.baked_file(name) for name in linux_pools(ctx)} if planned(ctx, "runner-dispatcher") else set()
    listed = host_out(ctx, "ci", f"ls -1 {ci.TEXTFILE_DIR} 2>/dev/null || true").split()
    stale = sorted(f for f in listed if re.fullmatch(ci.BAKED_FILE, f) and f not in keep)
    if stale:
        host_out(ctx, "ci", shlex.join(["rm", "-f", "--", *(f"{ci.TEXTFILE_DIR}/{f}" for f in stale)]))
        pools = _and([f.removeprefix("nullbill-ci-").removesuffix(".prom") for f in stale])
        ctx.say(f"ci: forgot when {pools} was baked; it is no longer planned, so no alert asks for its image")
