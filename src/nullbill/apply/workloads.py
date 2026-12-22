"""The stages for what the owner ticks: local models, file shares, Jellyfin,
the download client, game servers, the desktop and the owner's own services."""

import secrets
import shlex
import time

from nullbill import applied, custom, desktop, games, legacy, llm, media, mods, power, torrents
from nullbill.apply import core
from nullbill.apply.certs import BROWSER_CERT, browser_cert, trust_ca
from nullbill.apply.core import (
    ApplyError,
    CardBusy,
    Context,
    Step,
    away_note,
    card_away,
    ensure_on,
    fqdn,
    guest_out,
    host_files,
    host_out,
    planned,
    proxy_url,
    run_playbook,
    see_changes,
    shut_down,
    start,
    step,
    vm_out,
    vm_said,
)
from nullbill.apply.kept import FILES
from nullbill.errors import NullBillError

# The container's memory limit while llama.cpp builds: one file of its
# Vulkan backend took 1.8 GiB to compile (a measured peak, /usr/bin/time -v
# in a Debian container), more than the inference floor leaves.
BUILD_MEMORY_MIB = 4096


def give_gpu(ctx: Context, vmid: int, gpus: list[str]) -> None:
    """The inference cards' device nodes as devN entries of the container,
    set as root over SSH (PVE gives device passthrough to root@pam alone),
    then a restart so the container sees them."""
    minors = []
    for pci in gpus:
        info = f"/proc/driver/nvidia/gpus/{pci.lower()}/information"
        out = host_out(ctx, "inference", f"awk '/^Device Minor:/ {{print $3}}' {info} 2>/dev/null || true")
        if not out.strip().isdigit():
            raise ApplyError("inference", f"the NVIDIA driver does not list the card at {pci}; nvidia-smi on the host shows what it sees")
        minors.append(int(out))
    want = llm.wanted_devices(minors)
    current = llm.current_devices(host_out(ctx, "inference", f"pct config {vmid}"))
    if sorted(current.values()) == sorted(want):
        return
    if current:
        host_out(ctx, "inference", f"pct set {vmid} --delete {','.join(f'dev{n}' for n in sorted(current))}")
    host_out(ctx, "inference", f"pct set {vmid} " + " ".join(f"--dev{n} {shlex.quote(v)}" for n, v in enumerate(want)))
    see_changes(ctx, "inference", llm.INFERENCE, 120)
    ctx.say(f"inference: gave the inference container {len(minors)} graphics card(s) and restarted it")


def inference_inputs(ctx: Context) -> dict:
    name, model = llm.model(ctx.bare, ctx.model)
    version, sha256 = llm.nvidia_pin()
    return {
        "inference_nvidia_version": version,
        "inference_nvidia_sha256": sha256,
        "inference_model_name": name,
        "inference_model_url": model["url"],
        "inference_model_sha256": model["sha256"],
        "inference_context": model["context"],
        "inference_sampling": model.get("sampling", {}),
        "inference_reasoning": model.get("reasoning", "auto"),
        "inference_reasoning_effort": model.get("reasoning_effort", ""),
        "inference_cache_type": model.get("cache_type", "f16"),
        "inference_listen": ctx.bare["guests"][llm.INFERENCE]["ip"],
        "inference_port": llm.INFERENCE_PORT,
        "inference_api_key": ctx.secrets.ensure("inference_key", lambda: secrets.token_urlsafe(32)),
    }


def gateway_inputs(ctx: Context) -> dict:
    name, _ = llm.model(ctx.bare, ctx.model)
    return {
        "model_gateway_domain": fqdn(ctx, llm.GATEWAY),
        "model_gateway_port": llm.GATEWAY_PORT,
        "model_gateway_key": ctx.secrets.ensure("model_gateway_key", lambda: "sk-" + secrets.token_urlsafe(32)),
        "model_gateway_model": name,
        "model_gateway_backend": f"http://{fqdn(ctx, llm.INFERENCE)}:{llm.INFERENCE_PORT}/v1",
        "model_gateway_backend_key": ctx.secrets.ensure("inference_key", lambda: secrets.token_urlsafe(32)),
    }


def stage_inference(ctx: Context) -> None:
    """NVIDIA's driver on the host, the card in the inference container,
    llama.cpp serving the planned model there, and LiteLLM in front."""
    if not llm.enabled(ctx.bare):
        return
    if llm.INFERENCE in card_away(ctx):
        # Its driver and device nodes wait for the card to come back.
        away_note(ctx, "inference", llm.INFERENCE)
        return
    section = ctx.bare["inference"]
    name, _ = llm.model(ctx.bare, ctx.model)
    version, _ = llm.nvidia_pin()
    guest = ctx.bare["guests"][llm.INFERENCE]
    vmid = guest["vmid"]
    loaded = host_out(ctx, "inference", "cat /sys/module/nvidia/version 2>/dev/null || true").strip()
    if loaded and loaded != version:
        # The container holds the old driver open, and its user space must
        # change along with it.
        shut_down(ctx, "inference", llm.INFERENCE, vmid, 120)
        ctx.say(f"inference: stopped the inference container to replace NVIDIA's driver {loaded} with {version}")
    # The module is built for the running kernel and must be the one loaded.
    kernel = host_out(ctx, "inference", "uname -r").strip()
    run_playbook(ctx, "inference", "nvidia-host.yml", None, facts=f"{kernel} {loaded}")
    give_gpu(ctx, vmid, section["gpus"])
    if "status: running" not in host_out(ctx, "inference", f"pct status {vmid}"):
        start(ctx, "inference", llm.INFERENCE)
    variables = inference_inputs(ctx)
    ctx.say(f"inference: {name}; the first run builds llama.cpp and downloads the model, which takes a while")
    lift = guest["memory_mib"] < BUILD_MEMORY_MIB
    if lift:
        host_out(ctx, "inference", f"pct set {vmid} --memory {BUILD_MEMORY_MIB}")
    try:
        run_playbook(ctx, "inference", "inference.yml", llm.INFERENCE, variables)
    finally:
        if lift:
            host_out(ctx, "inference", f"pct set {vmid} --memory {guest['memory_mib']}")
    gateway = gateway_inputs(ctx)
    cert, key = browser_cert(ctx, "inference", llm.GATEWAY, ctx.bare["guests"][llm.GATEWAY]["ip"])
    gateway |= {"model_gateway_browser_cert": cert, "model_gateway_browser_key": key}
    run_playbook(ctx, "inference", "model-gateway.yml", llm.GATEWAY, gateway)
    trust_ca(ctx, "inference", llm.gateway_clients(ctx.bare, ctx.model))
    url = f"https://{fqdn(ctx, llm.GATEWAY)}:{llm.GATEWAY_PORT}/v1"
    ctx.say(f"inference: the model gateway serves {name} (also as local) at {url}; the page shows its key")


def foresee_inference(ctx: Context) -> list[Step]:
    if not llm.enabled(ctx.bare):
        return []
    return [
        # The driver is built for the kernel the host runs, which the run reads.
        step(ctx, "inference", "nvidia-host.yml", None, {}, (applied.FACTS,)),
        step(ctx, "inference", "inference.yml", llm.INFERENCE, inference_inputs(ctx)),
        step(ctx, "inference", "model-gateway.yml", llm.GATEWAY, gateway_inputs(ctx), BROWSER_CERT["model_gateway"]),
    ]


def files_inputs(ctx: Context) -> dict:
    shares = [{"name": m["share"], "read_only": m["mode"] == "ro"} for m in legacy.shares(ctx.bare)]
    # A copy of a converted disk is the owner's own ext4 volume: read-write.
    shares += [{"name": c["name"], "read_only": False} for c in legacy.copies(ctx.bare)]
    password = ctx.secrets.ensure("files_share_password", lambda: secrets.token_urlsafe(24))
    return {"files_shares": shares, "files_user": legacy.SHARE_USER, "files_password": password}


def stage_files(ctx: Context) -> None:
    """Samba on the files guest, one share per kept disk, for the owner only."""
    if not planned(ctx, FILES):
        return
    run_playbook(ctx, "files", "files.yml", FILES, files_inputs(ctx))
    address = ctx.bare["guests"][FILES]["ip"]
    where = f"\\\\{address}\\<share>"
    ctx.say(f"files: from your devices on the tailnet, open {where} as user {legacy.SHARE_USER}; the page shows the password")


def foresee_files(ctx: Context) -> list[Step]:
    return [step(ctx, "files", "files.yml", FILES, files_inputs(ctx))] if planned(ctx, FILES) else []


def give_render_node(ctx: Context, vmid: int) -> str | None:
    """The integrated GPU's render node as the container's devN, when the plan
    transcodes there, set as root (as give_gpu); none when it does not. The
    node's path, or None."""
    pci = media.igpu(ctx.bare)
    node = None
    want = []
    if pci:
        node = host_out(ctx, "media", media.render_node(pci)).strip()
        if not node:
            raise ApplyError(
                "media",
                f"the host has no render node for the integrated graphics at {pci}; "
                "probe again, or set media.transcode: cpu to transcode on the CPU",
            )
        want = [media.device(node)]
    current = media.current_devices(host_out(ctx, "media", f"pct config {vmid}"))
    if sorted(current.values()) == want:
        return node
    if current:
        host_out(ctx, "media", f"pct set {vmid} --delete {','.join(f'dev{n}' for n in sorted(current))}")
    if want:
        host_out(ctx, "media", f"pct set {vmid} --dev0 {shlex.quote(want[0])}")
    see_changes(ctx, "media", media.JELLYFIN, 120)
    what = "gave the Jellyfin guest the integrated graphics" if want else "took the graphics off the Jellyfin guest"
    ctx.say(f"media: {what} and restarted it")
    return node


NB_JELLYFIN = "/usr/local/sbin/nb-jellyfin"


def jellyfin_inputs(ctx: Context) -> dict:
    return {"jellyfin_proxy": proxy_url(ctx, media.JELLYFIN)}


def stage_media(ctx: Context) -> None:
    """Jellyfin in its guest: the integrated graphics when it transcodes there,
    the role, then nb-jellyfin finishes its first-run setup at once (until
    then anyone who reaches it could make themselves its admin), sets how it
    transcodes, adds each kept disk as a library, once, and starts one scan
    for the libraries it added."""
    if not media.enabled(ctx.bare):
        return
    guest = ctx.bare["guests"][media.JELLYFIN]
    node = give_render_node(ctx, guest["vmid"])
    run_playbook(ctx, "media", "jellyfin.yml", media.JELLYFIN, jellyfin_inputs(ctx))
    guest_out(ctx, "media", media.JELLYFIN, [NB_JELLYFIN, "wait"])
    if guest_out(ctx, "media", media.JELLYFIN, [NB_JELLYFIN, "setup", media.ADMIN_USER]).strip() == "changed":
        ctx.say(f"media: finished Jellyfin's first-run setup; its admin is {media.ADMIN_USER}")
    encoding = ["qsv", node] if node else ["none"]
    if guest_out(ctx, "media", media.JELLYFIN, [NB_JELLYFIN, "encoding", *encoding]).strip() == "changed":
        ctx.say(f"media: Jellyfin transcodes {'with Quick Sync on the integrated graphics' if node else 'on the CPU'}")
    shares = media.library(ctx.bare)
    for share in shares:
        if guest_out(ctx, "media", media.JELLYFIN, [NB_JELLYFIN, "library", share, f"{media.MEDIA_ROOT}/{share}"]).strip() == "changed":
            ctx.say(f"media: Jellyfin has a library of {media.MEDIA_ROOT}/{share}")
    # One scan after the last library: Jellyfin starts none for a library
    # added while it scans, which left a second kept disk's library empty.
    scan = guest_out(ctx, "media", media.JELLYFIN, [NB_JELLYFIN, "scan"]).strip() if shares else "same"
    if scan == "started":
        ctx.say("media: Jellyfin reads its new libraries now")
    elif scan == "waiting":
        ctx.say("media: Jellyfin is still scanning; the next setup run, or Scan All Libraries on its dashboard, reads the new libraries")
    password = guest_out(ctx, "media", media.JELLYFIN, ["cat", media.PASSWORD_FILE]).strip()
    ctx.secrets.set("jellyfin_admin_password", password)
    url = f"http://{guest['ip']}:{media.PORT}"
    ctx.say(f"media: from your devices on the tailnet Jellyfin is {url}; sign in as {media.ADMIN_USER}, the page shows the password")


def foresee_media(ctx: Context) -> list[Step]:
    return [step(ctx, "media", "jellyfin.yml", media.JELLYFIN, jellyfin_inputs(ctx))] if media.enabled(ctx.bare) else []


def torrents_inputs(ctx: Context) -> dict:
    """The qbittorrent role's variables; raises NullBillError when the plan
    sends through a VPN and the saved WireGuard file does not fit it."""
    password = ctx.secrets.ensure(torrents.PASSWORD_SECRET, lambda: secrets.token_urlsafe(18))
    return torrents.variables(ctx.bare, ctx.model, password, ctx.secrets.data.get(torrents.VPN_SECRET))


def stage_torrents(ctx: Context) -> None:
    """The download client in its guest. Behind a VPN, first the host loads
    WireGuard's module, which a container cannot; then the role, with the
    owner's WireGuard file from the secrets; then nb-torrents waits for the
    client and sets what NullBill decides (where files go, that it sends
    through the tunnel only, its page's sign-in)."""
    if not torrents.enabled(ctx.bare):
        return
    name = torrents.QBITTORRENT
    way = torrents.route(ctx.bare)
    if way == torrents.VPN:
        host_files(ctx, "torrents", "/etc/modules-load.d", {torrents.MODULE_FILE: f"# Generated by nullbill.\n{torrents.MODULE}\n"})
        rc, _, err = ctx.reach.host(f"modprobe {torrents.MODULE}")
        if rc != 0:
            raise ApplyError("torrents", f"the host cannot load WireGuard, which the VPN needs: {(err.strip() or f'exit {rc}')[:200]}")
    try:
        variables = torrents_inputs(ctx)
    except NullBillError as exc:
        raise ApplyError("torrents", "; ".join(exc.messages)) from exc
    # The role builds qBittorrent from source the first time and after each
    # new release; the guest's own memory is too little for the compiler.
    guest = ctx.bare["guests"][name]
    lift = guest["memory_mib"] < torrents.BUILD_MEMORY_MIB
    if lift:
        host_out(ctx, "torrents", f"pct set {guest['vmid']} --memory {torrents.BUILD_MEMORY_MIB}")
    try:
        run_playbook(ctx, "torrents", torrents.PLAYBOOK, name, variables)
    finally:
        if lift:
            host_out(ctx, "torrents", f"pct set {guest['vmid']} --memory {guest['memory_mib']}")
    guest_out(ctx, "torrents", name, [torrents.NB_TORRENTS, "wait"])
    if guest_out(ctx, "torrents", name, [torrents.NB_TORRENTS, "settings"]).strip() == "changed":
        ctx.say("torrents: set where qBittorrent saves, how it sends and its sign-in")
    # A download saved outside the folder cannot be written, and qBittorrent
    # says so only in its log. verify says what to do about it.
    for line in guest_out(ctx, "torrents", name, [torrents.NB_TORRENTS, "paths"]).splitlines():
        if line.strip() and line.strip() != torrents.INSIDE:
            ctx.say(f"torrents: {line.strip()[:300]}")
    found = torrents.store(ctx.bare)
    how = "through your VPN only" if way == torrents.VPN else "from the home connection, whose address others in a download see"
    ctx.say(f"torrents: downloads go to {found['folder']} on the kept disk {found['share']}, {how}")
    url = f"http://{ctx.bare['guests'][name]['ip']}:{torrents.PORT}"
    ctx.say(
        f"torrents: from your devices on the tailnet the download client is {url}; "
        f"sign in as {torrents.ADMIN_USER}, the page shows the password"
    )


def foresee_torrents(ctx: Context) -> list[Step]:
    if not torrents.enabled(ctx.bare):
        return []
    return [step(ctx, "torrents", torrents.PLAYBOOK, torrents.QBITTORRENT, torrents_inputs(ctx))]


def stage_games(ctx: Context) -> None:
    """Each planned game server in its guest: the role, a wait until the
    server answers (it makes its world at the first start), then the admins
    config.yaml names that the server does not have yet, typed on its
    console as the owner would."""
    for name in games.planned(ctx.bare, ctx.model):
        game = ctx.model["games"][name]
        playbook = games.playbook(ctx.model, name)
        run_playbook(ctx, "games", playbook, name, games.variables(ctx.bare, ctx.model, name))
        began = time.monotonic()
        guest_out(ctx, "games", name, [games.NB_GAME, "wait", str(games.START_WAIT_S)])
        if (name, playbook) in ctx.ran:
            # How long players waited after the role had run: the page's
            # preview says so before the next run that sets the game up.
            applied.note(ctx.home, name, playbook, answered_s=round(time.monotonic() - began, 1))
        mods.remember(ctx.home, ctx.model, name)
        # Only a game with admins in config.yaml is asked for its list:
        # Terraria keeps none, and nb-game fails there.
        missing = []
        if game.get("admins"):
            missing = games.missing_admins(ctx.model, name, guest_out(ctx, "games", name, [games.NB_GAME, "admins"]))
        for admin in missing:
            guest_out(ctx, "games", name, [games.NB_GAME, "console", games.admin_command(ctx.model, name, admin)])
        deadline = time.monotonic() + games.ADMIN_WAIT_S
        while missing and time.monotonic() < deadline:
            core.sleep(1)
            missing = games.missing_admins(ctx.model, name, guest_out(ctx, "games", name, [games.NB_GAME, "admins"]))
        if missing:
            # A name the game does not know. The server runs; verify names it too.
            ctx.say(f"games: {game['title']} did not make {', '.join(missing)} an admin; is the name spelled as in the game?")
        ctx.say(f"games: {game['title']} {game['version']} answers at {games.address(ctx.bare, name, ctx.model)}")


def foresee_games(ctx: Context) -> list[Step]:
    return [
        step(ctx, "games", games.playbook(ctx.model, name), name, games.variables(ctx.bare, ctx.model, name))
        for name in games.planned(ctx.bare, ctx.model)
    ]


def desktop_inputs(ctx: Context) -> dict:
    password = ctx.secrets.ensure(desktop.PASSWORD, lambda: secrets.token_urlsafe(18))
    return desktop.variables(ctx.bare, password)


def stage_desktop(ctx: Context) -> None:
    """The KDE desktop in its VM: Plasma, the sign-in at boot, KDE's Remote
    Desktop server with the browser CA's certificate. A desktop that is off
    is started for it, and the graphics card goes along (nb-power), but only
    when nothing uses the card now; it is stopped again right after, so the
    card comes back for the rest of the run."""
    if not desktop.planned(ctx.bare):
        return
    name = desktop.NAME
    cert, key = browser_cert(ctx, "desktop", name, ctx.bare["guests"][name]["ip"])
    variables = desktop_inputs(ctx) | dict(zip(desktop.CERT_INPUTS, (cert, key), strict=True))
    try:
        ensure_on(ctx, "desktop", [name])
        vm_out(ctx, "desktop", name, desktop.PREPARE)
        # The first install takes long and Ansible says nothing until a task
        # ends; this one says how far dnf is. Any failure is the role's to
        # report, whose own dnf then tries again with its whole output.
        if rc := vm_said(ctx, "desktop", name, desktop.first_install()):
            ctx.say(f"desktop: the first install of KDE Plasma stopped (exit {rc}); setting up the desktop tries again and says why")
        run_playbook(ctx, "desktop", "desktop.yml", name, variables)
    except CardBusy as e:
        ctx.say(f"desktop: left the desktop as it is: {e}; the next setup run sets it up, or start it on the page (Services) and run setup")
        return
    finally:
        if name in ctx.started and desktop.takes_from(ctx.bare):
            rc, out, err = ctx.reach.host(f"{power.COMMAND} stop {name} --by setup", timeout=900)
            ctx.started.discard(name)
            ctx.away = None
            if rc != 0:
                ctx.say(f"desktop: could not stop the desktop again ({(err.strip() or out.strip() or f'exit {rc}')[:200]})")
            else:
                ctx.say("desktop: stopped the desktop again, which gives the graphics card back")
    user = desktop.section(ctx.bare)["user"]
    address = ctx.bare["guests"][name]["ip"]
    ctx.say(
        f"desktop: from your devices on the tailnet, Remote Desktop to {fqdn(ctx, name)} (or {address}) as {user}; "
        "the page shows the password"
    )


def foresee_desktop(ctx: Context) -> list[Step]:
    if not desktop.planned(ctx.bare):
        return []
    return [step(ctx, "desktop", "desktop.yml", desktop.NAME, desktop_inputs(ctx), desktop.CERT_INPUTS)]


def stage_custom(ctx: Context) -> None:
    """Each planned service of the owner's own (custom.py): its setup script
    from beside config.yaml, run as root in its guest by the custom_service
    role. The playbook runs again when the script changed, and the script
    itself whenever its last run did not end well. A service without a
    script stays the Debian guest OpenTofu and the updates stage made.

    A script that fails does not stop setup: the program is not NullBill's,
    and one service's mistake must not keep the others, or the checks, from
    running. The run's log has its output, and verify fails on it by name."""
    failed = []
    for name in custom.planned(ctx.bare, ctx.model):
        text = custom.read_script(ctx.home, name)
        if text is None:
            ctx.say(f"custom: {name} has no setup script ({custom.DIR}/{name}/{custom.SCRIPT}); its guest stays as setup made it")
            continue
        variables = custom.variables(ctx.bare, ctx.model, name, text, proxy_url(ctx, name))
        try:
            run_playbook(ctx, "custom", custom.PLAYBOOK, name, variables)
        except NullBillError as exc:
            failed.append(name)
            ctx.say(f"custom: {name}'s setup script did not finish ({'; '.join(exc.messages)[:300]}); setup goes on without it")
            continue
        ctx.say(f"custom: {custom.title(ctx.model, name)} is set up in {name}")
    if failed:
        ctx.say(f"custom: not set up: {', '.join(failed)}. Their output is above; the checks name each one")


def foresee_custom(ctx: Context) -> list[Step]:
    steps = []
    for name in custom.planned(ctx.bare, ctx.model):
        text = custom.read_script(ctx.home, name)
        if text is not None:
            variables = custom.variables(ctx.bare, ctx.model, name, text, proxy_url(ctx, name))
            steps.append(step(ctx, "custom", custom.PLAYBOOK, name, variables))
    return steps
