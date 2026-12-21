"""nullbill apply: bring the host and its guests to the plan.

Stages run in order and stop at the first failure (docs/adr/0005-apply.md).
Each stage is idempotent, so running apply again resumes. run.py holds the
order; each stage lives with what it needs:

- core.py: the run's Context, reaching a machine, running a playbook
- certs.py, host.py, provision.py (OpenTofu), kept.py (kept disks) and
  guests.py (the tofu stage), debian.py, network.py, platform.py, forge.py,
  workloads.py, agents.py: the stages, each with the `foresee_` function
  that says which playbooks it will run (preview.py)
- reach.py: SSH and Ansible for real; the tests pass a stand-in

What the rest of NullBill uses is named here."""

from nullbill.apply.agents import OWNER_KEYS, stage_agents
from nullbill.apply.certs import SPKI, TLS, both_roots, browser_root, ca_root, pve_ca, shipper_cert, stage_ca
from nullbill.apply.core import (
    FULL_NEXT,
    GUESTS,
    NTFY,
    ApplyError,
    Context,
    Step,
    built_guests,
    card_away,
    connection,
    guest_out,
    host_out,
    planned,
    run_playbook,
    split_target,
)
from nullbill.apply.debian import CODENAME, CONTROLLER_TRIED, COPY_S, LOOK, controller_release, guest_tool, stage_release
from nullbill.apply.forge import (
    BAKING_DIR,
    CLUSTER_VMS,
    NB_FORGEJO_OWNER,
    forget_bakes,
    image_print,
    linux_pools,
    retire,
    stage_ci,
    stage_forgejo,
)
from nullbill.apply.guests import DISKS_LOOK, MOVE_BACKUPS_S, give_usb, grow_disks, place_datastore, stage_tofu
from nullbill.apply.host import confirm_lan, desktop_host_inputs, stage_host
from nullbill.apply.kept import COPY, DISKS_FILE, LEGACY, PVESM_FREE, STORAGE_DISK, copy_disks
from nullbill.apply.network import stage_proxy, stage_router, stage_tailnet, stage_vpn
from nullbill.apply.platform import (
    FIRST_BACKUP_S,
    shippers,
    stage_backups,
    stage_logs,
    stage_monitoring,
    stage_postgres,
    stage_updates,
    tls_targets,
    update_guests,
)
from nullbill.apply.provision import (
    DOWNLOAD_RETRY_S,
    GUEST_RESOURCES,
    ISO_LIST,
    REMOVALS,
    api_token,
    forget_remade_vms,
    guest_removals,
    guests_made,
)
from nullbill.apply.reach import SshReach, clear_work
from nullbill.apply.run import FORESEEN, STAGE_MARK, STAGE_TIME, STAGES, Stage, run_apply, stage_verify
from nullbill.apply.workloads import (
    BUILD_MEMORY_MIB,
    NB_JELLYFIN,
    stage_custom,
    stage_desktop,
    stage_files,
    stage_games,
    stage_inference,
    stage_media,
    stage_torrents,
)

__all__ = [
    "ApplyError",
    "BAKING_DIR",
    "BUILD_MEMORY_MIB",
    "CLUSTER_VMS",
    "CODENAME",
    "CONTROLLER_TRIED",
    "COPY",
    "COPY_S",
    "Context",
    "DISKS_FILE",
    "DISKS_LOOK",
    "DOWNLOAD_RETRY_S",
    "FIRST_BACKUP_S",
    "FORESEEN",
    "FULL_NEXT",
    "GUESTS",
    "GUEST_RESOURCES",
    "ISO_LIST",
    "LEGACY",
    "LOOK",
    "MOVE_BACKUPS_S",
    "NB_FORGEJO_OWNER",
    "NB_JELLYFIN",
    "NTFY",
    "OWNER_KEYS",
    "PVESM_FREE",
    "REMOVALS",
    "SPKI",
    "STAGES",
    "STAGE_MARK",
    "STAGE_TIME",
    "STORAGE_DISK",
    "SshReach",
    "Stage",
    "Step",
    "TLS",
    "api_token",
    "both_roots",
    "browser_root",
    "built_guests",
    "ca_root",
    "card_away",
    "clear_work",
    "confirm_lan",
    "connection",
    "controller_release",
    "copy_disks",
    "desktop_host_inputs",
    "forget_bakes",
    "forget_remade_vms",
    "give_usb",
    "grow_disks",
    "guest_out",
    "guest_removals",
    "guest_tool",
    "guests_made",
    "host_out",
    "image_print",
    "linux_pools",
    "place_datastore",
    "planned",
    "pve_ca",
    "retire",
    "run_apply",
    "run_playbook",
    "shipper_cert",
    "shippers",
    "split_target",
    "stage_agents",
    "stage_backups",
    "stage_ca",
    "stage_ci",
    "stage_custom",
    "stage_desktop",
    "stage_files",
    "stage_forgejo",
    "stage_games",
    "stage_host",
    "stage_inference",
    "stage_logs",
    "stage_media",
    "stage_monitoring",
    "stage_postgres",
    "stage_proxy",
    "stage_release",
    "stage_router",
    "stage_tailnet",
    "stage_tofu",
    "stage_torrents",
    "stage_updates",
    "stage_verify",
    "stage_vpn",
    "tls_targets",
    "update_guests",
]
