#!/usr/bin/env bash
# mev.sh — switch MEV-Boost on or off, or show where it stands.
#
#   sudo ./mev/mev.sh on       start the sidecar, point the beacon at it, turn on
#                              the validator's builder registration
#   sudo ./mev/mev.sh off      undo all three: blocks are built locally again
#   ./mev/mev.sh status        what is switched on and what is actually running
#
# "on" and "off" recreate the beacon (about a minute, go-pulse keeps running) and
# the validator, which then waits 2-3 epochs (doppelganger protection) before it
# signs again. Add --yes to skip the question.
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

usage() {
  sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

recreate_beacon() {
  echo "Recreating the beacon with the new setting (go-pulse keeps running)..."
  (cd "${MEV_ROOT}" && run_compose up -d --no-deps beacon)
}

apply_validator() {
  if val_running; then
    echo "Recreating the validator (doppelganger wait: 2-3 epochs before it signs)..."
    "${VAL_DIR}/restart.sh"
  elif [[ -e "${VAL_ENABLED}" ]]; then
    echo "The validator is switched on but not running; it picks up the setting when it starts."
  else
    echo "The validator is switched off; it picks up the setting if it is switched on."
  fi
}

ask() {
  local what="$1"
  [[ "${YES}" -eq 1 ]] && return 0
  if [[ ! -t 0 ]]; then
    echo "Run this in a terminal (it asks to confirm), or add --yes." >&2
    exit 1
  fi
  cat <<MSG
${what}
This recreates the beacon (about a minute) and, if it is running, the validator,
which then waits 2-3 epochs before it signs: expect a few missed attestations.
MSG
  confirm_yes "Continue? [y/N] " || { echo "Nothing changed."; exit 1; }
}

cmd_on() {
  require_root
  our_stack_running || { echo "The node isn't running. Start it first: ./start.sh" >&2; exit 1; }
  local relay min_bid
  relay="$(mev_env_value "${MEV_ROOT_ENV}" MEV_BOOST_RELAY)"
  min_bid="$(mev_env_value "${MEV_ROOT_ENV}" MEV_BOOST_MIN_BID)"
  ask "About to switch MEV-Boost ON.
  Relay:   ${relay:-Vouch (default in mev/docker-compose.yml)}
  Min bid: ${min_bid:-2000} PLS (below it the block is built locally)"

  echo "Starting the MEV-Boost sidecar..."
  mev_compose pull -q
  mev_compose up -d
  if ! mev_wait_status; then
    echo "MEV-Boost didn't report the relay as reachable within ${MEV_STATUS_WAIT_SEC} s. Last log lines:" >&2
    run_docker logs --tail=15 "${MEV_CONTAINER}" 2>&1 | sed 's/^/  /' >&2
    mev_compose down
    echo "Sidecar stopped again. Nothing else was changed." >&2
    exit 1
  fi
  echo "Sidecar up, relay reachable."

  mev_set "${MEV_ROOT_ENV}" MEV_BOOST_ENABLED 1
  mev_set "${MEV_ROOT_ENV}" BEACON_MEV_RELAY "${MEV_ENDPOINT}"
  install -d -m 0755 "${MEV_DATA}"
  date -u +%Y-%m-%dT%H:%M:%SZ > "${MEV_ENABLED}"
  recreate_beacon
  mev_set "${VAL_ENV}" VALIDATOR_ENABLE_BUILDER true
  apply_validator
  cat <<MSG

MEV-Boost is on. The validator registers with the relay once per epoch; check it
after the doppelganger wait (about 15 minutes):
  curl -s "https://boost-relay.vouch.run/relay/v1/data/validator_registration?pubkey=<validator pubkey>"
Switch it off again with: sudo ./mev/mev.sh off
MSG
}

cmd_off() {
  require_root
  ask "About to switch MEV-Boost OFF (blocks are built locally again)."
  mev_set "${MEV_ROOT_ENV}" MEV_BOOST_ENABLED 0
  mev_set "${MEV_ROOT_ENV}" BEACON_MEV_RELAY ""
  rm -f "${MEV_ENABLED}"
  if container_running "${BEACON_CONTAINER}"; then
    recreate_beacon
  fi
  mev_set "${VAL_ENV}" VALIDATOR_ENABLE_BUILDER false
  apply_validator
  echo "Stopping the MEV-Boost sidecar..."
  mev_compose down
  echo "MEV-Boost is off."
}

cmd_status() {
  local state
  if mev_switched_on; then
    echo "Switched on:  yes${MEV_ENABLED:+ (since $(cat "${MEV_ENABLED}" 2>/dev/null || echo '?'))}"
  else
    echo "Switched on:  no"
  fi
  if container_running "${MEV_CONTAINER}"; then
    if mev_status_ok; then state="running, relay reachable"; else state="running, relay NOT reachable"; fi
  else
    state="not running"
  fi
  echo "Sidecar:      ${state}"
  if container_running "${BEACON_CONTAINER}"; then
    if beacon_uses_mev; then echo "Beacon:       uses MEV-Boost"; else echo "Beacon:       builds locally"; fi
  else
    echo "Beacon:       not running"
  fi
  if val_running; then
    if validator_uses_builder; then echo "Validator:    builder registration on"; else echo "Validator:    builder registration off"; fi
  else
    echo "Validator:    not running"
  fi
  if mev_switched_on && ! { container_running "${MEV_CONTAINER}" && beacon_uses_mev; }; then
    echo "Note: switched on, but not everything uses it. Run: sudo ./mev/mev.sh on" >&2
  fi
}

YES=0
args=()
for a in "$@"; do
  case "${a}" in
    --yes|-y) YES=1 ;;
    -h|--help) usage 0 ;;
    *) args+=("${a}") ;;
  esac
done
case "${args[0]:-status}" in
  on) cmd_on ;;
  off) cmd_off ;;
  status) cmd_status ;;
  *) usage 1 ;;
esac
