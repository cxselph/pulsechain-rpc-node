#!/usr/bin/env bash
# lib.sh — shared helpers for the MEV-Boost switch (mev.sh) and its tests
# shellcheck shell=bash

MEV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MEV_ROOT="$(cd "${MEV_DIR}/.." && pwd)"
# shellcheck source=../validator/lib.sh
source "${MEV_ROOT}/validator/lib.sh"

# shellcheck disable=SC2034  # used by the scripts that source this file
{
MEV_BOOST_IMAGE_PINNED="ghcr.io/vouchrun/mev-boost:pulse-1a269f2@sha256:3296b0fe61e57adda19c8b32d0005012f3a81046651509396120cd714e2ff526"
MEV_CONTAINER=pulse-mev-boost
# What the beacon is pointed at when MEV-Boost is on (--http-mev-relay).
MEV_ENDPOINT="http://127.0.0.1:18550"
# The repo's .env: MEV_BOOST_ENABLED, BEACON_MEV_RELAY, MEV_BOOST_RELAY, MEV_BOOST_MIN_BID.
MEV_ROOT_ENV="${MEV_ROOT_ENV:-${MEV_ROOT}/.env}"
MEV_STATUS_WAIT_SEC="${MEV_STATUS_WAIT_SEC:-60}"
# Present while switched on. The monitoring helper reads it (it can't see the repo's .env).
MEV_DATA="${MEV_DATA:-${DATA_DIR}/mev}"
MEV_ENABLED="${MEV_DATA}/ENABLED"
}

# Compose for the sidecar, with the repo root as project directory so it reads the repo's .env.
mev_compose() {
  run_docker compose -f "${MEV_DIR}/docker-compose.yml" --project-directory "${MEV_ROOT}" "$@"
}

# Value of KEY in a dotenv file (empty if missing). Does not execute the file.
mev_env_value() {
  local file="$1" key="$2" line
  [[ -f "${file}" ]] || return 0
  line="$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "${file}" | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  _trim "${line}"
}

mev_switched_on() {
  [[ "$(mev_env_value "${MEV_ROOT_ENV}" MEV_BOOST_ENABLED)" == "1" ]]
}

# Writes KEY=VALUE to a dotenv file and exports it, because Compose lets the
# environment (common.sh loaded .env into it at start-up) win over the file.
mev_set() {
  local file="$1" key="$2" value="$3"
  upsert_dotenv "${file}" "${key}" "${value}"
  printf -v "${key}" '%s' "${value}"
  export "${key?}"
}

# True when the sidecar answers its status call (with -relay-check: the relay answered too).
mev_status_ok() {
  curl -fsS -o /dev/null -m 5 "${MEV_ENDPOINT}/eth/v1/builder/status" 2>/dev/null
}

mev_wait_status() {
  local waited=0
  while (( waited < MEV_STATUS_WAIT_SEC )); do
    mev_status_ok && return 0
    sleep 2
    waited=$(( waited + 2 ))
  done
  return 1
}

# The arguments a running container was started with, one per line.
container_args() {
  run_docker inspect -f '{{range .Args}}{{println .}}{{end}}' "$1" 2>/dev/null || true
}

beacon_uses_mev() {
  container_args "${BEACON_CONTAINER}" | grep -q -- "^--http-mev-relay=http"
}

validator_uses_builder() {
  container_args "${VALIDATOR_CONTAINER}" | grep -qx -- "--enable-builder=true"
}
