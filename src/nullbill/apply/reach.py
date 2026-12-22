"""The Reach that apply runs with: ssh to the host and ansible-playbook."""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from nullbill.apply.core import SSH_ARGS
from nullbill.errors import NullBillError
from nullbill.home import REPO_ROOT

ANSIBLE = REPO_ROOT / "ansible"


SSH_RETRIES = 12


# Each playbook's inventory and variables (with every secret it needs) sit
# in a private folder named for the apply's process, removed as the playbook
# ends (SshReach.playbook). A run stopped harder than SIGTERM, which the CLI
# turns into SystemExit so that this happens, leaves its folder: the next
# apply removes every one whose process has ended (clear_work).
WORK_PREFIX = "nullbill-apply-"
_STARTED = time.time()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def clear_work(folder: Path | None = None) -> list[Path]:
    """Removes the folders playbooks of earlier applies left behind: this
    user's, whose process is gone (or, named before folders carried one,
    older than this process)."""
    gone = []
    for path in Path(folder or tempfile.gettempdir()).glob(f"{WORK_PREFIX}*"):
        try:
            found = path.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
            continue
        named = re.match(rf"{re.escape(WORK_PREFIX)}([0-9]+)-", path.name)
        if named and (int(named[1]) == os.getpid() or _alive(int(named[1]))):
            continue
        if not named and found.st_mtime >= _STARTED:
            continue
        shutil.rmtree(path, ignore_errors=True)
        gone.append(path)
    return gone


# What ssh says when it never got as far as running the command: only then
# may the same command be sent again.
NEVER_RAN = re.compile(r"^(ssh: connect to host |kex_exchange_identification: |Connection timed out during banner exchange)", re.MULTILINE)
# Seconds before each further try: a firewall reload, sshd restarting, or a
# moment without the network, which used to end a whole run.
CONNECT_AGAIN_S = (3, 10, 20)


class SshReach:
    """The real Reach: ssh and ansible-playbook on the controller."""

    def __init__(self, target: str, collections: Path, extra: dict | None = None):
        self.target = target
        self.collections = collections
        # Variables under every stage's own; the checks turn off service
        # management with them, since their stand-ins have no init.
        self.extra = extra or {}

    def host(self, command: str, stdin: str | None = None, timeout: int = 900) -> tuple[int, str, str]:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", self.target, command]
        for pause in (*CONNECT_AGAIN_S, None):
            try:
                proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                # A stage error like any other, so the run stops with its stage named.
                return 124, "", f"no answer from the host within {timeout} s"
            if pause is None or proc.returncode != 255 or not NEVER_RAN.search(proc.stderr):
                break
            time.sleep(pause)
        return proc.returncode, proc.stdout, proc.stderr

    def local(self, argv: list[str], cwd: Path, env: dict[str, str], capture: bool = False) -> tuple[int, str]:
        try:
            proc = subprocess.run(argv, cwd=cwd, env=os.environ | env, capture_output=capture, text=True, check=False)
        except FileNotFoundError as exc:
            raise NullBillError(f"{argv[0]} not found; run tools/setup-controller") from exc
        return proc.returncode, proc.stdout if capture else ""

    def playbook(self, playbook: str, hosts: dict[str, dict], variables: dict) -> int:
        # Secrets reach Ansible through a 0600 file in a private directory that
        # is removed when the run ends; never through argv or build/.
        work = Path(tempfile.mkdtemp(prefix=f"{WORK_PREFIX}{os.getpid()}-"))
        try:
            inventory = work / "inventory.json"
            values = work / "vars.json"
            for path, data in ((inventory, {"all": {"hosts": hosts}}), (values, self.extra | variables)):
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f)
            env = os.environ | {
                "ANSIBLE_COLLECTIONS_PATH": str(self.collections),
                "ANSIBLE_RETRY_FILES_ENABLED": "false",
                # A VM OpenTofu has just made, or made again, is still booting
                # when its stage starts. Ansible retries an SSH connection
                # error with a growing pause (1, 3, 7, 15, then 30 s), so
                # 12 retries wait about four minutes for sshd and cloud-init.
                "ANSIBLE_SSH_RETRIES": str(SSH_RETRIES),
                # One exec per module instead of four, to containers and VMs.
                "ANSIBLE_PIPELINING": "true",
                "ANSIBLE_CONNECTION_PLUGINS": str(ANSIBLE / "connection_plugins"),
                "ANSIBLE_PARAMIKO_PTY": "false",
                # Through the host, a VM that stopped or froze sends nothing
                # back, and an SSH connection without keepalives waits for
                # it forever: the first real desktop run sat silent at one
                # task for an hour and a half. Asked every 30 s, a connection
                # with no answer for 5 min ends. Ansible's own arguments
                # first; set here, not per host, so no playbook's inputs move.
                "ANSIBLE_SSH_ARGS": SSH_ARGS,
                # A failed task's result as YAML, its output line by line,
                # not as one line of JSON a thousand characters long: the
                # owner reads this log on the page (progress.py reads both).
                "ANSIBLE_CALLBACK_RESULT_FORMAT": "yaml",
            }
            argv = ["ansible-playbook", "-i", str(inventory), "-e", f"@{values}", str(ANSIBLE / playbook)]
            try:
                return subprocess.run(argv, env=env, check=False).returncode
            except FileNotFoundError as exc:
                raise NullBillError("ansible-playbook not found; install requirements-apply.txt (docs/runbooks/controller.md)") from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)
