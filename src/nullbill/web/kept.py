"""What the page reads again and again, worked out once until it changes.

One look at the page reads plan.yaml, config.yaml and the secrets a dozen
times over, and an open page asks every few seconds. Each answer here is
kept with what it was made from (a file's own text, never its time), so it
is made again exactly when that differs, whoever changed it: this server, a
setup run or the owner's editor.
"""

import copy
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from pathlib import Path
from typing import Any

import yaml

from nullbill.secretfile import Sops

# libyaml reads a plan ten times faster than PyYAML's own parser.
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# Answers kept per name: the saved choices beside the form being edited.
KEEP = 4


def parse(text: str) -> Any:
    return yaml.load(text, Loader=LOADER)


class Memo:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.found: dict[str, OrderedDict[Hashable, Any]] = {}
        self.making: dict[tuple[str, Hashable], threading.Event] = {}

    def get(self, name: str, key: Hashable, make: Callable[[], Any]) -> Any:
        """make()'s answer for key, as a copy the caller may change. One
        that raises keeps nothing. Whoever asks while it is being made waits
        for it: a phone and a desk that open the page together would
        otherwise each make everything, at half the speed."""
        while True:
            with self.lock:
                known = self.found.setdefault(name, OrderedDict())
                if key in known:
                    known.move_to_end(key)
                    return copy.deepcopy(known[key])
                being_made = self.making.get((name, key))
                if being_made is None:
                    done = self.making[name, key] = threading.Event()
                    break
            being_made.wait()
        try:
            made = make()
            with self.lock:
                known[key] = copy.deepcopy(made)
                while len(known) > KEEP:
                    known.popitem(last=False)
            return made
        finally:
            with self.lock:
                del self.making[name, key]
            done.set()

    def forget(self, *names: str) -> None:
        with self.lock:
            for name in names:
                self.found.pop(name, None)

    def file(self, path: Path) -> Any:
        """A YAML file, or None when it is not there or empty."""
        try:
            text = path.read_text()
        except FileNotFoundError:
            return None
        return self.get(str(path), text, lambda: parse(text))


class KeptSops(Sops):
    """The secrets file opened by sops once per change: each run of sops
    takes a tenth of a second and more on a small server. The plaintext
    stays in this process, which holds the key to it on disk anyway."""

    def __init__(self, home: Path, memo: Memo):
        super().__init__(home)
        self.memo = memo

    def load(self) -> dict[str, str]:
        try:
            sealed = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        return self.memo.get("secrets", sealed, super().load)
