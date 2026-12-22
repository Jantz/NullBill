"""The page against stand-ins, in a named state, for looking at it in a
browser: `tools/page-demo/serve.py healthy` serves https://127.0.0.1:8443
and prints the session cookie a browser needs (README.md beside this file).

Nothing here reaches a server. `nullbill` is fake_nullbill.py, Prometheus
and the host answer from this file, the secrets stay in memory and the
home is a temporary folder that goes when the process ends.
"""

import argparse
import contextlib
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import yaml  # noqa: E402
from conftest import direct_answers, portmap_state, tailscale_peer  # noqa: E402
from fixturedata import fixture_config, games_config, torrents_config  # noqa: E402

from nullbill import backups, direct, lan, lifeline, localpins, pins, power  # noqa: E402
from nullbill.web import backupview, chat, demand, usage  # noqa: E402
from nullbill.web import server as web  # noqa: E402

PASSWORD = "correct horse battery"
OWNER = "owner-a@example.internal"
STATES = ("first", "fresh", "planned", "running", "failed", "healthy", "degraded", "changed", "unreachable")
# Alerts as the monitoring role's rules word them.
ALERTS = [
    ("BackupTooOld", "page", "forgejo", "forgejo has no backup newer than 26 h; open Backups for when each guest was last backed up"),
    ("DiskAlmostFull", "warn", "monitoring", "/ on monitoring is over 85% full; ask the agent what takes the room"),
    ("RebootRequired", "warn", "pve", "pve needs a restart for an update; restart it from Proxmox when nothing runs"),
]
CHECKS = [
    ["DEGRADED", "backups share a disk with the guests", "a disk failure takes both; give backups a disk of their own on the Backups page"],
    ["DEGRADED", "the agent has no root on the PVE host", "the owner's switch is on (Agent, Settings)"],
    ["SKIP", "devices on mobile data reach the vpn guest directly", "no device away from home answered; open the page on mobile data"],
    ["SKIP", "windows-dev answers on RDP", "Windows is not installed yet"],
]


class Codec:
    """The secrets as plain JSON in the demo's home, where fake_nullbill.py
    reads and writes them too."""

    def __init__(self, home: Path):
        self.path = home / "demo-secrets.json"

    def load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data))

    alone = staticmethod(contextlib.nullcontext)


# Something that happened, with nothing to settle: a rule's label says so.
NEWS = (
    "HostStarted",
    "warn",
    "pve",
    "The PVE host started 12m ago, after a power cut or a reboot; nothing to do unless a service stays down",
)


class Server:
    """Prometheus and the host, as a built server answers them."""

    def __init__(self, app: web.App, state: str):
        self.app, self.state = app, state
        self.on = {"media": True, "agents": False}

    def plan(self) -> dict:
        return self.app.saved_plan()

    def fired(self, now: float) -> list[dict]:
        """A week of ALERTS: what fires now, and two that came and went."""

        def series(name: str, severity: str, instance: str, *runs: tuple[float, float]) -> dict:
            values = [[now - start * 3600 + s, "1"] for start, hours in runs for s in range(0, int(hours * 3600) + 1, 300)]
            return {"metric": {"alertname": name, "severity": severity, "instance": instance}, "values": values}

        past = [
            series("TargetDown", "page", "forgejo", (120, 0.4), (76, 0.2), (30.5, 1.3)),
            series("HostMemoryLow", "warn", "pve", (52, 3)),
        ]
        return past + (
            [series(n, s, i, (hours, hours)) for hours, (n, s, i, _) in zip((9, 27, 14), ALERTS, strict=True)]
            if self.state == "degraded"
            else []
        )

    def prometheus(self, url: str) -> dict:
        if self.state == "unreachable":
            raise OSError("[Errno 113] No route to host")
        plan, now = self.plan(), time.time()
        if url.endswith("/alerts"):
            firing = {"degraded": ALERTS, "changed": [NEWS]}.get(self.state, [])
            return {
                "data": {
                    "alerts": [
                        {
                            "state": "firing",
                            "labels": {"alertname": n, "severity": s, "instance": i}
                            | ({"event": "yes"} if (n, s, i, text) == NEWS else {}),
                            "annotations": {"summary": text},
                        }
                        for n, s, i, text in firing
                    ]
                }
            }
        if "/query_range?" in url:
            return {"data": {"result": self.fired(now)}}
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]

        def row(value: object, **labels: str) -> dict:
            return {"metric": labels, "value": [now, str(value)]}

        guests = backups.guests(plan) if plan.get("backups", {}).get("status") not in (None, "disabled") else {}
        late = "forgejo" if self.state == "degraded" else None
        saved = {
            "listed": [row(1)],
            "last": [row(now - (30 if n == late else 5) * 3600, vmid=str(g["vmid"]), guest=n) for n, g in guests.items()],
            "exists": [row(1, vmid=str(g["vmid"]), guest=n) for n, g in guests.items()],
            "restore_ok": [row(1, vmid="2017", guest="forgejo")],
            "restore_at": [row(now - 4 * 3600, vmid="2017", guest="forgejo")],
            "restore_backup": [row(now - 5 * 3600, vmid="2017", guest="forgejo")],
            "store": [row(64 << 30, kind="size"), row((52 if self.state == "degraded" else 9) << 30, kind="used")],
            "read": [row(now - 600)],
        }
        for name, expr in backupview.QUERIES.items():
            if expr == query:
                return {"data": {"result": saved[name] if guests else []}}
        busy = self.state == "degraded"
        gib, held = 1 << 30, {n: g.get("memory_mib", 1024) << 20 for n, g in plan.get("guests", {}).items()}
        name = "node_memory_MemTotal_bytes", "node_memory_MemAvailable_bytes", "node_filesystem_size_bytes", "node_filesystem_avail_bytes"
        used = {
            "cpu": [row(0.62 if busy else 0.09, job="host")],
            "cpu_peak": [row(0.97 if busy else 0.71, job="host")],
            "memory_peak": [row(0.95 if busy else 0.74, instance="pve")],
            "memory": [
                row(31.2 * gib, __name__=name[0], job="host", instance="pve"),
                row((2.4 if busy else 11.8) * gib, __name__=name[1], job="host", instance="pve"),
                *(row(size, __name__=name[0], job="node", instance=n) for n, size in held.items()),
                *(
                    row(size * (0.25 + 0.6 * (i % 5) / 5), __name__=name[1], job="node", instance=n)
                    for i, (n, size) in enumerate(held.items())
                ),
            ],
            "disk": [
                *(row(g.get("disk_gib", 8) * gib, __name__=name[2], instance=n) for n, g in plan.get("guests", {}).items()),
                *(row(g.get("disk_gib", 8) * gib * 0.7, __name__=name[3], instance=n) for n, g in plan.get("guests", {}).items()),
            ],
            "storage": [
                row(394 * gib, storage="local-lvm", kind="size"),
                row((361 if busy else 148) * gib, storage="local-lvm", kind="used"),
            ],
        }
        for key, expr in usage.QUERIES.items():
            if expr == query:
                return {"data": {"result": used[key]}}
        off = [n for g in self.groups() if g["state"] == "off" for n in (m["name"] for m in g["guests"])]
        down = ["forgejo"] if self.state == "degraded" else []
        answers = {
            web.MACHINES: [row(0 if n in down else 1, instance=n) for n in ["pve", *plan.get("guests", {})]],
            'nb_power_guest_off{job="host"} == 1': [row(1, guest=n) for n in off],
            "node_reboot_required == 1": [row(1, instance="pve")] if self.state == "degraded" else [],
            'sum by (instance) (apt_upgrades_pending{origin=~".*-security.*"}) > 0': [row(3, instance="router")] if down else [],
        }
        return {"data": {"result": answers.get(query, [])}}

    def groups(self) -> list[dict]:
        """What nb-power says of each workload the plan runs on demand."""
        plan = self.plan()
        out = []
        for g in (demand.rules(plan) or {}).get("groups", []):
            on = self.on.get(g["name"], False)
            guests = [
                {"name": n, "kind": plan["guests"][n]["kind"], "vmid": plan["guests"][n]["vmid"], "state": "running" if on else "stopped"}
                for n in g["guests"]
            ]
            used = {"busy": ["playing on 1 device"], "idle_s": 0, "keep": False, "asks": False, "setup": False} if on else {}
            out.append({**g, "state": "on" if on else "off", "guests": guests} | used)
        return out

    def way_in(self) -> dict:
        """nb-lifeline's answer: up, or down for 40 minutes and open at home."""
        now = int(time.time())
        found = {"at": now - 50, "up": True, "watching": True, "down_s": 0, "cause": None, "held": None, "tried": [], "home": None}
        found |= {"router": {"running": True, "answers": True, "faults": []}, "vpn": {}, "page": {}}
        found["events"] = [{"at": now - 90000, "text": "the way in is back after 6 minutes"}]
        if self.state == "degraded":
            tried = ["restarted Tailscale", "restarted the router's network"]
            found |= {"up": False, "down_s": 2400, "cause": "the vpn guest cannot connect to Tailscale", "tried": tried}
            found["home"] = {"since": now - 600, "why": "tailscale", "proxmox": "192.0.2.10"}
            found["events"].append({"at": now - 600, "text": "NullBill: open on your home network for now"})
        return found

    def host(self, target: str, command: str) -> tuple[int, str, str]:
        if self.state == "unreachable":
            return 255, "", "ssh: connect to host 192.0.2.10 port 22: No route to host"
        plan = self.plan()
        if command == f"{power.COMMAND} status --json":
            groups, now = self.groups(), int(time.time())
            used = sum(g["memory_mib"] for g in groups if g["state"] == "on")
            room = (demand.rules(plan) or {}).get("headroom_mib", 0)
            status = {"now": now, "ticked": now - 20, "headroom_mib": room, "used_mib": used, "free_mib": room - used, "setup": False}
            events = [{"at": now - 1500, "group": "media", "what": "started", "why": "by the page"}]
            return 0, json.dumps(status | {"groups": groups, "events": events}), ""
        if command.startswith(power.COMMAND):
            words = command.split()
            if len(words) > 2 and words[1] in ("start", "stop"):
                self.on[words[2]] = words[1] == "start"
            return 0, json.dumps({"ok": True}), ""
        if command == f"{lifeline.COMMAND} status --json":
            return 0, json.dumps(self.way_in()), ""
        peers = [
            tailscale_peer("phone", cur_addr="198.51.100.23:41641"),
            tailscale_peer("laptop", cur_addr="192.168.1.20:41641"),
            tailscale_peer("tablet", online=False),
        ]
        if self.state == "degraded":
            peers = [tailscale_peer("phone"), tailscale_peer("laptop", cur_addr="192.168.1.20:41641")]
        try:
            # A minute before the stand-in router's own clock (conftest.ROUTER_CLOCK).
            state = portmap_state()
            answers = direct_answers(plan, state=state, peers=peers, pongs={"phone": "DERP(fra)"})
        except (KeyError, StopIteration):
            answers = {}
        if command in answers:
            return 0, answers[command], ""
        return 0, "", ""


def write_config(home: Path, config: dict) -> None:
    config = {**config, "target": {"ssh": "root@192.0.2.10"}}
    (home / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))


def rich_config() -> dict:
    """The large class with a kept disk, Jellyfin, the download client and
    every game: most of what the page can show."""
    games, torrents = games_config(), torrents_config("home")
    workloads = [*torrents["intent"]["workloads"], *(w for w in games["intent"]["workloads"] if w not in torrents["intent"]["workloads"])]
    config = {**torrents, "intent": {**torrents["intent"], "workloads": workloads}, "people": games["people"], "games": games["games"]}
    config["power"] = {"media": {"run": "on-demand", "stop": "auto", "idle_minutes": 30}, "agents": {"run": "on-demand"}}
    return config


def demo(home: Path, **how: object) -> None:
    (home / "demo.json").write_text(json.dumps(how))


def run(app: web.App, action: str, wait: bool = True, **more: object) -> web.Job:
    # As the page does before a run: the plan of the saved choices is written down.
    app.plan()
    job = app.start(action, **more)
    while wait and job.state() == "running":
        time.sleep(0.05)
    return job


def last_night(app: web.App, state: str) -> None:
    """Versions the server took by itself, and on a degraded one a big step
    that waits for the owner and one that failed and was put back."""
    table, now, night = pins.table(), localpins.checkout(), time.time() - 6 * 3600
    report: dict = {"installed": [], "rolled_back": [], "waits": []}

    def newer(name: str, big: bool = False) -> tuple[str, list]:
        first, *rest = pins.numbers(now[name])[:3]
        version = f"{first + 1}.0.0" if big else ".".join(map(str, [first, *rest[:-1], rest[-1] + 1]))
        return version, [(table[name]["file"], table[name]["key"], version)]

    for name in ("grafana", "tailscale"):
        version, edits = newer(name)
        localpins.mark_installed(app.home, name, edits, version)
        report["installed"].append(f"{table[name]['title']} {version}")
    if state == "degraded":
        version, edits = newer("forgejo", big=True)
        localpins.mark_waiting(app.home, "forgejo", edits, version)
        report["waits"].append(f"Forgejo {version}: a big jump")
        version, edits = newer("loki")
        localpins.mark_failed(app.home, "loki", version, "monitoring: Loki did not answer on port 3100 within 60 seconds", None, edits)
        report["rolled_back"].append(f"Loki {version}")
    text = "\n".join(line for lines in report.values() for line in lines)
    record = {"enabled": True, "step": "done", "day": time.strftime("%Y-%m-%d", time.localtime(night)), "report": report}
    record["ended"] = {"at": night, "how": "waits" if report["waits"] else "installed", "text": text}
    (app.home / web.NIGHTLY).write_text(json.dumps(record))


def prepare(app: web.App, home: Path, state: str) -> None:
    """Brings the page to the state, by the calls the page itself makes."""
    demo(home)
    if state == "first":
        return
    app.set_password(PASSWORD, app.code_file.read_text().strip())
    if state == "fresh":
        return
    run(app, "probe")
    write_config(home, rich_config() if state != "planned" else fixture_config("large"))
    if state == "planned":
        return
    agent_past(app)
    codec = Codec(home)
    owned = {"claude_oauth_token": "sk-ant-oat-notarealtoken", "tailscale_auth_key": "tskey-auth-notarealkey"}
    owned |= {"tailscale_client_id": "democlientid", "tailscale_client_secret": "tskey-client-notarealsecret"}
    codec.save(codec.load() | owned)
    if state == "failed":
        demo(home, fail={"stage": "forgejo", "output": "apt-403.txt", "message": "forgejo.yml failed on forgejo (exit 2)"})
        run(app, "apply")
        return
    if state == "running":
        demo(home, pace=6)
        run(app, "apply", wait=False)
        return
    demo(home, checks=CHECKS if state == "degraded" else CHECKS[2:])
    run(app, "apply")
    if not (home / direct.STATE).exists():
        app.path()
    last_night(app, state)
    if state == "changed":
        time.sleep(1.1)
        config = yaml.safe_load((home / "config.yaml").read_text())
        config["intent"]["workloads"] = [w for w in config["intent"]["workloads"] if w != "terraria"]
        write_config(home, config)
    if state == "degraded":
        lan.write(home, state=lan.CLOSED)
        app.home_mark = home / "home-open"
        app.home_mark.write_text(json.dumps({"since": time.time() - 600, "until": time.time() + 86400, "why": "tailscale"}))
        demo(home, checks=[*CHECKS, ["FAIL", "forgejo answers on its ports", "nothing answers on 443"]])
        run(app, "verify")


def agent_past(app: web.App) -> None:
    """What the agent did and remembers, for its log and its notes."""
    app.chat.save_notes("- The games are for the weekend; ask before stopping them.\n- Backups go to the USB disk on the shelf.\n")
    log = app.chat.audit
    log(action="settings", by="owner", mode="manual", auto_fix=True, model="default", effort="default")
    looked = "systemctl status jellyfin --no-pager"
    log(action="run", by="agent", kind="command", what="Look at Jellyfin", tier="read", command=looked, where="jellyfin")
    log(action="ran", where="jellyfin", rc=3, seconds=0.4, sha256=chat.short_digest(looked))
    log(action="ask-owner", by="agent", tier="change", what="Restart Jellyfin")
    log(action="approve", by="owner", what="Restart Jellyfin")
    again = "systemctl restart jellyfin"
    log(action="run", by="owner", kind="command", what="Restart Jellyfin", tier="change", command=again, where="jellyfin")
    log(action="ran", where="jellyfin", rc=0, seconds=2.1, sha256=chat.short_digest(again))
    log(action="metrics", by="agent", query="node_filesystem_avail_bytes")
    log(
        action="refused",
        by="agent",
        tier="blocked",
        what="Run on Proxmox",
        command="wipefs -a /dev/sdb",
        where="host",
        reason="erases a disk",
    )


def build(folder: Path, state: str) -> web.App:
    """The page's App over a new home in folder, brought to the state."""
    home = folder / "home"
    home.mkdir(mode=0o700)
    os.environ["NULLBILL_HOME"] = str(home)
    (home / "install.json").write_text(json.dumps({"host": "192.0.2.10", "node": "pve", "vmid": 2002}))
    app = web.App(
        home,
        command=[sys.executable, str(HERE / "fake_nullbill.py")],
        codec=Codec,
        send=lambda *a, **k: None,
        agent_command=[sys.executable, str(HERE / "fake_agent.py")],
        agent_user=None,
        agent_home=folder / "agent-home",
        tools_socket=folder / "s" / "tools.sock",
    )
    server = Server(app, state)
    app.fetch = server.prometheus
    app.host_run = app.host_act = app.host_long = server.host
    app.ensure_setup_code()
    prepare(app, home, state)
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("state", choices=STATES)
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="nb-page-demo-") as folder:
        # The page's files as they are now, so an edit shows with a reload.
        web.static_file = web.static_file.__wrapped__
        web.shell = web.shell.__wrapped__
        app = build(Path(folder), args.state)
        tools = web.serve_tools(app)
        site, _ = web.make_server(app, ("127.0.0.1", args.port), *web.ensure_certificate(app.home))
        threading.Thread(target=site.serve_forever, daemon=True).start()
        token = app.login(PASSWORD) if args.state != "first" else None
        print(f"https://127.0.0.1:{args.port}/  state: {args.state}", flush=True)
        if token:
            print(f"cookie: nb_session={token}", flush=True)
        else:
            print(f"setup code: {app.code_file.read_text().strip()}", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            site.shutdown()
            tools.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
