#!/usr/bin/env bash
# update.sh — pull images and recreate the containers that changed
# Only a client whose image or settings (compose file, .env) changed is recreated;
# the other keeps running. ./restart.sh bounces both.
# Default: pull the pinned tags in docker-compose.yml / .env
#   ./update.sh --latest   float on upstream :latest (can break flags)
#                         writes GETH_IMAGE / BEACON_IMAGE into .env so it sticks
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

if [[ "${1:-}" == "--latest" ]]; then
  export GETH_IMAGE="${GETH_IMAGE_LATEST}"
  export BEACON_IMAGE="${BEACON_IMAGE_LATEST}"
  if [[ ! -f .env ]]; then
    if [[ -f .env.example ]]; then
      cp .env.example .env
    else
      touch .env
    fi
  fi
  upsert_dotenv .env GETH_IMAGE "${GETH_IMAGE_LATEST}"
  upsert_dotenv .env BEACON_IMAGE "${BEACON_IMAGE_LATEST}"
  echo "Wrote GETH_IMAGE and BEACON_IMAGE=:latest into .env (survives restart/start)."
  echo "To return to digest-pinned images, remove those two lines from .env and run ./update.sh."
  echo "Pulling floating :latest PulseChain images..."
  echo "Note: :latest can change client flags and occasionally require a compose update."
else
  echo "Pulling pinned PulseChain images..."
  echo "  ${GETH_IMAGE}"
  echo "  ${BEACON_IMAGE}"
  echo "Use ./update.sh --latest to float on upstream :latest tags."
fi

run_compose pull

echo "Recreating containers whose image or settings changed (the rest keep running)..."
echo "Client upgrades are usually compatible, but a rare release can stall sync."
run_compose up -d --remove-orphans

# MEV-Boost sidecar (mev/): only when switched on with ./mev/mev.sh on.
# Recreated only if its pinned image or settings changed.
if [[ "${MEV_BOOST_ENABLED:-0}" == "1" ]]; then
  echo "MEV-Boost is on: updating its sidecar..."
  run_compose -f "${SCRIPT_DIR}/mev/docker-compose.yml" --project-directory "${SCRIPT_DIR}" pull -q
  run_compose -f "${SCRIPT_DIR}/mev/docker-compose.yml" --project-directory "${SCRIPT_DIR}" up -d
fi

echo "Update complete."
echo "Follow logs with: ./logs.sh"
echo "Check sync with:  ./status.sh"
