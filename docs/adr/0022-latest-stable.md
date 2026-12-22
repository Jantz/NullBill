# ADR 0022: Latest stable, daily, with every version still pinned

Status: accepted (the owner asked for it, 2026-11-13: "I want latest stable
installs that get auto updated by NullBill systems automatically daily.
Upgrade every service not just qBittorrent", and on the one open choice
picked "Small updates auto, big ones ask")

## Context

Two rules were in place and both stay:

- What is not Debian's is pinned: a version with a checksum, a signature or
  a commit, so a changed download fails instead of running.
- Debian's own packages update by themselves every night
  (unattended-upgrades, `ansible/roles/updates`), from Debian's origins
  only.

The result of the first rule was that a pin moved when somebody thought of
it. Forgejo sat two major versions back, guests ran Debian 12 while the
host ran 13, and the download client was the one Debian 12 ships, from
2023. The owner asked why, and then for the opposite: newest stable
everywhere, kept there daily, without him.

"Just install latest at setup time" would give that and lose the first
rule: nobody could say which bytes a server runs, a vendor's bad release
would reach every server the hour it appears, and no check would have
seen the combination before it runs.

What was checked before deciding (2026-11-13), each against the vendor's
own index or file:

- Every pinned program has a place that names its newest stable release
  and gives a checksum, a signature or a commit for it: Forgejo and its
  runner (Codeberg's releases, signed; the signing key's fingerprint is
  in `tools/pins`), Grafana, Loki, step-ca, Tailscale and Jellyfin (their
  apt indexes), LiteLLM (PyPI), llama.cpp and qBittorrent (tags), the
  agent CLI (npm's `stable` tag), Minecraft, Paper, Fabric, Terraria and
  Factorio (the vendors' own lists), Debian's cloud image and Proxmox's
  container template (their checksum files).
- qBittorrent publishes no Linux build of the headless program, only
  source. 5.3.0 builds against what Debian 13 ships (Qt 6.8, libtorrent
  2.0.11, Boost 1.83) in about ten minutes with one compiler in 2 GiB.
  Its API changed since 4.5: `torrents/stop` and `start` for `pause` and
  `resume`, state `stoppedDL`, and a sign-in answered by status alone.
- Debian 13 has what the roles took from elsewhere on Debian 12: Java 25
  for Minecraft (`openjdk-25-jre-headless`), Vulkan headers new enough for
  llama.cpp, PostgreSQL 17, Python 3.13.
- A Debian 12 container with PostgreSQL 15 and data in it upgrades to
  Debian 13 in place with apt's own steps, and Debian's
  `pg_upgradecluster` moves the cluster to 17 (`tools/check-release` does
  this on every CI run).
- The pinned Debian 13 cloud image boots under QEMU with a cloud-init
  seed on a SCSI CD-ROM, as OpenTofu attaches it: the user and key are
  made, and the network comes up through netplan and systemd-networkd
  with no ifupdown installed, which is what the router role expects from
  Debian 12's image.
- NVIDIA's `latest.txt` gave different answers to the same question within
  minutes. The driver is not followed.

## Decision

One mechanism, in three places.

**1. In the repository: every pin moves daily, after every check.**
`src/nullbill/data/pins.yaml` lists each pin: the file and key that hold
it, and how big a step waits for the owner. `tools/pins bump` asks each
vendor for its newest stable release and writes version and checksum into
the place the pin lives. `.github/workflows/pins.yml` runs it once a day,
regenerates what the tests keep equal to the pins, commits to the branch
`pins`, starts the whole of `check.yml` there as a run of that branch
(every role's container check installs and runs the new versions for
real; a run of the branch shares no cache or token with main's runs),
waits for it and only then fast-forwards main. A vendor that cannot be
read keeps its pin; the others move. Nothing ever moves back.

Amended 2026-11-18, after a review: vendors' answers, PyPI's packages and
the tests run in a job whose token can write nothing, and what they leave
is only a patch. A job that runs nothing but git applies it, refuses it
unless every file it changes is pin data (`PIN_PATHS`, equal to
`pins.paths()`), pushes it to `pins`, and the job that fast-forwards main
checks the same again. A vendor's answer is never written as it came:
`pins.WRITES` says what each value may look like (a version, a hash of
its length, an address on the vendor's own host), since Ansible templates
these files, and apt versions are read only from an index the
repository's signed InRelease names.

Amended 2026-12-21, after the job had failed every day since it was made
(a test compared the moved pins with the commit; one pin's failure held
all of them): one version that fails no longer holds the rest.
`tools/pins bump --tested` runs the tests with everything moved and, when
they fail, runs the failed ones again for each step alone, and leaves out
the steps that fail. When a job of `check.yml` fails on the branch, the
workflow starts itself once more without the versions that job is about
(`tools/pins suspects`: the pins whose files belong to the role the job
checks). What was left out is tried again the next day. The issue holds
what stayed and why, in one comment that is kept up to date, and is
closed when everything moved.

**2. On the server: main's pins are followed nightly.** Between 03:00 and
06:00 the page looks for an update, installs it (`nullbill upgrade`) and,
when the update changes what setup builds, runs setup. It installs by
itself only a range that changes nothing but pin data: the keys
`tools/pins bump` writes, each to a value a pin may hold, and the files
the tests regenerate (`version.not_pins`, amended 2026-11-18). main takes
pushes from more than the daily job, the agents' GitHub token among them,
and an update runs as root on the controller; anything else waits for
the owner's **Update NullBill**, and ntfy says so once per waiting
commit. The owner gets one ntfy
message when something was installed or something waits. A switch on the
Updates page turns it off. It does not run setup over choices the owner
saved and has not started, or over guests waiting to be deleted, and it
sets up only an update it installed itself that night: after the owner's
own update, a failed or stopped run, or a setup run that failed on an
earlier night, setup is the owner's to start. The hours are the NullBill
container's local time.

**3. Big steps wait for a yes.** `hold` in the table is the number of
leading version numbers that may not change by themselves: 1 for most
(Forgejo 17 to 18 waits, 17.0 to 17.1 does not), 2 where the second
number is the breaking one (step-ca 0.x), `all` for Terraria and
Minecraft, whose players need the exact version (and every plugin and mod
names one Minecraft; a new Minecraft is not even offered until Paper and
Fabric have a build for it). A held step that
touches a service this server runs stops the night before anything is
installed; the Updates page lists it as "Waits for your yes" and **Update
NullBill** is that yes. A server that does not run the service is not
asked; one whose last run left no plan to tell is asked about every held
step.

Debian in the guests is such a step, moved by hand in the table
(`by_hand`), since it needs work each time:

- New guests are made from Debian 13 images. A guest that exists keeps
  the image it was made from (OpenTofu ignores a newer one), so a new
  image pin never replaces a guest.
- apply's `release` stage, right after OpenTofu, upgrades each guest from
  before in place (`src/nullbill/release.py`,
  `src/nullbill/data/nb-release-upgrade`): a PVE snapshot first, or a
  backup where PVE cannot snapshot (a bind mount), and no upgrade without
  one; packages downloaded before any is installed; a unit of its own
  inside the guest; a restart; then a look at what the guest says it
  runs. A failed upgrade, or a guest that does not answer after its
  restart, puts the guest back from its snapshot and stops the run. A
  guest whose copy is a backup is not put back by NullBill; a run refuses
  to go on while a guest holds an upgrade that began and neither finished
  nor was put back, and leaves its copy alone. Snapshots are deleted a
  week later by the next run.
- Which guests are from before is asked of the guests, never taken from a
  file: a guest OpenTofu makes is written down as new when it is made,
  every other is asked once which Debian it runs.
- Only Debian's packages move in that step. Packages from a vendor's
  repository are held while it runs and let go after, so a vendor's
  newest does not come in past its pin; the role moves it afterwards.
- PostgreSQL 15's cluster is moved to 17 by Debian's `pg_upgradecluster`
  in the same step; the old cluster stays on disk, stopped.
- The container NullBill itself runs in goes last, after the run ended
  well, as a unit of its own (`tools/upgrade-controller`), which waits
  for the run to end and write down how it ended before the host takes
  the snapshot; the page is away for about ten minutes. A failure has the
  host roll it back, with the log kept on the host; it is tried again by
  itself only with a newer NullBill (`controller-release.json` holds the
  commit), and its snapshot goes after a week too.
- A CI pool's image is made again from the new image by the ci stage.
- Services of the owner's own stay on the Debian they were made with:
  NullBill does not know their programs.
- Until the upgrade ran, a run of one stage alone is refused: the roles
  are written for one release.

The download client is built from source at a pinned tag and commit in its
guest, as llama.cpp is; apply lends the container memory for the build.
Minecraft's Java and llama.cpp's Vulkan headers are Debian's now, which
update nightly with the rest of Debian.

The router asks the home router for a port (ADR 0014) without Debian's
`natpmpc`: Debian 13's refuses a home router whose own address is not a
public one before it asks for anything, so `nb-portmap` speaks NAT-PMP
itself (one UDP request, RFC 6886) and the package is no longer
installed. UPnP stays with Debian's `upnpc`.

## Not followed

OpenTofu and its Proxmox provider, sops, Ansible and its collections,
gitleaks, the models' files and the NVIDIA driver. They move by hand, as
before. A model is a choice, not a version. Proxmox VE's point releases
are followed on the host since the amendment below; a major release of
Proxmox VE or Debian stays the owner's step.

## Consequences

- A server runs what main pinned the day before, and every server on the
  same commit runs the same bytes. The delay is one check run.
- A vendor's broken release reaches main only if every check passes with
  it, and reaches a server one night later. A break the checks do not see
  does reach servers; **Update NullBill** then has nothing to go back to
  by itself. Going back is a commit that moves the pin back and marks it
  `by_hand` in the table, so the daily job leaves it until somebody
  removes the mark.
- One failing bump holds back itself (and what moves with it, such as
  Paper with Minecraft), not the day's others. A failure that no single
  version causes still holds all of them.
- The daily job pushes to main with the repository's own token. It
  changes pins, the files tests regenerate, and LiteLLM's lock; nothing
  else, and both its git job and the server refuse anything else.
- A change to NullBill itself reaches a server only when its owner
  presses Update NullBill.
- Services restart at night when their version moved. A game server with
  players on it is restarted too; the nightly window is the mitigation.
- First use on a server built before this: the Updates page shows Debian
  and Forgejo (15 to 17) as waiting. After the owner's yes, the review
  says which guests are upgraded, and that run takes much longer than
  usual: every guest is away in turn for some minutes.

## Known limits of the Debian upgrade

Found by a review of the first version (2026-11-13) and left as they are:

- Room is measured before any guest is changed (the owner asked for it
  after the review): each guest has apt work the upgrade out against the
  new release's lists in a folder of its own and compares what it needs
  with what is free; the guests' storage must have five times what the
  guests download, for the blocks their snapshots keep. That factor is an
  estimate (archives, plus the unpacked packages at three to four times
  their archives), not a measurement on a thin pool, and what the guests
  write during the week after is not in it. The room for a backup in
  place of a snapshot is not measured; a backup that fails leaves the
  guest untouched.
- A vendor's repository in a guest that has no suite for the new release
  fails the measuring, so the run stops before any guest is changed.
- The file shares' backup before the upgrade includes the copies of kept
  disks that are that guest's own volumes, so it can be large and slow.
- The review's rows per machine (ADR 0018) do not know the release
  stage: the review's reason says that guests are upgraded, the rows do
  not say "restarts".
- A guest with a backup as its copy is restored by the owner, by hand.
- Forgejo goes from 15 to 17 in one step. Forgejo migrates its database
  at start and the role check passes on 17 with a new database; a
  database from 15 was not moved in a check. The postgres guest's
  snapshot from the same run is the way back.

## Amendment, 2026-12-05: the server follows its vendors itself

Status: accepted (the owner asked for it, 2026-12-05: keep the server up
to date without GitHub; Grafana 13.3.1 to 13.3.2 and Loki 3.7.9 to 3.7.11
should install overnight by themselves, and so should a Proxmox 9.x point
release).

### Context

The daily job above moves pins on GitHub, and a server takes them only
through the night's update from main. When GitHub's job fails, waits on a
check or is off, nothing moves, and the owner decided on 2026-11-18 that
the night installs only pin data unattended: any change to NullBill's own
code waits for **Update NullBill**. That stays. Proxmox VE itself got
Debian's security updates only, and a PVE point release waited for the
owner by hand.

### Decision

The NullBill container asks the vendors itself, in the same window
(03:00 to 05:59, `nullbill nightly <part>`, one job per part started by
the page, each part with its own switch on **Updates**):

- **pins**: `nullbill/vendors.py` holds the readers `tools/pins` used
  (moved there, one copy): the same checksums, signatures and signed
  InRelease indexes, every value checked against `pins.WRITES` before it
  is kept, and a vendor that offers less than what runs is ignored.
  What moves is kept in `$NULLBILL_HOME/pins.local.yaml`, outside the git
  checkout (`nullbill/localpins.py`). Setup takes those values over the
  checkout's: a role's defaults as extra vars for each playbook whose
  inputs include that defaults file (also in the preview and the skip
  digest, so a moved pin runs its playbook again), catalog values in
  `model.build_model`. An entry counts only while it is newer than the
  checkout's pin, so a newer pin from **Update NullBill** replaces it and
  nothing goes back by itself. The file is read through the same checks
  when it is used; an entry that fails them is ignored.
- A step `pins.held` calls big (a new major, any Minecraft or Terraria
  version) is written as `waiting` and shown on **Updates** as
  "waits for your yes". It installs only after the owner presses its
  button there (`/api/updates/install`, `nightly pins --yes NAME`), with
  the same guard. Pins that move together (Minecraft, Paper and Fabric;
  Jellyfin and its ffmpeg) are one step: one held member holds the rest.
- The guard per step: verify once before; a PVE snapshot `nb-before-pins`
  of every built guest the step's playbooks reach (the night before's is
  replaced), else a vzdump to PBS or `local`; then only the stages those
  playbooks belong to (`run_apply(only=...)`, plus the table's `stages`
  for pins no playbook names, such as the CI runner); then verify. Any
  failure of a stage, its role checks included, or a check that passed
  before and fails now, rolls the guests back from their snapshots
  (started again only if they ran), puts the earlier local pin back,
  runs the same stages again with it (for what has no snapshot: the host,
  a guest copied as a backup, a CI image), and marks the version `failed`.
  A failed version is not tried again by itself; **Updates** lists it
  with the same button.
- Not followed here: LiteLLM (its lock is compiled by uv from PyPI's
  resolution, which the controller does not carry) and anything marked
  `by_hand` (Debian, which moves with the release stage). Images are kept
  for what setup makes next; no stage runs for them. Nothing runs while
  saved choices wait for review, a removal waits, or guests wait for the
  Debian upgrade.
- **host**: `data/nb-host-update`, copied to the host each night and run
  there as a transient unit: `apt-get update`, then a simulated
  `dist-upgrade` from the repositories the host has (pve-no-subscription
  and Debian's). It stops before installing when the simulation would
  remove any package or move `proxmox-ve`, `pve-manager` or `base-files`
  to another first number. pve-cluster restarts during the upgrade and
  root's SSH keys live in `/etc/pve/priv`, so the controller polls the
  unit's result file and keeps asking while SSH is refused (an hour at
  most). After it, every enabled PVE daemon that is not running is
  restarted (pvestatd stopped on a 9.2 to 9.3 upgrade), and DKMS modules
  are built for the kernel that boots next.
- **reboot**: when a new kernel, microcode or `/run/reboot-required`
  waits, the host restarts only if no game server has players (`nb-game
  players`; a server that does not answer counts as used), no vzdump
  task runs, every DKMS module is built for the next kernel, and, with
  backups on, every guest's newest backup is younger than 26 hours.
  Otherwise the next night asks again. After the restart the page checks
  that every `onboot: 1` guest runs and runs verify.
- Each morning one ntfy message ("NullBill updates") says what was
  installed, rolled back, failed and waits. `nb_updates_waiting` (one
  series per update that waits for the owner's yes or keeps failing,
  written by the controller to the host's textfile collector and read
  from `job="host"` only) drives `UpdatesWaiting`, which names them.

### Consequences

- A server is current without GitHub: a vendor's release reaches it the
  night after the vendor publishes it, guarded by the server's own checks
  instead of CI's. A break neither the role checks nor verify see does
  reach it; the snapshot `nb-before-pins` stays until the next new
  version, and docs/runbooks/debian-upgrade.md says how to go back.
- What runs can differ from the checkout: **Updates** lists each local
  pin beside the checkout's, and the page agent's status says so.
- The controller needs network to the vendors, and gpg and gpgv
  (setup-controller installs them).
- Services restart at night for a new version, as before, and the host
  restarts at night when its kernel moved and nothing is in use.

## Amendment, 2026-12-22: the night's own faults

Status: accepted (the owner asked on 2026-12-22 for every part to be
reworked; what the night may install by itself stays as decided on
2026-11-18).

### Context

A read of the whole path before its first real night found it would have
stopped at ordinary things:

- `pct snapshot` refuses a container with a host folder mounted into it, so
  Jellyfin, the files guest and the download client had no snapshot, and a
  vzdump leaves the mounts out without saying so.
- Whatever stood in the way before anything was changed (no room for a
  copy, a backup that ran) marked the version as failed for good, so it
  waited for the owner's yes.
- A guest that somebody used was stopped under them, a guest on demand that
  was off was set up but not checked, and a night whose job was killed half
  way left the new version in with nobody to judge it.
- A failed probe that would have passed a minute later rolled a version back.
- The controller wrote what waits to `nullbill-updates.prom`, the file the
  updates role's own metrics are in, so each wiped the other's.
- Nothing ran the checks unless a setup run did.
- The daily job on GitHub had moved nothing since it was made: one failing
  test held back every pin.

### Decision

- `data/nb-guest-copy` on the host makes, puts back and deletes the copies.
  For a container with host folders it shuts it down, takes the mounts out
  of its settings (written to disk first), takes the snapshot, sets the
  same mounts again and starts it if it ran. Where Proxmox cannot snapshot
  it makes a backup, after checking that it has room. Copies are deleted
  after a week.
- Until the copies exist nothing has changed, so anything in the way only
  puts the step off to the next night (`later`, on the page, not in the
  message). So do a guest in use (`nb-busy`, or `nb-power status` for one
  on demand; the owner's press on **Updates** goes ahead anyway) and the
  nightly backup, which the night waits for up to 90 minutes.
- Guests on demand are started for the stages and the checks after them and
  stopped again at the end.
- A step is written to `nightly/trying.json` before it changes anything. A
  later night that finds one there runs it to its end, and takes it back
  only within four hours of the copy: later the copy would undo what people
  did since.
- What fails is asked once more after two minutes, and only what fails
  twice counts.
- Pins that hold another's data move with it copied too (`data` in
  pins.yaml: Forgejo and its database), and one that stands on another
  (`under`: Paper and Fabric on Minecraft's version) counts as newer only
  on the version it was made for.
- A new part, **check**, runs every check each night, after the host's
  updates. The owner hears of a check when it starts to fail and again
  after a week.
- The host's updates are followed by the checks. Nothing of the host's goes
  back by itself, so what they broke is named.
- The host restarts only when nobody uses any guest, not only when nobody
  plays. After a week of nights in which something was in the way the
  morning message says what.
- One message, delivered at 08:00: what was done and what failed, and what
  waits when it is new or a week old. `UpdatesWaiting` stays on the page.
- The first ten nights on a real server moved no signed version: without
  `gpg-agent`, which nothing else needs, Debian 13's `gpg --import` reads
  the key and then fails. It runs with `--no-autostart` now, and
  `tools/check-install` checks a signature in the container setup makes.
- Nobody was told, since a vendor that could not be read was a line in the
  job's log. It is on the page the next morning, and in the message after
  three nights in a row and then each week (`nightly/unread.json`).
- pve-firewall ended some minutes after the host's update, past the look
  that follows it, and stayed down until the next night. `nb-host-health`
  looks after Proxmox's services all day: it starts an enabled one that has
  ended at its second look, never while the night is at work, and
  `PveServiceDown` tells when that did not help.
- On GitHub, `tools/pins bump --tested` finds the pin whose version fails
  the tests and leaves out that one, and a failed job of `check.yml` starts
  the job once more without the pins that job is about
  (`tools/pins suspects`). One issue says what stayed behind.

## Not tested on Proxmox VE

The upgrade script is tested in a Debian 12 container, the stage against
a stand-in host. Not run on a real host: `pct snapshot` and `rollback`
around the upgrade, `qm guest exec --pass-stdin` for the router VM, an
unprivileged container's systemd going from 252 to 257 under a running
unit, the router's interfaces after its restart, and the NullBill
container restarting itself. The router role was not run on a VM made
from the Debian 13 image; its check runs in a container. qBittorrent's
build was run in a container, not in a guest with the catalog's 4 GiB
disk beside everything else a guest holds. Holding vendors' packages
through the upgrade was tried once by hand in a Debian 12 container with
Jellyfin's and Tailscale's real packages; the check uses a stand-in
repository. The first real
run is the owner's, and docs/runbooks/debian-upgrade.md says how to go
back.

The amendment's parts were tested with stand-ins (`tests/test_nightly.py`,
the page's own tests): not run on a real host are the snapshot and
rollback around a pin, `nb-host-update` against real repositories, SSH
coming back after pve-cluster's restart, DKMS for a new kernel, and the
host's restart and the look after it.
The 2026-12-22 amendment's `nb-guest-copy` ran against stand-ins for `pct`,
`qm`, `pvesm` and `vzdump` only (`tests/test_guest_copy.py`).
