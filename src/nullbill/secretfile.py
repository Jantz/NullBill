"""Owner secrets in $NULLBILL_HOME/secrets.sops.yaml (docs/adr/0005-apply.md).

sops encrypts each value with the age key in $NULLBILL_HOME/age.key and
leaves the names readable. Plaintext only passes through pipes: sops reads
it from stdin when saving and writes it to stdout when loading.

Each secret is saved as soon as it is made, so a run that fails later still
finds the value it may already have given a guest.
"""

import contextlib
import fcntl
import json
import os
import secrets as random
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol

from nullbill.errors import NullBillError
from nullbill.home import write_private

FILE = "secrets.sops.yaml"
KEY = "age.key"


class Codec(Protocol):
    def load(self) -> dict[str, str]: ...

    def save(self, data: dict[str, str]) -> None: ...

    def alone(self) -> contextlib.AbstractContextManager:
        """Held while a change is read, made and saved."""


class Sops:
    """The real codec: the sops and age binaries on PATH."""

    def __init__(self, home: Path):
        self.path = home / FILE
        self.key = home / KEY

    def _run(self, argv: list[str], stdin: str | None = None) -> str:
        env = os.environ | {"SOPS_AGE_KEY_FILE": str(self.key)}
        try:
            proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=env, timeout=60)
        except FileNotFoundError as exc:
            raise NullBillError(f"{argv[0]} not found; apply needs sops and age (docs/runbooks/controller.md)") from exc
        if proc.returncode != 0:
            # sops never prints plaintext on failure; its error names the cause.
            raise NullBillError(f"{argv[0]} failed on {self.path}: {proc.stderr.strip()[:300]}")
        return proc.stdout

    def recipient(self) -> str:
        if not self.key.exists():
            self._run(["age-keygen", "-o", str(self.key)])
            print(f"nullbill: made {self.key}; back it up next to the PBS encryption key")
        for line in self.key.read_text().splitlines():
            if line.startswith("# public key: "):
                return line.removeprefix("# public key: ").strip()
        raise NullBillError(f"{self.key}: no '# public key:' line; it is not an age-keygen key file")

    def load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        return json.loads(self._run(["sops", "decrypt", "--output-type", "json", str(self.path)]))

    @contextlib.contextmanager
    def alone(self) -> Iterator[None]:
        with self.path.with_name(FILE + ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def save(self, data: dict[str, str]) -> None:
        argv = ["sops", "encrypt", "--age", self.recipient(), "--input-type", "json", "--output-type", "yaml", "/dev/stdin"]
        text = self._run(argv, json.dumps(data, sort_keys=True))
        write_private(self.path, text)


def password() -> str:
    """32 random bytes, URL-safe: no quoting needed in YAML, ini or a shell."""
    return random.token_urlsafe(32)


class Secrets:
    """The secrets as one run holds them. A setup run lasts minutes, and the
    page may save another meanwhile (a pasted key): each change is made to
    the file as it is then, never to what this run read at its start."""

    def __init__(self, codec: Codec):
        self.codec = codec
        self.data = codec.load()

    def _change(self, change: Callable[[dict[str, str]], object]) -> None:
        with self.codec.alone():
            fresh = self.codec.load()
            change(fresh)
            self.codec.save(fresh)
        # In place: others hold this very mapping.
        self.data.clear()
        self.data.update(fresh)

    def get(self, name: str) -> str:
        if name not in self.data:
            raise NullBillError(f"secret {name!r} is missing from {FILE}; add it with `sops edit {FILE}` in $NULLBILL_HOME")
        return self.data[name]

    def ensure(self, name: str, make: Callable[[], str] = password) -> str:
        """The stored value, or a new one from `make`, saved before it is used."""
        if name not in self.data:
            value = make()
            # Another run's or the page's, if one was made meanwhile.
            self._change(lambda data: data.setdefault(name, value))
        return self.data[name]

    def set(self, name: str, value: str) -> None:
        if self.data.get(name) == value:
            return
        self._change(lambda data: data.update({name: value}))

    def drop(self, name: str) -> None:
        """Forget a value that has been used up, such as a one-time key."""
        if name in self.data:
            self._change(lambda data: data.pop(name, None))
