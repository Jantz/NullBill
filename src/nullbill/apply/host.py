"""The Proxmox host itself: its baseline, its firewall files, the on-site
screen, and closing it to the home network (lan.py)."""

from pathlib import Path

from nullbill import desktop, lan, legacy, lifeline, power
from nullbill.apply.certs import BROWSER_CERT, browser_cert, page_spki, page_url
from nullbill.apply.core import NTFY, PVE_FIREWALL, PVE_HOST_FIREWALL, Context, Step, host_files, host_out, run_playbook, step
from nullbill.artifacts import write_build
from nullbill.errors import NullBillError


def stage_render(ctx: Context) -> None:
    write_build(ctx.files, ctx.home / "build")
    ctx.say(f"render: {len(ctx.files)} files in {ctx.home / 'build'}")


def host_inputs(ctx: Context) -> dict:
    topic = ctx.secrets.data.get("ntfy_topic")
    return {
        "host_baseline_api_name": f"pve.{ctx.bare['domain']}",
        "host_baseline_api_address": ctx.bare["zones"]["mgmt"]["host_ip"],
        "host_baseline_ntfs": any(m["fstype"] == "ntfs" for m in legacy.mounts(ctx.bare)),
        # What runs on demand, for the host's nb-power.
        "host_baseline_power": power.render_policy(ctx.plan),
        # What its nb-lifeline watches, and the phone it tells by itself.
        "host_baseline_lifeline": lifeline.render(ctx.plan, ctx.model),
        "host_baseline_ntfy_url": NTFY + topic if topic else "",
    } | desktop_host_inputs(ctx)


def desktop_host_inputs(ctx: Context) -> dict:
    """VFIO's modules when the desktop borrows a card, and nouveau kept off
    an NVIDIA one: on the host it would drive the card, and its screen,
    before the desktop takes it. Only then, so other servers' inputs stay."""
    pci = desktop.lent_card(ctx.bare)
    if not pci:
        return {}
    vendor = (desktop.section(ctx.bare).get("gpu") or {}).get("vendor", "")
    return {"host_baseline_vfio": True, "host_baseline_nouveau_off": vendor == "nvidia"}


def host_browser_cert(ctx: Context) -> bool:
    """The browser CA's certificate names the mgmt address only, so apply
    and the owner reach Proxmox there: only once the LAN is closed."""
    return lan.state(ctx.home) == lan.CLOSED and not ctx.open_lan


def stage_host(ctx: Context) -> None:
    address = ctx.bare["zones"]["mgmt"]["host_ip"]
    api = host_inputs(ctx)
    if host_browser_cert(ctx):
        cert, key = browser_cert(ctx, "host", "pve", address)
        api |= {"host_baseline_api_cert": cert, "host_baseline_api_key": key}
    run_playbook(ctx, "host", "host-baseline.yml", None, api)
    # Before the firewall: a close in this run ends the LAN path apply came by.
    run_playbook(ctx, "host", "console.yml", None, console_vars(ctx))
    prefix = "firewall/"
    files = {rel.removeprefix(prefix): text for rel, text in ctx.files.items() if rel.startswith(prefix)}
    open_variant = files.pop("cluster-lan-open.fw")
    host_fw = files.pop("host.fw")
    before = lan.state(ctx.home)
    state = lan_state(ctx, open_variant)
    if state == lan.OPEN:
        files["cluster.fw"] = open_variant
    # host.fw first: it admits the controller at the mgmt address a close moves it to.
    host_files(ctx, "host", PVE_HOST_FIREWALL, {"host.fw": host_fw})
    host_files(ctx, "host", PVE_FIREWALL, files)
    if state == lan.CLOSING and before == lan.OPEN:
        page = f"https://{ctx.bare['guests']['nullbill']['ip']}:8443"
        minutes = lan.REVERT_AFTER_S // 60
        ctx.say(f"host: Proxmox is closed to the home network. Within {minutes} minutes, open {page} over Tailscale")
        ctx.say("host: and press Keep it closed; otherwise the host opens it again by itself.")


def foresee_host(ctx: Context) -> list[Step]:
    console = console_inputs(ctx)
    return [
        step(ctx, "host", "host-baseline.yml", None, host_inputs(ctx), BROWSER_CERT["host_baseline"] if host_browser_cert(ctx) else ()),
        step(ctx, "host", "console.yml", None, console, ("console_page_spki",) if console["console_enabled"] else ()),
    ]


def trust_mgmt_address(ctx: Context) -> None:
    """The host's key under its mgmt address too, read over the connection
    already trusted, so the controller can reach it there once the LAN closes."""
    key = " ".join(host_out(ctx, "host", "cat /etc/ssh/ssh_host_ed25519_key.pub").split()[:2])
    line = f"{ctx.bare['zones']['mgmt']['host_ip']} {key}"
    known = ctx.known_hosts or Path.home() / ".ssh" / "known_hosts"
    lines = known.read_text().splitlines() if known.exists() else []
    if line not in lines:
        known.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        known.write_text("".join(f"{x}\n" for x in [*lines, line]))


def lan_state(ctx: Context, open_variant: str) -> str:
    """Whether the LAN keeps Proxmox access (lan.py), after acting on
    --open-lan and --close-lan; the open file is kept on the host for the
    revert timer."""
    state = lan.state(ctx.home)
    if state == lan.CLOSING and host_out(ctx, "host", lan.ARMED).strip() == "gone":
        ctx.say("host: nobody pressed Keep it closed in time, so the host opened the home network again")
        lan.write(ctx.home, lan.OPEN, lapsed=lan.read(ctx.home).get("deadline"))
        state = lan.OPEN
    host_out(ctx, "host", f"mkdir -p -m 0700 {lan.SAVED_OPEN.rsplit('/', 1)[0]}")
    host_files(ctx, "host", lan.SAVED_OPEN.rsplit("/", 1)[0], {lan.SAVED_OPEN.rsplit("/", 1)[1]: open_variant})
    host_files(ctx, "host", "/etc/systemd/system", {lan.BOOT_UNIT: lan.boot_unit()})
    # Acted on at boot only, so enabling is enough; enable also reloads a running systemd.
    host_out(ctx, "host", f"systemctl enable -q {lan.BOOT_UNIT}")
    if ctx.open_lan:
        host_out(ctx, "host", f"{lan.DISARM} 2>/dev/null || true")
        lan.write(ctx.home, lan.OPEN)
        ctx.say("host: Proxmox is open to the home network again")
        return lan.OPEN
    if ctx.close_lan and state == lan.OPEN:
        trust_mgmt_address(ctx)
        host_out(ctx, "host", lan.arm_command())
        lan.write(ctx.home, lan.CLOSING, lan.deadline())
        return lan.CLOSING
    return state


def confirm_lan(ctx: Context) -> None:
    """Keep the LAN closed: stop the revert timer, then ask the host whether
    the closed file is still in place (lan.KEEP_CLOSED)."""
    if lan.state(ctx.home) != lan.CLOSING:
        raise NullBillError("the home network is not being closed; close it first")
    if host_out(ctx, "confirm", lan.KEEP_CLOSED).strip() != "closed":
        lan.write(ctx.home, lan.OPEN, lapsed=lan.read(ctx.home).get("deadline"))
        raise NullBillError("too late: the host already opened the home network again; close it once more")
    lan.write(ctx.home, lan.CLOSED)
    ctx.say("Proxmox stays closed to the home network; reach it over Tailscale")


def console_inputs(ctx: Context) -> dict:
    """The on-site screen: on or off, and the page it shows."""
    if not ctx.model["host"]["console"]["enabled"]:
        return {"console_enabled": False}
    return {"console_enabled": True, "console_url": page_url(ctx)}


def console_vars(ctx: Context) -> dict:
    """console_inputs, and the page's key for the screen to pin."""
    found = console_inputs(ctx)
    return found | {"console_page_spki": page_spki(ctx, "host")} if found["console_enabled"] else found
