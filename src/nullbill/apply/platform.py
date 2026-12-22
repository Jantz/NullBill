"""The stages every NullBill server has: updates, PostgreSQL, monitoring,
the command logs and the backups."""

import json
import shlex

from nullbill import backups, llm
from nullbill.apply.certs import BROWSER_CERT, both_roots, browser_cert, ca_root, page_url, shipper_ca, shipper_cert
from nullbill.apply.core import (
    NTFY,
    ApplyError,
    Context,
    Step,
    agent_guests,
    fqdn,
    guest_out,
    host_out,
    planned,
    proxy_url,
    run_playbook,
    run_playbooks,
    step,
    vm_out,
)
from nullbill.apply.kept import FILES
from nullbill.apply.provision import PBS_VARS, run_tofu
from nullbill.flows import PROXIED
from nullbill.model import NODE_EXPORTER, debian_guest, node_exporter_guest
from nullbill.proxy import PROXY, proxy_port

# What the updates role takes when it is told nothing (its defaults; a test
# keeps the two equal).
DEBIAN_ORIGINS = [
    "origin=Debian,codename=${distro_codename}-security,label=Debian-Security",
    "origin=Debian,codename=${distro_codename},label=Debian",
]

# The first backup of every guest, from the controller's side of one SSH call.
FIRST_BACKUP_S = 3 * 3600


def update_guests(ctx: Context) -> dict[str | None, dict]:
    """Each Linux guest that lives on, with its proxy and reboot settings."""
    owner_reboots = set(ctx.bare["updates"]["owner_reboots"])
    proxy = f"http://{ctx.bare['guests'][PROXY]['ip']}:{proxy_port(ctx.model)}"
    guests = {}
    for name, guest in ctx.bare["guests"].items():
        if not debian_guest(ctx.model["services"][name] | guest):
            continue
        # The router has its own uplink; other guests in a proxied zone
        # reach the mirrors through the proxy only.
        proxied = name != "router" and ctx.bare["zones"][guest["zone"]]["egress"] in PROXIED
        guests[name] = {
            "updates_apt_proxy": proxy if proxied else "",
            "updates_auto_reboot": name not in owner_reboots,
            "updates_reboot_time": ctx.bare["updates"]["reboot_at"],
            "updates_guest_agent": guest["kind"] == "vm",
            "updates_keep_host_keys": guest["kind"] == "vm",
            "updates_busy_ports": busy_ports(ctx, name),
        }
    # Nothing else brings Proxmox Backup Server its fixes: no pin names its
    # version, and its repository is not Debian's. The repository holds the
    # major made for this Debian only.
    if "pbs" in guests:
        guests["pbs"]["updates_origins"] = [*DEBIAN_ORIGINS, "origin=Proxmox,codename=${distro_codename}"]
    return guests


def busy_ports(ctx: Context, name: str) -> list[int]:
    """The service's own TCP ports, where a connection from outside means
    someone is using it (the updates role's nb-busy, until the service's
    role says what use is). Not node_exporter's, which monitoring scrapes
    all day, nor SSH, whose sessions nb-busy counts by themselves."""
    ports = {p["port"] for p in ctx.model["services"][name].get("ports", []) if p["proto"] == "tcp"}
    return sorted(ports - {22, NODE_EXPORTER["port"]})


def stage_updates(ctx: Context) -> None:
    run_playbooks(ctx, "updates", "updates.yml", update_guests(ctx), {})


def foresee_updates(ctx: Context) -> list[Step]:
    return [step(ctx, "updates", "updates.yml", name, extra) for name, extra in update_guests(ctx).items()]


def db_name(service: str) -> str:
    return service.replace("-", "_")


def postgres_clients(ctx: Context) -> list[str]:
    """Planned services the catalog lets reach PostgreSQL: one database each."""
    sources = [s for p in ctx.model["services"]["postgres"].get("ports", []) if p["port"] == 5432 for s in p["from"]]
    return [s.removeprefix("service:") for s in sources if s.startswith("service:") and planned(ctx, s.removeprefix("service:"))]


def postgres_inputs(ctx: Context) -> dict:
    guests = ctx.bare["guests"]
    databases = [
        {"name": db_name(c), "client": guests[c]["ip"], "password": ctx.secrets.ensure(f"postgres_{db_name(c)}")}
        for c in postgres_clients(ctx)
    ]
    return {
        "postgres_listen": [guests["postgres"]["ip"]],
        "postgres_tls_name": fqdn(ctx, "postgres"),
        "postgres_databases": databases,
    }


def stage_postgres(ctx: Context) -> None:
    if not planned(ctx, "postgres"):
        return
    run_playbook(ctx, "postgres", "postgres.yml", "postgres", postgres_inputs(ctx))


def foresee_postgres(ctx: Context) -> list[Step]:
    return [step(ctx, "postgres", "postgres.yml", "postgres", postgres_inputs(ctx))] if planned(ctx, "postgres") else []


def tls_targets(ctx: Context) -> list[str]:
    """Endpoints that speak TLS from the first byte, so blackbox can see their
    certificates renew; PostgreSQL negotiates TLS inside its own protocol."""
    ports = {"step-ca": 443, "monitoring": 3100, "forgejo": 443, "runner-dispatcher": 8443, llm.GATEWAY: llm.GATEWAY_PORT}
    return [f"{fqdn(ctx, n)}:{p}" for n, p in ports.items() if planned(ctx, n)]


def monitoring_inputs(ctx: Context) -> dict:
    guests = ctx.bare["guests"]
    topic = ctx.secrets.data.get("ntfy_topic")
    return {
        "monitoring_node_targets": [f"{fqdn(ctx, n)}:9100" for n, g in guests.items() if node_exporter_guest(g)],
        "monitoring_host_target": f"pve.{ctx.bare['domain']}:9100",
        "monitoring_tls_targets": tls_targets(ctx),
        "monitoring_tls_name": fqdn(ctx, "monitoring"),
        "monitoring_ntfy_url": NTFY + topic if topic else "",
        "monitoring_healthchecks_url": ctx.secrets.data.get("healthchecks_url", ""),
        "monitoring_page_url": f"{page_url(ctx)}#alerts",
        "monitoring_https_proxy": proxy_url(ctx, "monitoring"),
        # Who may query Loki through the gate: the operator's agent (its
        # rules point it there). Grafana and verify ask Loki on localhost.
        "monitoring_loki_readers": [guests[n]["ip"] for n in LOKI_READERS if n in guests],
        # Whose lines Loki takes: the names shipper_cert puts on certificates.
        "monitoring_loki_tenants": [*shippers(ctx), HOST_SHIPPER],
    }


LOKI_READERS = ("operator",)


def monitoring_vars(ctx: Context) -> dict:
    """monitoring_inputs, and the roots it trusts as the server holds them."""
    return monitoring_inputs(ctx) | {
        "monitoring_probe_ca": both_roots(ctx, "monitoring"),
        "monitoring_shipper_ca": shipper_ca(ctx, "monitoring"),
    }


def stage_monitoring(ctx: Context) -> None:
    if not planned(ctx, "monitoring"):
        return
    cert, key = browser_cert(ctx, "monitoring", "monitoring", ctx.bare["guests"]["monitoring"]["ip"])
    variables = monitoring_vars(ctx) | {"monitoring_browser_cert": cert, "monitoring_browser_key": key}
    if not variables["monitoring_ntfy_url"]:
        ctx.say("monitoring: no ntfy topic yet, so alerts stay on the server; set a password on the page to make one")
    run_playbook(ctx, "monitoring", "monitoring.yml", "monitoring", variables)
    # The role makes it once on the guest; keep it with the owner's secrets.
    password = guest_out(ctx, "monitoring", "monitoring", ["cat", "/etc/grafana/admin-password"]).strip()
    ctx.secrets.set("grafana_admin_password", password)


def foresee_monitoring(ctx: Context) -> list[Step]:
    if not planned(ctx, "monitoring"):
        return []
    read = ("monitoring_probe_ca", "monitoring_shipper_ca", *BROWSER_CERT["monitoring"])
    return [step(ctx, "monitoring", "monitoring.yml", "monitoring", monitoring_inputs(ctx), read)]


def shippers(ctx: Context) -> list[str]:
    """Guests whose agent commands and SSH logins go to Loki: the operator,
    agent-managed guests, and the VMs that run sshd."""
    guests = ctx.bare["guests"]
    vms = [n for n, g in guests.items() if g["kind"] == "vm" and debian_guest(ctx.model["services"][n] | g)]
    return [n for n in guests if n in ("operator", FILES) or n in agent_guests(ctx) or n in vms]


# The host label and certificate name of the PVE host's own shipper.
HOST_SHIPPER = "pve"


def shipper_inputs(ctx: Context, name: str | None) -> dict:
    """Where a shipper guest, or the host (None), pushes and under which name.
    The host asks the owner's LAN for names, so it is given the gate's address."""
    gate = fqdn(ctx, "monitoring")
    found: dict = {"log_shipper_url": f"https://{gate}:3100/loki/api/v1/push", "log_shipper_host": name or HOST_SHIPPER}
    if name is None:
        found["log_shipper_resolve"] = {gate: ctx.bare["guests"]["monitoring"]["ip"]}
    return found


def stage_logs(ctx: Context) -> None:
    """Agent commands and SSH logins to Loki, from each shipper guest and
    from the PVE host. The host asks the owner's LAN for names, so it is
    given the gate's address."""
    if not planned(ctx, "monitoring"):
        return
    root = ca_root(ctx, "logs")
    for name in [*shippers(ctx), None]:
        label = name or HOST_SHIPPER
        cert, key = shipper_cert(ctx, "logs", label)
        variables = shipper_inputs(ctx, name) | {"log_shipper_ca": root, "log_shipper_cert": cert, "log_shipper_key": key}
        run_playbook(ctx, "logs", "log-shipper.yml", name, variables)


def foresee_logs(ctx: Context) -> list[Step]:
    if not planned(ctx, "monitoring"):
        return []
    read = ("log_shipper_ca", "log_shipper_cert", "log_shipper_key")
    return [step(ctx, "logs", "log-shipper.yml", name, shipper_inputs(ctx, name), read) for name in [*shippers(ctx), None]]


def encryption_key(ctx: Context) -> str:
    """The key the host encrypts backups with, made on the host by PVE's own
    client and kept in secrets, so a copy outlives the host. A key the host
    already holds is kept rather than replaced."""
    held = f"{backups.PRIV_DIR}/{backups.STORAGE}.enc"
    make = (
        f"if [ -s {held} ]; then cat {held}; else d=$(mktemp -d) && "
        'proxmox-backup-client key create --kdf none "$d/key.json" >/dev/null && cat "$d/key.json"; rc=$?; rm -rf "$d"; exit $rc; fi'
    )

    def new() -> str:
        ctx.say("backups: made the backup encryption key; keep a paper copy (docs/runbooks/pbs-encryption-key.md)")
        return host_out(ctx, "backups", f"bash -c {shlex.quote(make)}").strip()

    return ctx.secrets.ensure("pbs_encryption_key", new)


def pbs_inputs(ctx: Context) -> dict:
    return {"pbs_disk": backups.DISK_PATH, "pbs_proxy_url": proxy_url(ctx, "pbs")}


def stage_backups(ctx: Context) -> None:
    """PBS with its datastore volume, then the host's PBS storage and
    nightly job, which OpenTofu adds once it has PBS's fingerprint and token."""
    if not backups.enabled(ctx.plan):
        return
    run_playbook(ctx, "backups", "pbs.yml", "pbs", pbs_inputs(ctx))
    token = json.loads(vm_out(ctx, "backups", "pbs", "sudo cat /root/nullbill/pbs-token.json"))["value"]
    info = vm_out(ctx, "backups", "pbs", "sudo proxmox-backup-manager cert info")
    fingerprint = next((line.split(": ", 1)[1].strip() for line in info.splitlines() if line.startswith("Fingerprint (sha256):")), "")
    if not fingerprint:
        raise ApplyError("backups", "pbs: no certificate fingerprint in proxmox-backup-manager cert info")
    before = {name: ctx.secrets.data.get(name) for name in PBS_VARS}
    encryption_key(ctx)
    ctx.secrets.set("pbs_fingerprint", fingerprint)
    ctx.secrets.set("pbs_token_secret", token)
    if any(ctx.secrets.data.get(name) != value for name, value in before.items()):
        run_tofu(ctx, "backups", init=False)
    # A guest without a backup yet gets one now, so verify can check age and
    # restore from the first run on, not only after the first night.
    listing = json.loads(host_out(ctx, "backups", backups.LIST) or "[]")
    missing = backups.unbacked(ctx.plan, listing)
    if missing:
        ctx.say(f"backups: first backup of {len(missing)} guests now; this can take a while")
        argv = ["vzdump", *map(str, missing), "--storage", backups.STORAGE, "--mode", "snapshot", "--notes-template", "{{guestname}}"]
        host_out(ctx, "backups", shlex.join(argv), timeout=FIRST_BACKUP_S)
    # Monitoring sees the job and the first backups now, not within the hour.
    host_out(ctx, "backups", backups.METRICS)
    ctx.say(f"backups: nightly at {backups.SCHEDULE} to {backups.STORAGE}, encrypted on the host")


def foresee_backups(ctx: Context) -> list[Step]:
    return [step(ctx, "backups", "pbs.yml", "pbs", pbs_inputs(ctx))] if backups.enabled(ctx.plan) else []
