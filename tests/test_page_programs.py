"""The Updates page's table of programs (web/versions.py) and the Alerts
page's last week (web/fired.py)."""

from fixturedata import fixture_config, games_config
from test_web import OWNER, probed, sign_in, site  # noqa: F401
from test_web import built as set_up

from nullbill import localpins, pins
from nullbill.model import build_model
from nullbill.plan import build_plan
from nullbill.render import strip_notes
from nullbill.web import fired, versions

NOW = 1_800_000_000


def built(facts, config):
    return strip_notes(build_plan(build_model(config), facts("large")))


def by_name(rows):
    return {r["name"]: r for r in rows}


def test_a_row_per_program_the_server_runs(facts):
    now = localpins.checkout()
    rows = by_name(versions.programs(built(facts, fixture_config("large")), {}, now, {}, {}, {}))
    assert {"debian", "forgejo", "grafana", "loki", "tailscale", "step-ca"} <= set(rows)
    # Nothing that is not on the server: no games, no images guests are made from.
    assert not {"minecraft", "terraria", "paper", "fabric", "debian-template", "debian-cloud", "fedora-cloud"} & set(rows)
    assert rows["forgejo"]["version"] == now["forgejo"] and rows["forgejo"]["next"] is None
    config = games_config()
    config["games"]["minecraft"]["server"] = "fabric"
    rows = by_name(versions.programs(built(facts, config), config, now, {}, {}, {}))
    assert {"minecraft", "terraria", "factorio", "fabric"} <= set(rows) and "paper" not in rows
    # Before the first setup run nothing is on the server.
    assert versions.programs(None, {}, now, {}, {}, {}) == []


def test_what_is_newer_says_what_it_waits_for(facts):
    now = localpins.checkout() | {"grafana": "13.9.9", "forgejo": "17.0.9"}
    waits = {
        "loki": {"title": "Loki", "from": now["loki"], "to": "4.0.0", "why": "yes"},
        "step-ca": {"title": "step-ca", "from": now["step-ca"], "to": "0.31.0", "why": "failed", "said": "it did not answer"},
    }
    own = {"grafana": {"version": "13.9.9", "at": NOW}}
    then = localpins.checkout()
    found = versions.programs(built(facts, fixture_config("large")), {}, now, own, then, waits)
    # What the owner can act on stands first.
    assert [r["name"] for r in found[:3]] == ["loki", "step-ca", "forgejo"]
    rows = by_name(found)
    assert (rows["loki"]["next"], rows["loki"]["why"]) == ("4.0.0", "yes")
    assert (rows["step-ca"]["why"], rows["step-ca"]["said"]) == ("failed", "it did not answer")
    # The night installed this one here; the update brought the other, which no setup run has installed yet.
    assert (rows["grafana"]["version"], rows["grafana"]["at"], rows["grafana"]["next"]) == ("13.9.9", NOW, None)
    assert (rows["forgejo"]["version"], rows["forgejo"]["next"], rows["forgejo"]["why"]) == (then["forgejo"], "17.0.9", "setup")


def test_a_game_the_owner_holds_at_a_version_says_so(facts):
    config = games_config()
    plan = built(facts, config)
    config["games"]["terraria"]["version"] = "1.4.4.9"
    row = by_name(versions.programs(plan, config, localpins.checkout(), {}, {}, {}))["terraria"]
    assert (row["version"], row["pinned"], row["next"]) == ("1.4.4.9", True, None)


def test_every_program_has_a_place_in_the_table():
    """A new pin is a program with a row, an image or a part; its names here exist."""
    table = pins.table()
    assert {*versions.IMAGES, *versions.PARTS, *versions.MINECRAFT_KINDS} <= set(table)


def week(*series):
    """Prometheus's answer to a range query: (labels, [(first, last) in hours ago])."""

    def ask(query, start, end, step):
        assert "Watchdog" in query and (end, step) == (NOW, fired.STEP_S) and end - start == 7 * 86400
        return [
            {"metric": labels, "values": [[t, "1"] for a, b in runs for t in range(NOW - int(a * 3600), NOW - int(b * 3600) + 1, step)]}
            for labels, runs in series
        ]

    return ask


def test_what_fired_in_the_last_week():
    down = {"alertname": "TargetDown", "severity": "page", "instance": "forgejo"}
    rows = fired.read(
        week(
            (down | {"job": "node"}, [(100, 99), (30, 29.5)]),
            # The same alert for another program of that guest at the same time is no other time.
            (down | {"job": "blackbox"}, [(30, 29)]),
            ({"alertname": "HostMemoryLow", "severity": "warn", "instance": "pve"}, [(3, 0)]),
        ),
        NOW,
    )
    assert [(r["name"], r["instance"], r["severity"], r["times"]) for r in rows] == [
        ("HostMemoryLow", "pve", "warn", 1),
        ("TargetDown", "forgejo", "page", 2),
    ]
    assert rows[0]["ended"] is None and rows[0]["began"] == NOW - 3 * 3600
    assert (rows[1]["began"], rows[1]["ended"]) == (NOW - 30 * 3600, NOW - 29 * 3600)
    assert rows[1]["total_s"] == 2 * 3600 + 2 * fired.STEP_S


def test_a_gap_of_one_look_is_the_same_time():
    values = [[NOW - 3000, "1"], [NOW - 2700, "1"], [NOW - 2100, "1"], [NOW - 900, "1"]]
    [row] = fired.read(lambda *_: [{"metric": {"alertname": "A"}, "values": values}], NOW)
    assert row["times"] == 2 and row["instance"] == "" and row["began"] == NOW - 900


def test_the_alerts_page_asks_for_the_week(site):  # noqa: F811
    app, client = site
    sign_in(app, client)
    assert client.call("/api/alerts/fired")[1] == {"state": "none", "rows": []}
    probed(app)
    client.call("/api/choices", {**OWNER, "workloads": ["agents"]})
    set_up(app, client)
    asked = []

    def fetch(url):
        asked.append(url)
        return {"data": {"result": []}}

    app.fetch = fetch
    assert client.call("/api/alerts/fired")[1] == {"state": "ok", "days": 7, "rows": []}
    assert ":9090/api/v1/query_range?query=ALERTS%7B" in asked[-1]

    def silent(_):
        raise OSError("no route to host")

    app.fetch = silent
    assert client.call("/api/alerts/fired")[1] == {"state": "no answer", "rows": []}
    # The page's list of programs comes with its version.
    rows = by_name(client.call("/api/state")[1]["version"]["programs"])
    # A moved pin that is not committed yet, as the daily job tests it, waits
    # for a setup run: what comes is the checkout's either way.
    grafana = rows["grafana"]
    assert (grafana["next"] or grafana["version"]) == localpins.checkout()["grafana"] and "jellyfin" not in rows
