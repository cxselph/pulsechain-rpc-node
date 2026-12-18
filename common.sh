#!/usr/bin/env bash
# common.sh — shared helpers for pulsechain-rpc-node scripts
# shellcheck shell=bash

_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Debian does not put /usr/sbin on a normal user's PATH, so `command -v ufw`
# missed an active UFW and the P2P/RPC rules were never added.
case ":${PATH}:" in *:/usr/sbin:*) ;; *) PATH="${PATH}:/usr/sbin" ;; esac
case ":${PATH}:" in *:/sbin:*) ;; *) PATH="${PATH}:/sbin" ;; esac
export PATH

GETH_IMAGE_PINNED="registry.gitlab.com/pulsechaincom/go-pulse:v3.3.0@sha256:d2f59592244decca2d1f53b5c8a1d2f7b26cf25d0722118567cc8978b44e526f"
BEACON_IMAGE_PINNED="registry.gitlab.com/pulsechaincom/prysm-pulse/beacon-chain:v2.3.0@sha256:31b44010a9e1ed35125541c4347bae8d343ea98e792651d48d595e610f4d1d78"
GETH_IMAGE_LATEST="registry.gitlab.com/pulsechaincom/go-pulse:latest"
BEACON_IMAGE_LATEST="registry.gitlab.com/pulsechaincom/prysm-pulse/beacon-chain:latest"
export GETH_IMAGE_LATEST BEACON_IMAGE_LATEST
# Docker's apt signing key, as published at https://docs.docker.com/engine/install/debian/
# (same key for the Ubuntu and Debian repos). install.sh refuses any other key.
DOCKER_GPG_FINGERPRINT="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
GETH_CONTAINER="pulse-geth"
BEACON_CONTAINER="pulse-beacon"

# Env keys interpolated by docker-compose.yml / passed through sudo.
COMPOSE_ENV_KEYS="DATA_DIR,HTTP_PORT,WS_PORT,HTTP_ADDR,WS_ADDR,BEACON_HTTP_PORT,BEACON_GRPC_PORT,BEACON_HTTP_HOST,BEACON_GRPC_HOST,GETH_IMAGE,BEACON_IMAGE,GETH_CACHE,GETH_P2P_PORT,BEACON_P2P_TCP_PORT,BEACON_P2P_UDP_PORT,BEACON_P2P_HOST_DNS,BEACON_P2P_HOST_IP,BEACON_MEV_RELAY,MEV_BOOST_RELAY,MEV_BOOST_MIN_BID,VALIDATOR_ENABLE_BUILDER,VALIDATOR_GAS_LIMIT,GETH_METRICS_PORT,BEACON_METRICS_PORT"

_trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "${s}"
}

# Load KEY=VALUE pairs from .env without executing it. Existing environment
# variables win so `DATA_DIR=/other ./install.sh` still works.
# Accepts optional "export ", optional spaces around "=", and unquoted inline comments.
load_dotenv() {
  local file="${1:-}"
  local line key val rest quoted
  [[ -n "${file}" && -f "${file}" ]] || return 0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    [[ "${line}" =~ ^[[:space:]]*$ ]] && continue
    [[ "${line}" =~ ^[[:space:]]*# ]] && continue
    rest="${line}"
    if [[ "${rest}" =~ ^[[:space:]]*export[[:space:]]+ ]]; then
      rest="${rest#*export}"
      rest="${rest#"${rest%%[![:space:]]*}"}"
    fi
    if [[ "${rest}" =~ ^([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
      key="${BASH_REMATCH[1]}"
      val="${BASH_REMATCH[2]}"
      quoted=0
      if [[ "${val}" =~ ^\"(.*)\"[[:space:]]*(#.*)?$ ]]; then
        val="${BASH_REMATCH[1]}"
        quoted=1
      elif [[ "${val}" =~ ^\'(.*)\'[[:space:]]*(#.*)?$ ]]; then
        val="${BASH_REMATCH[1]}"
        quoted=1
      fi
      if [[ "${quoted}" -eq 0 && "${val}" == *" #"* ]]; then
        val="${val%% #*}"
      fi
      val="$(_trim "${val}")"
      if [[ -z "${!key+x}" ]]; then
        printf -v "${key}" '%s' "${val}"
        export "${key?}"
      fi
    elif [[ "${line}" == *"="* ]]; then
      echo "load_dotenv: skipped line (expected KEY=VALUE): ${line}" >&2
    fi
  done < "${file}"
}

# Set or uncomment KEY=VALUE in a dotenv file. Preserves other lines.
upsert_dotenv() {
  local file="$1"
  local key="$2"
  local value="$3"
  local tmp line replaced=0

  if [[ ! -f "${file}" ]]; then
    printf '%s=%s\n' "${key}" "${value}" > "${file}"
    return 0
  fi

  tmp="$(mktemp)"
  while IFS= read -r line || [[ -n "${line}" ]]; do
    if [[ "${line}" =~ ^[[:space:]]*#?[[:space:]]*${key}= ]]; then
      if [[ "${replaced}" -eq 0 ]]; then
        printf '%s=%s\n' "${key}" "${value}"
        replaced=1
      fi
    else
      printf '%s\n' "${line}"
    fi
  done < "${file}" > "${tmp}"
  if [[ "${replaced}" -eq 0 ]]; then
    printf '%s=%s\n' "${key}" "${value}" >> "${tmp}"
  fi
  cat "${tmp}" > "${file}"
  rm -f "${tmp}"
}

load_dotenv "${_COMMON_DIR}/.env"

# Defaults match docker-compose.yml ${VAR:-default} interpolation.
# Empty values (HTTP_PORT=) are treated as unset so scripts and Compose agree.
[[ -n "${DATA_DIR:-}" ]] || DATA_DIR=/blockchain
[[ -n "${HTTP_PORT:-}" ]] || HTTP_PORT=8545
[[ -n "${WS_PORT:-}" ]] || WS_PORT=8546
[[ -n "${HTTP_ADDR:-}" ]] || HTTP_ADDR=0.0.0.0
[[ -n "${WS_ADDR:-}" ]] || WS_ADDR=0.0.0.0
[[ -n "${BEACON_HTTP_PORT:-}" ]] || BEACON_HTTP_PORT=3500
[[ -n "${BEACON_GRPC_PORT:-}" ]] || BEACON_GRPC_PORT=4000
[[ -n "${BEACON_HTTP_HOST:-}" ]] || BEACON_HTTP_HOST=127.0.0.1
[[ -n "${BEACON_GRPC_HOST:-}" ]] || BEACON_GRPC_HOST=127.0.0.1
[[ -n "${GETH_CACHE:-}" ]] || GETH_CACHE=1024
[[ -n "${GETH_P2P_PORT:-}" ]] || GETH_P2P_PORT=30303
[[ -n "${BEACON_P2P_TCP_PORT:-}" ]] || BEACON_P2P_TCP_PORT=13000
[[ -n "${BEACON_P2P_UDP_PORT:-}" ]] || BEACON_P2P_UDP_PORT=12000
# Networks allowed to reach wallet RPC / the HTTPS front end through UFW.
# Space-separated CIDRs. Default: all private IPv4 ranges. Tighten in .env.
[[ -n "${LAN_ALLOW_FROM:-}" ]] || LAN_ALLOW_FROM="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16"
[[ -n "${GETH_METRICS_PORT:-}" ]] || GETH_METRICS_PORT=6060
[[ -n "${BEACON_METRICS_PORT:-}" ]] || BEACON_METRICS_PORT=8080
[[ -n "${GETH_IMAGE:-}" ]] || GETH_IMAGE="${GETH_IMAGE_PINNED}"
[[ -n "${BEACON_IMAGE:-}" ]] || BEACON_IMAGE="${BEACON_IMAGE_PINNED}"
export DATA_DIR HTTP_PORT WS_PORT HTTP_ADDR WS_ADDR BEACON_HTTP_PORT BEACON_GRPC_PORT
export BEACON_HTTP_HOST BEACON_GRPC_HOST GETH_CACHE GETH_P2P_PORT
export BEACON_P2P_TCP_PORT BEACON_P2P_UDP_PORT GETH_IMAGE BEACON_IMAGE
export GETH_METRICS_PORT BEACON_METRICS_PORT LAN_ALLOW_FROM

# Prints each LAN_ALLOW_FROM entry on its own line; returns 1 if any entry is
# not an IPv4 CIDR (so a typo can't turn into a broad or broken UFW rule).
lan_allow_from_list() {
  local cidr ok=0
  for cidr in ${LAN_ALLOW_FROM}; do
    if [[ "${cidr}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$ ]]; then
      printf '%s\n' "${cidr}"
    else
      echo "LAN_ALLOW_FROM: '${cidr}' is not an IPv4 CIDR like 192.168.1.0/24" >&2
      ok=1
    fi
  done
  return "${ok}"
}

wallet_rpc_is_localhost() {
  case "${HTTP_ADDR}" in
    127.0.0.1|localhost) return 0 ;;
    *) return 1 ;;
  esac
}

# Cache how we talk to Docker so we do not run `docker info` on every call.
_DOCKER_MODE=""

_detect_docker_mode() {
  if docker info >/dev/null 2>&1; then
    _DOCKER_MODE=direct
    return 0
  fi
  if command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
    _DOCKER_MODE=sudo
    return 0
  fi
  _DOCKER_MODE=none
  return 1
}

wait_for_docker() {
  local i
  _DOCKER_MODE=""
  for ((i = 1; i <= 30; i++)); do
    if _detect_docker_mode; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# Run docker with sudo only when the current user cannot talk to the daemon.
run_docker() {
  if [[ -z "${_DOCKER_MODE}" ]]; then
    _detect_docker_mode || true
  fi
  case "${_DOCKER_MODE}" in
    direct) docker "$@" ;;
    sudo)
      sudo --preserve-env="${COMPOSE_ENV_KEYS}" docker "$@"
      ;;
    *)
      echo "Cannot access Docker. Install Docker, or add your user to the docker group, or re-run with sudo." >&2
      return 1
      ;;
  esac
}

run_compose() {
  run_docker compose "$@"
}

container_running() {
  local name="$1"
  local state=""
  state="$(run_docker inspect -f '{{.State.Running}}' "${name}" 2>/dev/null || true)"
  [[ "${state}" == "true" ]]
}

our_stack_running() {
  container_running "${GETH_CONTAINER}" || container_running "${BEACON_CONTAINER}"
}

# True when TCP or UDP sport is bound on the host.
port_in_use() {
  local port="$1"
  [[ "${port}" =~ ^[0-9]+$ ]] || return 1
  if command -v ss >/dev/null 2>&1; then
    [[ -n "$(ss -H -ltn "sport = :${port}" 2>/dev/null)" ]] && return 0
    [[ -n "$(ss -H -lun "sport = :${port}" 2>/dev/null)" ]] && return 0
    return 1
  fi
  if command -v lsof >/dev/null 2>&1; then
    lsof -iTCP:"${port}" -sTCP:LISTEN >/dev/null 2>&1 && return 0
    lsof -iUDP:"${port}" >/dev/null 2>&1 && return 0
    return 1
  fi
  return 1
}

# Prefer the source address of the default route over `hostname -I` (which can
# be docker0, a VPN, or an unexpected first interface).
detect_lan_ip() {
  local ip=""
  ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')"
  if [[ -z "${ip}" ]]; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  fi
  printf '%s\n' "${ip:-YOUR_LAN_IP}"
}

# Loopback, RFC1918, link-local, and CGNAT (100.64.0.0/10) are not "public".
is_nonpublic_ipv4() {
  local addr="$1"
  case "${addr}" in
    127.*|10.*|192.168.*|169.254.*) return 0 ;;
    172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) return 0 ;;
    100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) return 0 ;;
    *) return 1 ;;
  esac
}

is_public_ipv4() {
  [[ -n "${1:-}" ]] || return 1
  if is_nonpublic_ipv4 "$1"; then
    return 1
  fi
  return 0
}

# True when the host itself has a publicly routable IPv4 address (typical VPS).
# IPv6 is ignored: wallet listeners bind 0.0.0.0, so dual-stack home fiber
# must not trigger the installer warning. CGNAT (100.64.0.0/10) is not public.
host_has_public_ip() {
  local addr
  while read -r addr; do
    [[ -z "${addr}" ]] && continue
    if is_public_ipv4 "${addr}"; then
      return 0
    fi
  done < <(ip -o -4 addr show up 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
  return 1
}

effective_install_user() {
  if [[ "${EUID}" -eq 0 && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    printf '%s\n' "${SUDO_USER}"
    return 0
  fi
  id -un
}

effective_install_group() {
  local user="$1"
  id -gn "${user}"
}

# Canonical JWT payload: 64 hex chars, no whitespace.
jwt_payload() {
  tr -d '[:space:]' < "$1"
}

jwt_payload_is_valid() {
  local payload="$1"
  [[ "${#payload}" -eq 64 && "${payload}" =~ ^[0-9a-fA-F]{64}$ ]]
}

# Primary-key fingerprint of an armored or binary OpenPGP key file (needs gpg).
gpg_key_fingerprint() {
  gpg --batch --show-keys --with-colons "$1" 2>/dev/null \
    | awk -F: '$1 == "fpr" { print $10; exit }'
}

# True only when the file holds Docker's apt signing key.
docker_gpg_key_is_valid() {
  local fpr=""
  [[ -s "$1" ]] || return 1
  fpr="$(gpg_key_fingerprint "$1")"
  [[ -n "${fpr}" && "${fpr}" == "${DOCKER_GPG_FINGERPRINT}" ]]
}

# --- Docker shutdown / mount safeguards ------------------------------------
# Out of the box, systemd kills dockerd after 90 s and dockerd stops containers
# after 15 s on shutdown, which can cut go-pulse off mid-write. And if the chain
# disk fails to mount, Docker would start the node against an empty directory.
# Containers on the host network copy /etc/resolv.conf when they start, and a
# DHCP client (dhcpcd on Debian 13) may write it only after boot has moved on.
# Docker then starts them with no DNS server for good (Grafana alert email
# failed with "lookup ... on [::1]:53"), so Docker waits for a nameserver first.
DOCKER_DNS_WAIT_SEC=60
DOCKER_DROPIN_NAME="pulsechain-rpc-node.conf"
DOCKER_STOP_TIMEOUT_SEC=390      # systemd -> dockerd (must exceed the next line)
DOCKER_SHUTDOWN_TIMEOUT_SEC=300  # dockerd -> containers (= compose stop_grace_period 5m)

docker_dropin_content() {
  local data_dir="$1"
  printf '%s\n' \
    "# Managed by pulsechain-rpc-node install.sh" \
    "[Unit]" \
    "# Never start Docker (and the node) without the chain data mounted." \
    "RequiresMountsFor=${data_dir}" \
    "" \
    "[Service]" \
    "# Leave time for containers to finish their stop_grace_period on shutdown." \
    "TimeoutStopSec=${DOCKER_STOP_TIMEOUT_SEC}" \
    "# Wait for DHCP to write a DNS server, so containers start with working DNS." \
    "# The leading - lets Docker start anyway (without DNS) if none appears." \
    "ExecStartPre=-/usr/bin/timeout ${DOCKER_DNS_WAIT_SEC} /bin/sh -c 'until grep -qs \"^nameserver\" /etc/resolv.conf; do sleep 1; done'"
}

# install_docker_safeguards <root-prefix> <data-dir>
# Root prefix is "" on a real host (tests pass a temp dir). Uses $SUDO if set.
# Sets DOCKER_SAFEGUARDS_CHANGED=1 when a file was written, and
# DOCKER_DAEMON_JSON_NEEDS_EDIT=1 when an existing daemon.json lacks
# shutdown-timeout (it is never rewritten, to keep other settings intact).
# shellcheck disable=SC2034  # results are read by install.sh
install_docker_safeguards() {
  local root="$1" data_dir="$2"
  local sudo_cmd="${SUDO:-}"
  local dropin_dir="${root}/etc/systemd/system/docker.service.d"
  local dropin="${dropin_dir}/${DOCKER_DROPIN_NAME}"
  local daemon_json="${root}/etc/docker/daemon.json"
  local want have
  DOCKER_SAFEGUARDS_CHANGED=0
  DOCKER_DAEMON_JSON_NEEDS_EDIT=0

  want="$(docker_dropin_content "${data_dir}")"
  have="$(${sudo_cmd} cat "${dropin}" 2>/dev/null || true)"
  if [[ "${have}" != "${want}" ]]; then
    ${sudo_cmd} mkdir -p "${dropin_dir}"
    printf '%s\n' "${want}" | ${sudo_cmd} tee "${dropin}" >/dev/null
    DOCKER_SAFEGUARDS_CHANGED=1
  fi

  if ! ${sudo_cmd} test -e "${daemon_json}"; then
    ${sudo_cmd} mkdir -p "$(dirname "${daemon_json}")"
    printf '{\n  "shutdown-timeout": %s\n}\n' "${DOCKER_SHUTDOWN_TIMEOUT_SEC}" \
      | ${sudo_cmd} tee "${daemon_json}" >/dev/null
    DOCKER_SAFEGUARDS_CHANGED=1
  elif ! ${sudo_cmd} grep -q '"shutdown-timeout"' "${daemon_json}"; then
    DOCKER_DAEMON_JSON_NEEDS_EDIT=1
  fi
}

confirm_yes() {
  local prompt="$1"
  local reply=""
  if [[ ! -t 0 ]]; then
    return 1
  fi
  read -r -p "${prompt}" reply || reply="n"
  case "${reply}" in
    y|Y|yes|YES) return 0 ;;
    *) return 1 ;;
  esac
}

os_is_debian_family() {
  local os_id="${1:-}"
  case "${os_id}" in
    ubuntu|debian|linuxmint|pop) return 0 ;;
    *) return 1 ;;
  esac
}

# Omarchy (https://omarchy.org) is Arch-based. Stock images still report ID=arch,
# so also look for Omarchy tools and install paths — but only on Arch-family hosts.
# Leftover ~/.local/share/omarchy on Ubuntu must not steal the Debian Docker CE path.
os_is_omarchy() {
  local os_id="${1:-}"
  local id_like="${2:-}"
  [[ "${os_id}" == "omarchy" ]] && return 0
  os_is_arch_family "${os_id}" "${id_like}" || return 1
  command -v omarchy-pkg-add >/dev/null 2>&1 && return 0
  command -v omarchy >/dev/null 2>&1 && return 0
  [[ -f /etc/profile.d/omarchy.sh ]] && return 0
  [[ -d /usr/share/omarchy ]] && return 0
  [[ -d "${HOME}/.local/share/omarchy" ]] && return 0
  [[ -n "${OMARCHY_PATH:-}" && -e "${OMARCHY_PATH}" ]] && return 0
  return 1
}

os_is_arch_family() {
  local os_id="${1:-}"
  local id_like="${2:-}"
  case "${os_id}" in
    arch|omarchy) return 0 ;;
  esac
  [[ "${id_like}" == *arch* ]] && return 0
  [[ -f /etc/arch-release ]] && return 0
  return 1
}
