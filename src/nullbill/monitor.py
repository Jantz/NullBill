"""verify's look at monitoring itself (ansible/roles/monitoring): what
watches the server is watched by nothing on it but Healthchecks.io, when
the owner set that up. A Prometheus that lost its rules or a guest whose
node_exporter is gone looks from outside like a server with no alerts.

One program runs inside the monitoring guest and asks each part on
localhost; it prints what it found as JSON, which check() judges.
"""

import json
import shlex

from nullbill.probe import Runner
from nullbill.render import strip_notes
from nullbill.results import Result

GUEST = "monitoring"
PARTS = "Prometheus, Alertmanager, Loki and Grafana answer"
RULES = "Prometheus evaluates every alert rule"
TARGETS = "every machine answers monitoring"
RELAY = "alerts leave for the owner's phone"
LABELS = (PARTS, RULES, TARGETS, RELAY)

# The ports are the monitoring role's (defaults/main.yml); a test keeps them equal.
READY = {
    "Prometheus": "http://127.0.0.1:9090/-/ready",
    "Alertmanager": "http://127.0.0.1:9093/-/ready",
    "Loki": "http://127.0.0.1:3101/ready",
    "Grafana": "http://127.0.0.1:3001/api/health",
}
# Loki says "waiting for 15s after being ready" to whoever asks first after it
# started, and its 15 seconds begin with that ask, however long it has run.
# Nothing else asks, so each setup run that restarted it failed its checks.
ASK_FOR_S = 30
RELAY_PORT = 9097
# A machine counts as silent after three minutes: a guest or node_exporter
# that restarted a moment ago misses a scrape or two.
SILENT = 'max by (instance) (max_over_time(up{job=~"node|host"}[3m])) == 0'
UNDELIVERED = 'ALERTS{alertname="AlertsNotDelivered",alertstate="firing"}'

ASK = (
    f"""
READY = {READY!r}
ASK_FOR_S, RELAY_PORT = {ASK_FOR_S}, {RELAY_PORT}
SILENT = {SILENT!r}
UNDELIVERED = {UNDELIVERED!r}
"""
    """import json, socket, time, urllib.parse, urllib.request
direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def get(url):
    with direct.open(url, timeout=10) as answer:
        return answer.read()
def query(expr):
    found = json.loads(get("http://127.0.0.1:9090/api/v1/query?" + urllib.parse.urlencode({"query": expr})))
    return [r["metric"].get("instance", "?") for r in found["data"]["result"]]
out, silent, until = {}, READY, time.monotonic() + ASK_FOR_S
while True:
    said = {}
    for name in silent:
        try:
            get(READY[name])
        except Exception as e:
            said[name] = f"{name} ({e})"[:80]
    silent = said
    if not silent or time.monotonic() >= until:
        break
    time.sleep(5)
out["silent_parts"] = list(silent.values())
try:
    groups = json.loads(get("http://127.0.0.1:9090/api/v1/rules"))["data"]["groups"]
    rules = [r for g in groups for r in g["rules"]]
    out["rules"] = len(rules)
    out["bad_rules"] = [f"{r['name']} ({r.get('lastError', '')})"[:120] for r in rules if r.get("health") == "err"]
    out["silent"] = query(SILENT)
    out["undelivered"] = bool(query(UNDELIVERED))
except Exception as e:
    out["error"] = str(e)[:120]
try:
    socket.create_connection(("127.0.0.1", RELAY_PORT), 5).close()
    out["relay"] = True
except OSError as e:
    out["relay"] = False
print(json.dumps(out))
"""
)


def enabled(plan: dict) -> bool:
    return GUEST in plan["guests"]


def skipped(plan_with_notes: dict, reason: str) -> list[Result]:
    return [Result("SKIP", label, reason) for label in LABELS] if enabled(strip_notes(plan_with_notes)) else []


def command(plan: dict) -> str:
    return f"pct exec {plan['guests'][GUEST]['vmid']} -- python3 -I -c {shlex.quote(ASK)}"


def check(plan_with_notes: dict, target: str, run: Runner, off: dict[str, str] | None = None) -> list[Result]:
    """off: the guests that run on demand and are off, which answer nothing."""
    plan = strip_notes(plan_with_notes)
    if not enabled(plan):
        return []
    rc, out, err = run(target, command(plan))
    try:
        found = json.loads(out)
    except ValueError:
        return [Result("FAIL", PARTS, (err or out).strip()[:120] or f"exit {rc}"), *skipped(plan, "monitoring did not answer")[1:]]

    def judge(label: str, wrong: str, status: str = "FAIL") -> Result:
        return Result(status, label, wrong[:200]) if wrong else Result("PASS", label)

    results = [judge(PARTS, ", ".join(found["silent_parts"]))]
    if "error" in found:
        return [*results, *(Result("SKIP", label, f"Prometheus did not say: {found['error']}") for label in LABELS[1:])]
    silent = sorted(name for name in found["silent"] if name not in (off or {}))
    relay = "" if found["relay"] else "the relay to ntfy (nb-alert-relay) does not run"
    return [
        *results,
        judge(RULES, ", ".join(found["bad_rules"]) if found["rules"] else "it has none"),
        judge(TARGETS, ", ".join(silent)),
        judge(RELAY, relay) if relay else judge(RELAY, "the last ones could not be sent" if found["undelivered"] else "", "DEGRADED"),
    ]
