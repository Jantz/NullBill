"""nullbill command line. Only implemented subcommands are listed."""

import argparse
import contextlib
import hashlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable

from nullbill import browserca, lan, tailscale
from nullbill.apply import STAGES, Context, SshReach, clear_work, confirm_lan, run_apply, split_target
from nullbill.artifacts import render_all, write_build
from nullbill.errors import NullBillError
from nullbill.home import REPO_ROOT, nullbill_home, only_run, refuse_on_pve_host, write_private
from nullbill.model import build_model, load_config, use_local_pins
from nullbill.plan import build_plan, mgmt_host_ip
from nullbill.probe import run_probe, ssh_run
from nullbill.render import render, strip_notes
from nullbill.secretfile import Secrets, Sops
from nullbill.verify import run_verify


def probe_target(home) -> str:
    """target.ssh from config.yaml, or before the first choices the host
    install.sh recorded; the host's mgmt address once the LAN is closing or
    closed, as for apply, worked out from the config without a plan."""
    path = home / "config.yaml"
    configured = (load_config(path) if path.is_file() else {}).get("target", {}).get("ssh")
    install = home / "install.json"
    if not configured and install.is_file():
        configured = f"root@{json.loads(install.read_text())['host']}"
    if not configured:
        raise NullBillError(f"{path}: target.ssh is required for probe")
    if lan.state(home) == lan.OPEN or not path.is_file():
        return configured
    # Not through the plan: reading the hardware is how a plan that fails on
    # an old reading passes again.
    user, _ = split_target(configured)
    return f"{user}@{mgmt_host_ip(build_model(load_config(path)))}"


def cmd_probe(_args: argparse.Namespace) -> int:
    home = nullbill_home()
    run_dir = run_probe(probe_target(home), home)
    print(f"probe stored in {run_dir}")
    return 0


def plan_text(model: dict, facts_bytes: bytes) -> str:
    plan = build_plan(model, json.loads(facts_bytes))
    digest = hashlib.sha256(facts_bytes).hexdigest()[:16]
    header = f"NullBill plan. Generated; change config.yaml instead of this file.\nfacts sha256: {digest}"
    return render(plan, header)


def _load(home):
    facts_path = home / "probe" / "latest" / "facts.json"
    if not facts_path.is_file():
        raise NullBillError(f"{facts_path} not found; run `nullbill probe` first")
    return build_model(load_config(home / "config.yaml")), facts_path.read_bytes()


def cmd_plan(_args: argparse.Namespace) -> int:
    home = nullbill_home()
    model, facts_bytes = _load(home)
    text = plan_text(model, facts_bytes)
    write_private(home / "plan.yaml", text)
    sys.stdout.write(text)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    from nullbill import nightly

    home = nullbill_home()
    model, facts_bytes = _load(home)
    plan = build_plan(model, json.loads(facts_bytes))
    files = render_all(plan, model)
    if args.dry_run:
        # Renders what apply would place on the host and touches nothing remote.
        write_build(files, home / "build")
        print(f"rendered {len(files)} files into {home / 'build'}:")
        for rel in files:
            print(f"  {rel}")
        return 0
    if args.close_lan and args.open_lan:
        raise NullBillError("--close-lan and --open-lan contradict each other")
    ctx = apply_context(
        home,
        (model, plan, files),
        close_lan=args.close_lan,
        open_lan=args.open_lan,
        full=args.full,
        remove_guests=args.remove_guests,
    )
    if args.confirm_lan:
        # Beside whatever else runs: the LAN opens again when it waits too long.
        confirm_lan(ctx)
        return 0
    with only_run(home, "apply"):
        for left in clear_work():
            print(f"removed {left}, which a stopped run left behind")
        # Changing LAN access is the host stage's work; it ends the LAN path,
        # so nothing runs after it in the same apply.
        run_apply(ctx, only="host" if args.close_lan or args.open_lan else args.stage)
        # What waited for the owner's yes may have come with this run: the
        # alert went on asking for it until the next night.
        nightly.write_metrics(ctx, home)
    return 0


def apply_context(home, built: tuple | None = None, **kw) -> Context:
    """An apply Context for this server: the plan from config.yaml and the
    latest probe, unless built gives (model, plan, files)."""
    if built is None:
        model, facts_bytes = _load(home)
        plan = build_plan(model, json.loads(facts_bytes))
        built = (model, plan, render_all(plan, model))
    model, plan, files = built
    configured = load_config(home / "config.yaml").get("target", {}).get("ssh")
    if not configured:
        raise NullBillError(f"{home / 'config.yaml'}: target.ssh is required for apply")
    target = reach_target(home, configured, plan)
    reach = SshReach(target, REPO_ROOT / ".ansible" / "collections")
    return Context(plan, model, home, target, reach, Secrets(Sops(home)), files, lan_host=split_target(configured)[1], run=ssh_run, **kw)


def checks(home, plan: dict, model: dict, target: str | None, lan_host: str | None, tailnet: Callable) -> list:
    """verify, each result printed as it comes."""
    # A close nobody confirmed in time: the host says whether it is still on.
    lan_state = lan.settle(home, lambda command: ssh_run(target, command)[1]) if target else lan.state(home)
    return run_verify(
        plan,
        model,
        target,
        ssh_run,
        lan_state=lan_state,
        lan_host=lan_host,
        say=lambda r: print(r.line(), flush=True),
        browser_root=home / browserca.DIR / "ca.crt",
        tailnet=tailnet,
        home=home,
    )


def verify_in(ctx: Context) -> list:
    """verify against the server a Context reaches."""
    return checks(ctx.home, ctx.plan, ctx.model, ctx.target, ctx.lan_host, lambda: tailscale.from_secrets(ctx.secrets.data))


def cmd_nightly(args: argparse.Namespace) -> int:
    from nullbill import nightly

    home = nullbill_home()
    if args.yes and args.part != "pins":
        raise NullBillError("--yes is for pins only")
    with only_run(home, f"nightly {args.part}"):
        for left in clear_work():
            print(f"removed {left}, which a stopped run left behind")
        night = nightly.Night(home, lambda: apply_context(home), verify_in, say=lambda line: print(line, flush=True))
        report = nightly.run(night, args.part, args.yes or None)
    return 1 if report.failed or report.rolled_back else 0


def reach_target(home, configured: str, plan: dict) -> str:
    """target.ssh, or the host's mgmt address once the LAN is closing or closed."""
    if lan.state(home) == lan.OPEN:
        return configured
    user, _ = split_target(configured)
    return f"{user}@{strip_notes(plan)['zones']['mgmt']['host_ip']}"


def cmd_verify(_args: argparse.Namespace) -> int:
    home = nullbill_home()
    model, facts_bytes = _load(home)
    config = load_config(home / "config.yaml")
    configured = config.get("target", {}).get("ssh")
    plan = build_plan(model, json.loads(facts_bytes))
    target = reach_target(home, configured, plan) if configured else None
    lan_host = split_target(configured)[1] if configured else None
    results = checks(home, plan, model, target, lan_host, lambda: tailscale.from_secrets(Secrets(Sops(home)).data))
    counts = {s: sum(r.status == s for r in results) for s in ("PASS", "FAIL", "SKIP", "DEGRADED")}
    print(", ".join(f"{n} {s}" for s, n in counts.items()))
    return 1 if counts["FAIL"] else 0


def cmd_status(_args: argparse.Namespace) -> int:
    from nullbill import status

    home = nullbill_home()

    def plan() -> dict:
        model, facts_bytes = _load(home)
        return build_plan(model, json.loads(facts_bytes))

    found = status.looks(home, lambda: probe_target(home), plan, ssh_run)
    return status.report(found, say=lambda line: print(line, flush=True))


def cmd_upgrade(args: argparse.Namespace) -> int:
    from nullbill.upgrade import upgrade

    home = nullbill_home()
    # It changes the code and the programs under a run, so not beside one.
    with only_run(home, "upgrade"):
        upgrade(REPO_ROOT, home, say=lambda line: print(line, flush=True), only_pins=args.only_pins, to=args.to)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from nullbill.web.server import serve

    serve(nullbill_home(), args.listen)
    return 0


def cmd_agent_tools(_args: argparse.Namespace) -> int:
    from nullbill.agenttools import serve

    return serve()


def _terminated(signum: int, _frame: object) -> None:
    # Python's own SIGTERM ends the process at once, skipping every finally:
    # a run stopped from the page left a playbook's vars file, with every
    # secret it passes, in /tmp. As SystemExit, the run cleans up and ends.
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def exit_on_sigterm():
    """SIGTERM as SystemExit(143) while the command runs."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = signal.signal(signal.SIGTERM, _terminated)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nullbill")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="read-only hardware probe of the target over SSH").set_defaults(func=cmd_probe)
    sub.add_parser("plan", help="size a commented plan from the latest probe and config.yaml").set_defaults(func=cmd_plan)
    stages = ", ".join(name for name, _ in STAGES)
    apply = sub.add_parser("apply", help=f"bring the host to the plan, stage by stage: {stages}")
    apply.add_argument("--dry-run", action="store_true", help="render into $NULLBILL_HOME/build, change nothing")
    apply.add_argument("--stage", choices=[name for name, _ in STAGES], help="run only this stage")
    apply.add_argument("--full", action="store_true", help="run every playbook, also where nothing it depends on changed")
    apply.add_argument(
        "--close-lan", action="store_true", help="close the LAN to 8006 and 22; reopens by itself unless confirmed over Tailscale"
    )
    apply.add_argument("--confirm-lan", action="store_true", help="keep the LAN closed: stop the timer that would reopen it")
    apply.add_argument("--open-lan", action="store_true", help="give the LAN access to 8006 and 22 again")
    apply.add_argument(
        "--remove-guests", action="store_true", help="delete the guests (and their disks) the last apply stopped before deleting"
    )
    apply.set_defaults(func=cmd_apply)
    verify = sub.add_parser("verify", help="probe allowed and denied flows from each zone and the LAN; exits 1 on FAIL")
    verify.set_defaults(func=cmd_verify)
    status = sub.add_parser("status", help="what works and what to put right first, in a few seconds; for when the page does not open")
    status.set_defaults(func=cmd_status)
    upgrade = sub.add_parser("upgrade", help="move this controller's NullBill to main's newest commit and restart the page")
    upgrade.add_argument("--only-pins", action="store_true", help="refuse an update that changes more than pinned versions (the nightly's)")
    upgrade.add_argument("--to", metavar="COMMIT", help="move to this commit of main's, not further")
    upgrade.set_defaults(func=cmd_upgrade)
    night = sub.add_parser("nightly", help="one part of the server's own nightly updates (the page starts them)")
    night.add_argument("part", choices=["pins", "host", "check", "reboot", "after-reboot"])
    night.add_argument("--yes", action="append", metavar="PIN", help="install this held or failed step (pins)")
    night.set_defaults(func=cmd_nightly)
    web = sub.add_parser("web", help="serve the setup and status page over HTTPS")
    web.add_argument("--listen", default="0.0.0.0:8443", help="address:port (default 0.0.0.0:8443)")
    web.set_defaults(func=cmd_web)
    tools = sub.add_parser("agent-tools", help="the page agent's tools as an MCP server on stdio (the page starts it)")
    tools.set_defaults(func=cmd_agent_tools)
    args = parser.parse_args(argv)
    # The page and the agent's tools are long-lived servers that end on
    # SIGTERM as before; the commands a job runs clean up first.
    terminating = contextlib.nullcontext() if args.command in ("web", "agent-tools") else exit_on_sigterm()
    try:
        refuse_on_pve_host()
        # This server's own pins (localpins.py), for every command that plans.
        if os.environ.get("NULLBILL_HOME"):
            use_local_pins(nullbill_home())
        with terminating:
            return args.func(args)
    except NullBillError as exc:
        for message in exc.messages:
            print(f"nullbill: {message}", file=sys.stderr)
        return 1
