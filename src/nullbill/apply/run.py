"""The stages in their order, and running them (run_apply)."""

import time
from collections.abc import Callable

from nullbill import browserca, lan, release
from nullbill.apply.agents import foresee_agents, stage_agents
from nullbill.apply.certs import foresee_ca, stage_ca
from nullbill.apply.core import FULL_NEXT, ApplyError, Context, Step, _and, built_guests, end_hold, split_target
from nullbill.apply.debian import controller_release, stage_release
from nullbill.apply.forge import foresee_ci, foresee_forgejo, stage_ci, stage_forgejo
from nullbill.apply.guests import stage_tofu
from nullbill.apply.host import foresee_host, stage_host, stage_render
from nullbill.apply.network import (
    foresee_proxy,
    foresee_router,
    foresee_vpn,
    stage_proxy,
    stage_router,
    stage_tailnet,
    stage_vpn,
    tailnet_api,
)
from nullbill.apply.platform import (
    foresee_backups,
    foresee_logs,
    foresee_monitoring,
    foresee_postgres,
    foresee_updates,
    stage_backups,
    stage_logs,
    stage_monitoring,
    stage_postgres,
    stage_updates,
)
from nullbill.apply.workloads import (
    foresee_custom,
    foresee_desktop,
    foresee_files,
    foresee_games,
    foresee_inference,
    foresee_media,
    foresee_torrents,
    stage_custom,
    stage_desktop,
    stage_files,
    stage_games,
    stage_inference,
    stage_media,
    stage_torrents,
)
from nullbill.errors import NullBillError
from nullbill.verify import run_verify


def stage_verify(ctx: Context) -> None:
    lan_host = ctx.lan_host or split_target(ctx.target)[1]
    results = run_verify(
        ctx.plan,
        ctx.model,
        ctx.target,
        ctx.run,
        lan_state=lan.settle(ctx.home, lambda command: ctx.run(ctx.target, command)[1]),
        lan_host=lan_host,
        say=lambda r: ctx.say(r.line()),
        browser_root=ctx.home / browserca.DIR / "ca.crt",
        tailnet=lambda: tailnet_api(ctx),
        home=ctx.home,
    )
    failed = [r for r in results if r.status == "FAIL"]
    flag = ctx.home / FULL_NEXT
    if failed:
        flag.touch()
        ctx.say("verify: the next setup runs every step in full, not only what changed")
        raise ApplyError("verify", f"{len(failed)} checks failed")
    flag.unlink(missing_ok=True)


# Per stage, the playbook runs it makes, worked out from the plan, the
# choices, the saved secrets and files in NULLBILL_HOME alone: the page's
# preview (preview.py) calls these with a Reach that refuses, so none may ask
# the server anything or write a file. A stage's own code takes its inputs
# from the same builders, and tests/test_preview.py holds each stage to what
# its entry here says. None: the stage runs no playbook on a machine that
# keeps a mark.
FORESEEN: dict[str, Callable[[Context], list[Step]] | None] = {
    "render": None,
    "tailnet": None,
    "host": foresee_host,
    "tofu": None,
    "release": None,
    "router": foresee_router,
    "proxy": foresee_proxy,
    "updates": foresee_updates,
    "ca": foresee_ca,
    "postgres": foresee_postgres,
    "monitoring": foresee_monitoring,
    "forgejo": foresee_forgejo,
    "inference": foresee_inference,
    "files": foresee_files,
    "media": foresee_media,
    "torrents": foresee_torrents,
    "games": foresee_games,
    "desktop": foresee_desktop,
    "ci": foresee_ci,
    "agents": foresee_agents,
    "logs": foresee_logs,
    "backups": foresee_backups,
    "vpn": foresee_vpn,
    "custom": foresee_custom,
    "verify": None,
}


Stage = tuple[str, Callable[[Context], None]]
STAGE_MARK = "--- stage "
STAGE_TIME = "%Y-%m-%d %H:%M:%S"
STAGES: list[Stage] = [
    ("render", stage_render),
    ("tailnet", stage_tailnet),
    ("host", stage_host),
    ("tofu", stage_tofu),
    # Before any role runs in a guest: the roles are written for one release.
    ("release", stage_release),
    ("router", stage_router),
    ("proxy", stage_proxy),
    ("updates", stage_updates),
    ("ca", stage_ca),
    ("postgres", stage_postgres),
    ("monitoring", stage_monitoring),
    ("forgejo", stage_forgejo),
    ("inference", stage_inference),
    ("files", stage_files),
    ("media", stage_media),
    ("torrents", stage_torrents),
    ("games", stage_games),
    ("desktop", stage_desktop),
    ("ci", stage_ci),
    ("agents", stage_agents),
    ("logs", stage_logs),
    ("backups", stage_backups),
    ("vpn", stage_vpn),
    # Last before the checks: nothing of NullBill's own waits for a program it does not know.
    ("custom", stage_custom),
    ("verify", stage_verify),
]


# Stages a run of one stage may do whatever release the guests run.
BEFORE_RELEASE = ("render", "tailnet", "host", "tofu", "release", "verify")


def run_apply(ctx: Context, stages: list[Stage] = STAGES, only: str | set[str] | None = None, hold: bool = False) -> None:
    """only: one stage, or several (the nightly's own pins run the stages
    whose pins moved), each in apply's order. hold: leave the guests on
    demand that were started for it running, for the checks after it; the
    caller ends that (end_hold)."""
    names = [n for n, _ in stages]
    chosen = None if only is None else {only} if isinstance(only, str) else set(only)
    unknown = sorted((chosen or set()) - set(names))
    if unknown:
        raise NullBillError(f"unknown stage {unknown[0]!r}; stages are {', '.join(names)}")
    if chosen is not None and chosen - set(BEFORE_RELEASE):
        waiting = release.unknown(ctx.home, ctx.bare, ctx.model, built_guests(ctx.home, ctx.bare))
        if waiting:
            rel = ctx.model["images"]["release"]
            raise ApplyError(
                ", ".join(n for n in names if n in chosen),
                f"{_and(waiting)} {'was' if len(waiting) == 1 else 'were'} built before guests ran Debian {rel['version']}, "
                "which this stage's setup is written for. Run setup in full once, from Setup, Review and run: it upgrades them first",
            )
    try:
        for name, stage in stages:
            if chosen is None or name in chosen:
                # The page follows apply by these lines (nullbill/web/progress.py).
                print(f"{STAGE_MARK}{name}, {time.strftime(STAGE_TIME)}", flush=True)
                stage(ctx)
        if only is None and stages is STAGES:
            controller_release(ctx)
    finally:
        if not hold:
            end_hold(ctx)
