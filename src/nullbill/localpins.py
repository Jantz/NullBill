"""This server's own pins: versions the server moved itself, newer than the
checkout's (docs/adr/0022-latest-stable.md, amended 2026-12-05).

The nightly asks each vendor for its newest stable release with the same
readers as tools/pins (nullbill/vendors.py) and keeps what it installed in
$NULLBILL_HOME/pins.local.yaml, outside the git checkout: setup and the plan
take a value there over the checkout's (`variables` for a role's defaults,
`catalog` for catalog.yaml's). An entry counts only while it is newer than
the checkout's pin, so a newer pin from Update NullBill replaces it, and
nothing goes back.

The file also holds the steps that wait for the owner's yes (`waiting`: a
held step, as pins.held says) and the versions that failed here and were
rolled back (`failed`), which are not tried again by themselves. Every value
in it is checked against pins.WRITES when it is read, as when it was
written: Ansible templates them.
"""

import copy
import os
import re
import time
from pathlib import Path

import yaml

from nullbill import applied, pins
from nullbill.errors import NullBillError
from nullbill.home import REPO_ROOT

FILE = "pins.local.yaml"
HEADER = (
    "# This server's own pins, newer than its NullBill checkout's: what the\n"
    "# nightly installed, what waits for your yes on the Updates page, and what\n"
    "# failed here and was rolled back (docs/adr/0022-latest-stable.md).\n"
    "# Written by NullBill; an entry counts only while it is newer than the\n"
    "# checkout's pin.\n"
)
# Not followed on the server: Debian moves with the release stage, LiteLLM's
# lock is compiled with uv from PyPI's resolution, which the controller does
# not carry. Both come with Update NullBill.
NOT_HERE = ("litellm",)
DEFAULTS = re.compile(r"ansible/roles/[a-z_]+/defaults/main\.yml")

Edit = tuple[str, str, object]


def path(home: Path) -> Path:
    return home / FILE


def read(home: Path) -> dict:
    """The file as it is, each section a mapping by pin name."""
    try:
        found = yaml.safe_load(path(home).read_text()) or {}
    except (OSError, yaml.YAMLError):
        found = {}
    if not isinstance(found, dict):
        found = {}
    return {section: dict(found.get(section) or {}) for section in ("installed", "waiting", "failed")}


def write(home: Path, data: dict) -> None:
    target = path(home)
    tmp = target.with_name(target.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(HEADER + yaml.safe_dump({k: data.get(k) or {} for k in ("installed", "waiting", "failed")}, sort_keys=True))
    tmp.replace(target)


def as_edits(entry: dict) -> list[Edit]:
    """An entry's edits, each checked as tools/pins checks it before
    writing; NullBillError for any that a pin may not hold."""
    edits = []
    for edit in entry.get("edits") or []:
        if not isinstance(edit, dict) or set(edit) != {"file", "key", "value"}:
            raise NullBillError("pins.local.yaml: an edit is not file, key and value")
        pins.check(edit["file"], edit["key"], edit["value"])
        edits.append((edit["file"], edit["key"], edit["value"]))
    return edits


def entry(edits: list[Edit], version: str, **more: object) -> dict:
    return {"version": version, "edits": [{"file": f, "key": k, "value": v} for f, k, v in edits], **more}


def newer(version: str, than: str | None) -> bool:
    return than is None or pins.numbers(str(version)) > pins.numbers(str(than))


def _ground(name: str, found: dict) -> str | None:
    """The version an entry's own counts under (pins.yaml's `under`)."""
    under = (pins.table().get(name) or {}).get("under")
    edits = [e for e in found.get("edits") or [] if isinstance(e, dict)]
    return next((str(e.get("value")) for e in edits if under and e.get("key") == under), None)


def ahead(name: str, found: dict, than: str | None, ground: str | None) -> bool:
    """Is an entry newer than a version? One that counts under another
    program's (Paper's builds under each Minecraft) goes by that one first."""
    own = _ground(name, found)
    if own and ground and pins.numbers(own) != pins.numbers(ground):
        return newer(own, ground)
    return newer(found.get("version", ""), than)


def _stamp(*files: Path) -> tuple:
    """Changes when one of the files does."""
    out: list[object] = []
    for file in files:
        try:
            found = file.stat()
        except OSError:
            out.append(str(file))
        else:
            out.append((str(file), found.st_mtime_ns, found.st_size))
    return tuple(out)


# What checkout() and values() last read, with the stamp of the files it
# came from. The page works out what a setup run does from one Step per
# playbook run, and each asks for its local pins: read afresh every time,
# that parsed every role's defaults some sixty times for one page.
_checkout_seen: tuple[tuple, dict[str, str], dict[str, str]] | None = None
_values_seen: tuple[tuple, dict[str, dict[str, object]]] | None = None


def _pin_files() -> list[Path]:
    return [REPO_ROOT / file for file in sorted({pin["file"] for pin in pins.table().values()})]


def _checkout() -> tuple[tuple, dict[str, str], dict[str, str]]:
    """What the checkout pins, read again only when a file that holds a pin
    changed: each version, and what a version counts under."""
    global _checkout_seen
    stamp, seen = _stamp(*_pin_files()), _checkout_seen
    if seen is None or seen[0] != stamp:
        read = pins.checkout(REPO_ROOT)
        seen = _checkout_seen = (stamp, pins.current(read), pins.grounds(read))
    return seen


def checkout() -> dict[str, str]:
    """Each pin's version in the checkout."""
    return dict(_checkout()[1])


def grounds(home: Path | None = None, repo: dict[str, str] | None = None) -> dict[str, str]:
    """What each version that counts under another's counts under: in the
    checkout, or with home as this server runs it."""
    out = dict(_checkout()[2])
    if home is not None:
        installed = read(home)["installed"]
        out |= {name: own for name in effective(home, repo) if (own := _ground(name, installed[name]))}
    return out


def effective(home: Path, repo: dict[str, str] | None = None) -> dict[str, list[Edit]]:
    """Per installed pin that is still newer than the checkout's, its edits.
    An entry that no longer checks is left out (and said on stderr): the
    checkout's pin stands."""
    repo, under = checkout() if repo is None else repo, grounds()
    out = {}
    for name, found in read(home)["installed"].items():
        if not isinstance(found, dict) or not ahead(name, found, repo.get(name), under.get(name)):
            continue
        try:
            out[name] = as_edits(found)
        except NullBillError as exc:
            print(f"nullbill: {exc}; {name} stays at the checkout's {repo.get(name)}", flush=True)
    return out


def values(home: Path | None) -> dict[str, dict[str, object]]:
    """Every local value, by file and key, worked out again only when the
    local pins or the checkout's changed."""
    global _values_seen
    if home is None or not path(home).exists():
        return {}
    stamp, seen = _stamp(path(home), *_pin_files()), _values_seen
    if seen is None or seen[0] != stamp:
        out: dict[str, dict[str, object]] = {}
        for edits in effective(home).values():
            for file, key, value in edits:
                out.setdefault(file, {})[key] = value
        seen = _values_seen = (stamp, out)
    return copy.deepcopy(seen[1])


def variables(home: Path | None, playbook: str) -> dict[str, object]:
    """The local values of every role's defaults this playbook reaches, as
    Ansible variables: extra vars, so they stand over the defaults."""
    if home is None or not path(home).exists():
        return {}
    reached = {str(p.relative_to(REPO_ROOT)) for p in applied.sources(playbook) if p.is_relative_to(REPO_ROOT)}
    out: dict[str, object] = {}
    for file, keys in values(home).items():
        if DEFAULTS.fullmatch(file) and file in reached:
            out |= keys
    return out


def catalog(home: Path | None) -> dict[str, object]:
    """The local values for catalog.yaml, by dotted key."""
    return values(home).get(pins.CATALOG, {})


def put_catalog(doc: dict, found: dict[str, object]) -> None:
    for key, value in found.items():
        parts = key.split(".")
        at = doc
        for part in parts[:-1]:
            at = at.setdefault(part, {})
        at[parts[-1]] = value


def current(home: Path, repo: dict[str, str] | None = None) -> dict[str, str]:
    """Each pin's version as this server runs it: the checkout's, or the
    local one where that is newer."""
    repo = checkout() if repo is None else repo
    now = dict(repo)
    table = pins.table()
    for name, edits in effective(home, repo).items():
        pin = table.get(name)
        if pin is None:
            continue
        found = next((v for f, k, v in edits if (f, k) == (pin["file"], pin["key"])), None)
        if found is not None:
            now[name] = str(found)
    return now


def pending(home: Path, repo: dict[str, str] | None = None) -> dict[str, dict]:
    """What waits for the owner and is still ahead of what runs: held steps
    (`why: yes`) and versions that failed here (`why: failed`), each with
    title, from and to."""
    repo = checkout() if repo is None else repo
    now, table, data, under = current(home, repo), pins.table(), read(home), grounds(home, repo)
    out = {}
    for name, step in data["waiting"].items():
        if name in table and isinstance(step, dict) and ahead(name, step, now.get(name), under.get(name)):
            out[name] = {"title": table[name]["title"], "from": now.get(name), "to": str(step["version"]), "why": "yes"}
    for name, failed in data["failed"].items():
        if name in table and isinstance(failed, dict) and ahead(name, failed, now.get(name), under.get(name)) and name not in out:
            out[name] = {
                "title": table[name]["title"],
                "from": now.get(name),
                "to": str(failed["version"]),
                "why": "failed",
                "at": failed.get("at"),
                "said": failed.get("why", ""),
            }
    return out


def mark_installed(home: Path, name: str, edits: list[Edit], version: str) -> None:
    data = read(home)
    data["installed"][name] = entry(edits, version, at=time.time())
    data["waiting"].pop(name, None)
    data["failed"].pop(name, None)
    write(home, data)


def mark_failed(home: Path, name: str, version: str, why: str, was: dict | None, edits: list[Edit]) -> None:
    """Roll the pin back to what it was (was: its earlier entry, or None for
    the checkout's) and keep the version that failed, which is not tried
    again by itself; its edits stay for the owner's yes."""
    data = read(home)
    if was is None:
        data["installed"].pop(name, None)
    else:
        data["installed"][name] = was
    data["failed"][name] = entry(edits, version, at=time.time(), why=why[:300])
    data["waiting"].pop(name, None)
    write(home, data)


def mark_waiting(home: Path, name: str, edits: list[Edit], version: str) -> None:
    data = read(home)
    known = data["waiting"].get(name) or {}
    data["waiting"][name] = entry(edits, version, since=known.get("since") or time.time())
    write(home, data)


def prune(home: Path, repo: dict[str, str] | None = None) -> list[str]:
    """Drop what the checkout caught up with; the names dropped."""
    repo, under = checkout() if repo is None else repo, grounds()
    data, gone = read(home), []
    for section in ("installed", "waiting", "failed"):
        for name, found in list(data[section].items()):
            if not isinstance(found, dict) or not ahead(name, found, repo.get(name), under.get(name)):
                data[section].pop(name)
                gone.append(f"{section}/{name}")
    if gone:
        write(home, data)
    return gone
