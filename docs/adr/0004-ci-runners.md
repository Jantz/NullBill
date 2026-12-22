# ADR 0004: One throwaway VM per CI job

Status: proposed, awaiting owner review

## Context

M5 runs Forgejo Actions for code the owner, people with the `default` role,
and the agent push. A job is arbitrary code. It must not see another job's
files or credentials, must not keep anything between jobs, and must not
reach anything a build has no business with. A long-lived runner with a
Docker socket fails all three, because a job that escapes its container
owns the runner and every later job.

## Decision

Each job runs on its own linked clone of a golden VM, which is destroyed
when the job ends.

| Piece | What it does | Where |
| --- | --- | --- |
| Golden image | Debian with `forgejo-runner` (pinned by checksum) and a boot unit. apply bakes it, then converts it to a PVE template. | `ansible/roles/ci_runner`, `tofu.py` |
| Dispatcher | Polls Forgejo for waiting jobs. Per job, it registers an ephemeral runner, clones the template into the `nb-ci` pool with a random one-time nonce in the SMBIOS serial, and starts the clone. It destroys the clone when it stops. | `ansible/roles/runner_dispatcher` (`nb-dispatcher`) |
| Handoff | At boot the clone reads its serial and fetches its registration once over TLS (`:8443`), as root from a port below 1024; the dispatcher answers only such a request from the pool's clone range, and a refused one leaves the nonce. It runs exactly that job (`one-job --handle`) as the unprivileged `runner` user, then powers off. | `nb-runner-job`, `nb-dispatcher` |
| PVE token | Clone the templates; create, start, stop, set the serial of, and destroy VMs in `nb-ci`; disk on the guest storage; the pool zones' bridges. Nothing on `/` or any other guest. | `ci.py`, `tofu.py` |
| Network | Clones live in `build`. They reach Forgejo on 443, the dispatcher on 8443 (nothing else in `build` does), and the internet only through the egress proxy. The dispatcher, outside `build`, alone reaches the PVE API. | `catalog.yaml`, `flows.py` |
| Limits | Clones that never fetch their job are stopped after 5 minutes. A pool has a time limit per job and a fixed VMID range no larger than the zone's DHCP range. | `nb-dispatcher`, `plan.py` |

Alternatives considered:

- **Forgejo Runner in daemon mode with Docker or LXC on one VM.** It is
  simpler, but jobs share a kernel and a host that persists.
- **Pass the registration through cloud-init.** PVE stores cloud-init
  values in the VM config, where anything with `VM.Audit` reads them, and
  that includes the agent. The serial holds only a nonce, which is useless
  once fetched.

  2026-11-18: before it is fetched, the nonce was enough. The agent reads
  every clone's serial with its token (PVEAuditor on `/`), and the
  workspace, where it has a shell, is in `build`, which reached 8443: it
  could take a clone's registration first, run the job itself and get its
  Actions secrets. Now only the pool's clone range reaches 8443 (the clones'
  ipfilter keeps them in it) and the dispatcher hands a registration only
  to a request from that range and from a port below 1024, which only
  root binds; the agent reaches clones over SSH as its unprivileged
  `agent` user. Root on one clone (a job that gets root) with a nonce from
  the agent could still take another clone's; binding each clone to its
  own address needs addresses fixed per VMID, which DHCP does not give.
- **Let the clone register itself with a shared token.** A job could then
  read the token and register runners of its own.

## Consequences

- A job starts after a clone boots (tens of seconds) instead of at once.
- Clones are as many as the plan sizes for (`count`). Further jobs wait.
- The golden image changes only when apply re-bakes it. It carries what
  jobs usually call (`ci_runner_packages`), since they run without root;
  other tools a job fetches come through the proxy's allow-list.
- The dispatcher's container holds a Forgejo admin token (scope
  `write:admin`). It sits outside `build`, takes no job code, and its only
  port is the handoff.
- `verify` proves the token's grants and the dispatcher's handoff on a
  deployed host. The dispatcher's container check runs a real job through
  a real Forgejo with a stand-in PVE API. Real clones need a PVE host.

Amended 2026-12-22: three limits end a job that runs too long, each a
little later than the one before, so that the job's own log says so first:
the runner's (5 h 50 min, `ci_runner_job_timeout`), Forgejo's
(`ENDLESS_TASK_TIMEOUT`, 5 h 55 min) and the dispatcher's (6 h, when the
clone is stopped). Forgejo's and the runner's defaults, both 3 h, had ended
jobs the dispatcher would have let run. With no job waiting and no clone
about, the dispatcher asks Forgejo for jobs every few seconds as before, and
Proxmox and Forgejo's list of runners once a minute.
