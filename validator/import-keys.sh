#!/usr/bin/env bash
# import-keys.sh — import validator keystores (keystore-m_*.json) into the wallet
#   sudo ./validator/import-keys.sh /media/usb/validator_keys
#   sudo ./validator/import-keys.sh --live /media/usb/validator_keys   (add a key to a running validator)
# Asks for the keystore password, and on first use for a new wallet password,
# which is saved root-only in the data dir so the validator can start unattended.
# Only keystores are needed. Never bring the mnemonic to this machine.
#
# --live: Prysm watches the wallet's accounts file and loads new keys without a
# restart (validator/keymanager/local/refresh.go), so the keys already running keep
# attesting with no doppelganger wait. Use it only for a NEW key that has never run
# anywhere (e.g. the next index, before its deposit).
set -euo pipefail
# shellcheck source=lib.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
require_root

live=0
if [[ "${1:-}" == "--live" ]]; then live=1; shift; fi
keys_dir="${1:-}"
[[ -n "${keys_dir}" && -d "${keys_dir}" ]] || { echo "Usage: sudo $0 [--live] <folder with keystore-m_*.json>" >&2; exit 1; }
keys_dir="$(cd "${keys_dir}" && pwd)"
shopt -s nullglob
keystores=("${keys_dir}"/keystore-m_*.json)
shopt -u nullglob
[[ "${#keystores[@]}" -gt 0 ]] || { echo "No keystore-m_*.json files in ${keys_dir}." >&2; exit 1; }
running=0
if val_running; then
  running=1
  if [[ "${live}" -ne 1 ]]; then
    echo "The validator is running. Either stop it first (sudo ./validator/stop.sh), or, to add a NEW key" >&2
    echo "that has never run anywhere without restarting the ones already attesting:" >&2
    echo "  sudo $0 --live ${keys_dir}" >&2
    exit 1
  fi
  [[ -s "${VAL_PASSWORD_FILE}" ]] || { echo "The validator is running but has no wallet password file: stop it and import normally." >&2; exit 1; }
fi
[[ -t 0 ]] || { echo "Run this in a terminal: it asks for passwords." >&2; exit 1; }

val_make_dirs
if [[ ! -s "${VAL_PASSWORD_FILE}" ]]; then
  echo "Choose a wallet password (at least 8 characters). Save it in your password manager."
  while :; do
    read -r -s -p "New wallet password: " pw1; echo
    read -r -s -p "Again: " pw2; echo
    if [[ "${pw1}" != "${pw2}" ]]; then echo "They don't match. Try again."; continue; fi
    if [[ "${#pw1}" -lt 8 ]]; then echo "Too short. Try again."; continue; fi
    break
  done
  (umask 077; printf '%s' "${pw1}" > "${VAL_PASSWORD_FILE}")
  unset pw1 pw2
fi
chmod 600 "${VAL_PASSWORD_FILE}"

echo "Importing ${#keystores[@]} keystore(s) from ${keys_dir}. Prysm asks for the keystore password next."
since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
val_run -it -v "${keys_dir}:/import:ro" -- accounts import --pulsechain \
  --wallet-dir=/validator-data/wallet --wallet-password-file=/validator-data/wallet-password.txt --keys-dir=/import

echo
echo "Keys in the wallet now:"
val_run -- accounts list --pulsechain --wallet-dir=/validator-data/wallet --wallet-password-file=/validator-data/wallet-password.txt

if [[ "${running}" -eq 1 ]]; then
  echo
  echo "Waiting for the running validator to load the new key(s) (up to 2 minutes)..."
  loaded=0
  for _ in $(seq 1 24); do
    # Read the log into a variable first: grep -q in a pipe would trip pipefail (SIGPIPE).
    recent="$(run_docker logs --since "${since}" "${VALIDATOR_CONTAINER}" 2>&1 || true)"
    if [[ "${recent}" == *"Reloaded validator keys into keymanager"* ]]; then
      loaded=1; break
    fi
    sleep 5
  done
  if [[ "${loaded}" -eq 1 ]]; then
    echo "Loaded without a restart. What the validator says about the keys now:"
    run_docker logs --since "${since}" "${VALIDATOR_CONTAINER}" 2>&1 | grep -iE "reloaded|status|deposit|activation|pubkey" | tail -n 10 || true
    echo
    echo "Next:"
    echo "  - Check the public keys above against your deposit_data-*.json."
    echo "  - Wipe the keystores from the USB stick."
    echo "  - Add the new public key to VALIDATOR_PUBKEYS in control/.env (comma-separated), then ./control/restart.sh."
  else
    echo "The validator didn't log a key reload. The key is in the wallet; to load it, restart the validator:"
    echo "  sudo ./validator/restart.sh   (doppelganger then waits 2-3 epochs for every key, ~10-16 min)"
  fi
  exit 0
fi

echo
echo "Next:"
echo "  - Check the public keys above against your deposit_data-*.json."
echo "  - Wipe the keystores from the USB stick once you've confirmed the offline copy."
echo "  - When everything is ready: sudo ./validator/enable.sh"
