"""Which version of each program runs on the server, for the Updates page.

The versions are pins (nullbill/pins.py): the checkout's, or this server's
own where the night installed a newer one (nullbill/localpins.py). A pin
says what the next setup run installs. What is on the server already is
what the last finished setup run built from, or what a night installed
since; where the two differ the page says that the newer one waits for a
setup run.
"""

from nullbill import pins

# Images guests are made from: nothing on the server runs at that version.
IMAGES = ("debian-template", "debian-cloud", "fedora-cloud")
# Moves with the program it is a part of, which has a row of its own.
PARTS = ("jellyfin-ffmpeg",)
# Kinds of Minecraft server (nullbill/mods.py); a row only when one runs.
MINECRAFT_KINDS = ("paper", "fabric")


def _runs(name: str, pin: dict, plan: dict, used: set[str]) -> bool:
    if name in IMAGES or name in PARTS:
        return False
    if name in MINECRAFT_KINDS:
        return any(str(game.get("server", "")).split(" ")[0] == name for game in plan.get("games", {}).values())
    return not pin.get("services") or bool(used & set(pin["services"]))


def programs(
    plan: dict | None, config: dict, now: dict[str, str], own: dict[str, dict], then: dict[str, str], waits: dict[str, dict]
) -> list[dict]:
    """A row per program the server runs: {name, title, version, next, why,
    said, at, pinned}. `next` is the version that comes, `why` how: "setup"
    with the next setup run, "yes" once the owner says so, "failed" after a
    try that was put back. `at`: when the night installed it here.

    plan: what the last finished setup run built (None: nothing yet).
    now: each pin's version as the next run takes it (localpins.current).
    own: what the night installed here (pins.local.yaml's `installed`).
    then: each pin's version in the commit that run built from.
    waits: localpins.pending."""
    if plan is None:
        return []
    table, used = pins.table(), pins.in_use(plan)
    rows = []
    for name, pin in table.items():
        wait = waits.get(name)
        if name not in now or not (wait or _runs(name, pin, plan, used)):
            continue
        row = {
            "name": name,
            "title": pin["title"],
            "version": now[name],
            "next": None,
            "why": None,
            "said": "",
            "at": None,
            "pinned": False,
        }
        fixed = ((config.get("games") or {}).get(name) or {}).get("version")
        if fixed:
            row |= {"version": str(fixed), "pinned": True}
        elif name in own:
            row["at"] = own[name].get("at")
        elif then.get(name, now[name]) != now[name]:
            row |= {"version": then[name], "next": now[name], "why": "setup"}
        if wait and not fixed:
            row |= {"next": wait["to"], "why": wait["why"], "said": wait.get("said", "")}
        rows.append(row)
    return sorted(rows, key=lambda r: ({"yes": 0, "failed": 1, "setup": 2}.get(r["why"], 3), r["title"].lower()))
