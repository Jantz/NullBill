"""The server's way in, kept working by the host itself
(docs/adr/0024-lifeline.md).

Tailscale is the only way in once the owner closed the home network, and it
hangs on three machines: the vpn guest, the router it goes out through and
the host. In December 2026 the router lost its address and everything was
out of reach for five days, with the alerts stuck behind the same router.

host_baseline's nb-lifeline runs on the host, which has a connection of its
own. Every two minutes it asks the vpn guest whether Tailscale is connected
and whether the page or Proxmox answers through the router; while not, it
repairs in steps, tells the owner's phone, and after
tailnet.home_fallback_minutes opens the page and Proxmox's web page on the
home network until Tailscale is back (lan.opened_at_home). This module
renders its settings from the plan (apply's host stage) and holds verify's
checks of what it found.
"""

import ipaddress
import json
import time
from pathlib import Path

from nullbill import router, tailnet
from nullbill.probe import Runner
from nullbill.render import strip_notes
from nullbill.results import Result

COMMAND = "/usr/local/sbin/nb-lifeline"
OPEN_COMMAND = "nb-open-lan"
SETTINGS = "/etc/nullbill/lifeline.json"
TIMER = "nb-lifeline.timer"
# The timer runs every two minutes, and a tick that restarts guests takes some.
STALE_S = 15 * 60
PAGE_PORT = 8443
PROXMOX_PORT = 8006

WATCHING = "the host watches the server's way in"
LEGS = "the router has every card, address and service it needs"
AT_HOME = "the page and Proxmox are closed at home"
# tools/nullbill-lan-guard.nft, loaded by tools/setup-controller.
ONLY_PAGE = "the home network reaches nothing of NullBill's container but the page"
SHUT_PORTS = (22, 9100)
ROUTES = "Tailscale sends the server's addresses to the vpn guest"


def settings(plan_with_notes: dict, model: dict) -> dict:
    """What nb-lifeline needs of the plan."""
    plan = strip_notes(plan_with_notes)
    guests, mgmt = plan["guests"], plan["zones"]["mgmt"]
    out = {
        "base": model["network"]["base"],
        "home_after_min": model["tailnet"]["home_fallback_minutes"],
        "router": {
            "vmid": guests["router"]["vmid"],
            "uplink": router.UPLINK,
            "uplink_unit": router.UPLINK_UNIT.removesuffix(".service"),
            "legs": router.legs(plan),
            "units": list(router.UNITS),
        },
        "controller": {"vmid": guests["nullbill"]["vmid"], "ip": guests["nullbill"]["ip"], "port": PAGE_PORT},
    }
    if "vpn" in guests:
        reaches = {"page": [guests["nullbill"]["ip"], PAGE_PORT], "proxmox": [mgmt["host_ip"], PROXMOX_PORT]}
        out["vpn"] = {"vmid": guests["vpn"]["vmid"], "reaches": reaches, "routes": tailnet.routes(plan, model)}
    return out


def render(plan: dict, model: dict) -> str:
    return json.dumps(settings(plan, model), indent=2, sort_keys=True) + "\n"


# What verify runs on the host.
INSTALLED = f"test -x {COMMAND} || echo missing; systemctl is-active {TIMER}"
LOOK = f"{COMMAND} look --json"


def knock(home: str) -> str:
    """The container's ports at home that are to be shut, tried from the
    host, which has a leg on the same network."""
    tries = [f"timeout 3 bash -c '</dev/tcp/{home}/{port}' 2>/dev/null && echo open {port}" for port in SHUT_PORTS]
    return "; ".join([*tries, "true"])


def _look(target: str, run: Runner) -> tuple[dict | None, str]:
    rc, out, err = run(target, LOOK)
    if rc != 0:
        return None, (err or out).strip()[:200] or f"exit {rc}"
    try:
        return json.loads(out), ""
    except ValueError:
        return None, "it answered something else than JSON"


def check(target: str, run: Runner, now: float | None = None) -> list[Result]:
    """verify's checks. The look is made anew, so a router that lost a card
    since the last tick shows."""
    rc, out, _ = run(target, INSTALLED)
    if "missing" in out:
        return skipped("run setup once: the host gets this from its host stage")
    found, why = _look(target, run)
    if found is None:
        return [Result("FAIL", WATCHING, why), *[Result("SKIP", name, "the host could not look") for name in (LEGS, ONLY_PAGE)]]
    at, clock = found.get("at"), now if now is not None else time.time()
    if rc != 0:
        watching = Result("FAIL", WATCHING, f"{TIMER} does not run")
    elif at is not None and clock - at > STALE_S:
        watching = Result("FAIL", WATCHING, f"it last looked {round((clock - at) / 60)} minutes ago")
    else:
        watching = Result("PASS", WATCHING)
    results = [watching, _router(found.get("router") or {}), _only_page((found.get("page") or {}).get("home"), target, run)]
    if found.get("vpn"):
        results.append(_routes(found["vpn"]))
    if found.get("home"):
        results.append(Result("DEGRADED", AT_HOME, _why_open(found)))
    return results


def skipped(reason: str) -> list[Result]:
    return [Result("SKIP", name, reason) for name in (WATCHING, LEGS, ONLY_PAGE)]


def _only_page(address: str | None, target: str, run: Runner) -> Result:
    try:
        home = str(ipaddress.ip_address(address or ""))
    except ValueError:
        return Result("SKIP", ONLY_PAGE, "it has no address on the home network")
    _, out, _ = run(target, knock(home))
    answers = [line.split()[1] for line in out.splitlines() if line.startswith("open ")]
    if answers:
        return Result(
            "FAIL", ONLY_PAGE, f"port {' and '.join(answers)} answers there; press Update NullBill, or run tools/setup-controller in it"
        )
    return Result("PASS", ONLY_PAGE)


def _routes(seen: dict) -> Result:
    """The owner's devices find the page and every service through these
    routes; the vpn guest itself reaches them without, so nothing else here
    would notice that Tailscale dropped one."""
    if not seen.get("online"):
        return Result("SKIP", ROUTES, "it is not connected to Tailscale")
    if seen.get("unrouted"):
        what = f"not {', '.join(seen['unrouted'])}; run setup, and look at the vpn guest's routes under Machines in Tailscale"
        return Result("DEGRADED", ROUTES, what)
    return Result("PASS", ROUTES)


def _router(seen: dict) -> Result:
    if not seen.get("running"):
        return Result("FAIL", LEGS, "the router is off")
    if not seen.get("answers"):
        return Result("FAIL", LEGS, "its guest agent does not answer the host")
    if seen.get("faults"):
        return Result("FAIL", LEGS, "; ".join(seen["faults"]))
    return Result("PASS", LEGS)


def _why_open(found: dict) -> str:
    if found["home"].get("why") == "by hand":
        return f"opened by hand with {OPEN_COMMAND}; nb-lifeline close on the host ends it"
    return "the host opened them because Tailscale was down; they close by themselves once it has been back for ten minutes"


def script() -> Path:
    """The program itself, for the checks that call into it."""
    return Path(__file__).resolve().parents[2] / "ansible" / "roles" / "host_baseline" / "files" / "nb-lifeline"
