# Updates by themselves, and the move to Debian 13

NullBill keeps every program at its vendor's newest stable version and
installs what is new each night. Why it is built this way:
[ADR 0022](../adr/0022-latest-stable.md).

| What | Where |
|---|---|
| What waits, what the last night did, the switches for each night's parts | the page's **Updates** |
| What the next setup run upgrades | the page's **Setup**, **Review and run** |
| What is pinned now | `tools/pins list` in `/opt/nullbill` |

## 1. What happens each night

You need: nothing. It is on unless you turn it off on **Updates**, where
each part has its own switch under **Every night**: **New program
versions**, **Proxmox updates on the host** and **Restart the host when an
update needs it**. The table under them lists every program on the server
with its version.

1. Once a day the repository moves every version to the vendor's newest
   stable one, runs every check with them, and only then publishes it.
2. Between 03:00 and 06:00 your server fetches that, installs it and runs
   setup when the update changes something on the server. Debian's own
   security updates install every night as before. The hours are by the
   clock of the NullBill container, which may be UTC and not your time;
   `date` in the container says.
3. Then the server asks each vendor itself for its newest stable version,
   so it stays current when GitHub's job did not run (section 5).
4. Then the host gets Proxmox's and Debian's point updates, and restarts
   when a new kernel waits and nothing is in use (section 6).
5. In the morning you get one message, "NullBill updates", with what was
   installed, what was put back and what waits for you.

The night installs only new versions of programs. An update that changes
NullBill itself waits for you: **Updates** says so, you get one message,
and **Update NullBill** installs it.

The night sets up only what the night installed. After an update you
installed yourself, or a nightly setup run that failed, setup waits for
you under **Setup**, **Review and run**.

Small steps install by themselves. A big one waits: a new major version
of a service you run (Forgejo 17 to 18, say), any new Minecraft version
(your players and every plugin or mod must follow), or a new Debian. **Updates** lists it as "Waits for
your yes". Press **Update NullBill** when you want it.

## 2. A server built before Debian 13

You need: about an hour in which nobody uses the server, and the Proxmox
host's password or an SSH key for it in case something has to be put back.

Guests made before this version run Debian 12. The first setup run after
the update moves each to Debian 13 in place:

1. On **Updates**, "Debian in every guest, 12 to 13" waits. Press **Update
   NullBill**.
2. Open **Setup**, **Review and run**. It says how many guests are
   upgraded. Press **Start setup**.
3. The run first measures the room, and changes nothing while it does:
   each guest works out what its upgrade needs on its own disk, and the
   server's disk must have room for what the snapshots keep for a week. If
   anything is short, the run stops there and says which guest or disk,
   how much it needs and how much is free.
4. The run upgrades one guest after another, the router first. For each it
   takes a snapshot in Proxmox, upgrades, restarts the guest and checks it.
   Each guest is away for some minutes; while the router restarts, nothing
   on the server is reachable for about a minute, this page included.
5. PostgreSQL moves from 15 to 17 in the same step. Its old data stays on
   the guest's disk, stopped.
6. When the run has finished, the NullBill container upgrades itself. This
   page is away for about ten minutes and comes back by itself.

Only Debian's own packages move in this step. Programs from their vendors'
repositories (Jellyfin, Grafana, Tailscale, step-ca) stay at their version
until the setup stages after it move them to the pinned one.

Windows, backups (PBS) and services of your own are not touched. A service
of your own stays on Debian 12, which gets security updates until June
2028.

The snapshots are named `nb-before-debian-13`. A setup run a week or more
later deletes them, the NullBill container's too. Until then each grows
with what its guest writes, so look at the disk's free room on
**Overview** during that week.

## 3. When an upgrade fails

The run stops at "Bring guests from before to Debian 13" and names the
guest. The guests before it are on Debian 13 and stay there; the ones
after it were not touched. What happened to the guest itself is the last
sentence of the error:

- "It is back as it was before, from its snapshot": it runs Debian 12 as
  before. This is also what happens when the guest does not answer after
  its restart. Run setup again to try once more. If it stops at the same
  guest, copy the details and report them.
- "Its backup from before is on ...": the file shares, Jellyfin and the
  download client cannot be snapshotted, so nothing put the guest back.
  It is half upgraded. Restore it as section 4 says, then run setup again.
- "Putting back its snapshot failed too": put it back by hand, section 4.

Setup refuses to go on with a guest that was left half upgraded ("an
upgrade began in it and was neither finished nor put back") until you
have put it back, and it leaves the guest's copy alone until then.

The end of the upgrade's log is in the run's details. The whole log is in
the guest at `/var/log/nb-release-upgrade.log` only until the guest is
put back.

NullBill's own container is upgraded after the setup run has ended and
written down how it ended, so the run shows as finished. When that
upgrade fails, the host puts the container back and the page returns on
Debian 12, with the run still finished. The log of that try is on the
Proxmox host, `/root/nullbill/controller-upgrade.log`. NullBill tries
again by itself only once **Update NullBill** brought a new version,
which may hold the fix. To try again sooner, delete
`/var/lib/nullbill/controller-release.json` in the NullBill container and
run setup.

A container with less than 2048 MiB of memory has that much while it is
upgraded, and its own again after: the upgrade needs more than a small
guest has. You change nothing for this. A line in the run says so, and
if the memory could not be set back, the next setup run sets it.

"Too little room to upgrade the guests": nothing was changed. For a guest,
make its disk larger in Proxmox (the guest, **Resources**, the disk,
**Volume Action**, **Resize**) or delete what it does not need, then run
setup again. For the server's storage, free room on it first: old backups
on `local`, a guest you no longer use.

## 4. Putting a guest back by hand

You need: a shell on the Proxmox host.

A container (find its number in Proxmox, here 2013):

```
pct stop 2013
pct rollback 2013 nb-before-debian-13
pct start 2013
```

The router is a VM; use `qm` in place of `pct`. The NullBill container is
2002 unless you chose another number at install.

A guest that Proxmox could not snapshot (the file shares, Jellyfin and the
download client hold folders of your kept disks) got a backup instead.
The run's log names where: `nb-pbs` or `local`. In Proxmox, open that
storage, pick the backup dated just before the upgrade and press
**Restore**. The backup holds the guest's own disk, not the folders of
your kept disks, which the upgrade does not touch.

After putting a guest back, delete its line from
`/var/lib/nullbill/releases.json` in the NullBill container if it has one,
so the next setup run looks at the guest again.

## 5. New versions the server finds itself

You need: nothing.

Each night the NullBill container asks every vendor for its newest stable
version, with the same checksums and signatures as the repository's job.
What it installs is written in `/var/lib/nullbill/pins.local.yaml` in the
NullBill container, not in NullBill's own files, and the table on
**Updates** says since when it runs. When **Update NullBill** brings the same or
a newer version, the server's own line is dropped.

For each new version the server:

1. leaves it for the next night when somebody uses a guest it changes
   (a film, players, an SSH session) or the nightly backup still runs,
2. runs the checks,
3. copies each guest it changes: a Proxmox snapshot `nb-before-pins`, or a
   backup where Proxmox cannot snapshot (a guest with a folder of the host,
   such as Jellyfin, is shut down for the few seconds that takes),
4. sets up only what uses that program, and
5. runs the checks again.

When setup fails or a check that passed before fails now, the guests go
back to their copies, the version before is set up again, and the new
version is marked as failed. It is not tried again by itself: **Updates**
lists it first, as "failed here, put back", with why, and the button there
tries it once more. A big step (a new major version, a new Minecraft or
Terraria) waits there the same way, as "waits for your yes", and installs
only when you press **Install**. When the power goes in the middle, the
next night finishes the step or takes it back.

The copies are deleted after a week, or when the next new version copies
the guest again. To go back from a version that passed its checks, put the
guest back from `nb-before-pins` as section 4 says, then in the NullBill
container move the program's entry in `pins.local.yaml` from `installed:`
to `failed:` so the night does not install it again, and run setup.

Then, new version or not, the server runs every check. In the morning, at
8, one message on your phone says what was installed, what was put back,
which checks have started to fail and what waits for you. What still waits
or still fails is said again after a week, not every morning; a night with
nothing to say sends nothing.

A vendor that cannot be asked keeps its version. **Updates** says so the
next morning, and after three nights in a row the message does too, then
once a week.

Not followed this way: LiteLLM, and Debian itself (section 2). Both come
with **Update NullBill**.

## 6. Proxmox updates and the host's restart

You need: nothing. The host uses Proxmox's no-subscription repository.

Each night the host installs Proxmox VE's and Debian's point updates
(Proxmox 9.1 to 9.2, say), never a new major version. It first works out
what the upgrade would do and stops before installing anything when it
would remove a package or move Proxmox or Debian to a new major; then
**Updates** and the morning message say why, and the alert names it.
While Proxmox restarts its services the host refuses SSH for some
minutes; NullBill waits for it. Afterwards it starts any Proxmox service
the upgrade left stopped and builds the NVIDIA driver's module for the
new kernel.

At any time of day the host looks every five minutes whether Proxmox's own
services run, its firewall among them, and starts one that has ended at
the second look. An alert reaches your phone when that does not help. To
keep one off, disable it (`systemctl disable --now <service>` on the host).

The host restarts at night only when a new kernel or microcode waits and
all of this holds: nobody uses the server (players, a film, an SSH session,
a CI job, a download under way; finished downloads that are shared do not
count), no backup runs, the driver's module is built for the new kernel,
and with backups on, each guest's last backup is less than 26 hours old.
Otherwise the next night tries again, and after a week of that the morning
message says what stands in the way. After the restart NullBill checks that
every guest that starts at boot runs, runs every check, and says in the
morning what failed. Turn **Restart the host when an update needs it** off
on **Updates** to restart the host yourself, from Proxmox's **Reboot**.

The host's log of the night is in `journalctl -u nb-host-update` on the
host, and its last result in `/var/lib/nullbill/host-update.json` there.
