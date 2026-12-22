#!/usr/bin/env bash
# Container check for the workspace role, run by tools/check-roles:
# converge twice, find the tools, and prove that an SSH session's and a
# login shell's environment go out through the proxy, reach NullBill's own
# names without it, and trust the browser CA for Forgejo's name, in curl,
# git and Node.js.
set -euo pipefail
# shellcheck source=tools/role-check/role-check.sh
source /usr/local/lib/role-check.sh

name=forgejo.nullbill.internal
browser_pki /tmp/pki "$name" 127.0.0.1
python3 - >/tmp/vars.json <<'PY'
import json
print(json.dumps({
    "workspace_proxy_url": "http://127.0.0.1:3128",
    "workspace_no_proxy": ".nullbill.internal,10.42.0.0/16,localhost,127.0.0.1",
    "workspace_browser_root": open("/tmp/pki/browser-ca.crt").read(),
}))
PY
# What else a guest may hold there stays.
echo 'LANG="C.UTF-8"' >/etc/environment
converge workspace.yml -e @/tmp/vars.json
for tool in git gcc make python3 node npm tmux rg fd jq vim shellcheck; do
  command -v "$tool" >/dev/null || fail "$tool is there"
done
python3 -m venv /tmp/venv || fail "a Python virtual environment"
grep -qx 'LANG="C.UTF-8"' /etc/environment || fail "the guest's own environment stays"
pass "the tools are there"

echo "127.0.0.1 $name" >>/etc/hosts
mkdir -p /tmp/www && git init -q --bare /tmp/www/repo.git && git -C /tmp/www/repo.git update-server-info
cat >/tmp/serve.py <<'PY'
"""Forgejo's name over HTTPS on 443, and on 3128 a proxy that writes down
what it is asked for."""
import functools, http.server, ssl, threading

class Proxy(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self):
        with open("/tmp/asked", "a") as f:
            f.write(self.path + "\n")
        self.send_error(403)
    def log_message(self, *args):
        pass

threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", 3128), Proxy).serve_forever, daemon=True).start()
files = functools.partial(http.server.SimpleHTTPRequestHandler, directory="/tmp/www")
server = http.server.ThreadingHTTPServer(("127.0.0.1", 443), files)
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain("/tmp/pki/browser.crt", "/tmp/pki/browser.key")
server.socket = tls.wrap_socket(server.socket, server_side=True)
server.serve_forever()
PY
python3 /tmp/serve.py >/tmp/serve.log 2>&1 &
for _ in $(seq 30); do (exec 3<>/dev/tcp/127.0.0.1/443) 2>/dev/null && break; sleep 0.2; done

# An SSH session, as Debian's sshd and its PAM make one, and a login shell.
apt-get install -y -qq openssh-server >/dev/null 2>&1
ssh-keygen -q -t ed25519 -N '' -f /tmp/key
install -D -m 0600 /tmp/key.pub /root/.ssh/authorized_keys
mkdir -p /run/sshd && /usr/sbin/sshd
session() { ssh -n -q -i /tmp/key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@127.0.0.1 "$(printf '%q ' "$@")"; }
login() { env -i HOME=/root TERM=dumb bash -lc "$1"; }
[ "$(session printenv HTTPS_PROXY)" = "http://127.0.0.1:3128" ] || fail "an SSH session's proxy"
[ "$(session printenv LANG)" = "C.UTF-8" ] || fail "an SSH session's own environment"
grep -hv '^#' /etc/environment | grep -Evx '[A-Za-z_]+="[^"$]*"' && fail "/etc/environment holds only what pam_env takes"
# shellcheck disable=SC2016 # for the login shell to expand
[ "$(login 'echo $https_proxy $NO_PROXY')" = "http://127.0.0.1:3128 .nullbill.internal,10.42.0.0/16,localhost,127.0.0.1" ] || fail "a login shell's proxy"
session curl -sS -o /dev/null https://git.example.internal 2>/dev/null && fail "the stand-in proxy refuses"
grep -qx 'git.example.internal:443' /tmp/asked || fail "curl asks the proxy for an outside name"
: >/tmp/asked
session curl -fsS -o /dev/null "https://$name/" || fail "curl trusts Forgejo's name"
session git ls-remote "https://$name/repo.git" || fail "git trusts Forgejo's name"
session node -e "require('https').get('https://$name/', r => process.exit(r.statusCode === 200 ? 0 : 1)).on('error', e => { console.error(e.message); process.exit(1) })" ||
  fail "Node.js trusts Forgejo's name"
[ ! -s /tmp/asked ] || { cat /tmp/asked; fail "NullBill's own names never go through the proxy"; }
pass "programs go out through the proxy, and reach Forgejo by its name directly, over a certificate they trust"
