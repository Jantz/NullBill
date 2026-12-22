#!/usr/bin/env bash
# Container check for the monitoring role, run by tools/check-roles: apply
# it twice, unit-test the alert rules, then start each service and query it.
set -euo pipefail
# shellcheck source=tools/role-check/role-check.sh
source /usr/local/lib/role-check.sh

test_pki /tmp/pki
guest=$(hostname -i | cut -d' ' -f1)
browser_pki /tmp/browser monitoring.nullbill.internal "$guest"
# What tls_cert leaves behind, from a throwaway CA instead of step-ca.
install -d -m 0755 /etc/nullbill/tls
install -m 0644 /tmp/pki/loki.crt /etc/nullbill/tls/monitoring.nullbill.internal.crt
install -m 0640 /tmp/pki/loki.key /etc/nullbill/tls/monitoring.nullbill.internal.key
vars=$(mktemp)
python3 - "$vars" "$guest" <<'PY'
import json, sys
read = lambda f: open(f"/tmp/pki/{f}").read()
json.dump({
    "monitoring_shipper_ca": read("shipper-ca.crt"),
    # The one reader through the gate, as apply passes the operator's address.
    "monitoring_loki_readers": [sys.argv[2]],
    # The name on the shipper's certificate, and another machine that ships.
    "monitoring_loki_tenants": ["test.shipper", "pve"],
    # As apply.both_roots: step-ca's root, then the browser CA's.
    "monitoring_probe_ca": read("ca.crt").strip() + "\n" + open("/tmp/browser/browser-ca.crt").read(),
    "monitoring_browser_cert": open("/tmp/browser/browser.crt").read(),
    "monitoring_browser_key": open("/tmp/browser/browser.key").read(),
    # A stand-in for ntfy.sh and Healthchecks.io, started below.
    "monitoring_ntfy_url": "http://127.0.0.1:8099/nullbill-topic",
    "monitoring_healthchecks_url": "http://127.0.0.1:8099/ping/check",
    "monitoring_watchdog_interval": "1m",
    "monitoring_page_url": "https://nullbill.nullbill.internal:8443/#alerts",
    # Nothing answers there; the scrape still names the instance.
    "monitoring_node_targets": ["nothing-here.nullbill.internal:9100"],
}, open(sys.argv[1], "w"))
PY
converge monitoring.yml -e monitoring_manage_services=false -e "@$vars"

(cd /ansible/roles/monitoring/files && promtool test rules nullbill.rules.test.yml) >/tmp/rules.log 2>&1 \
  || { cat /tmp/rules.log; fail "alert rule unit tests"; }
pass "every alert fires on the series it is meant for"

test "$(stat -c %a /etc/nullbill/alert-relay.json)" = 600 || fail "alert relay configuration is root only"
amtool check-config /etc/prometheus/alertmanager.yml >/dev/null || fail "alertmanager configuration"

# The stand-in records each POST it gets: path, then the ntfy headers, body.
cat >/tmp/receiver.py <<'PY'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        keep = {k: self.headers[k] for k in ("Title", "Priority", "Tags", "Click") if k in self.headers}
        with open("/tmp/received.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path, "headers": keep, "body": body}) + "\n")
        self.send_response(200)
        self.end_headers()

HTTPServer(("127.0.0.1", 8099), H).serve_forever()
PY
python3 /tmp/receiver.py >/tmp/receiver.log 2>&1 &

# No init in the container: start each daemon the way its unit does.
# shellcheck disable=SC1091 # written by the role
. /etc/default/prometheus
# shellcheck disable=SC2086 # ARGS is a flag list, as in the unit
setpriv --reuid=prometheus --regid=prometheus --init-groups prometheus \
  --config.file=/etc/prometheus/prometheus.yml --storage.tsdb.path=/tmp/prom $ARGS >/tmp/prometheus.log 2>&1 &
# shellcheck disable=SC1091 # written by the role
. /etc/default/prometheus-alertmanager
# shellcheck disable=SC2086 # ARGS is a flag list, as in the unit
setpriv --reuid=prometheus --regid=prometheus --init-groups prometheus-alertmanager \
  --config.file=/etc/prometheus/alertmanager.yml --storage.path=/tmp/am $ARGS >/tmp/alertmanager.log 2>&1 &
# As the unit does: a copy of the configuration only the relay can read,
# and a directory of its own for what it told.
install -d -m 0700 -o nobody /tmp/creds /tmp/relay-state
install -m 0400 -o nobody /etc/nullbill/alert-relay.json /tmp/creds/config
STATE_DIRECTORY=/tmp/relay-state setpriv --reuid=nobody --regid=nogroup --clear-groups /usr/local/bin/nb-alert-relay /tmp/creds/config >/tmp/relay.log 2>&1 &
setpriv --reuid=loki --regid=nogroup --init-groups loki -config.file=/etc/loki/config.yml >/tmp/loki.log 2>&1 &
nginx
setpriv --reuid=grafana --regid=grafana --init-groups grafana server --homepath=/usr/share/grafana \
  --config=/etc/grafana/grafana.ini cfg:default.paths.provisioning=/etc/grafana/provisioning \
  cfg:default.paths.data=/tmp/grafana >/tmp/grafana.log 2>&1 &

wait_for() {
  for _ in $(seq 60); do curl -fsS "$1" >/dev/null 2>&1 && return 0; sleep 1; done
  return 1
}
wait_for http://127.0.0.1:9090/-/ready || { cat /tmp/prometheus.log; fail "prometheus ready"; }
grep -q CertificateExpiresSoon <<<"$(curl -fsS http://127.0.0.1:9090/api/v1/rules)" || fail "prometheus loaded the rules"
# The operator queries it from another guest; the guest firewall limits who.
curl -fsS "http://$(hostname -i | cut -d' ' -f1):9090/-/ready" >/dev/null || fail "prometheus answers on the guest address"
pass "prometheus is up on the guest address with the rules loaded"

for _ in $(seq 60); do
  grep -q '"instance":"nothing-here"' <<<"$(curl -fsS -G http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job="node"}')" && break
  sleep 1
done
grep -q '"instance":"nothing-here"' <<<"$(curl -fsS -G http://127.0.0.1:9090/api/v1/query --data-urlencode 'query=up{job="node"}')" ||
  fail "a node target is named by its guest"
pass "node targets are named by their guest in alerts"

wait_for http://127.0.0.1:9093/-/ready || { cat /tmp/alertmanager.log; fail "alertmanager ready"; }
received() { # received PATH: wait until the stand-in got a POST to PATH
  for _ in $(seq 90); do grep -qF "\"path\": \"$1\"" /tmp/received.jsonl 2>/dev/null && return 0; sleep 1; done
  return 1
}
received /ping/check || { tail /tmp/alertmanager.log /tmp/relay.log; fail "Watchdog pings Healthchecks.io"; }
pass "Watchdog reaches Healthchecks.io through Alertmanager and the relay"
curl -fsS -H 'Content-Type: application/json' http://127.0.0.1:9093/api/v2/alerts -d \
  '[{"labels": {"alertname": "SecurityUpdatesPending", "instance": "forgejo:9100", "severity": "page"}, "annotations": {"summary": "forgejo:9100 has had security updates waiting"}}]' \
  || fail "post an alert to alertmanager"
received /nullbill-topic || { tail /tmp/alertmanager.log /tmp/relay.log; fail "a paging alert reaches ntfy"; }
python3 - <<'PY' || fail "the ntfy message carries title, priority and summary"
import json
sent = [json.loads(line) for line in open("/tmp/received.jsonl")]
msg = next(m for m in sent if m["path"] == "/nullbill-topic")
page = "https://nullbill.nullbill.internal:8443/#alerts"
assert msg["headers"] == {"Title": "NullBill: Security updates pending", "Priority": "high", "Tags": "warning", "Click": page}, msg
assert msg["body"] == "forgejo:9100 has had security updates waiting", msg
PY
grep -q '^{"' /tmp/relay-state/told.json || fail "the relay keeps what it told"
if curl -fsS -m 3 "http://$(hostname -i | cut -d' ' -f1):9093/-/ready" >/dev/null 2>&1; then fail "alertmanager answers on the guest address"; fi
pass "a paging alert reaches the owner's ntfy topic with high priority; alertmanager is local"

wait_for http://127.0.0.1:3101/ready || { tail -20 /tmp/loki.log; fail "loki ready"; }
echo "127.0.0.1 monitoring.nullbill.internal" >>/etc/hosts
gate=https://monitoring.nullbill.internal:3100
tls=(--cacert /tmp/pki/ca.crt)
shipper=(--cert /tmp/pki/shipper.crt --key /tmp/pki/shipper.key)
# push [curl options...]: push one failed-login line; prints the HTTP status.
push() {
  curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "$@" -H 'Content-Type: application/json' "$gate/loki/api/v1/push" --data \
    "{\"streams\":[{\"stream\":{\"job\":\"auth\",\"host\":\"forgejo\"},\"values\":[[\"$(date +%s%N)\",\"sshd: Failed password for root\"]]}]}"
}
test "$(push "${shipper[@]}")" = 204 || fail "a shipper certificate pushes"
found=0
for _ in $(seq 20); do
  grep -q "Failed password for root" <<<"$(curl -fsS "${tls[@]}" -G "$gate/loki/api/v1/query_range" \
    --data-urlencode 'query={job="auth"} |~ "Failed password"')" && { found=1; break; }
  sleep 1
done
[ "$found" = 1 ] || fail "query the pushed line back without a certificate"
for tenant in test.shipper pve; do
  grep -q "FailedLogins.*failed logins on $tenant " <<<"$(curl -fsS -H "X-Scope-OrgID: $tenant" http://127.0.0.1:3101/prometheus/api/v1/rules)" ||
    fail "loki ruler loaded FailedLogins for $tenant"
done
# query [curl options...]: one query through the gate; prints the HTTP status.
query() {
  curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "$@" -G "$gate/loki/api/v1/query_range" --data-urlencode 'query={job="auth"}'
}
test "$(query --resolve "monitoring.nullbill.internal:3100:$guest")" = 200 || fail "the reader's address cannot query"
# Any other address in NullBill: a game server, a CI clone, the workspace.
for path in "query_range?query=%7Bjob%3D%22auth%22%7D" "query?query=%7Bjob%3D%22auth%22%7D" labels series tail "label/job/values"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" --interface 127.0.0.2 "$gate/loki/api/v1/$path")
  test "$code" = 403 || fail "an address that is no reader got $code for /loki/api/v1/$path"
done
code=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "${shipper[@]}" --interface 127.0.0.2 -G "$gate/loki/api/v1/query_range" --data-urlencode 'query={job="auth"}')
test "$code" = 403 || fail "a shipper certificate from an address that is no reader read Loki ($code)"
test "$(push "${shipper[@]}" --interface 127.0.0.2)" = 204 || fail "a shipper pushes from an address that is no reader"
pass "loki stores lines a shipper pushes from anywhere, only its readers may query them, and the failed-login rule is loaded"

# A machine's certificate says whose its lines are, not the line and not the
# request: this one says it is the host.
says_pve="{\"streams\":[{\"stream\":{\"job\":\"commands\",\"host\":\"pve\",\"uid\":\"0\"},\"values\":[[\"$(date +%s%N)\",\"forged command\"]]}]}"
code=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "${shipper[@]}" -H 'Content-Type: application/json' -H 'X-Scope-OrgID: pve' \
  "$gate/loki/api/v1/push" --data "$says_pve")
test "$code" = 204 || fail "a push that names another tenant answered $code"
# lines TENANTS: what Loki holds of the forged line for them, as a reader asks.
lines() {
  curl -fsS "${tls[@]}" -H "X-Scope-OrgID: $1" -G "$gate/loki/api/v1/query_range" --data-urlencode 'query={job="commands",host="pve"}'
}
for _ in $(seq 20); do grep -q "forged command" <<<"$(lines test.shipper)" && break; sleep 1; done
grep -q "forged command" <<<"$(lines test.shipper)" || fail "the forged line is not under the certificate that sent it"
grep -q "forged command" <<<"$(lines pve)" && fail "a machine wrote into the host's log"
grep -q '"__tenant_id__":"test.shipper"' <<<"$(curl -fsS "${tls[@]}" -G "$gate/loki/api/v1/query_range" --data-urlencode 'query={job="commands"}')" ||
  fail "a reader of every machine's lines is not told whose they are"
test "$(push --cert /tmp/pki/stranger.crt --key /tmp/pki/stranger.key)" = 403 || fail "push with a certificate for a machine that ships nothing"
pass "a line is stored under the machine whose certificate sent it, whatever it says"

test "$(push)" = 403 || fail "push without a certificate"
code=$(push --cert /tmp/pki/rogue.crt --key /tmp/pki/rogue.key || true)
case $code in 2*) fail "push with a certificate from an untrusted CA" ;; esac
for path in "loki/api/v1/delete?query=%7Bjob%3D%22auth%22%7D&start=0" loki/api/v1/rules/x; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "${shipper[@]}" -X POST "$gate/$path")
  test "$code" = 403 || fail "POST /$path answered $code"
done
code=$(curl -sS -o /dev/null -w '%{http_code}' "${tls[@]}" "$gate/config")
test "$code" = 403 || fail "/config answered $code"
if curl -fsS -m 3 "http://$guest:3101/ready" >/dev/null 2>&1; then fail "loki answers on the guest address"; fi
pass "no push without a shipper certificate; no deletes, rule changes or other paths; loki itself is local"

# As a browser opens it: by address, trusting only the browser CA.
grafana=(--cacert /tmp/browser/browser-ca.crt "https://$guest:3000")
wait_for_grafana() {
  for _ in $(seq 60); do curl -fsS "${grafana[0]}" "${grafana[1]}" "${grafana[2]}/api/health" >/dev/null 2>&1 && return 0; sleep 1; done
  return 1
}
wait_for_grafana || { tail -20 /tmp/grafana.log; fail "grafana health over HTTPS"; }
pw=$(cat /etc/grafana/admin-password)
grep -q '"type":"loki"' <<<"$(curl -fsS "${grafana[@]:0:2}" -u "admin:$pw" "${grafana[2]}/api/datasources")" || fail "grafana data sources"
loki_id=$(curl -fsS "${grafana[@]:0:2}" -u "admin:$pw" "${grafana[2]}/api/datasources/name/Loki" | python3 -c 'import json, sys; print(json.load(sys.stdin)["uid"])')
grep -q "Failed password for root" <<<"$(curl -fsS "${grafana[@]:0:2}" -u "admin:$pw" -G \
  "${grafana[2]}/api/datasources/proxy/uid/$loki_id/loki/api/v1/query_range" --data-urlencode 'query={job="auth"}')" ||
  fail "grafana reads every machine's lines"
stock="admin"  # Grafana's out-of-the-box admin password
code=$(curl -s -o /dev/null -w '%{http_code}' "${grafana[@]:0:2}" -u "admin:$stock" "${grafana[2]}/api/datasources")
[ "$code" = 401 ] || fail "default admin password still works ($code)"
if curl -fsS -m 3 "http://$guest:3001/api/health" >/dev/null 2>&1; then fail "grafana answers on the guest address without TLS"; fi
pass "grafana answers over HTTPS with the browser CA's certificate, provisions both data sources and refuses the default password"

# Monitoring watches itself: what a rule reads is kept, the rest is not.
prom() { curl -fsS -G http://127.0.0.1:9090/api/v1/query --data-urlencode "query=$1"; }
for _ in $(seq 60); do
  grep -q '"1"\]' <<<"$(prom 'sum(up{job="monitoring"}) == bool 4')" && break
  sleep 1
done
grep -q '"1"\]' <<<"$(prom 'sum(up{job="monitoring"}) == bool 4')" ||
  { prom 'up{job="monitoring"}'; fail "prometheus scrapes itself, alertmanager, loki and grafana"; }
grep -q '"integration":"webhook"' <<<"$(prom 'alertmanager_notifications_failed_total{job="monitoring",integration="webhook"}')" ||
  fail "the count of alerts that could not be sent"
grep -q '"result":\[\]' <<<"$(prom 'go_goroutines{job="monitoring"}')" || fail "metrics no rule reads are kept"
bad=$(curl -fsS http://127.0.0.1:9090/api/v1/rules | python3 -c 'import json, sys
print([r["name"] for g in json.load(sys.stdin)["data"]["groups"] for r in g["rules"] if r["health"] == "err"])')
[ "$bad" = "[]" ] || fail "rules that do not evaluate: $bad"
pass "prometheus watches alertmanager, loki, grafana and itself, and evaluates every rule"

# Certificate probes: Loki's gate has a step-ca certificate, Grafana the
# browser CA's (as Forgejo's name does); blackbox must verify both.
# shellcheck disable=SC1091 # written by the role
. /etc/default/prometheus-blackbox-exporter
# shellcheck disable=SC2086 # ARGS is a flag list, as in the unit
setpriv --reuid=prometheus --regid=prometheus --init-groups prometheus-blackbox-exporter $ARGS >/tmp/blackbox.log 2>&1 &
wait_for http://127.0.0.1:9115/-/healthy || { cat /tmp/blackbox.log; fail "blackbox ready"; }
for target in monitoring.nullbill.internal:3100 monitoring.nullbill.internal:3000; do
  grep -qx "probe_success 1" <<<"$(curl -fsS "http://127.0.0.1:9115/probe?module=tls&target=$target")" ||
    { curl -sS "http://127.0.0.1:9115/probe?module=tls&target=$target&debug=true" | tail -20; fail "blackbox verifies $target"; }
done
pass "certificate probes verify both step-ca's and the browser CA's certificates"
