#!/usr/bin/env bash
# mev-switch.sh — carry out a "MEV-Boost on/off" or "restart the validator" request from
# the control page, as root.
#
# Installed by ./control/install.sh as /usr/local/lib/pulsechain-rpc-node/node-control-mev.sh
# and started by node-control-mev.path when the node-control helper (not root) leaves
# a request. The request is one line, "<word> <id>", with one of three words:
#   on, off            run <repo>/mev/mev.sh on|off --yes
#   restart-validator  run <repo>/validator/restart.sh
# Anything else is ignored. (The helper looks for the word restart-validator in the
# installed copy to tell whether install.sh was re-run since it was added.)
# The result and the log go to a root-owned folder the helper can read.
set -euo pipefail

REPO="${1:?usage: mev-switch.sh <repo>}"
REQ_DIR="${MEV_SWITCH_REQUESTS:-/var/lib/node-control/mev-request}"
OUT_DIR="${MEV_SWITCH_RESULTS:-/var/lib/node-control/mev-result}"
KEEP_LOGS=10

req="${REQ_DIR}/request"
# A plain file only: never follow a link someone left in the request folder. Remove
# anything else (the link itself, not its target) so the .path unit doesn't fire again.
if [[ -L "${req}" || ( -e "${req}" && ! -f "${req}" ) ]]; then
  rm -rf -- "${req}"
  echo "mev-switch: removed a request that wasn't a plain file" >&2
  exit 0
fi
[[ -f "${req}" ]] || exit 0
line="$(head -c 64 "${req}" | head -n 1)"
rm -f "${req}"
if [[ ! "${line}" =~ ^(on|off|restart-validator)\ ([0-9a-f]{16,32})$ ]]; then
  echo "mev-switch: ignored a malformed request" >&2
  exit 0
fi
word="${BASH_REMATCH[1]}"
id="${BASH_REMATCH[2]}"

install -d -m 0755 "${OUT_DIR}"
log="${OUT_DIR}/${id}.log"
case "${word}" in
  restart-validator) cmd=("${REPO}/validator/restart.sh") ;;
  *) cmd=("${REPO}/mev/mev.sh" "${word}" --yes) ;;
esac
echo "mev-switch: running ${cmd[*]} (request ${id})"
set +e
"${cmd[@]}" > "${log}" 2>&1 < /dev/null
rc=$?
set -e
printf '{"id": "%s", "word": "%s", "rc": %d, "at": "%s"}\n' "${id}" "${word}" "${rc}" \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "${OUT_DIR}/result.json.tmp"
mv -f "${OUT_DIR}/result.json.tmp" "${OUT_DIR}/result.json"
chmod 0644 "${OUT_DIR}/result.json" "${log}"
# Keep the last few logs.
# shellcheck disable=SC2012  # names are <hex id>.log, written here
ls -1t "${OUT_DIR}"/*.log 2>/dev/null | tail -n +$((KEEP_LOGS + 1)) | xargs rm -f -- || true
echo "mev-switch: ${word} exited ${rc}"
