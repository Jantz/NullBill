# ADR 0024: The host keeps the server's way in working

Status: accepted (the owner asked for a rework of everything on 2026-12-22,
after an outage whose only way out was the server's own keyboard, and chose
"The page and Proxmox" for what opens at home after 30 minutes; the rest of
the design was left to Claude)

## Context

Once the home network is closed (docs/runbooks/vpn.md), Tailscale is the
only way in. It hangs on the vpn guest, on the router that guest goes out
through, and on the host. From 2026-11-29 the router had no address on the
home network, and everything was out of reach until the owner typed a
repair at the server's keyboard on 2026-12-04. Three things made it that
bad:

- The router's DHCP client was a child of `networking.service`. That unit
  failed at boot, for a zone whose network card was missing, and systemd
  ended the client with it. A day later the lease ran out.
- Nothing noticed. The alerts leave through the same router.
- Nothing else let the owner in.

What was checked before deciding (2026-12-22):

- Debian 13's cloud image as the router VM under QEMU, set up with the role
  as it was and then with this change, on a network with its own DHCP
  server: the address at home stays the same over the change, killing
  `dhcpcd` brings it back within seconds, and a home router that starts
  later than the server is picked up when it answers.
- A router upgraded from Debian 12 still has `dhclient`. Its DHCP identity
  carried over to `dhcpcd` keeps the lease; without it the home router sees
  a new device and may give another address, which breaks a port forwarded
  by hand.
- Tailscale 1.104's `status --json`: `Self.Online` is false while the
  daemon has no connection to Tailscale's servers.
- PVE's firewall, parsed and simulated with the stock `pve-firewall`
  (`tools/check-firewall`): a rule in the closed `cluster.fw` admits the
  home network at 8006 and leaves 22 shut.

## Decision

1. The router's DHCP client is a service of its own,
   `nullbill-uplink.service`, started again whenever it ends. dnsmasq is
   too, and waits for nothing outside the server.
2. The host runs `nb-lifeline` every two minutes (`host_baseline`; settings
   from `src/nullbill/lifeline.py`). It is the one machine whose connection
   hangs on no other. The way in counts as up while the vpn guest is
   connected to Tailscale and reaches the page or Proxmox through the
   router, so one question covers all three machines.
3. While it is down, repairs go from small to large: start what is off and
   restart the unit that is not running (after 4 and 10 minutes), restart
   the router and the vpn guest (after 20 minutes, then 1, 3 and 12 hours,
   then twice a day). No machine is restarted while the internet at home is
   out. Nothing is touched while setup, an update, a backup or a package
   manager is at work, nor before Tailscale has worked once.
4. The owner's phone hears of it through ntfy straight from the host: after
   15 minutes, when something opens at home, and when it is over.
5. After `tailnet.home_fallback_minutes` (30; 0 is never) the page and
   Proxmox's web page open on the home network, both behind their sign-in,
   and close again once the way in has been up for ten minutes. SSH stays
   shut there. `lan.json` stays `closed`: the opening is the host's, passes
   by itself, and the page honours it only while the host keeps saying so
   (`lan.opened_at_home`).
6. `nb-open-lan` at the host's keyboard does the same at once, for a day.
   The login prompt there names it.
7. verify asks the host to look (`nb-lifeline look`) and fails when the
   router lacks a card, an address or a service, so a router that would not
   come through its next restart is found before that restart.

## Consequences

- An outage of half an hour, an internet outage included, opens two sign-in
  pages to whoever is on the home network. That is what the owner chose
  over a trip to the keyboard; `home_fallback_minutes: 0` goes back.
- The browser warns there: the certificates name NullBill's own addresses.
- A person who stops the router or the vpn guest in Proxmox finds it
  started again after a few minutes. `systemctl stop nb-lifeline.timer` on
  the host holds it back until the next restart or setup run.
- A server switched off, or a wrong clock, counts as no outage: minutes are
  added up tick by tick.

## Not chosen

- A second Tailscale on the host. It would survive the router and the vpn
  guest, but it puts a daemon with the tailnet's reach on the one machine
  that holds everything, past the firewall that keeps the host apart.
- Opening SSH at home too: Proxmox's page has a shell behind its sign-in.
- Restarting machines sooner. Most outages are the home connection's, and
  a restart ends games and downloads for nothing.
- Repairing from the controller: it reaches the zones through the router.
