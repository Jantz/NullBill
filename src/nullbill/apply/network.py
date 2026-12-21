"""The stages for the tailnet, the router, the egress proxy and the vpn
guest."""

import json

from nullbill import direct, names, tailscale
from nullbill.apply import core
from nullbill.apply.certs import page_url
from nullbill.apply.core import ApplyError, Context, Step, fqdn, guest_out, planned, rendered, run_playbook, step
from nullbill.flows import TAILSCALE_PORT
from nullbill.proxy import PROXY
from nullbill.tailnet import TAG, nameserver, routes
from nullbill.tailscale import MissingScope, Tailnet, TailscaleError


def stage_router(ctx: Context) -> None:
    """The router VM OpenTofu made: its rendered files, then its services."""
    run_playbook(ctx, "router", "router.yml", "router", {"router_files": rendered(ctx, "router")})


def foresee_router(ctx: Context) -> list[Step]:
    return [step(ctx, "router", "router.yml", "router", {"router_files": rendered(ctx, "router")})]


def stage_proxy(ctx: Context) -> None:
    """Squid on the egress proxy, which every proxied zone's apt needs next."""
    run_playbook(ctx, "proxy", "egress-proxy.yml", PROXY, {"egress_proxy_files": rendered(ctx, PROXY)})


def foresee_proxy(ctx: Context) -> list[Step]:
    return [step(ctx, "proxy", "egress-proxy.yml", PROXY, {"egress_proxy_files": rendered(ctx, PROXY)})]


def tailnet_api(ctx: Context) -> Tailnet | None:
    """The owner's Tailscale OAuth client, or None until one is pasted."""
    return tailscale.from_secrets(ctx.secrets.data, Tailnet)


def push_policy(ctx: Context, stage: str) -> bool:
    """Make the tailnet's policy the rendered one, or stop apply. False while
    no OAuth client is saved. Tailscale runs the policy's tests before it
    takes it; the policy read back must equal the rendered one."""
    api = tailnet_api(ctx)
    if api is None:
        return False
    want = json.loads(ctx.files["tailnet/policy.json"])
    limit = ctx.model["tailnet"]["free_limits"]["tagged_devices"]
    try:
        changed, count = tailscale.sync_policy(api, want, TAG, limit)
    except TailscaleError as error:
        raise ApplyError(stage, str(error)) from error
    if changed:
        ctx.say(f"{stage}: pushed the tailnet policy; Tailscale ran its tests ({count} of {limit} tagged devices)")
    else:
        ctx.say(f"{stage}: the tailnet policy is in place ({count} of {limit} tagged devices)")
    return True


def split_dns(ctx: Context, stage: str, api: Tailnet) -> None:
    """Every tailnet device looks up the plan's names at the router
    (names.py). An OAuth client without the dns scope leaves them to
    addresses, which work all the same, and says how to change that."""
    domain, server = ctx.bare["domain"], nameserver(ctx.bare)
    try:
        if api.split_dns().get(domain) == [server]:
            ctx.say(f"{stage}: your devices look up {domain} names at the router ({server})")
            names.record(ctx.home, domain, server)
            return
        api.set_split_dns(domain, [server])
        back = api.split_dns().get(domain)
    except MissingScope:
        names.forget(ctx.home)
        ctx.say(
            f"{stage}: the Tailscale OAuth client cannot change DNS, so your devices reach the services by address only; {names.ADVICE}"
        )
        return
    except TailscaleError as error:
        raise ApplyError(stage, str(error)) from error
    if back != [server]:
        raise ApplyError(
            stage, f"Tailscale's split DNS for {domain} reads back as {back}, not [{server}]; check the admin console's DNS page"
        )
    names.record(ctx.home, domain, server)
    ctx.say(f"{stage}: your devices now look up {domain} names at the router ({server})")


def stage_tailnet(ctx: Context) -> None:
    """Before anything on the host changes: the tailnet's policy, so nobody
    reaches more than the plan grants once the vpn guest is in; then the
    tailnet's DNS for the plan's names."""
    if not planned(ctx, "vpn"):
        return
    if not push_policy(ctx, "tailnet"):
        ctx.say("tailnet: no Tailscale OAuth client saved; the vpn guest stays off the tailnet until one is pasted on the page")
        return
    split_dns(ctx, "tailnet", tailnet_api(ctx))


def direct_path(ctx: Context) -> None:
    """Say, and keep for the page, whether a device on mobile data reaches the
    vpn guest directly or through Tailscale's relays (direct.py). tailscaled,
    just restarted on another port, takes some seconds to learn the address
    its packets have past the home router."""
    found = None
    for pause in (0, 5, 10, 15):
        if pause:
            core.sleep(pause)
        found = direct.find(ctx.plan, ctx.model, ctx.target, lambda _target, command: ctx.reach.host(command))
        if found is None or found.kind != direct.UNSEEN:
            break
    direct.record(ctx.home, found)
    if found:
        ctx.say(f"vpn: {direct.line(found)}")


def vpn_inputs(ctx: Context) -> dict:
    return {
        "vpn_routes": routes(ctx.plan, ctx.model),
        "vpn_tag": TAG,
        "vpn_auth_key": ctx.secrets.data.get("tailscale_auth_key", ""),
        "vpn_port": TAILSCALE_PORT,
    }


def stage_vpn(ctx: Context) -> None:
    """Tailscale on the vpn guest as the tagged subnet router. It logs in once
    with the owner's one-time auth key; until then it waits, logged out. It
    runs only once the tailnet's policy is the rendered one: Tailscale's
    default policy lets every device reach every route."""
    if not planned(ctx, "vpn"):
        return
    if not push_policy(ctx, "vpn"):
        ctx.say("vpn: waiting for a Tailscale OAuth client; paste one on the page and run setup again")
        return
    variables = vpn_inputs(ctx)
    run_playbook(ctx, "vpn", "vpn.yml", "vpn", variables)
    status = json.loads(guest_out(ctx, "vpn", "vpn", ["tailscale", "status", "--json"]))
    if status.get("BackendState") == "Running":
        name = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
        ctx.say(f"vpn: on the tailnet as {name or 'nullbill'}, advertising {', '.join(variables['vpn_routes'])}")
        page = f"https://{fqdn(ctx, 'nullbill')}:8443" if names.active(ctx.home) else page_url(ctx).rstrip("/")
        ctx.say(f"vpn: from your devices on the tailnet the page is {page}")
        # A one-time key is spent once it has logged in.
        ctx.secrets.drop("tailscale_auth_key")
        direct_path(ctx)
    elif variables["vpn_auth_key"]:
        state = status.get("BackendState")
        raise ApplyError("vpn", f"Tailscale did not log in ({state}); make a new one-time auth key and paste it on the page")
    else:
        ctx.say("vpn: waiting for a Tailscale auth key; paste one on the page and run setup again")


def foresee_vpn(ctx: Context) -> list[Step]:
    """Tailscale is set up only once an OAuth client has pushed the policy."""
    if not planned(ctx, "vpn") or tailnet_api(ctx) is None:
        return []
    return [step(ctx, "vpn", "vpn.yml", "vpn", vpn_inputs(ctx))]
