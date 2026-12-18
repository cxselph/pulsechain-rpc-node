#!/usr/bin/env bash
# Report when PulseChain publishes a client release newer than our digest pins.
# Dependabot cannot follow these images (GitLab registry, defaults inside
# ${VAR:-...} interpolation), so the weekly workflow runs this instead.
# It only reports. Bumping a pin is a reviewed PR, preferably once the
# release has been public for about 14 days.
# Exit 0 = pins are current, 1 = a newer release exists, 2 = lookup failed.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=../common.sh
# shellcheck disable=SC1091
source "${ROOT}/common.sh"

# Prints "<tag> <released_at>" for the newest GitLab release of a project.
latest_release() {
  python3 - "$1" <<'PY'
import json, sys, urllib.parse, urllib.request

project = urllib.parse.quote(sys.argv[1], safe="")
url = f"https://gitlab.com/api/v4/projects/{project}/releases?per_page=1&order_by=released_at"
with urllib.request.urlopen(url, timeout=20) as r:
    releases = json.load(r)
if not releases:
    raise SystemExit("no releases")
print(releases[0]["tag_name"], releases[0]["released_at"][:10])
PY
}

# registry.gitlab.com/group/name:tag@sha256:... -> tag
pinned_tag() {
  local ref="${1%@*}"
  printf '%s\n' "${ref##*:}"
}

STATUS=0
check() {
  local label="$1" project="$2" pinned="$3"
  local out tag released tag_pinned
  tag_pinned="$(pinned_tag "${pinned}")"
  if ! out="$(latest_release "${project}")"; then
    echo "ERROR: could not read releases for ${project}" >&2
    STATUS=2
    return
  fi
  read -r tag released <<< "${out}"
  if [[ "${tag}" == "${tag_pinned}" ]]; then
    echo "OK: ${label} pinned to ${tag_pinned}, the newest release (${released})"
  else
    echo "UPDATE: ${label} ${tag} was released ${released}; we pin ${tag_pinned}."
    echo "        Read the release notes, then bump the digest pin in docker-compose.yml and common.sh in a PR."
    [[ "${STATUS}" -eq 0 ]] && STATUS=1
  fi
}

# MEV-Boost (mev/): Vouch's fork has no releases; its CI pushes pulse-<sha> for
# every commit on the "pulse" branch. Report when that branch moves past our pin.
check_mev_boost() {
  local pinned head
  pinned="$(sed -n 's/^MEV_BOOST_IMAGE_PINNED=".*:pulse-\([0-9a-f]\{7\}\)@.*/\1/p' "${ROOT}/mev/lib.sh")"
  if ! head="$(python3 - <<'PY'
import json, urllib.request
req = urllib.request.Request("https://api.github.com/repos/Vouchrun/mev-boost/branches/pulse",
                             headers={"Accept": "application/vnd.github+json"})
with urllib.request.urlopen(req, timeout=20) as r:
    c = json.load(r)["commit"]
print(c["sha"][:7], c["commit"]["committer"]["date"][:10])
PY
)"; then
    echo "ERROR: could not read Vouchrun/mev-boost branch pulse" >&2
    STATUS=2
    return
  fi
  read -r sha date <<< "${head}"
  if [[ "${sha}" == "${pinned}" ]]; then
    echo "OK: mev-boost pinned to pulse-${pinned}, the head of Vouchrun/mev-boost pulse (${date})"
  else
    echo "UPDATE: mev-boost: Vouchrun/mev-boost pulse is at ${sha} (${date}); we pin pulse-${pinned}."
    echo "        Read the diff (github.com/Vouchrun/mev-boost/compare/${pinned}...${sha}), then bump mev/docker-compose.yml and mev/lib.sh in a PR."
    [[ "${STATUS}" -eq 0 ]] && STATUS=1
  fi
}

check go-pulse pulsechaincom/go-pulse "${GETH_IMAGE_PINNED}"
check prysm-pulse pulsechaincom/prysm-pulse "${BEACON_IMAGE_PINNED}"
check_mev_boost
exit "${STATUS}"
