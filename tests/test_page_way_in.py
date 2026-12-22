"""The way in on the page: what the host's watch saw (lifeline.py), the
owner's time until the server opens at home, and what the agent may do."""

import json
import time

import yaml
from test_web import OWNER, probed, sign_in, site  # noqa: F401
from test_web import built as set_up

from nullbill import lan, lifeline
from nullbill.model import build_model
from nullbill.web import gate

DOWN = {
    "at": 1_000,
    "up": False,
    "watching": True,
    "down_s": 720,
    "cause": "the router is off",
    "held": None,
    "tried": ["started the router"],
    "home": None,
    "router": {"running": False, "answers": False, "uplink": None, "faults": ["it has no address on uplink"]},
    "vpn": None,
    "page": None,
    "events": [{"at": 900, "text": "started the router"}],
}


def test_the_page_tells_what_the_host_saw(site):  # noqa: F811
    app, client = site
    sign_in(app, client)
    probed(app)
    client.call("/api/choices", {**OWNER, "workloads": ["agents"]})
    assert client.call("/api/way-in")[1] == {"way_in": None}  # nothing built yet
    set_up(app, client)
    asked, answer = [], [(0, json.dumps(DOWN), "")]

    def host(target, command):
        asked.append(command)
        return answer[0]

    app.host_run = host
    found = client.call("/api/way-in")[1]["way_in"]
    assert found["state"] == "ok" and found["cause"] == "the router is off" and found["faults"] == ["it has no address on uplink"]
    client.call("/api/way-in")
    agent = yaml.safe_load(app.tools.call("status", {})[0])
    assert agent["tailscale_as_the_host_sees_it"]["tried"] == ["started the router"]
    assert [c for c in asked if c.startswith(lifeline.COMMAND)] == [f"{lifeline.COMMAND} status --json"]  # kept for some seconds
    for said, state in (((127, "", "not found"), "not set up"), ((255, "", "no route"), "no answer"), ((0, "[]", ""), "no answer")):
        answer[0], app.way_in_seen = said, None
        assert client.call("/api/way-in")[1]["way_in"] == {"state": state}


def test_the_owner_says_when_the_server_opens_at_home(site):  # noqa: F811
    app, client = site
    sign_in(app, client)
    assert client.call("/api/home-fallback", {"minutes": 60})[0] == 400  # no choices yet
    client.call("/api/choices", OWNER)
    saved = lambda: yaml.safe_load((app.home / "config.yaml").read_text())  # noqa: E731
    assert client.call("/api/state")[1]["lan"]["fallback_minutes"] == 30
    status, data = client.call("/api/home-fallback", {"minutes": 0})
    assert status == 200 and data["lan"]["fallback_minutes"] == 0 and saved()["tailnet"] == {"home_fallback_minutes": 0}
    assert build_model(saved())["tailnet"]["home_fallback_minutes"] == 0
    # The catalog's own time leaves nothing in config.yaml.
    assert client.call("/api/home-fallback", {"minutes": 30})[1]["minutes"] == 30 and "tailnet" not in saved()
    for wrong in (-1, 1441, True, "30", None):
        assert client.call("/api/home-fallback", {"minutes": wrong})[0] == 400


def test_the_page_says_that_it_is_open_at_home_for_now(site, tmp_path):  # noqa: F811
    app, client = site
    sign_in(app, client)
    app.network = lambda: ("127.0.0.0/8", "127.0.0.1")
    app.home_mark = tmp_path / "open"
    app.home_mark.write_text(json.dumps({"since": 5, "until": time.time() + 60, "why": "tailscale"}))
    assert client.call("/api/state")[1]["lan"]["opened"] is None  # the owner never closed it
    lan.write(app.home, lan.CLOSED)
    assert client.call("/api/state")[1]["lan"]["opened"]["why"] == "tailscale"


def test_opening_the_server_at_home_waits_for_the_owner():
    for command, tier in {
        "nb-lifeline status --json": gate.READ,
        "/usr/local/sbin/nb-lifeline look": gate.READ,
        "nb-lifeline tick": gate.CHANGE,
        "nb-lifeline open 48": gate.RISKY,
        "nb-lifeline close": gate.RISKY,
        "nb-open-lan": gate.RISKY,
    }.items():
        assert gate.classify(command, set()).tier == tier, command
