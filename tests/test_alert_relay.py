"""nb-alert-relay (ansible/roles/monitoring/files) against stand-ins for
ntfy and Healthchecks.io on localhost."""

import http.client
import importlib.machinery
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "ansible" / "roles" / "monitoring" / "files" / "nb-alert-relay"


def load(monkeypatch):
    # No __pycache__ next to the script the role copies.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    loader = importlib.machinery.SourceFileLoader("nb_alert_relay", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server


@pytest.fixture
def outside():
    """Records what reaches ntfy and Healthchecks.io; status 500 on /broken."""
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            got.append((self.path, {k: self.headers[k] for k in ("Title", "Priority", "Tags", "Click") if k in self.headers}, body))
            self.send_response(500 if self.path == "/broken" else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = serve(Handler)
    yield f"http://127.0.0.1:{server.server_address[1]}", got
    server.shutdown()


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def relay(outside, monkeypatch, clock, tmp_path):
    url, _ = outside
    module = load(monkeypatch)
    servers = []

    def start(ntfy="/topic", hc="/ping", **more):
        config = {"ntfy_url": url + ntfy if ntfy else "", "healthchecks_url": url + hc if hc else ""} | more
        server = serve(module.handler(config, module.Told(tmp_path / "told.json", clock)))
        servers.append(server)
        return server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()


def post(port, alerts, path="/alertmanager"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", path, body=json.dumps({"alerts": alerts}), headers={"Content-Type": "application/json"})
    return conn.getresponse().status


def alert(name, status="firing", severity="page", summary="something happened", **labels):
    return {"status": status, "labels": {"alertname": name, "severity": severity} | labels, "annotations": {"summary": summary}}


HOUR = 3600


def test_watchdog_pings_healthchecks_and_nothing_else(relay, outside):
    _, got = outside
    port = relay()
    assert post(port, [alert("Watchdog", severity="none")]) == 200
    assert post(port, [alert("Watchdog", status="resolved", severity="none")]) == 200
    assert [path for path, _, _ in got] == ["/ping"]


def test_alerts_reach_ntfy_with_priority_by_severity(relay, outside):
    _, got = outside
    port = relay()
    waits = "forgejo has had security updates waiting; ask the agent"
    assert post(port, [alert("SecurityUpdatesPending", summary=waits, instance="forgejo")]) == 200
    assert post(port, [alert("RebootRequired", severity="warn")]) == 200
    assert post(port, [alert("SecurityUpdatesPending", status="resolved", summary=waits, instance="forgejo")]) == 200
    assert got == [
        (
            "/topic",
            {"Title": "NullBill: Security updates pending", "Priority": "high", "Tags": "warning"},
            "forgejo has had security updates waiting\nAsk the agent",
        ),
        ("/topic", {"Title": "NullBill: Reboot required", "Priority": "default", "Tags": "warning"}, "Something happened"),
        (
            "/topic",
            {"Title": "NullBill: Security updates pending, resolved", "Priority": "low", "Tags": "white_check_mark"},
            "Resolved: forgejo has had security updates waiting",
        ),
    ]


def test_one_message_for_an_alert_that_fires_for_many_guests(relay, outside):
    _, got = outside
    port = relay()

    def old(guest, **more):
        return alert("BackupTooOld", summary=f"{guest} has no backup from the last 26 hours; look at Backups", guest=guest, **more)

    assert post(port, [old("forgejo"), old("files")]) == 200
    assert [body for _, _, body in got] == [
        "- forgejo has no backup from the last 26 hours\n- files has no backup from the last 26 hours\nLook at Backups"
    ]
    # One more joins, one ends: each is said, what goes on is not said again.
    assert post(port, [old("forgejo", status="resolved"), old("files"), old("media")]) == 200
    assert [body for _, _, body in got[1:]] == [
        "Resolved: forgejo has no backup from the last 26 hours",
        "media has no backup from the last 26 hours\nLook at Backups",
    ]
    # However many, a message stays one (ntfy makes a file of a long one).
    assert post(port, [old(f"guest-{i:03}") for i in range(200)]) == 200
    assert len(got[-1][2]) < 4096 and "more, on the page under Alerts" in got[-1][2] and got[-1][2].endswith("Look at Backups")


def test_what_goes_on_is_told_again_by_severity_also_after_a_restart(relay, outside, clock):
    _, got = outside
    both = [alert("DiskFailing"), alert("RebootRequired", severity="warn")]
    assert post(relay(), both) == 200
    assert len(got) == 2
    clock.now += 6 * HOUR
    assert post(relay(), both) == 200  # a relay that restarted reads what it told
    assert len(got) == 2
    clock.now += 6 * HOUR
    assert post(relay(), both) == 200
    assert [h["Title"] for _, h, _ in got[2:]] == ["NullBill: Disk failing"]
    clock.now += 60 * HOUR
    assert post(relay(), both) == 200
    assert [h["Title"] for _, h, _ in got[3:]] == ["NullBill: Disk failing", "NullBill: Reboot required"]


def test_an_event_has_no_end_and_some_alerts_are_the_pages_alone(relay, outside):
    _, got = outside
    port = relay()
    started = {"severity": "warn", "event": "yes"}
    assert post(port, [alert("HostStarted", **started)]) == 200
    assert post(port, [alert("HostStarted", status="resolved", **started)]) == 200
    assert post(port, [alert("UpdatesWaiting", severity="warn", phone="no")]) == 200
    assert post(port, [alert("UpdatesWaiting", status="resolved", severity="warn", phone="no")]) == 200
    # Nor the end of one that was never told.
    assert post(port, [alert("DiskAlmostFull", status="resolved")]) == 200
    assert [h["Title"] for _, h, _ in got] == ["NullBill: Host started"]


def test_a_failed_send_answers_502_and_only_what_failed_is_sent_again(relay, outside):
    _, got = outside
    assert post(relay(ntfy="/broken"), [alert("DiskAlmostFull")]) == 502
    # Nothing was told, so the next try tells it.
    port = relay()
    assert post(port, [alert("DiskAlmostFull")]) == 200
    assert post(port, [alert("DiskAlmostFull"), alert("TargetDown")]) == 200
    assert [(path, h["Title"]) for path, h, _ in got] == [
        ("/broken", "NullBill: Disk almost full"),
        ("/topic", "NullBill: Disk almost full"),
        ("/topic", "NullBill: Target down"),
    ]


def test_a_tap_opens_the_page(relay, outside):
    _, got = outside
    page = "https://10.10.0.5:8443/#alerts"
    assert post(relay(page_url=page), [alert("DiskAlmostFull")]) == 200
    assert got[0][1]["Click"] == page


def test_unset_channels_stay_silent_and_other_paths_are_refused(relay, outside):
    _, got = outside
    port = relay(ntfy="", hc="")
    assert post(port, [alert("Watchdog"), alert("DiskAlmostFull")]) == 200
    assert got == []
    assert post(port, [], path="/other") == 404


def test_every_alert_name_reads_as_words(monkeypatch):
    module = load(monkeypatch)
    assert module.words("BackupTooOld") == "Backup too old"
    assert module.words("PveApiCertificateExpires") == "Pve api certificate expires"
    assert module.words("CiImageOld") == "Ci image old"
