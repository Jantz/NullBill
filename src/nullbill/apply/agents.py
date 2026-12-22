"""The stage for the agents: the operator and the workspace."""

import hashlib
import json
import os
import secrets
import subprocess

from nullbill import hostroot, owner
from nullbill.apply.certs import STEP, browser_root, ca_root, page_spki, page_url, pve_ca, ssh_user_ca
from nullbill.apply.core import Context, Step, agent_guests, fqdn, guest_out, host_out, planned, proxy_url, run_playbook, step
from nullbill.apply.provision import tofu_output
from nullbill.home import REPO_ROOT

AGENT_CREDENTIALS = {"anthropic_api_key": "operator_anthropic_api_key", "claude_oauth_token": "operator_claude_oauth_token"}


# Root's authorized_keys on the workspace keeps the owner's keys from the
# page between these lines; keys outside them (OpenTofu's, the owner's own)
# stay. Reads the keys on stdin, prints "changed" or "same".
OWNER_KEYS = r"""
import os, sys
path, begin, end = "/root/.ssh/authorized_keys", "# nullbill: owner keys (the page's Access, SSH keys)", "# nullbill: end"
try:
    old = open(path).read()
except FileNotFoundError:
    old = ""
lines, inside, kept = old.splitlines(), False, []
for line in lines:
    if line == begin:
        inside = True
    elif line == end and inside:
        inside = False
    elif not inside:
        kept.append(line)
keys = [k.strip() for k in sys.stdin if k.strip()]
new = "".join(k + "\n" for k in kept + ([begin, *keys, end] if keys else []))
if new == old:
    print("same")
    sys.exit()
os.makedirs("/root/.ssh", mode=0o700, exist_ok=True)
fd = os.open(path + ".nb", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(new)
os.replace(path + ".nb", path)
print("changed")
"""


def workspace_keys(ctx: Context) -> None:
    """The owner's SSH keys from the page, for root on the workspace."""
    if not planned(ctx, "workspace") or not owner.person(ctx.model):
        return
    keys = owner.keys(ctx.model)
    out = guest_out(ctx, "agents", "workspace", ["python3", "-c", OWNER_KEYS], stdin="".join(k + "\n" for k in keys))
    if out.strip() == "changed":
        ctx.say(f"agents: the workspace takes {len(keys)} SSH key(s) of yours for root")


def workspace_inputs(ctx: Context) -> dict:
    return {
        "workspace_proxy_url": proxy_url(ctx, "workspace"),
        "workspace_no_proxy": f".{ctx.bare['domain']},{ctx.model['network']['base']},localhost,127.0.0.1",
    }


def agent_credential(ctx: Context) -> dict:
    """The agent CLI's credential as the operator role takes it, or {} while none is saved."""
    stored = {var: ctx.secrets.data.get(name, "") for name, var in AGENT_CREDENTIALS.items()}
    return stored if any(stored.values()) else {}


def operator_inputs(ctx: Context) -> dict:
    return {
        **agent_credential(ctx),
        "operator_proxy_url": proxy_url(ctx, "operator"),
        "operator_ca_url": f"https://{fqdn(ctx, 'step-ca')}",
        "operator_guests": agent_map(ctx),
        "operator_domain": ctx.bare["domain"],
        "operator_host_ip": ctx.bare["zones"]["mgmt"]["host_ip"],
        "operator_page_url": page_url(ctx),
        "operator_page_token": ctx.secrets.ensure("agent_page_token", lambda: secrets.token_urlsafe(32)),
    } | agent_repo(ctx)


# What the operator is also given, as the server holds it when the run gets there.
OPERATOR_READ = (
    "operator_pve_token",
    "operator_pve_ca",
    "operator_ca_root",
    "operator_step_password",
    "operator_host_key",
    "operator_page_spki",
)


def stage_agents(ctx: Context) -> None:
    """The workspace's tools and the owner's keys on it, the operator with
    the agent CLI and its tokens, and agent SSH on each agent-managed guest."""
    if planned(ctx, "workspace"):
        # The run makes the root when there is none yet, so a preview does not.
        root = {"workspace_browser_root": browser_root(ctx).read_text()}
        run_playbook(ctx, "agents", "workspace.yml", "workspace", workspace_inputs(ctx) | root)
    workspace_keys(ctx)
    if not planned(ctx, "operator"):
        return
    if not agent_credential(ctx):
        ctx.say("agents: no API key or subscription token for the agent CLI yet; paste one on the page and run setup again")
        return
    variables = operator_inputs(ctx) | {
        "operator_pve_token": tofu_output(ctx, "agents", "agent_token").strip(),
        "operator_pve_ca": pve_ca(ctx, "agents"),
        "operator_ca_root": ca_root(ctx, "agents"),
        "operator_step_password": guest_out(ctx, "agents", "step-ca", ["cat", f"{STEP}/secrets/agent-password"]).strip(),
        "operator_host_key": agent_host_key_line(ctx),
    }
    variables |= agent_page(ctx)
    run_playbook(ctx, "agents", "operator.yml", "operator", variables)
    keep_agent_key(ctx)
    key = ssh_user_ca(ctx, "agents")
    for name in agent_guests(ctx):
        run_playbook(ctx, "agents", "agent-ssh.yml", name, {"agent_ssh_user_ca_key": key})


def foresee_agents(ctx: Context) -> list[Step]:
    steps = []
    if planned(ctx, "workspace"):
        steps.append(step(ctx, "agents", "workspace.yml", "workspace", workspace_inputs(ctx), ("workspace_browser_root",)))
    if not planned(ctx, "operator") or not agent_credential(ctx):
        return steps
    key = ("agent_ssh_user_ca_key",)
    return [
        *steps,
        step(ctx, "agents", "operator.yml", "operator", operator_inputs(ctx), OPERATOR_READ),
        *(step(ctx, "agents", "agent-ssh.yml", name, {}, key) for name in agent_guests(ctx)),
    ]


def agent_host_key_line(ctx: Context) -> str:
    """The host's own key, for `ssh pve` on the operator to pin."""
    key = host_out(ctx, "agents", "cat /etc/ssh/ssh_host_ed25519_key.pub").split()
    return " ".join(key[:2])


def agent_repo(ctx: Context) -> dict:
    """NullBill's repository for the agent's pull requests: the owner's
    GitHub token and noreply identity (saved on the page), and identifiers
    of this server its pre-push hook refuses."""
    data = ctx.secrets.data
    login, user_id = data.get("agent_github_login", ""), data.get("agent_github_id", "")
    out = {"operator_denylist": agent_denylist(ctx), "operator_github_token": data.get("agent_github_token", "")}
    if login and user_id:
        out |= {"operator_git_name": login, "operator_git_email": f"{user_id}+{login}@users.noreply.github.com"}
    origin = subprocess.run(["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"], capture_output=True, text=True, check=False)
    if origin.returncode == 0 and origin.stdout.strip().startswith("https://"):
        out["operator_repo_url"] = origin.stdout.strip()
    return out


def agent_denylist(ctx: Context) -> list[str]:
    """What identifies this server or its owner and must never reach the
    public repository: the host's LAN address, people's logins, disk ids
    (they hold serials), partition UUIDs and labels, and the owner's own
    $NULLBILL_HOME/denylist.txt."""
    entries = {ctx.lan_host or ""}
    entries |= {p.get("login", "") for p in ctx.model.get("people", {}).values()}
    facts_path = ctx.home / "probe" / "latest" / "facts.json"
    facts = json.loads(facts_path.read_text()) if facts_path.exists() else {}
    for disk in facts.get("disks") or []:
        entries.add(disk.get("id", ""))
        for part in disk.get("partitions") or []:
            entries |= {str(part.get("uuid") or ""), str(part.get("label") or "")}
    own = ctx.home / "denylist.txt"
    if own.exists():
        entries |= {line.strip() for line in own.read_text().splitlines() if not line.lstrip().startswith("#")}
    # Short entries (a label like "Data") would refuse ordinary words.
    return sorted(e for e in entries if len(e) >= 6)


def keep_agent_key(ctx: Context) -> None:
    """The agent's public key for the page's root switch, and the host's
    authorized_keys line again while the switch is on: setup may have made
    the operator, and its key, anew."""
    key = guest_out(ctx, "agents", "operator", ["cat", "/home/agent/.ssh/nb-host.pub"]).strip()
    path = ctx.home / hostroot.PUBLIC_KEY
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(key + "\n")
    if hostroot.enabled(ctx.home):
        host_out(ctx, "agents", hostroot.command(hostroot.line(hostroot.public_key(ctx.home) or "", ctx.bare["guests"]["operator"]["ip"])))
        ctx.say("agents: the agent has root on the host (the page's switch is on)")


# The page keeps the SHA-256 of the agent's token, never the token itself.
AGENT_PAGE_TOKEN = "web/agent-token.sha256"


def agent_page(ctx: Context) -> dict:
    """The agent's way to run verify and read its output through the page
    (web/server.py), with the page's key pinned."""
    token = ctx.secrets.ensure("agent_page_token", lambda: secrets.token_urlsafe(32))
    path = ctx.home / AGENT_PAGE_TOKEN
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256(token.encode()).hexdigest() + "\n"
    if not path.exists() or path.read_text() != digest:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(digest)
    return {"operator_page_spki": page_spki(ctx, "agents")}


def agent_map(ctx: Context) -> list[dict]:
    """What the agent's rules tell it about the guests: name, address, zone,
    kind, and whether it may act on it."""
    guests = ctx.bare["guests"]
    return [
        {
            "name": name,
            "fqdn": fqdn(ctx, name),
            "ip": g["ips"][g["zone"]] if "ips" in g else g.get("ip") or g.get("template_ip", ""),
            "zone": g["zone"],
            "kind": g["kind"],
            "vmid": g.get("vmid") or g.get("template_vmid"),
            "agent_managed": bool(g.get("agent_managed")),
        }
        for name, g in sorted(guests.items())
    ]
