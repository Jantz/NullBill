"""Certificates apply hands out: the browser CA's for what the owner opens
(browserca.py), step-ca's for the guests among themselves, and the log
shippers'."""

import os
import shlex
from pathlib import Path

from nullbill import browserca, desktop, llm
from nullbill.apply.core import (
    ApplyError,
    Context,
    Step,
    _on_machine,
    ensure_on,
    fqdn,
    guest_out,
    host_out,
    run_playbook,
    run_playbooks,
    step,
)

SPKI = 'openssl x509 -in "$1" -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64'


def page_spki(ctx: Context, stage: str) -> str:
    """The page's public key, for clients that pin it."""
    cert = ctx.home / "web" / "cert.pem"
    rc, out = ctx.reach.local(["sh", "-c", SPKI, "sh", str(cert)], ctx.home, dict(os.environ), capture=True)
    if rc != 0 or not out.strip():
        raise ApplyError(stage, f"cannot read the page's key from {cert} (exit {rc}); is `nullbill web` set up?")
    return out.strip()


def page_url(ctx: Context) -> str:
    return f"https://{ctx.bare['guests']['nullbill']['ip']}:8443/"


def browser_root(ctx: Context) -> Path:
    return browserca.root(ctx.home, ctx.bare["domain"], ctx.model["network"]["base"])


def browser_cert(ctx: Context, stage: str, name: str, address: str) -> tuple[str, str]:
    """name's certificate and key for browsers, which open it by address."""
    directory = ctx.home / browserca.DIR
    crt, key = directory / f"{name}.crt", directory / f"{name}.key"
    if browserca.issue(ctx.home, browser_root(ctx), crt, key, browserca.sans([fqdn(ctx, name)], [address])):
        ctx.say(f"{stage}: made {name}'s certificate for browsers")
    return crt.read_text(), key.read_text()


def page_certificate(ctx: Context) -> None:
    """The page's certificate from the browser CA, for the key it has, so the
    on-site screen's and the agents' pins of that key still hold. The page
    takes it up within a minute (web/server.py)."""
    web = ctx.home / "web"
    wanted = browserca.sans([fqdn(ctx, "nullbill")], [ctx.bare["guests"]["nullbill"]["ip"]])
    if browserca.issue(ctx.home, browser_root(ctx), web / "cert.pem", web / "key.pem", wanted):
        ctx.say("ca: gave the page a certificate from the browser CA")


def pve_ca(ctx: Context, stage: str) -> str:
    """What PVE API clients trust: PVE's CA, and the browser CA, whose
    certificate the host serves once the LAN is closed (stage_host)."""
    return host_out(ctx, stage, "cat /etc/pve/pve-root-ca.pem") + browser_root(ctx).read_text()


STEP = "/etc/step-ca"


def ca_root(ctx: Context, stage: str) -> str:
    return guest_out(ctx, stage, "step-ca", ["cat", f"{STEP}/certs/root_ca.crt"])


def ca_token(ctx: Context, stage: str, name: str) -> str:
    """A one-time token for name's first certificate, made on the CA guest so
    the provisioner password never leaves it."""
    fqdn = f"{name}.{ctx.bare['domain']}"
    argv = ["env", f"STEPPATH={STEP}", "step", "ca", "token", fqdn, "--san", fqdn]
    argv += ["--ca-url", f"https://step-ca.{ctx.bare['domain']}", "--root", f"{STEP}/certs/root_ca.crt"]
    argv += ["--provisioner", "admin", "--provisioner-password-file", f"{STEP}/secrets/password"]
    return guest_out(ctx, stage, "step-ca", argv).strip()


# Each TLS service, the group that reads its key and what reloads it.
TLS = {
    "postgres": ("postgres", "systemctl reload postgresql"),
    "monitoring": ("www-data", "systemctl reload nginx"),
    "forgejo": ("www-data", "systemctl reload nginx"),
    "runner-dispatcher": ("nb-dispatcher", "systemctl restart nb-dispatcher"),
    llm.GATEWAY: ("www-data", "systemctl reload nginx"),
}


def stage_ca(ctx: Context) -> None:
    """The page's certificate for browsers, step-ca, then a certificate for each planned TLS service."""
    page_certificate(ctx)
    domain = ctx.bare["domain"]
    run_playbook(ctx, "ca", "step-ca.yml", "step-ca", {"step_ca_domain": domain})
    root = ca_root(ctx, "ca")
    targets = cert_targets(ctx)
    # A guest without a certificate good for another hour (they last 24 h,
    # so one runs out while the server is off) gets a one-time token for a
    # new one, and the role runs there whatever its inputs; all at once.
    lapsed = {name for name in targets if name is not None and not cert_valid(ctx, name)}
    tokens: dict[str | None, dict] = {name: {"tls_cert_token": ca_token(ctx, "ca", name)} for name in sorted(lapsed)}
    variables = {"tls_cert_ca_url": f"https://step-ca.{domain}", "tls_cert_ca_root": root}
    run_playbooks(ctx, "ca", "tls-cert.yml", targets, variables, force=lapsed, fresh=tokens)


def foresee_ca(ctx: Context) -> list[Step]:
    domain = ctx.bare["domain"]
    url = {"tls_cert_ca_url": f"https://step-ca.{domain}"}
    certs = [step(ctx, "ca", "tls-cert.yml", name, extra | url, ("tls_cert_ca_root",)) for name, extra in cert_targets(ctx).items()]
    return [step(ctx, "ca", "step-ca.yml", "step-ca", {"step_ca_domain": domain}), *certs]


def cert_targets(ctx: Context) -> dict[str | None, dict]:
    """Each planned TLS service with what its certificate is named and who reads it."""
    domain = ctx.bare["domain"]
    return {
        name: {"tls_cert_name": f"{name}.{domain}", "tls_cert_group": group, "tls_cert_reload": reload}
        for name, (group, reload) in TLS.items()
        if name in ctx.bare["guests"]
    }


def cert_valid(ctx: Context, name: str) -> bool:
    """Whether name's tls_cert certificate is good for another hour, as the role asks."""
    ensure_on(ctx, "ca", [name])
    path = shlex.quote(f"/etc/nullbill/tls/{name}.{ctx.bare['domain']}.crt")
    rc, out = _on_machine(ctx, name, f"openssl x509 -checkend 3600 -noout -in {path} >/dev/null 2>&1 && echo valid || true")
    return rc == 0 and out.strip() == "valid"


SHIPPER_CA = "shipper-ca"
# Renewed by the apply that finds fewer than 30 days left.
SHIPPER_DAYS = 825
EC = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]


def openssl(ctx: Context, args: list[str]) -> int:
    directory = ctx.home / SHIPPER_CA
    directory.mkdir(mode=0o700, exist_ok=True)
    rc, _ = ctx.reach.local(["openssl", *args], directory, {}, capture=True)
    return rc


def shipper_ca(ctx: Context, stage: str) -> str:
    """The CA whose certificates Loki's gate takes pushes from. Its key stays
    in NULLBILL_HOME, so no guest, and not the agent, can mint one."""
    crt = ctx.home / SHIPPER_CA / "ca.crt"
    if not crt.exists():
        args = ["req", "-x509", *EC, "-days", "3650", "-subj", "/CN=NullBill log shipper CA", "-keyout", "ca.key", "-out", "ca.crt"]
        if openssl(ctx, args) != 0:
            raise ApplyError(stage, "openssl could not make the log shipper CA")
        ctx.say(f"{stage}: made the log shipper CA in {crt.parent}")
    return crt.read_text()


def shipper_cert(ctx: Context, stage: str, name: str) -> tuple[str, str]:
    """name's push certificate and key, made again when under 30 days remain."""
    shipper_ca(ctx, stage)
    directory = ctx.home / SHIPPER_CA
    crt, key = directory / f"{name}.crt", directory / f"{name}.key"
    if not crt.exists() or openssl(ctx, ["x509", "-checkend", str(30 * 86400), "-noout", "-in", crt.name]) != 0:
        steps = (
            ["req", *EC, "-subj", f"/CN={name}", "-keyout", key.name, "-out", f"{name}.csr"],
            ["x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial"]
            + ["-days", str(SHIPPER_DAYS), "-out", crt.name],
        )
        for args in steps:
            if openssl(ctx, args) != 0:
                raise ApplyError(stage, f"openssl could not make {name}'s log shipper certificate")
        ctx.say(f"{stage}: made {name}'s log shipper certificate")
    return crt.read_text(), key.read_text()


def trust_ca(ctx: Context, stage: str, names: list[str]) -> None:
    """step-ca's root in each guest's system store, so its clients check the
    certificates NullBill's services present."""
    root = ca_root(ctx, stage)
    install = "cat > /usr/local/share/ca-certificates/nullbill-root.crt && update-ca-certificates >/dev/null"
    for name in names:
        guest_out(ctx, stage, name, ["sh", "-c", install], stdin=root)


def ssh_user_ca(ctx: Context, stage: str) -> str:
    return guest_out(ctx, stage, "step-ca", ["cat", f"{STEP}/certs/ssh_user_ca_key.pub"]).strip()


def both_roots(ctx: Context, stage: str) -> str:
    """What clients of Forgejo's name trust, and monitoring's certificate
    probes: Forgejo's name has the browser CA's certificate (stage_forgejo),
    step-ca's root covers the rest."""
    return ca_root(ctx, stage).strip() + "\n" + browser_root(ctx).read_text()


# The browser CA's certificate and key as a role takes them: signed by the
# run, and signed again when under 90 days remain.
BROWSER_CERT = {
    "host_baseline": ("host_baseline_api_cert", "host_baseline_api_key"),
    "monitoring": ("monitoring_browser_cert", "monitoring_browser_key"),
    "forgejo": ("forgejo_browser_cert", "forgejo_browser_key", "forgejo_browser_root"),
    "model_gateway": ("model_gateway_browser_cert", "model_gateway_browser_key"),
    "desktop": desktop.CERT_INPUTS,
}
