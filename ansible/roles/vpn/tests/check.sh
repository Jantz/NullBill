#!/usr/bin/env bash
# Container check for the vpn role, run by tools/check-roles: install
# Tailscale, run tailscaled as its unit would, converge twice logged out,
# then try a login with a key Tailscale refuses.
set -euo pipefail
# shellcheck source=tools/role-check/role-check.sh
source /usr/local/lib/role-check.sh

routes='["10.42.1.0/24", "10.42.2.0/24"]'
play() { ansible-playbook -i localhost, -c local -e vpn_manage_services=false -e "{\"vpn_routes\": $routes}" "$@" /ansible/vpn.yml; }

# The packages first, then tailscaled the way its unit starts it.
play --skip-tags vpn_login >/tmp/install.log 2>&1 || { cat /tmp/install.log; fail "install"; }
dpkg-query -W -f '${Version}' tailscale | grep -qx "$(sed -n 's/^vpn_tailscale_version: //p' /ansible/roles/vpn/defaults/main.yml)" ||
  fail "tailscale at the pinned version"
grep -qx 'FLAGS="--tun=userspace-networking"' /etc/default/tailscaled || fail "userspace networking"
# The port both firewall layers name and the router passes in (flows.TAILSCALE_PORT).
grep -qx 'PORT="41642"' /etc/default/tailscaled || fail "tailscaled's port"
# As the packaged unit starts it: ExecStart reads PORT and FLAGS from that file.
# shellcheck disable=SC2016 # the unit's own text
grep -q -- '--port=${PORT} $FLAGS' /lib/systemd/system/tailscaled.service || fail "the unit no longer takes its port from /etc/default/tailscaled"
mkdir -p /var/lib/tailscale
# shellcheck source=/dev/null
. /etc/default/tailscaled
# shellcheck disable=SC2086 # FLAGS, split as the unit does
tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock --port="$PORT" $FLAGS \
  >/tmp/tailscaled.log 2>&1 &
for _ in $(seq 30); do tailscale status --json >/dev/null 2>&1 && break; sleep 1; done
for _ in $(seq 30); do grep -q ":41642 " <<<"$(ss -Hlun)" && break; sleep 1; done
grep -q ":41642 " <<<"$(ss -Hlun)" || fail "tailscaled listens on UDP 41642: $(ss -Hlun)"
pass "Tailscale from its signed repository at the pinned version, in userspace networking (no tun device), on UDP 41642"

converge vpn.yml -e vpn_manage_services=false -e "{\"vpn_routes\": $routes}"
state=$(tailscale status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["BackendState"])')
test "$state" = NeedsLogin || fail "logged out without a key: $state"
pass "without an auth key the guest stays logged out and the role still converges"

if play -e vpn_auth_key=tskey-auth-NOTAREALKEY0000 >/tmp/login.log 2>&1; then fail "a refused key logged in"; fi
grep -q "Log in as the tagged subnet router" /tmp/login.log || { cat /tmp/login.log; fail "login was not tried"; }
grep -q -- "--advertise-routes=10.42.1.0/24,10.42.2.0/24" /tmp/login.log || fail "routes advertised at login"
grep -q "NOTAREALKEY" /tmp/login.log && fail "the auth key reached the log"
test ! -e /run/nullbill-tailscale-key || fail "the key file was left behind"
pass "a login uses the key from a root-only file, removes it either way, and never logs it"

# What the host's nb-lifeline (host_baseline) asks this guest every two
# minutes, asked of the real tailscaled: pct runs its commands here.
mkdir -p /tmp/host
cat >/tmp/host/pct <<'SH'
#!/bin/sh
case $1 in
  status) echo "status: running" ;;
  config) echo "hostname: vpn" ;;
  exec) shift 3 && exec "$@" ;;
esac
SH
chmod +x /tmp/host/pct
python3 -m http.server --bind 127.0.0.1 8443 >/dev/null 2>&1 &
sleep 1
seen=$(PATH=/tmp/host:$PATH python3 - <<'PY'
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

loader = SourceFileLoader("nb_lifeline", "/ansible/roles/host_baseline/files/nb-lifeline")
nb = module_from_spec(spec_from_loader("nb_lifeline", loader))
loader.exec_module(nb)
vpn = nb.look_vpn({"vpn": {"vmid": 2011, "routes": ["10.42.1.0/24"], "reaches": {"page": ["127.0.0.1", 8443], "proxmox": ["127.0.0.1", 8006]}}})
print(vpn["running"], vpn["backend"], vpn["online"], *vpn["reaches"], vpn["locked"])
PY
)
test "$seen" = "True NeedsLogin False page False" || fail "the host reads this guest: $seen"
pass "the host sees that Tailscale is signed out, and what this guest reaches"
