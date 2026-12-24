#!/usr/bin/env bash
# Checks for the optional MEV-Boost sidecar (mev/): pin, localhost-only binds,
# off by default (beacon and validator flags empty/false), the gas limit, and
# the switch script's helpers.
# shellcheck disable=SC2015,SC2016  # pass() never fails; '${VAR}' patterns are literal compose text
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MEV="${ROOT}/mev"
FAILED=0
fail() { echo "FAIL: $*" >&2; FAILED=1; }
pass() { echo "PASS: $*"; }
in_ci() { [[ -n "${CI:-}${GITHUB_ACTIONS:-}" ]]; }

TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
compose="${MEV}/docker-compose.yml"
export VAL_DATA="${TMP}/data" VAL_ENV="${TMP}/val.env" MEV_ROOT_ENV="${TMP}/root.env"
# shellcheck source=../mev/lib.sh
source "${MEV}/lib.sh"

# --- Image: pinned by commit tag + digest, same in compose and lib.sh, matches GHCR ---
image="$(grep -E '^\s+image:' "${compose}" | awk '{print $2}')"
[[ "${image}" == "${MEV_BOOST_IMAGE_PINNED}" ]] && pass "compose image matches MEV_BOOST_IMAGE_PINNED" \
  || fail "compose image '${image}' != MEV_BOOST_IMAGE_PINNED '${MEV_BOOST_IMAGE_PINNED}'"
[[ "${image}" =~ ^ghcr\.io/vouchrun/mev-boost:pulse-[0-9a-f]{7}@sha256:[0-9a-f]{64}$ ]] \
  && pass "mev-boost image pinned by commit tag + digest" || fail "mev-boost image not pinned by pulse-<sha> tag + digest: ${image}"
tag="${image%%@*}"; tag="${tag##*:}"; want="${image##*@}"
if got="$(python3 - "vouchrun/mev-boost" "${tag}" <<'PY' 2>/dev/null
import json, sys, time, urllib.request
repo, tag = sys.argv[1], sys.argv[2]
def lookup():
    token = json.load(urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{repo}:pull", timeout=20))["token"]
    req = urllib.request.Request(f"https://ghcr.io/v2/{repo}/manifests/{tag}", method="HEAD", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"})
    return urllib.request.urlopen(req, timeout=20).headers["Docker-Content-Digest"]
for attempt in range(4):  # registries sometimes answer 5xx for a moment
    try:
        print(lookup()); break
    except Exception:
        if attempt == 3: raise
        time.sleep(5 * (attempt + 1))
PY
)"; then
  [[ "${got}" == "${want}" ]] && pass "GHCR digest matches mev-boost:${tag}" || fail "mev-boost:${tag} GHCR digest ${got} != pin ${want}"
elif in_ci; then
  fail "could not read GHCR digest for mev-boost:${tag}"
else
  echo "SKIP: GHCR digest for mev-boost:${tag} (offline?)"
fi

# --- Sidecar flags and binds ---------------------------------------------------------
for flag in '-pulsechain' '-addr=127.0.0.1:18550' '-metrics' '-metrics-addr=127.0.0.1:18551' \
            '-relay-check' '-min-bid=${MEV_BOOST_MIN_BID:-2000}'; do
  grep -qxE -- "\s+- ${flag//[\$\{\}]/.}" "${compose}" && pass "sidecar flag ${flag}" || fail "mev compose is missing ${flag}"
done
grep -qF -- '0xa6b974cbc17ce9c37b5f9796e167455d22882f2ca662c19379b0b9c476b1fbe745c19006444b653f9fb8409ffda9a450@boost-relay.vouch.run' "${compose}" \
  && pass "default relay URL carries Vouch's relay key" || fail "default relay must be Vouch's, with its BLS key in the URL"
if grep -qE '0\.0\.0\.0|ports:|-addr=localhost|-addr=:' "${compose}"; then
  fail "mev-boost must listen on 127.0.0.1 only and publish no ports"
else
  pass "mev-boost binds 127.0.0.1 only, no published ports"
fi
grep -qE '^\s+mev-boost:' "${ROOT}/docker-compose.yml" && fail "the node's compose project must not contain mev-boost" \
  || pass "mev-boost is not part of the node's compose project"

# --- Beacon and validator: off by default, gas limit 45M ----------------------------------
grep -qE '^\s+- --http-mev-relay=\$\{BEACON_MEV_RELAY:-\}$' "${ROOT}/docker-compose.yml" \
  && pass "beacon --http-mev-relay from BEACON_MEV_RELAY, empty by default" || fail "beacon needs --http-mev-relay=\${BEACON_MEV_RELAY:-}"
grep -qE -- '--http-mev-relay=[^$]' "${ROOT}/docker-compose.yml" && fail "hard-coded --http-mev-relay in docker-compose.yml" \
  || pass "no hard-coded relay endpoint on the beacon"
vcompose="${ROOT}/validator/docker-compose.yml"
grep -qE '^\s+- --enable-builder=\$\{VALIDATOR_ENABLE_BUILDER:-false\}$' "${vcompose}" \
  && pass "validator --enable-builder defaults to false" || fail "validator needs --enable-builder=\${VALIDATOR_ENABLE_BUILDER:-false}"
grep -qE '^\s+- --suggested-gas-limit=\$\{VALIDATOR_GAS_LIMIT:-45000000\}$' "${vcompose}" \
  && pass "validator asks builders for a 45M gas limit" || fail "validator needs --suggested-gas-limit=\${VALIDATOR_GAS_LIMIT:-45000000}"

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  if cfg="$(docker compose --env-file /dev/null -f "${compose}" config 2>&1)"; then
    [[ "${cfg}" == *"name: pulse-mev"* ]] && pass "own compose project (pulse-mev)" || fail "compose project should be pulse-mev"
    [[ "${cfg}" == *"-min-bid=2000"* ]] && pass "min bid defaults to 2000 PLS" || fail "min bid default should render as 2000"
    [[ "${cfg}" == *"-relay=https://0xa6b974"*"@boost-relay.vouch.run"* ]] && pass "relay default renders" || fail "relay default did not render"
  else
    fail "mev compose config failed: ${cfg}"
  fi
  cfg="$(MEV_BOOST_MIN_BID=5000 MEV_BOOST_RELAY=https://0xabc@relay.example docker compose --env-file /dev/null -f "${compose}" config 2>&1)" || cfg=""
  [[ "${cfg}" == *"-min-bid=5000"* && "${cfg}" == *"-relay=https://0xabc@relay.example"* ]] \
    && pass "MEV_BOOST_MIN_BID / MEV_BOOST_RELAY interpolate" || fail "MEV_BOOST_MIN_BID / MEV_BOOST_RELAY did not interpolate"
  bcfg="$(env -u BEACON_MEV_RELAY docker compose --env-file /dev/null -f "${ROOT}/docker-compose.yml" config 2>&1)" || bcfg=""
  [[ "${bcfg}" == *"--http-mev-relay="$'\n'* || "${bcfg}" =~ --http-mev-relay=[[:space:]]*$'\n' ]] \
    && pass "beacon renders with no relay by default (local building)" || fail "beacon --http-mev-relay should render empty by default"
  vcfg="$(env -u VALIDATOR_ENABLE_BUILDER -u VALIDATOR_GAS_LIMIT FEE_RECIPIENT=0x000000000000000000000000000000000000dEaD \
    docker compose --env-file /dev/null -f "${vcompose}" config 2>&1)" || vcfg=""
  [[ "${vcfg}" == *"--enable-builder=false"* && "${vcfg}" == *"--suggested-gas-limit=45000000"* ]] \
    && pass "validator renders builder off, gas limit 45000000" || fail "validator defaults did not render: builder off / 45000000"
else
  in_ci && fail "docker compose is needed for the compose checks" || echo "SKIP: docker compose not available"
fi

# --- Switch helpers -----------------------------------------------------------------------
mev_switched_on && fail "no .env: should read as switched off" || pass "switched off without a .env"
printf 'OTHER=1\n# MEV_BOOST_ENABLED=0\n' > "${MEV_ROOT_ENV}"
mev_set "${MEV_ROOT_ENV}" MEV_BOOST_ENABLED 1
mev_set "${MEV_ROOT_ENV}" BEACON_MEV_RELAY "${MEV_ENDPOINT}"
mev_switched_on && pass "mev_set + mev_switched_on" || fail "MEV_BOOST_ENABLED=1 should read as switched on"
[[ "${BEACON_MEV_RELAY}" == "http://127.0.0.1:18550" ]] && pass "mev_set exports the value (Compose prefers the environment)" \
  || fail "mev_set should export BEACON_MEV_RELAY"
grep -qx 'OTHER=1' "${MEV_ROOT_ENV}" && [[ "$(grep -c MEV_BOOST_ENABLED "${MEV_ROOT_ENV}")" -eq 1 ]] \
  && pass "other lines kept, commented key replaced once" || fail "mev_set mangled the .env"
mev_set "${MEV_ROOT_ENV}" BEACON_MEV_RELAY ""
[[ "$(mev_env_value "${MEV_ROOT_ENV}" BEACON_MEV_RELAY)" == "" && -z "${BEACON_MEV_RELAY}" ]] \
  && pass "switching off empties BEACON_MEV_RELAY" || fail "BEACON_MEV_RELAY should be empty after off"
[[ "${MEV_ENABLED}" == "${DATA_DIR}/mev/ENABLED" ]] && grep -q 'date -u .* > "${MEV_ENABLED}"' "${MEV}/mev.sh" \
  && grep -q 'rm -f "${MEV_ENABLED}"' "${MEV}/mev.sh" \
  && pass "on/off keep the ENABLED marker under DATA_DIR (read by the monitoring helper)" \
  || fail "mev.sh should write \${DATA_DIR}/mev/ENABLED on 'on' and remove it on 'off'"
[[ "${MEV_ENDPOINT}" == "http://127.0.0.1:18550" ]] && grep -qF -- '-addr=127.0.0.1:18550' "${compose}" \
  && pass "beacon endpoint matches the sidecar's listen address" || fail "MEV_ENDPOINT and -addr disagree"

# --- Scripts ---------------------------------------------------------------------------------
for sub in on off; do
  if out="$(bash "${MEV}/mev.sh" "${sub}" --yes 2>&1)"; then
    [[ "${EUID}" -eq 0 ]] && pass "mev.sh ${sub} (running as root, skipped)" || fail "mev.sh ${sub} should refuse without root"
  else
    [[ "${out}" == *"sudo"* ]] && pass "mev.sh ${sub} refuses without root" || fail "mev.sh ${sub} failed without mentioning sudo: ${out}"
  fi
done
if out="$(bash "${MEV}/mev.sh" status 2>&1)"; then
  [[ "${out}" == *"Switched on:"* && "${out}" == *"Sidecar:"* ]] && pass "mev.sh status runs without root" || fail "unexpected status output: ${out}"
else
  fail "mev.sh status failed: ${out}"
fi
bash "${MEV}/mev.sh" bogus >/dev/null 2>&1 && fail "mev.sh should reject an unknown command" || pass "mev.sh rejects an unknown command"
grep -q 'MEV_BOOST_ENABLED:-0}" == "1"' "${ROOT}/update.sh" && grep -q 'mev/docker-compose.yml' "${ROOT}/update.sh" \
  && pass "update.sh updates the sidecar only when switched on" || fail "update.sh should update mev/ only when MEV_BOOST_ENABLED=1"
grep -q 'BEACON_MEV_RELAY' "${ROOT}/common.sh" && pass "BEACON_MEV_RELAY passes through sudo (COMPOSE_ENV_KEYS)" \
  || fail "COMPOSE_ENV_KEYS should include BEACON_MEV_RELAY"

# --- control/mev-switch.sh (root's side of the control page's on/off buttons) -------------
SW="${ROOT}/control/mev-switch.sh"
fake="${TMP}/fakerepo"; mkdir -p "${fake}/mev" "${TMP}/req" "${TMP}/out"
printf '#!/usr/bin/env bash\necho "mev.sh $*"\n[[ "$1" == on ]]\n' > "${fake}/mev/mev.sh"; chmod +x "${fake}/mev/mev.sh"
sw() { MEV_SWITCH_REQUESTS="${TMP}/req" MEV_SWITCH_RESULTS="${TMP}/out" bash "${SW}" "${fake}" >/dev/null 2>&1; }
printf 'on 0123456789abcdef\n' > "${TMP}/req/request"; sw
[[ ! -e "${TMP}/req/request" ]] && grep -q '"id": "0123456789abcdef", "word": "on", "rc": 0' "${TMP}/out/result.json" \
  && grep -qx 'mev.sh on --yes' "${TMP}/out/0123456789abcdef.log" \
  && pass "mev-switch.sh runs mev.sh on --yes and records the result" || fail "mev-switch.sh did not run 'on' as asked"
printf 'off fedcba9876543210\n' > "${TMP}/req/request"; sw
grep -q '"word": "off", "rc": 1' "${TMP}/out/result.json" && pass "mev-switch.sh records a failing run" || fail "mev-switch.sh should record mev.sh's exit code"
mkdir -p "${fake}/validator"; printf '#!/usr/bin/env bash\necho "restart.sh args=$#"\n' > "${fake}/validator/restart.sh"; chmod +x "${fake}/validator/restart.sh"
printf 'restart-validator 00112233445566aa\n' > "${TMP}/req/request"; sw
grep -q '"id": "00112233445566aa", "word": "restart-validator", "rc": 0' "${TMP}/out/result.json" \
  && [[ "$(cat "${TMP}/out/00112233445566aa.log")" == 'restart.sh args=0' ]] \
  && pass "mev-switch.sh runs validator/restart.sh for restart-validator" || fail "mev-switch.sh did not run validator/restart.sh as asked"
for bad in 'on; rm -rf /' 'on 0123' 'restart 0123456789abcdef' 'restart-validator' 'restart-validator 0123456789abcdef --yes' 'on 0123456789abcdef extra' '--yes 0123456789abcdef'; do
  cp "${TMP}/out/result.json" "${TMP}/before.json"
  printf '%s\n' "${bad}" > "${TMP}/req/request"; sw
  cmp -s "${TMP}/out/result.json" "${TMP}/before.json" && [[ ! -e "${TMP}/req/request" ]] \
    && pass "mev-switch.sh ignores (and removes) the request '${bad}'" || fail "mev-switch.sh acted on '${bad}'"
done
echo 'on 0123456789abcdef' > "${TMP}/target"; ln -s "${TMP}/target" "${TMP}/req/request"; cp "${TMP}/out/result.json" "${TMP}/before.json"; sw
cmp -s "${TMP}/out/result.json" "${TMP}/before.json" && [[ -e "${TMP}/target" && ! -L "${TMP}/req/request" ]] \
  && pass "mev-switch.sh never follows a link in the request folder (removes the link, keeps its target)" \
  || fail "mev-switch.sh followed or kept a symlinked request"
grep -q '^User=root$' "${ROOT}/control/systemd/node-control-mev.service" \
  && grep -q '^ExecStart=/usr/local/lib/pulsechain-rpc-node/node-control-mev.sh @REPO@$' "${ROOT}/control/systemd/node-control-mev.service" \
  && grep -q '^PathExists=/var/lib/node-control/mev-request/request$' "${ROOT}/control/systemd/node-control-mev.path" \
  && grep -q 'install -m 0755 -o root -g root "${CONTROL_DIR}/mev-switch.sh" /usr/local/lib/pulsechain-rpc-node/node-control-mev.sh' "${ROOT}/control/install.sh" \
  && grep -q 'install -d -m 0755 -o root -g root "${CONTROL_VAR}/mev-result"' "${ROOT}/control/install.sh" \
  && pass "root unit runs a root-owned copy; results folder is root's" || fail "node-control-mev units / install.sh copy are not as expected"

if [[ "${FAILED}" -ne 0 ]]; then
  echo "One or more MEV-Boost checks failed." >&2
  exit 1
fi
echo "All MEV-Boost checks passed."
