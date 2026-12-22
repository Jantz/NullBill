"""`nullbill status`: in a few seconds and a few lines, what of the server
works and what to do first. For the moment the page does not open: it runs
at the host's own screen (`pct exec <vmid> -- nullbill status`), changes
nothing, and reads on past whatever is broken. `nullbill verify` is the
thorough one, for a server that is up."""

import json
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

from nullbill import lan, power, router
from nullbill.errors import NullBillError
from nullbill.home import read_record
from nullbill.probe import Runner
from nullbill.render import strip_notes

SERVICE = "nullbill-web"
# A thin pool that is full stops every guest that writes to it.
FULL_PCT = 95
# One look at the host, each part under a line of its own.
HOST = "echo '== lxc'; pct list; echo '== vm'; qm list; echo '== storage'; pvesm status; echo '== root'; df -P /; true"
ROUTER = "ip -j -4 addr show; echo; systemctl list-units --failed --plain --no-legend --no-pager"
UPLINK_GONE = "the router has no address on your home network, so nothing in it reaches the internet, Tailscale included"


@dataclass(frozen=True)
class Look:
    ok: bool | None  # None: nothing to say either way
    text: str
    todo: str = ""

    def lines(self) -> list[str]:
        mark = {True: "ok", False: "BAD", None: "-"}[self.ok]
        return [f"{mark:<4} {self.text}"] + ([f"     {self.todo}"] if self.todo else [])


def sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith("== "):
            out[line[3:].strip()] = []
        elif out:
            out[next(reversed(out))].append(line)
    return out


def local(argv: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return done.returncode, done.stdout


def page(run: Callable[[list[str]], tuple[int, str]]) -> Look:
    _, said = run(["systemctl", "is-active", SERVICE])
    said = said.strip()
    if said == "active":
        return Look(True, "the page runs in this container, on port 8443")
    if not said:
        return Look(None, "this machine runs no page")
    return Look(False, f"the page does not run ({said})", f"Start it: systemctl restart {SERVICE} (its log: journalctl -u {SERVICE})")


def ways_in(home: Path) -> Look:
    try:
        closed = lan.state(home) == lan.CLOSED
    except (OSError, ValueError, KeyError) as exc:
        return Look(None, f"who may open the page is not known: {lan.FILE} cannot be read ({type(exc).__name__})")
    if closed:
        return Look(None, "your home network is closed to the page and to Proxmox: both open over Tailscale alone")
    return Look(None, "the page and Proxmox open from your home network")


def last_run(home: Path) -> Look:
    from nullbill.web.server import App

    app = App(home / "web")
    app.load_jobs()
    runs = [r for r in app.runs(limit=200) if r["action"] in ("apply", "remove-guests")]
    if not runs:
        return Look(None, "no setup run yet")
    last = runs[0]
    what = f"setup's {last['only']['name']} stage" if last["only"] else "setup"
    at = time.strftime("%d %b %H:%M", time.localtime(last["started"]))
    if last["state"] == "running":
        return Look(None, f"{what} runs now, since {at}")
    if last["stopped"]:
        return Look(False, f"{what} of {at} was stopped before it ended", "Run setup again; it goes on from there")
    if last["state"] == "failed":
        return Look(False, f"{what} of {at} failed{': ' + last['where'] if last['where'] else ''}", "Its page under Activity says why")
    return Look(True, f"{what} of {at} finished")


def storage(found: dict[str, list[str]]) -> Iterator[Look]:
    for line in found.get("storage", [])[1:]:
        fields = line.split()
        if len(fields) < 7:
            continue
        name, state, used = fields[0], fields[2], fields[6].rstrip("%")
        if state == "inactive":
            yield Look(False, f"Proxmox's storage {name} is not there", "A disk that is unplugged or failing, or a server that is off")
        elif used.replace(".", "", 1).isdigit() and float(used) >= FULL_PCT:
            yield Look(False, f"Proxmox's storage {name} is {used}% full; guests on it stop when it is full", "Free room on it first")
    for line in found.get("root", [])[1:]:
        fields = line.split()
        if len(fields) >= 5 and fields[4].rstrip("%").isdigit() and int(fields[4].rstrip("%")) >= FULL_PCT:
            yield Look(False, f"the host's own disk is {fields[4]} full", "Usually old ISO images and backups under /var/lib/vz")


def guests(plan: dict, found: dict[str, list[str]], off: dict[str, str]) -> Iterator[Look]:
    """Whether each guest that should always run does."""
    states = {f[0]: f[1] for line in found.get("lxc", [])[1:] if len(f := line.split()) >= 2}
    states |= {f[0]: f[2] for line in found.get("vm", [])[1:] if len(f := line.split()) >= 3}
    demand = power.on_demand(plan)
    want = {n: g for n, g in plan["guests"].items() if g["kind"] != "vm-pool" and n not in demand and n not in off}
    missing = [n for n, g in want.items() if str(g["vmid"]) not in states]
    if len(missing) == len([n for n in want if n != "nullbill"]):
        yield Look(None, "no guest is on the server yet; setup makes them")
        return
    down = [n for n, g in want.items() if states.get(str(g["vmid"]), "running") != "running"]
    for name in down:
        guest = want[name]
        tool = "pct" if guest["kind"] == "lxc" else "qm"
        yield Look(False, f"{name} is {states[str(guest['vmid'])]}", f"Start it on the host: {tool} start {guest['vmid']}")
    if missing:
        yield Look(None, f"not made yet: {', '.join(sorted(missing))}")
    if not down:
        yield Look(True, f"all {len(want) - len(missing)} guests that always run do")


def the_router(plan: dict, target: str, run: Runner) -> Iterator[Look]:
    vmid = plan["guests"]["router"]["vmid"]
    rc, out, err = run(target, f"qm guest exec {vmid} --timeout 15 -- sh -c {shlex.quote(ROUTER)}")
    again = f"Restart it on the host: qm reboot {vmid}"
    try:
        text = json.loads(out)["out-data"] if rc == 0 else ""
        links, _, failed = text.partition("\n")
        addresses = {i["ifname"]: [a["local"] for a in i.get("addr_info", [])] for i in json.loads(links)}
    except (ValueError, KeyError, TypeError):
        said = (err.strip() or "it says nothing").splitlines()[0][:120]
        yield Look(False, f"the router does not answer the host ({said})", again)
        return
    if not addresses.get(router.UPLINK):
        yield Look(False, UPLINK_GONE, f"{again}. If that does not help, your home router gives it no address")
    if gone := [z for z in plan["zones"] if not addresses.get(router._iface(z))]:
        yield Look(False, f"the router is not in {', '.join(gone)}, so guests there reach nothing", "Run setup, which connects it")
    units = [line.split()[0] for line in failed.splitlines() if line.strip()]
    if units:
        yield Look(False, f"failed on the router: {', '.join(units)}", again)
    if addresses.get(router.UPLINK) and not gone and not units:
        yield Look(True, "the router is on your home network and in every zone")


def tailscale(plan: dict, target: str, run: Runner) -> Look:
    vmid = plan["guests"]["vpn"]["vmid"]
    rc, out, err = run(target, f"pct exec {vmid} -- tailscale status --json --peers=false")
    try:
        found = json.loads(out)
        state, online = found["BackendState"], bool((found.get("Self") or {}).get("Online"))
    except (ValueError, KeyError, TypeError):
        said = (err.strip() or f"exit {rc}")[:120]
        return Look(False, f"Tailscale does not answer in the vpn guest ({said})", f"Restart it on the host: pct reboot {vmid}")
    if state == "NeedsLogin":
        return Look(False, "Tailscale has signed this server out", "Paste a new auth key on the page (Access, Tailscale) and run setup")
    if state != "Running" or not online:
        todo = "It connects by itself once the router and the internet work"
        return Look(False, "the server is not connected to Tailscale", todo)
    return Look(True, "the server is connected to Tailscale")


def known_plan(home: Path, plan: Callable[[], dict]) -> tuple[dict | None, Look | None]:
    """The plan of the saved choices, or the last one written when they no
    longer plan, with what is wrong with them."""
    if not (home / "config.yaml").exists():
        return None, Look(None, "nothing is chosen yet; the page's setup guide starts with it")
    try:
        return strip_notes(plan()), None
    except NullBillError as exc:
        bad = Look(False, "the saved choices cannot be set up: " + "; ".join(exc.messages), "Correct them under Setup, What to run")
    try:
        old = yaml.safe_load((home / "plan.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return None, bad
    return (old if isinstance(old, dict) and "guests" in old else None), bad


def host_address(home: Path, planned: dict | None, target: Callable[[], str]) -> str:
    """The host as config.yaml has it, or, with a config.yaml that cannot be
    read, as install.sh or the last plan wrote it down."""
    try:
        return target()
    except NullBillError:
        if planned and lan.state(home) != lan.OPEN:
            return f"root@{planned['zones']['mgmt']['host_ip']}"
        found = read_record(home / "install.json").get("host")
        if not found:
            raise
        return f"root@{found}"


def looks(home: Path, target: Callable[[], str], plan: Callable[[], dict], run: Runner, here=local) -> Iterator[Look]:
    """Each thing in the order one depends on the next, so the first that is
    wrong is the one to put right."""
    yield page(here)
    yield ways_in(home)
    yield last_run(home)
    planned, bad = known_plan(home, plan)
    if bad:
        yield bad
    try:
        host = host_address(home, planned, target)
    except (NullBillError, OSError, ValueError, KeyError) as exc:
        yield Look(False, f"where the host is, is not known: {exc}")
        return
    rc, out, err = run(host, HOST)
    if rc != 0:
        said = (err.strip() or f"exit {rc}").splitlines()[-1][:160]
        yield Look(False, f"the host does not answer this container over SSH: {said}", f"Try it: ssh {host} true")
        return
    yield Look(True, "the host answers")
    found = sections(out)
    yield from storage(found)
    if planned is None:
        return
    powered = power.status(host, run)
    made = [line.split()[0] for part in ("lxc", "vm") for line in found.get(part, [])[1:] if line.split()]
    yield from guests(planned, found, power.off_guests(powered))
    if str(planned["guests"]["router"]["vmid"]) in made:
        yield from the_router(planned, host, run)
    if str(planned["guests"]["vpn"]["vmid"]) in made:
        yield tailscale(planned, host, run)


def report(found: Iterator[Look], say: Callable[[str], None]) -> int:
    first = None
    for look in found:
        for line in look.lines():
            say(line)
        first = first or (look if look.ok is False else None)
    say("")
    if first is None:
        say("Nothing is wrong that this can see. `nullbill verify` checks everything, in a few minutes.")
        return 0
    say(f"Put this right first: {first.text}.")
    return 1
