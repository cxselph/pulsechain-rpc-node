#!/usr/bin/env bash
# Checks for the optional monitoring stack (monitoring/): pins, localhost-only
# binds, provisioning files, and the node status helper against fake endpoints.
# shellcheck disable=SC2015,SC2016  # pass() never fails; '${VAR}' patterns are literal compose text
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MON="${ROOT}/monitoring"
FAILED=0
fail() { echo "FAIL: $*" >&2; FAILED=1; }
pass() { echo "PASS: $*"; }
in_ci() { [[ -n "${CI:-}${GITHUB_ACTIONS:-}" ]]; }

compose="${MON}/docker-compose.yml"

# --- Images: tag + digest, and the digest matches the registry ---------------
images=()
while IFS= read -r ref; do images+=("${ref}"); done < <(grep -E '^\s+image:' "${compose}" | awk '{print $2}')
if [[ "${#images[@]}" -eq 3 ]]; then pass "3 monitoring images"; else fail "expected 3 images, found ${#images[@]}"; fi
for ref in "${images[@]}"; do
  if [[ "${ref}" =~ ^[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$ ]]; then
    pass "pinned by tag + digest: ${ref%%@*}"
  else
    fail "not pinned by tag + digest: ${ref}"
    continue
  fi
  repo="${ref%%:*}"; rest="${ref#*:}"; tag="${rest%%@*}"; want="${ref##*@}"
  if got="$(python3 - "${repo}" "${tag}" <<'PY' 2>/dev/null
import json, sys, time, urllib.request
repo, tag = sys.argv[1], sys.argv[2]
def lookup():
    tok = json.load(urllib.request.urlopen(
        f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull", timeout=20))["token"]
    req = urllib.request.Request(f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}", method="HEAD", headers={
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"})
    return urllib.request.urlopen(req, timeout=20).headers["Docker-Content-Digest"]
for attempt in range(4):  # registries sometimes answer 5xx for a moment
    try:
        print(lookup()); break
    except Exception:
        if attempt == 3: raise
        time.sleep(5 * (attempt + 1))
PY
)"; then
    if [[ "${got}" == "${want}" ]]; then pass "registry digest matches ${repo}:${tag}"; else fail "${repo}:${tag} registry digest ${got} != pin ${want}"; fi
  elif in_ci; then
    fail "could not read registry digest for ${repo}:${tag}"
  else
    echo "SKIP: registry digest for ${repo}:${tag} (offline?)"
  fi
done

# --- Everything binds 127.0.0.1 ---------------------------------------------
if grep -q -- '--web.listen-address=127.0.0.1:9090' "${compose}" \
   && grep -q -- '--web.listen-address=127.0.0.1:9100' "${compose}" \
   && grep -qE 'GF_SERVER_HTTP_ADDR: 127\.0\.0\.1$' "${compose}"; then
  pass "Prometheus, node_exporter and Grafana bind 127.0.0.1"
else
  fail "a monitoring service is not bound to 127.0.0.1"
fi
if grep -qE '0\.0\.0\.0|ports:' "${compose}"; then fail "monitoring compose must not publish ports or bind 0.0.0.0"; else pass "no published ports / 0.0.0.0 in monitoring compose"; fi
if grep -E 'targets:' "${MON}/prometheus/prometheus.yml" | grep -vq '127\.0\.0\.1'; then
  fail "every Prometheus target should be 127.0.0.1"
else
  pass "Prometheus scrapes only 127.0.0.1"
fi
if grep -qx 'GF_AUTH_ANONYMOUS_ENABLED: "false"' <(sed 's/^ *//' "${compose}") \
   && grep -qx 'GF_USERS_ALLOW_SIGN_UP: "false"' <(sed 's/^ *//' "${compose}"); then
  pass "Grafana: no anonymous access, no sign-up"
else
  fail "Grafana must disable anonymous access and sign-up"
fi

# --- Provisioning files -------------------------------------------------------
rules="${MON}/grafana/provisioning/alerting/rules.yml"
n_rules="$(grep -c '^      - uid: pulse-' "${rules}")"
grep -q -- '--storage.tsdb.retention.time=${PROMETHEUS_RETENTION:-45d}' "${compose}" && grep -qx 'PROMETHEUS_RETENTION=45d' "${MON}/.env.example" \
  && pass "Prometheus keeps 45 days (a full 30-day uptime window)" || fail "Prometheus retention should default to 45d"
for uid in pulse-clock pulse-no-inbound pulse-cl-no-inbound pulse-resync-report pulse-resync-slow; do
  grep -q "uid: ${uid}$" "${rules}" && pass "alert ${uid} present" || fail "alert ${uid} missing"
done
if [[ "${n_rules}" -ge 10 && "$(grep -c 'noDataState: OK' "${rules}")" -eq "${n_rules}" && "$(grep -c 'condition: C' "${rules}")" -eq "${n_rules}" ]]; then
  pass "${n_rules} alert rules, each with condition C and noDataState OK"
else
  fail "alert rules malformed (rules=${n_rules})"
fi
if grep -q '\$' "${rules}"; then fail "rules.yml must not contain \$ (Grafana would treat it as an env variable)"; else pass "rules.yml has no \$ (no accidental env interpolation)"; fi
if grep -A12 'name: email-report' "${MON}/grafana/provisioning/alerting/contact-points.yml" | grep -q 'disableResolveMessage: true' \
   && grep -q '"notify", "=", "report"' "${MON}/grafana/provisioning/alerting/policies.yml" \
   && grep -q 'notify: report' "${rules}"; then
  pass "resync report goes to email-report (no resolved email)"
else
  fail "resync report should route to the email-report contact point with resolve messages off"
fi
# shellcheck disable=SC2016  # literal ${ALERT_EMAIL_TO}: Grafana expands it, not bash
if grep -qF 'addresses: ${ALERT_EMAIL_TO}' "${MON}/grafana/provisioning/alerting/contact-points.yml"; then
  pass "alert recipient comes from ALERT_EMAIL_TO"
else
  fail "contact point should use \${ALERT_EMAIL_TO}"
fi
for f in "${MON}"/grafana/dashboards/*.json; do
  if python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["title"]' "${f}" 2>/dev/null; then
    pass "dashboard JSON valid: $(basename "${f}")"
  else
    fail "invalid dashboard JSON: ${f}"
  fi
done
for key in GF_SMTP_HOST GF_SMTP_USER GF_SMTP_PASSWORD GF_SMTP_FROM_ADDRESS ALERT_EMAIL_TO; do
  grep -qE "^${key}=" "${MON}/.env.example" || fail ".env.example is missing ${key}"
done
pass ".env.example lists the SMTP and recipient settings"
if git -C "${ROOT}" check-ignore -q monitoring/.env; then pass "monitoring/.env is gitignored"; else fail "monitoring/.env must be gitignored (it holds the SMTP password)"; fi

# The disk-forecast expression promtool tests (disk_test.yml) must be the one Grafana runs.
disk_expr="$(grep -A1 'Chain disk forecast' "${ROOT}/tests/promtool/disk_test.yml" >/dev/null && grep -m1 -oE "count\(predict_linear.*\)'$" "${ROOT}/tests/promtool/disk_test.yml" | sed "s/'\$//; s/''/'/g")"
if [[ -n "${disk_expr}" ]] && grep -qF "expr: '${disk_expr}'" "${rules}"; then
  pass "disk forecast rule matches its promtool test"
else
  fail "disk forecast expression in rules.yml differs from tests/promtool/disk_test.yml"
fi
# Same for the dashboard's "Chain disk days left" tile.
tile_expr="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print([p for p in d["panels"] if p.get("title")=="Chain disk days left"][0]["targets"][0]["expr"])' "${MON}/grafana/dashboards/validator-readiness.json" 2>/dev/null)"
if [[ -n "${tile_expr}" ]] && grep -qF "count((${tile_expr}) " "${ROOT}/tests/promtool/disk_test.yml"; then
  pass "disk days-left tile matches its promtool test"
else
  fail "Chain disk days left expression in validator-readiness.json differs from tests/promtool/disk_test.yml"
fi

# Same for the head-age alert (pulse-head-stalled).
head_expr="$(grep -m1 -oE "count\(max\(pulse_el_head_age_seconds\).*\)'$" "${ROOT}/tests/promtool/readiness_test.yml" | sed "s/'\$//")"
if [[ -n "${head_expr}" ]] && grep -qF "expr: '${head_expr}'" "${rules}"; then
  pass "head-age alert matches its promtool test"
else
  fail "pulse-head-stalled expression in rules.yml differs from tests/promtool/readiness_test.yml"
fi

# Same for the Prysm inbound-peers alert (pulse-cl-no-inbound).
inbound_expr="$(grep -m1 -oE "count\(max\(pulse_cl_inbound_peers\).*\)'$" "${ROOT}/tests/promtool/readiness_test.yml" | sed "s/'\$//")"
if [[ -n "${inbound_expr}" ]] && grep -qF "expr: '${inbound_expr}'" "${rules}"; then
  pass "Prysm inbound-peers alert matches its promtool test"
else
  fail "pulse-cl-no-inbound expression in rules.yml differs from tests/promtool/readiness_test.yml"
fi

# The dashboard's "Days without an outage" tile, the control page and the promtool test use one expression.
clean_expr="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print([p for p in d["panels"] if p.get("title")=="Days without an outage"][0]["targets"][0]["expr"])' "${MON}/grafana/dashboards/validator-readiness.json" 2>/dev/null)"
if [[ -n "${clean_expr}" ]] && grep -qF "\"clean_days\": \"${clean_expr}\"" "${ROOT}/control/app/control.py" \
   && grep -qF "round((${clean_expr}) * 1440)" "${ROOT}/tests/promtool/readiness_test.yml"; then
  pass "uptime counter: dashboard, control page and promtool test agree"
else
  fail "Uptime counter expression differs between validator-readiness.json, control/app/control.py and readiness_test.yml"
fi

# --- Validator alerts: tested in promtool, and silent while switched off ----------
val_uids="$(grep -oE 'uid: pulse-val-[a-z-]+' "${rules}" | awk '{print $2}')"
if [[ "$(wc -w <<<"${val_uids}")" -ge 6 ]]; then pass "$(wc -w <<<"${val_uids}" | tr -d ' ') validator alert rules"; else fail "expected at least 6 pulse-val-* rules"; fi
for uid in ${val_uids}; do
  expr="$(awk -v u="uid: ${uid}" '$0 ~ u"$" {f=1} f && /expr:/ {sub(/^ *expr: \x27/, ""); sub(/\x27$/, ""); print; exit}' "${rules}")"
  if [[ -n "${expr}" ]] && grep -qF "expr: '${expr}'" "${ROOT}/tests/promtool/validator_alerts_test.yml"; then
    pass "${uid}: expression has a promtool test"
  else
    fail "${uid}: expression differs from tests/promtool/validator_alerts_test.yml (or has no test)"
  fi
  [[ "${expr}" == *"and on() max(pulse_validator_enabled) == 1)" ]] && pass "${uid}: only while switched on" \
    || fail "${uid}: must end with 'and on() max(pulse_validator_enabled) == 1' so it stays quiet while switched off"
done
mev_expr="$(awk '$0 ~ "uid: pulse-mev-relay$" {f=1} f && /expr:/ {sub(/^ *expr: \x27/, ""); sub(/\x27$/, ""); print; exit}' "${rules}")"
if [[ -n "${mev_expr}" ]] && grep -qF "expr: '${mev_expr}'" "${ROOT}/tests/promtool/validator_alerts_test.yml" \
   && [[ "${mev_expr}" == *"and on() max(pulse_mev_boost_enabled) == 1)" ]]; then
  pass "pulse-mev-relay: has a promtool test and stays quiet while MEV-Boost is off"
else
  fail "pulse-mev-relay: expression must match tests/promtool/validator_alerts_test.yml and end with 'and on() max(pulse_mev_boost_enabled) == 1)'"
fi
grep -qE 'targets: \["127\.0\.0\.1:18551"\]' "${MON}/prometheus/prometheus.yml" && pass "Prometheus scrapes MEV-Boost metrics on 127.0.0.1:18551" \
  || fail "prometheus.yml should scrape mev-boost at 127.0.0.1:18551"
grep -q '^Environment=PULSE_MEV_ENABLED=@DATA_DIR@/mev/ENABLED$' "${MON}/exporter/pulse-node-metrics.service" \
  && pass "status helper looks for the MEV-Boost marker under DATA_DIR" || fail "pulse-node-metrics.service should set PULSE_MEV_ENABLED=@DATA_DIR@/mev/ENABLED"
grep -qE 'targets: \["127\.0\.0\.1:8081"\]' "${MON}/prometheus/prometheus.yml" && pass "Prometheus scrapes the validator on 127.0.0.1:8081" \
  || fail "prometheus.yml should scrape the validator at 127.0.0.1:8081"
grep -q '^Environment=PULSE_VALIDATOR_ENABLED=@DATA_DIR@/validator/ENABLED$' "${MON}/exporter/pulse-node-metrics.service" \
  && grep -q 's#@DATA_DIR@#${DATA_DIR}#g' "${MON}/install.sh" \
  && pass "status helper looks for ENABLED under DATA_DIR (filled in by install.sh)" \
  || fail "pulse-node-metrics.service should get PULSE_VALIDATOR_ENABLED from DATA_DIR via install.sh"

# --- Validator dashboard: charts name each key; tested expressions = dashboard's ---
if python3 - "${MON}/grafana/dashboards/validator.json" "${ROOT}/tests/promtool/validator_names_test.yml" <<'PY'
import json, sys
panels = {p["title"]: p for p in json.load(open(sys.argv[1]))["panels"] if p["type"] in ("timeseries", "stat")}
charts = [p for p in json.load(open(sys.argv[1]))["panels"] if p["type"] == "timeseries"]
tests = open(sys.argv[2]).read()
for p in charts:
    for t in p["targets"]:
        assert "{{validator}}" in t["legendFormat"] and "pulse_validator_info" in t["expr"], p["title"]
bal = next(p for p in charts if p["title"] == "Balance")["targets"][0]["expr"]
for e in (bal, next(p for p in charts if p["title"].startswith("Slots since"))["targets"][0]["expr"],
          panels["Since last attestation"]["targets"][0]["expr"]):
    assert f"expr: '{e}'" in tests, e
# The other charts use the same join, with another metric.
for title in ("Correct votes (last epoch)", "Inactivity score"):
    for t in panels[title]["targets"]:
        assert t["expr"].replace(t["expr"].split(" ")[0], "validator_balance") == bal, t["expr"]
PY
then pass "Validator dashboard: every chart names its validators, as tested in promtool"
else fail "Validator dashboard chart expressions or legends differ from tests/promtool/validator_names_test.yml"; fi

# --- Prometheus config is valid and the readiness rules behave (promtool) -------
prom_image="$(grep -E '^\s+image: prom/prometheus' "${compose}" | awk '{print $2}')"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if docker run --rm --entrypoint promtool -v "${MON}/prometheus:/etc/prometheus:ro" "${prom_image}" check config /etc/prometheus/prometheus.yml >/dev/null 2>&1; then
    pass "promtool check config (with rules.yml)"
  else
    fail "promtool check config failed"
  fi
  if docker run --rm --entrypoint promtool -v "${MON}/prometheus:/rules:ro" -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/readiness_test.yml >/dev/null 2>&1; then
    pass "promtool test rules: uptime signals, uptime counter, downtime, outages"
  else
    docker run --rm --entrypoint promtool -v "${MON}/prometheus:/rules:ro" -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/readiness_test.yml || true
    fail "uptime rule tests failed"
  fi
  if docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/disk_test.yml >/dev/null 2>&1; then
    pass "promtool test rules: chain disk forecast and days left"
  else
    fail "promtool chain disk tests failed:"
    docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/disk_test.yml || true
  fi
  if docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/validator_alerts_test.yml >/dev/null 2>&1; then
    pass "promtool test rules: validator alerts"
  else
    fail "promtool validator alert tests failed:"
    docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/validator_alerts_test.yml || true
  fi
  if docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/validator_names_test.yml >/dev/null 2>&1; then
    pass "promtool test rules: validator names on the dashboard"
  else
    fail "promtool validator name tests failed:"
    docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/validator_names_test.yml || true
  fi
elif in_ci; then
  fail "docker needed for promtool check"
else
  echo "SKIP: promtool (no Docker)"
fi

# --- Node status helper against fake go-pulse / Prysm endpoints ---------------
if python3 - "${MON}/exporter/pulse-node-metrics.py" <<'PY'
import http.server, json, os, subprocess, sys, tempfile, threading, time

helper = sys.argv[1]
state = {}

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._send({"jsonrpc": "2.0", "id": 1, "result": state["rpc"][req["method"]]})
    def do_GET(self):
        if self.path == "/metrics":
            body = state["metrics"].encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        if self.path not in state["beacon"]:
            self.send_error(404); return
        self._send({"data": state["beacon"][self.path]})

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}"

def run(rpc_url, beacon_url, out=None, boot=None):
    out = out or tempfile.mkdtemp()
    env = dict(os.environ, STATE_DIRECTORY=out, PULSE_RPC_URL=rpc_url, PULSE_BEACON_URL=beacon_url,
               PULSE_BOOT_TIME=str(boot if boot is not None else int(time.time()) - 3600))
    subprocess.run([sys.executable, helper], env=env, check=True, capture_output=True)
    m = {}
    for line in open(os.path.join(out, "pulse_node.prom")):
        if line and not line.startswith("#"):
            k, v = line.rsplit(" ", 1); m[k] = int(v)
    return m

def expect(m, **want):
    for k, v in want.items():
        assert m.get(k) == v, f"{k}={m.get(k)} want {v}"

state["rpc"] = {"eth_syncing": {"currentBlock": "0x1c9c3c", "highestBlock": "0x1a88a40", "syncedAccounts": "0x10",
                                "syncedStorage": "0x20", "syncedBytecodes": "0x0", "healedTrienodes": "0x0", "healedBytecodes": "0x0"},
                "net_peerCount": "0x2c", "eth_getBlockByNumber": {"timestamp": hex(int(time.time()) - 900)}}
state["beacon"] = {"/eth/v1/node/syncing": {"head_slot": "2780000", "sync_distance": "0", "is_syncing": False,
                                            "is_optimistic": True, "el_offline": True},
                   "/eth/v1/node/peer_count": {"connected": "14", "disconnected": "10"},
                   "/eth/v1/node/peers?state=connected&direction=inbound": [{"peer_id": "a"}, {"peer_id": "b"}],
                   "/eth/v1/beacon/genesis": {"genesis_time": "1683776400", "genesis_fork_version": "0x00000171"},
                   "/eth/v1/config/spec": {"SECONDS_PER_SLOT": "10", "SLOTS_PER_EPOCH": "32"}}
m = run(url, url)
expect(m, pulse_el_up=1, pulse_el_syncing=1, pulse_el_current_block=1875004, pulse_el_highest_block=27822656,
       pulse_el_peers=44, pulse_el_sync_progress=1875004 + 16 + 32, pulse_el_snap_synced_accounts=16,
       pulse_cl_up=1, pulse_cl_syncing=0, pulse_cl_el_offline=1, pulse_cl_optimistic=1,
       pulse_cl_head_slot=2780000, pulse_cl_sync_distance=0, pulse_cl_peers=14, pulse_cl_inbound_peers=2,
       pulse_cl_genesis_time_seconds=1683776400, pulse_cl_seconds_per_slot=10)
print("PASS: helper while syncing")

# No inbound peers is 0; a call that fails leaves the metric out (never a false 0).
inbound_path = "/eth/v1/node/peers?state=connected&direction=inbound"
saved = state["beacon"].pop(inbound_path)
m = run(url, url)
assert "pulse_cl_inbound_peers" not in m, "a failed inbound call must not report a count"
expect(m, pulse_cl_up=1, pulse_cl_peers=14)
state["beacon"][inbound_path] = []
expect(run(url, url), pulse_cl_inbound_peers=0)
state["beacon"][inbound_path] = saved
print("PASS: helper counts Prysm's inbound peers")

synced_rpc = {"eth_syncing": False, "eth_blockNumber": "0x1a88b00", "net_peerCount": "0x32",
              "eth_getBlockByNumber": {"timestamp": hex(int(time.time()) - 5)}}
synced_beacon = dict(state["beacon"])
synced_beacon["/eth/v1/node/syncing"] = {"head_slot": "2780000", "sync_distance": "0", "is_syncing": False,
                                         "is_optimistic": False, "el_offline": False}
state["rpc"] = synced_rpc
m = run(url, url)
expect(m, pulse_el_syncing=0, pulse_el_current_block=27822848, pulse_el_highest_block=27822848, pulse_el_sync_progress=27822848)
assert 0 <= m["pulse_el_head_age_seconds"] <= 10, m.get("pulse_el_head_age_seconds")
print("PASS: helper when synced")

# Resync after a reboot: the first run only records the boot (no report).
out = tempfile.mkdtemp()
now = int(time.time())
state["beacon"] = synced_beacon
m = run(url, url, out, boot=now - 86400)
expect(m, pulse_resync_pending=0)
assert not any(k.startswith("pulse_resync_report") for k in m)
# New boot 2 min ago, clients answering but go-pulse still catching up.
state["rpc"] = dict(synced_rpc, eth_syncing={"currentBlock": "0x1", "highestBlock": "0x2"})
m = run(url, url, out, boot=now - 120)
expect(m, pulse_resync_pending=1, pulse_resync_boot_timestamp_seconds=now - 120)
assert 115 <= m["pulse_resync_elapsed_seconds"] <= 130 and "pulse_resync_seconds" not in m
# Not synced while the newest block is stale, even if eth_syncing says false.
state["rpc"] = dict(synced_rpc, eth_getBlockByNumber={"timestamp": hex(now - 600)})
m = run(url, url, out, boot=now - 120)
expect(m, pulse_resync_pending=1)
# Caught up: one report series with the times, within the 15 min target.
state["rpc"] = synced_rpc
m = run(url, url, out, boot=now - 120)
expect(m, pulse_resync_pending=0)
assert 115 <= m["pulse_resync_seconds"] <= 130 and "pulse_resync_outage_seconds" in m
report = [k for k in m if k.startswith("pulse_resync_report{")]
assert len(report) == 1 and 'verdict="within the 15 min target"' in report[0] and 'took="2m ' in report[0], report
# Later runs on the same boot keep the first synced time.
m2 = run(url, url, out, boot=now - 120)
assert m2["pulse_resync_seconds"] == m["pulse_resync_seconds"]
# A boot that took over 15 min to sync says so.
m = run(url, url, out, boot=now - 1200)
report = [k for k in m if k.startswith("pulse_resync_report{")]
assert len(report) == 1 and 'verdict="OVER the 15 min target"' in report[0], report
print("PASS: resync after reboot")

# Validator switch: 0 without the ENABLED marker, 1 with it.
marker = os.path.join(tempfile.mkdtemp(), "ENABLED")
os.environ["PULSE_VALIDATOR_ENABLED"] = marker
expect(run(url, url), pulse_validator_enabled=0)
open(marker, "w").write("2026-10-25T00:00:00Z\n")
expect(run(url, url), pulse_validator_enabled=1)
print("PASS: helper reports the validator switch")

# Validator names: index per key from the beacon; a key without one is left out;
# known ones survive a beacon outage; HELP appears once for the two series.
ka, kb, kc = ("0x" + c * 96 for c in "abc")
def info(m): return sorted(k for k in m if k.startswith("pulse_validator_info"))
def name(k, i): return f'pulse_validator_info{{pubkey="{k}",validator="#{i}"}}'
state["metrics"] = "# TYPE validator_statuses gauge\n" + "".join(f'validator_statuses{{pubkey="{k}"}} 3\n' for k in (ka, kb, kc))
os.environ["PULSE_VALIDATOR_METRICS_URL"] = url + "/metrics"
ids = "/eth/v1/beacon/states/head/validators?id="
state["beacon"] = dict(synced_beacon, **{ids + ",".join((ka, kb, kc)): [
    {"index": "101", "validator": {"pubkey": ka}}, {"index": "202", "validator": {"pubkey": kb}}]})
out = tempfile.mkdtemp()
assert info(run(url, url, out)) == [name(ka, 101), name(kb, 202)]
assert open(os.path.join(out, "pulse_node.prom")).read().count("# HELP pulse_validator_info ") == 1
assert info(run(url, "http://127.0.0.1:9", out)) == [name(ka, 101), name(kb, 202)]
state["beacon"] = dict(synced_beacon, **{ids + kc: [{"index": "303", "validator": {"pubkey": kc}}]})
assert info(run(url, url, out)) == [name(ka, 101), name(kb, 202), name(kc, 303)]
os.environ["PULSE_VALIDATOR_METRICS_URL"] = "http://127.0.0.1:9/metrics"
m = run(url, url, out)
assert not info(m) and m["pulse_validator_enabled"] == 1
print("PASS: helper names each validator by its index")

# MEV-Boost switch: no relay metric while off; with the marker, relay_ok from the status call.
mev_marker = os.path.join(tempfile.mkdtemp(), "ENABLED")
os.environ["PULSE_MEV_ENABLED"] = mev_marker
os.environ["PULSE_MEV_STATUS_URL"] = "http://127.0.0.1:9/eth/v1/builder/status"
m = run(url, url)
expect(m, pulse_mev_boost_enabled=0)
assert "pulse_mev_boost_relay_ok" not in m
open(mev_marker, "w").write("2026-12-18T00:00:00Z\n")
expect(run(url, url), pulse_mev_boost_enabled=1, pulse_mev_boost_relay_ok=0)
print("PASS: helper reports the MEV-Boost switch")

m = run("http://127.0.0.1:9", "http://127.0.0.1:9")
expect(m, pulse_el_up=0, pulse_cl_up=0)
assert "pulse_metrics_last_run_timestamp_seconds" in m and "pulse_el_peers" not in m
print("PASS: helper when both clients are down")
PY
then
  pass "node status helper"
else
  fail "node status helper"
fi

# --- Cable modem (UCI) monitor -------------------------------------------------
uci_uids="$(grep -oE 'uid: pulse-uci-[a-z-]+' "${rules}" | awk '{print $2}')"
if [[ "$(wc -w <<<"${uci_uids}")" -ge 6 ]]; then pass "$(wc -w <<<"${uci_uids}" | tr -d ' ') cable modem alert rules"; else fail "expected at least 6 pulse-uci-* rules"; fi
for uid in ${uci_uids}; do
  expr="$(awk -v u="uid: ${uid}" '$0 ~ u"$" {f=1} f && /expr:/ {sub(/^ *expr: \x27/, ""); sub(/\x27$/, ""); print; exit}' "${rules}")"
  if [[ -n "${expr}" ]] && grep -qF "expr: '${expr}'" "${ROOT}/tests/promtool/uci_alerts_test.yml"; then
    pass "${uid}: expression has a promtool test"
  else
    fail "${uid}: expression differs from tests/promtool/uci_alerts_test.yml (or has no test)"
  fi
done
modem_expr="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print([p for p in d["panels"] if p.get("title")=="Modem"][0]["targets"][0]["expr"])' "${MON}/grafana/dashboards/cable-modem.json" 2>/dev/null)"
if [[ -n "${modem_expr}" ]] && grep -qF "expr: '${modem_expr}'" "${ROOT}/tests/promtool/uci_alerts_test.yml" \
   && grep -q '"text": "Not set up"' "${MON}/grafana/dashboards/cable-modem.json"; then
  pass "cable modem dashboard: Modem tile shows Not set up / Online / Not online (promtool test)"
else
  fail "cable modem dashboard: the Modem tile expression should match tests/promtool/uci_alerts_test.yml and map -1 to Not set up"
fi
# Lowest downstream SNR: query A (green/red) and B (yellow: 31-35 dB with uncorrectable errors) are tested in promtool.
snr_ok=1
snr_exprs="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); p=[p for p in d["panels"] if p.get("title")=="Lowest downstream SNR"][0]; assert len(p["targets"])==2 and p["fieldConfig"]["overrides"][0]["matcher"]["options"]=="B"; [print(t["expr"]) for t in p["targets"]]' "${MON}/grafana/dashboards/cable-modem.json" 2>/dev/null)" || snr_ok=0
[[ -n "${snr_exprs}" ]] || snr_ok=0
while IFS= read -r e; do
  grep -qF "expr: '${e}'" "${ROOT}/tests/promtool/uci_alerts_test.yml" || snr_ok=0
done <<< "${snr_exprs}"
if [[ ${snr_ok} -eq 1 ]]; then
  pass "cable modem dashboard: SNR tile is yellow only with uncorrectable errors (promtool test)"
else
  fail "cable modem dashboard: Lowest downstream SNR queries A/B should match tests/promtool/uci_alerts_test.yml, with B coloured yellow"
fi
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/uci_alerts_test.yml >/dev/null 2>&1; then
    pass "promtool test rules: cable modem alerts"
  else
    fail "promtool cable modem alert tests failed:"
    docker run --rm --entrypoint promtool -v "${ROOT}/tests/promtool:/t:ro" "${prom_image}" test rules /t/uci_alerts_test.yml || true
  fi
fi
grep -q -- '--collector.textfile.directory=/textfile-uci' "${compose}" && grep -q '/var/lib/pulse-uci-metrics:/textfile-uci:ro' "${compose}" \
  && pass "node_exporter reads the cable modem textfile directory (read-only)" || fail "node_exporter should mount /var/lib/pulse-uci-metrics read-only as a second textfile directory"
svc="${MON}/uci/pulse-uci-metrics.service"
grep -qx 'DynamicUser=yes' "${svc}" && grep -qx 'IPAddressDeny=any' "${svc}" && ! grep -q '^IPAddressAllow' "${svc}" && ! grep -q '^LoadCredential' "${svc}" \
  && pass "UCI helper unit: unprivileged, no network until setup.sh allows the UDM" || fail "pulse-uci-metrics.service must be DynamicUser with IPAddressDeny=any and no allow/credentials of its own"
grep -q 'IPAddressAllow=${UDM}' "${MON}/uci/setup.sh" && grep -q 'StrictHostKeyChecking=yes' "${MON}/uci/pulse-uci-metrics.py" \
  && pass "UCI helper only reaches the UDM, with its host key pinned" || fail "setup.sh should allow only the UDM and the helper should require the pinned host key"
grep -q -- '--print-line)' "${MON}/uci/setup.sh" && grep -q 'setup.sh --print-line' "${MON}/uci/README.md" \
  && grep -q 'setup.sh --print-line' "${rules}" \
  && pass "UCI: the UDM line can be printed again after a UniFi OS update (setup.sh, README, alert)" || fail "setup.sh --print-line should exist and be named in the README and the monitor-stopped alert"
grep -q 'dynamic_part->>' "${MON}/uci/README.md" \
  && pass "UCI README covers UniFi Network 11 (PostgreSQL) for the inform key" || fail "UCI README step 3 should cover UniFi Network 11's PostgreSQL database"

# udm-capture.sh: settings are validated, never executed; the client's command is ignored.
tmpd="$(mktemp -d)"
sed "s#/data/pulse-uci/capture.conf#${tmpd}/capture.conf#" "${MON}/uci/udm-capture.sh" >"${tmpd}/capture.sh"
mkdir "${tmpd}/bin"
printf '#!/bin/sh\nshift\nprintf "%%s|" "$@" >"%s/args"\n' "${tmpd}" >"${tmpd}/bin/timeout"
chmod +x "${tmpd}/bin/timeout"
printf 'IFACE=eth8\nUCI_ADDR=fe80::d221:f9ff:fe00:1\n' >"${tmpd}/capture.conf"
if SSH_ORIGINAL_COMMAND='rm -rf /' PATH="${tmpd}/bin:${PATH}" sh "${tmpd}/capture.sh" && \
   [[ "$(cat "${tmpd}/args")" == "tcpdump|-i|eth8|-nn|-U|-s|0|-w|-|ip6 and host fe80::d221:f9ff:fe00:1 and tcp port 8080|" ]]; then
  pass "udm-capture.sh runs only the bounded tcpdump"
else
  fail "udm-capture.sh should run exactly 'timeout 60 tcpdump … ip6 and host <UCI> and tcp port 8080' (got: $(cat "${tmpd}/args" 2>/dev/null))"
fi
printf 'IFACE=eth8; touch %s/pwned\nUCI_ADDR=fe80::1 or port 22\n' "${tmpd}" >"${tmpd}/capture.conf"
rm -f "${tmpd}/args"
if ! PATH="${tmpd}/bin:${PATH}" sh "${tmpd}/capture.sh" 2>/dev/null && [[ ! -e "${tmpd}/args" && ! -e "${tmpd}/pwned" ]]; then
  pass "udm-capture.sh refuses settings that aren't a plain interface and address"
else
  fail "udm-capture.sh accepted unsafe settings"
fi
rm -rf "${tmpd}"

# The helper against a recorded-style capture (built here: an encrypted inform in TCP segments).
if python3 -c 'import cryptography' 2>/dev/null; then
  if python3 - "${MON}/uci/pulse-uci-metrics.py" <<'PY'
import json, os, struct, subprocess, sys, tempfile, zlib
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding

helper = sys.argv[1]
KEY = bytes(range(16))

def inform(doc, gcm=True, key=KEY):
    data = zlib.compress(json.dumps(doc).encode())
    iv = bytes(16 - i for i in range(16))
    flags = 0x01 | 0x02 | (0x08 if gcm else 0)
    if gcm:
        enc_len = len(data) + 16
        header = b"TNBU" + struct.pack("!I", 0) + bytes(6) + struct.pack("!H", flags) + iv + struct.pack("!II", 1, enc_len)
        payload = AESGCM(key).encrypt(iv, data, header)
    else:
        p = padding.PKCS7(128).padder(); data = p.update(data) + p.finalize()
        e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor(); payload = e.update(data) + e.finalize()
        header = b"TNBU" + struct.pack("!I", 0) + bytes(6) + struct.pack("!H", flags) + iv + struct.pack("!II", 1, len(payload))
    body = header + payload
    return b"POST /inform HTTP/1.1\r\nHost: [fe80::1]:8080\r\nContent-Type: application/x-binary\r\nContent-Length: %d\r\n\r\n" % len(body) + body

def pcap(*streams):
    out = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    src = bytes.fromhex("fe800000000000000000000000000002")
    dst = bytes.fromhex("fe800000000000000000000000000001")
    for n, raw in enumerate(streams):
        seq, segs = 1000 + n, []
        for i in range(0, len(raw), 64):
            segs.append((seq + i, raw[i:i + 64]))
        assert len(segs) > 4
        segs.insert(2, segs[1])  # a retransmission
        segs[3], segs[4] = segs[4], segs[3]  # out of order
        for s, data in segs:
            tcp = struct.pack("!HHIIBBHHH", 40000 + n, 8080, s % 2**32, 0, 5 << 4, 0x18, 65535, 0, 0) + data
            ip6 = struct.pack("!IHBB", 6 << 28, len(tcp), 6, 64) + src + dst + tcp
            frame = bytes(6) + bytes(6) + struct.pack("!H", 0x86DD) + ip6
            out += struct.pack("<IIII", 1700000000 + n, 0, len(frame), len(frame)) + frame
    return out

def row(i, freq, state="Locked", pwr="9.0", snr="-40.4", unc=0):
    return {"ch_id": i, "freq": f"{freq:7.1f}", "modulation": "QAM256", "pwr": pwr, "snr": snr, "state": state,
            "correctable": 3, "uncorrectable": unc, "speed": "42.88"}

doc = {"model": "UCI", "model_display": "UniFi Cable Internet", "version": "1.5.3.413", "uptime": 69362,
       "ci_state_table": {"ci_state": "Operational", "ci_mode": "D3.1", "ci_reinit_reason": "US_CHANNEL_ID_OVERRIDE"},
       "ds_table": [row(1, 507), row(2, 0, "Not Locked", "-60.0", "-4.2"), row(3, 483, unc=7)],
       "ofdm_table": [{"ch_id": 1, "freq": "   0.0", "pwr": " 0.0", "snr": 0, "state": "Not Locked"},
                      {"ch_id": 2, "freq": " 617.6", "pwr": " 7.0", "snr": 0, "state": "Locked"}],
       "us_table": [{"ch_id": 1, "freq": "  35.6", "pwr": "41.27", "state": "Locked"},
                    {"ch_id": 3, "freq": "  29.2", "pwr": "50.52", "state": "Locked"},
                    {"ch_id": 4, "freq": "  22.8", "pwr": "40.77", "offset": 10916, "state": "Not Locked", "type": "STDMA"},
                    {"ch_id": 7, "freq": "  10.0", "pwr": "0.00", "offset": 0, "state": "Not Locked", "type": "unknown"}],
       "ofdma_table": [{"ch_id": 1, "freq": "   0.0", "pwr": "0.00", "state": "Not Locked"}],
       "ev_log_docsis": "12-02 07:02:17 : [Critical] No Ranging Response received - T3 time-out;CM-MAC=<x>;\n"
                        "12-02 07:02:17 : [Critical] Ranging Request Retries exhausted;CM-MAC=<x>;\n"
                        "12-02 07:02:29 : [Critical] No Ranging Response received - T3 time-out;CM-MAC=<x>;\n"}
# Older inform first, then the newest: the helper must report the newest.
old = dict(doc, uptime=1)
d = tempfile.mkdtemp()
cap = os.path.join(d, "cap.pcap")

def run(blob, out, key=KEY.hex(), extra=None):
    open(cap, "wb").write(blob)
    creds = os.path.join(out, "creds"); os.makedirs(creds, exist_ok=True)
    open(os.path.join(creds, "authkey"), "w").write(key + "\n")
    env = dict(os.environ, STATE_DIRECTORY=out, CREDENTIALS_DIRECTORY=creds, PULSE_UCI_TEST_PCAP=cap, UDM_HOST="192.0.2.1")
    env.update(extra or {})
    r = subprocess.run([sys.executable, helper], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    m = {}
    for line in open(os.path.join(out, "pulse_uci.prom")):
        if line.strip() and not line.startswith("#"):
            k, v = line.rsplit(" ", 1); m[k] = float(v)
    return m, r

out = tempfile.mkdtemp()
m, _ = run(pcap(inform(old), inform(doc)), out)
assert m["pulse_uci_configured"] == 1 and m["pulse_uci_last_run_ok"] == 1 and m["pulse_uci_docsis_operational"] == 1
assert m["pulse_uci_uptime_seconds"] == 69362, "should report the newest inform"
L = lambda **kv: "{" + ",".join(f'{k}="{v}"' for k, v in kv.items()) + "}"
assert m["pulse_uci_channel_locked" + L(direction="up", type="scqam", channel=4, frequency_mhz="22.8")] == 0
assert m["pulse_uci_channel_power_dbmv" + L(direction="up", type="scqam", channel=3, frequency_mhz="29.2")] == 50.52
assert m["pulse_uci_channel_snr_db" + L(direction="down", type="scqam", channel=1, frequency_mhz="507")] == 40.4
assert m["pulse_uci_channel_codewords_total" + L(direction="down", type="scqam", channel=3, frequency_mhz="483", kind="uncorrectable")] == 7
assert not any('frequency_mhz="0"' in k for k in m), "0 MHz placeholders must be left out"
# Upstream slot 7 (10.0 MHz, type unknown, no power) is a placeholder too, as on the real modem.
assert m["pulse_uci_channels_assigned" + L(direction="up", type="scqam")] == 3
assert not any('channel="7"' in k for k in m)
assert m["pulse_uci_channels_locked" + L(direction="up", type="scqam")] == 2
assert m["pulse_uci_channels_locked" + L(direction="down", type="ofdm")] == 1
assert m['pulse_uci_docsis_events_total{kind="t3"}'] == 2 and m['pulse_uci_docsis_events_total{kind="critical"}'] == 1
assert any(k.startswith("pulse_uci_info{") and 'reinit_reason="US_CHANNEL_ID_OVERRIDE"' in k for k in m)
assert not any("CM-MAC" in k or "serial" in k for k in m), "no MACs or serials in the metrics"
print("PASS: decodes a GCM inform from reassembled TCP (retransmit, out of order), newest wins")

# Same log again: no double counting. One new T3 line: counted once.
m, _ = run(pcap(inform(doc)), out)
assert m['pulse_uci_docsis_events_total{kind="t3"}'] == 2
doc2 = dict(doc, ev_log_docsis=doc["ev_log_docsis"] + "12-02 07:02:43 : [Critical] No Ranging Response received - T3 time-out;\n")
m, _ = run(pcap(inform(doc2)), out)
assert m['pulse_uci_docsis_events_total{kind="t3"}'] == 3
print("PASS: DOCSIS events are counted once across runs")

m, _ = run(pcap(inform(doc, gcm=False)), tempfile.mkdtemp())
assert m["pulse_uci_last_run_ok"] == 1 and m["pulse_uci_docsis_operational"] == 1
print("PASS: decodes an AES-CBC inform (older firmware)")

last = m["pulse_uci_last_success_timestamp_seconds"]
m, r = run(pcap(inform(doc)), out, key="00" * 16)
assert m["pulse_uci_last_run_ok"] == 0 and "pulse_uci_channel_locked" not in "".join(m) and "decrypt failed" in r.stderr
assert m['pulse_uci_docsis_events_total{kind="t3"}'] == 3, "counters survive a failed run"
print("PASS: wrong inform key reports a failed run, keeps counters")

# A read that leaves out a channel row keeps it (last values) for 15 min, then drops it.
h = tempfile.mkdtemp()
t0 = 1_800_000_000
m, r = run(pcap(inform(doc)), h, extra={"PULSE_UCI_TEST_NOW": str(t0)})
ch3 = "pulse_uci_channel_locked" + L(direction="down", type="scqam", channel=3, frequency_mhz="483")
assert m[ch3] == 1 and m["pulse_uci_channels_held" + L(direction="down", type="scqam")] == 0
assert m["pulse_uci_inform_rows" + L(direction="down", type="scqam", kind="reported")] == 3
assert m["pulse_uci_inform_rows" + L(direction="down", type="scqam", kind="placeholder")] == 1
partial = dict(doc, ds_table=[row(1, 507), row(2, 0, "Not Locked", "-60.0", "-4.2")])
m, r = run(pcap(inform(partial)), h, extra={"PULSE_UCI_TEST_NOW": str(t0 + 60)})
assert m[ch3] == 1, "a channel missing from one read is kept"
assert m["pulse_uci_channel_codewords_total" + L(direction="down", type="scqam", channel=3, frequency_mhz="483", kind="uncorrectable")] == 7
assert m["pulse_uci_channels_assigned" + L(direction="down", type="scqam")] == 2
assert m["pulse_uci_channels_held" + L(direction="down", type="scqam")] == 1
assert m["pulse_uci_inform_rows" + L(direction="down", type="scqam", kind="reported")] == 2
assert "(1 held from earlier reads)" in r.stdout, r.stdout
# Back in the next read: fresh values, not held.
back = dict(doc, ds_table=[row(1, 507), row(3, 483, unc=9)])
m, r = run(pcap(inform(back)), h, extra={"PULSE_UCI_TEST_NOW": str(t0 + 120)})
assert m["pulse_uci_channel_codewords_total" + L(direction="down", type="scqam", channel=3, frequency_mhz="483", kind="uncorrectable")] == 9
assert m["pulse_uci_channels_held" + L(direction="down", type="scqam")] == 0
# Missing for longer than 15 min: dropped.
m, r = run(pcap(inform(partial)), h, extra={"PULSE_UCI_TEST_NOW": str(t0 + 120 + 14 * 60)})
assert m[ch3] == 1
m, r = run(pcap(inform(partial)), h, extra={"PULSE_UCI_TEST_NOW": str(t0 + 120 + 16 * 60)})
assert ch3 not in m and m["pulse_uci_channels_assigned" + L(direction="down", type="scqam")] == 1
assert m["pulse_uci_channels_held" + L(direction="down", type="scqam")] == 0
# Upstream unlocked channel stays reported as unlocked throughout.
assert m["pulse_uci_channel_locked" + L(direction="up", type="scqam", channel=4, frequency_mhz="22.8")] == 0
print("PASS: a channel left out of a read is held 15 min with its last values, then dropped")

# A spare slot reported at a locked channel's frequency (seen 2026-12-11: ch 2 and ch 19 both at 477 MHz,
# ch 2 Not Locked, SNR 4.2) is a placeholder, not an unlocked channel; it is also dropped from the held rows.
g = tempfile.mkdtemp()
dup = dict(doc, ds_table=[row(1, 507), row(2, 483, "Not Locked", "9.0", "-4.2"), row(3, 483, unc=7)])
m, r = run(pcap(inform(doc)), g, extra={"PULSE_UCI_TEST_NOW": str(t0)})
m, r = run(pcap(inform(dup)), g, extra={"PULSE_UCI_TEST_NOW": str(t0 + 60)})
assert not any(k.startswith("pulse_uci_channel_locked") and 'type="scqam",channel="2"' in k and 'direction="down"' in k for k in m), m
assert m[ch3] == 1
assert m["pulse_uci_channels_assigned" + L(direction="down", type="scqam")] == 2
assert m["pulse_uci_channels_locked" + L(direction="down", type="scqam")] == 2
assert m["pulse_uci_inform_rows" + L(direction="down", type="scqam", kind="placeholder")] == 1
assert min(v for k, v in m.items() if k.startswith("pulse_uci_channel_snr_db") and 'direction="down"' in k) == 40.4
# An unlocked channel with no locked twin still counts as unlocked (upstream 22.8 MHz here).
assert m["pulse_uci_channel_locked" + L(direction="up", type="scqam", channel=4, frequency_mhz="22.8")] == 0
print("PASS: an unlocked duplicate of a locked channel's frequency is treated as a placeholder")

open(cap, "wb").write(b"")
n = tempfile.mkdtemp()
r = subprocess.run([sys.executable, helper], env=dict(os.environ, STATE_DIRECTORY=n), capture_output=True, text=True)
assert r.returncode == 0
text = open(os.path.join(n, "pulse_uci.prom")).read()
assert "pulse_uci_configured 0" in text and "pulse_uci_last_run" not in text
print("PASS: not set up: only pulse_uci_configured 0")
PY
  then
    pass "cable modem helper"
  else
    fail "cable modem helper"
  fi
elif in_ci; then
  fail "python3-cryptography needed for the cable modem helper test"
else
  echo "SKIP: cable modem helper (no python3 cryptography)"
fi

if [[ "${FAILED}" -ne 0 ]]; then
  echo "One or more monitoring checks failed." >&2
  exit 1
fi
echo "All monitoring checks passed."
exit 0
