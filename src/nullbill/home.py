"""$NULLBILL_HOME: finding it, writing its records whole, and one run at a
time over them. And refusing unsafe places to run."""

import contextlib
import fcntl
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from nullbill.errors import NullBillError

REPO_ROOT = Path(__file__).resolve().parents[2]


def refuse_on_pve_host() -> None:
    # NullBill runs from a controller over SSH, never on the host it manages.
    if Path("/etc/pve").exists():
        raise NullBillError("this looks like a Proxmox VE host (/etc/pve exists); run nullbill from a controller")


def nullbill_home() -> Path:
    raw = os.environ.get("NULLBILL_HOME")
    if not raw:
        raise NullBillError("NULLBILL_HOME is not set; point it at the private, backed-up directory for owner data")
    home = Path(raw).expanduser().resolve()
    if not home.is_dir():
        raise NullBillError(f"NULLBILL_HOME {home} is not a directory")
    if home == REPO_ROOT or REPO_ROOT in home.parents:
        raise NullBillError(f"NULLBILL_HOME {home} is inside the repository; owner data must live outside it")
    return home


def write_private(path: Path, text: str) -> None:
    """Put `text` in place of a file as a whole, for its owner alone: a run
    stopped or a machine cut off half way leaves the file as it was."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def write_record(path: Path, data: dict) -> None:
    write_private(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def read_record(path: Path) -> dict:
    """A record a run left, {} when there is none or what is there is none
    (cut short by a full or failing disk): for records the next run makes
    again. One that protects something is read by its owner, which stops."""
    try:
        found: Any = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


LOCK = "run.lock"


@contextlib.contextmanager
def only_run(home: Path, what: str) -> Iterator[None]:
    """Hold the server for one run. Two at once would work on the same
    guests, the same OpenTofu state and the same checkout: a second one,
    such as a command typed while the page's nightly run is at work, is
    refused with what is at work. The kernel lets go of the lock when the
    process ends, however it ends."""
    with (home / LOCK).open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock.seek(0)
            running = lock.read().strip() or "another run"
            raise NullBillError(f"{running} is still at work on this server; wait for it, or stop it on the page's Activity page") from exc
        lock.truncate(0)
        lock.write(f"`nullbill {what}`, started {time.strftime('%H:%M')} (process {os.getpid()}),")
        lock.flush()
        yield
