"""verify's look at monitoring itself (nullbill/monitor.py)."""

import http.server
import json
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest
import yaml
from conftest import fixture_config

from nullbill import monitor
from nullbill.model import build_model
from nullbill.plan import build_plan

ROLE = Path(__file__).parents[1] / "ansible/roles/monitoring"
GOOD = {"silent_parts": [], "rules": 44, "bad_rules": [], "silent": [], "undelivered": False, "relay": True}


@pytest.fixture
def plan(facts):
    return build_plan(build_model(fixture_config("mid")), facts("mid"))


def judged(plan, found, off=None, rc=0, err=""):
    out = json.dumps(GOOD | found) if isinstance(found, dict) else found
    return {r.name: (r.status, r.detail) for r in monitor.check(plan, "root@pve.internal", lambda t, c: (rc, out, err), off)}


def test_ports_are_the_roles():
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert monitor.READY["Loki"] == f"http://127.0.0.1:{defaults['monitoring_loki_internal_port']}/ready"
    assert monitor.READY["Grafana"] == f"http://127.0.0.1:{defaults['monitoring_grafana_internal_port']}/api/health"
    assert defaults["monitoring_relay_port"] == monitor.RELAY_PORT
    assert "AlertsNotDelivered" in (ROLE / "files/nullbill.rules.yml").read_text()


def test_each_part_is_judged(plan):
    assert {s for s, _ in judged(plan, {}).values()} == {"PASS"}
    assert judged(plan, {"silent_parts": ["Loki (refused)"]})[monitor.PARTS] == ("FAIL", "Loki (refused)")
    assert judged(plan, {"rules": 0})[monitor.RULES] == ("FAIL", "it has none")
    assert judged(plan, {"bad_rules": ["DiskFailing (many-to-many)"]})[monitor.RULES] == ("FAIL", "DiskFailing (many-to-many)")
    assert judged(plan, {"relay": False})[monitor.RELAY][0] == "FAIL"
    assert judged(plan, {"undelivered": True})[monitor.RELAY][0] == "DEGRADED"


def test_a_guest_that_is_off_on_purpose_is_not_silent(plan):
    silent = {"silent": ["forgejo", "windows-dev"]}
    assert judged(plan, silent, off={"windows-dev": "Windows desktop"})[monitor.TARGETS] == ("FAIL", "forgejo")
    assert judged(plan, {"silent": ["windows-dev"]}, off={"windows-dev": "Windows desktop"})[monitor.TARGETS][0] == "PASS"


def test_no_answer_fails_once_and_skips_the_rest(plan):
    found = judged(plan, "", rc=255, err="container 2012 not running")
    assert found[monitor.PARTS] == ("FAIL", "container 2012 not running")
    assert {found[label][0] for label in monitor.LABELS[1:]} == {"SKIP"}
    found = judged(plan, {"silent_parts": ["Prometheus (refused)"], "error": "refused"})
    assert found[monitor.PARTS][0] == "FAIL" and {found[label][0] for label in monitor.LABELS[1:]} == {"SKIP"}


@pytest.mark.parametrize("starting", [True, False])
def test_what_runs_in_the_guest_reads_the_real_answers(starting):
    """The program itself, against stand-ins on ports of their own. Loki
    refuses the first ask after it started, however long ago that was."""
    asked = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            expr = urllib.parse.parse_qs(url.query).get("query", [""])[0]
            asked.append(expr or url.path)
            if url.path == "/loki-ready" and not (starting and asked.count("/loki-ready") > 1):
                self.send_error(503)
                return
            bad = {"name": "DiskFailing", "health": "err", "lastError": "many-to-many"}
            silent = [{"metric": {"instance": "forgejo"}, "value": [0, "0"]}]
            body = {
                "/api/v1/rules": {"data": {"groups": [{"rules": [{"name": "Watchdog", "health": "ok"}, bad]}]}},
                "/api/v1/query": {"data": {"result": silent if expr == monitor.SILENT else []}},
            }.get(url.path, {})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    port = server.server_address[1]
    try:
        program = monitor.ASK.replace("127.0.0.1:3101/ready", f"127.0.0.1:{port}/loki-ready")
        for old in (9090, 9093, 3001):
            program = program.replace(f"127.0.0.1:{old}", f"127.0.0.1:{port}")
        program = program.replace(str(monitor.RELAY_PORT), str(port))
        program = program.replace(f"ASK_FOR_S, RELAY_PORT = {monitor.ASK_FOR_S}", "ASK_FOR_S, RELAY_PORT = 0.2").replace(
            "sleep(5)", "sleep(0.05)"
        )
        done = subprocess.run([sys.executable, "-I", "-c", program], capture_output=True, text=True, check=True, timeout=30)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert json.loads(done.stdout) == {
        "silent_parts": [] if starting else ["Loki (HTTP Error 503: Service Unavailable)"],
        "rules": 2,
        "bad_rules": ["DiskFailing (many-to-many)"],
        "silent": ["forgejo"],
        "undelivered": False,
        "relay": True,
    }
    assert monitor.SILENT in asked and monitor.UNDELIVERED in asked
    assert asked.count("/-/ready") == 2, "a part that answered is not asked again"
