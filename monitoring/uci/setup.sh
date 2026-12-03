#!/usr/bin/env bash
# setup.sh — read a UniFi Cable Internet (UCI) modem's DOCSIS status from the
# UniFi gateway (UDM) into Prometheus/Grafana. Optional. See README.md here.
#
#   sudo ./monitoring/uci/setup.sh --udm <UDM IP> [--user root]
#   sudo ./monitoring/uci/setup.sh --test        (one run now, prints the result)
#   sudo ./monitoring/uci/setup.sh --print-line  (the UDM authorized_keys line again, e.g. after a UniFi OS update)
#   sudo ./monitoring/uci/setup.sh --remove
#
# Run ./monitoring/install.sh first (it installs the helper and its timer).
# This creates a dedicated SSH key, pins the UDM's host key (you compare the
# fingerprint), stores the UCI's inform key, limits the helper's network access
# to the UDM, and prints what to add on the UDM. Re-run it to change any of them;
# the SSH key is kept unless you delete /etc/pulse-uci/capture_key.
set -euo pipefail

CONF_DIR=/etc/pulse-uci
UNIT=pulse-uci-metrics
DROPIN_DIR=/etc/systemd/system/${UNIT}.service.d
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}✓${NC} $*"; }
warn() { echo -e "${YELLOW}⚠${NC}  $*"; }
die()  { echo -e "${RED}✗${NC} $*" >&2; exit 1; }
usage() { sed -n '5,8p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }

[[ "${EUID}" -eq 0 ]] || die "Run with sudo."

show_result() {
  systemctl start "${UNIT}.service" || true
  journalctl -u "${UNIT}.service" -n 3 --no-pager -o cat | sed 's/^/    /'
  local prom=/var/lib/${UNIT}/pulse_uci.prom
  if grep -q '^pulse_uci_last_run_ok 1' "${prom}" 2>/dev/null; then
    ok "Decoded the UCI's status: $(grep -c '^pulse_uci_channel_locked' "${prom}") channels, $(grep -c '^pulse_uci_channel_locked.* 0$' "${prom}") not locked"
  else
    warn "No status decoded yet. Check the steps on the UDM, then: sudo $0 --test"
    return 1
  fi
}

# The line for the UDM's /root/.ssh/authorized_keys. Not a secret (a public key,
# usable only from this VM and only to run the capture script), so it can always
# be printed again from the stored key.
udm_line() {
  local udm="$1" vm_ip
  vm_ip="$(ip -4 route get "${udm}" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' || true)"
  [[ -n "${vm_ip}" ]] || vm_ip="<this VM IP>"
  echo "command=\"/data/pulse-uci/capture.sh\",from=\"${vm_ip}\",restrict $(cat "${CONF_DIR}/capture_key.pub")"
}

case "${1:-}" in
  --print-line)
    [[ -f "${CONF_DIR}/uci.conf" && -f "${CONF_DIR}/capture_key.pub" ]] || die "Not set up yet: sudo $0 --udm <UDM IP>"
    udm="$(sed -n 's/^UDM_HOST=//p' "${CONF_DIR}/uci.conf")"
    echo -e "${BOLD}On the UDM (ssh root@${udm}), add this line if it's missing:${NC}"
    echo "  mkdir -p /root/.ssh && chmod 700 /root/.ssh"
    echo "  grep -q pulse-uci /root/.ssh/authorized_keys 2>/dev/null || echo '<the line below>' >> /root/.ssh/authorized_keys"
    echo "  chmod 600 /root/.ssh/authorized_keys"
    echo ""
    udm_line "${udm}"
    echo ""
    echo "Also check /data/pulse-uci/capture.sh is still there (ls -l /data/pulse-uci/). Then: sudo $0 --test"
    exit 0 ;;
  --remove)
    systemctl disable --now "${UNIT}.timer" 2>/dev/null || true
    rm -rf "${DROPIN_DIR}" "${CONF_DIR}"
    systemctl daemon-reload
    systemctl start "${UNIT}.service" 2>/dev/null || true  # rewrites the metrics as "not configured"
    ok "Removed the UCI monitor's settings and key. Also remove the pulse-uci line from /root/.ssh/authorized_keys on the UDM."
    exit 0 ;;
  --test)
    [[ -f "${DROPIN_DIR}/uci.conf" ]] || die "Not set up yet: sudo $0 --udm <UDM IP>"
    show_result
    exit $? ;;
esac

UDM=""
UDM_USER=root
while [[ $# -gt 0 ]]; do
  case "$1" in
    --udm) UDM="${2:-}"; shift 2 ;;
    --user) UDM_USER="${2:-}"; shift 2 ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done
[[ "${UDM}" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "--udm must be the UDM's IPv4 address, got: ${UDM:-nothing}"
[[ "${UDM_USER}" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "--user doesn't look like a user name"
[[ -f "/usr/local/lib/pulsechain-rpc-node/${UNIT}.py" && -f "/etc/systemd/system/${UNIT}.service" ]] \
  || die "Helper not installed. Run ./monitoring/install.sh first."

# The helper decrypts with python3-cryptography (Debian's package, from the signed apt repo).
if ! python3 -c 'import cryptography' 2>/dev/null; then
  echo "Installing python3-cryptography (Debian package)..."
  apt-get install -y python3-cryptography >/dev/null
fi
ok "python3-cryptography $(python3 -c 'import cryptography; print(cryptography.__version__)')"

install -d -m 0700 -o root -g root "${CONF_DIR}"

# --- 1. Dedicated SSH key ----------------------------------------------------
if [[ ! -f "${CONF_DIR}/capture_key" ]]; then
  ssh-keygen -q -t ed25519 -N '' -C "pulse-uci@$(hostname)" -f "${CONF_DIR}/capture_key"
  ok "Created a dedicated SSH key (${CONF_DIR}/capture_key)"
else
  ok "Keeping the existing SSH key"
fi
chmod 600 "${CONF_DIR}/capture_key"

# --- 2. Pin the UDM's host key -----------------------------------------------
tmp="$(mktemp)"
trap 'rm -f "${tmp}"' EXIT
ssh-keyscan -T 10 -t ed25519 "${UDM}" 2>/dev/null >"${tmp}" || true
[[ -s "${tmp}" ]] || die "Couldn't read an ed25519 SSH host key from ${UDM}. Is SSH turned on for the UniFi console?"
fp="$(ssh-keygen -lf "${tmp}" | awk '{print $2}')"
if [[ -f "${CONF_DIR}/known_hosts" ]] && [[ "$(ssh-keygen -lf "${CONF_DIR}/known_hosts" | awk '{print $2}')" == "${fp}" ]]; then
  ok "UDM host key unchanged (${fp})"
else
  echo ""
  echo -e "${BOLD}The UDM at ${UDM} presents this SSH host key:${NC} ${fp}"
  echo "Compare it with the UDM's own, in an SSH session on the UDM:"
  echo "  ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"
  read -r -p "Type yes if they match: " answer
  [[ "${answer}" == "yes" ]] || die "Not pinned. Nothing was changed on the UDM side."
  install -m 0600 -o root -g root "${tmp}" "${CONF_DIR}/known_hosts"
  ok "Pinned the UDM's host key"
fi

# --- 3. The UCI's inform key -------------------------------------------------
if [[ -f "${CONF_DIR}/authkey" ]]; then
  read -r -p "Keep the stored UCI inform key? [Y/n] " answer
else
  answer=n
fi
if [[ "${answer}" =~ ^[Nn] ]]; then
  echo "Paste the UCI's inform key (x_authkey, 32 hex characters; README step 3). It isn't shown."
  read -r -s -p "Inform key: " authkey; echo ""
  authkey="$(tr -d '[:space:]' <<<"${authkey}" | tr 'A-F' 'a-f')"
  [[ "${authkey}" =~ ^[0-9a-f]{32}$ ]] || die "That isn't 32 hex characters."
  (umask 077; printf '%s\n' "${authkey}" >"${CONF_DIR}/authkey")
  unset authkey
  ok "Stored the inform key (${CONF_DIR}/authkey, root only)"
fi

# --- 4. Settings + systemd drop-in --------------------------------------------
printf 'UDM_HOST=%s\nUDM_USER=%s\n' "${UDM}" "${UDM_USER}" >"${CONF_DIR}/uci.conf"
chmod 600 "${CONF_DIR}/uci.conf"
install -d -m 0755 "${DROPIN_DIR}"
cat >"${DROPIN_DIR}/uci.conf" <<EOF
# Written by monitoring/uci/setup.sh. Remove with: sudo ./monitoring/uci/setup.sh --remove
[Service]
EnvironmentFile=${CONF_DIR}/uci.conf
LoadCredential=ssh_key:${CONF_DIR}/capture_key
LoadCredential=known_hosts:${CONF_DIR}/known_hosts
LoadCredential=authkey:${CONF_DIR}/authkey
# The UDM is the only address this helper may reach.
IPAddressAllow=${UDM}
EOF
systemctl daemon-reload
ok "Helper allowed to reach ${UDM} only"

# --- 5. What to add on the UDM -----------------------------------------------
echo ""
echo -e "${BOLD}On the UDM (SSH in as root), if not done already:${NC}"
echo "  1. Copy ${HERE}/udm-capture.sh to /data/pulse-uci/capture.sh (chmod 755)"
echo "     and write /data/pulse-uci/capture.conf with IFACE= and UCI_ADDR= (README step 4)."
echo "  2. Add this line to /root/.ssh/authorized_keys:"
echo ""
udm_line "${UDM}"
echo ""
echo "(Not a secret, and sudo $0 --print-line shows it again; no need to save it.)"
read -r -p "Press Enter when that's done on the UDM (or Ctrl-C to finish later)... " _

systemctl enable --now "${UNIT}.timer" >/dev/null
ok "Timer on: the modem's status is read every minute"
show_result || true
