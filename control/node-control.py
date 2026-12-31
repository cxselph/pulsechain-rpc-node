#!/usr/bin/env python3
"""node-control: does what the control page asks, from a fixed list of actions.

The control page (a container with no Docker access) drops small JSON request
files into the requests directory. A systemd path unit starts this script as the
repo owner, which:

  process   handles each request: restart-node, restart-geth, restart-beacon,
            check-updates, apply-update, rollback, stop/start-node,
            stop/start/restart-validator and mev-on/off. Anything else is rejected.
  refresh   writes status.json (git/update state, containers, Debian updates)
            for the page to read. Also run by a timer.
  watchdog  run every minute by a timer: restarts a container that started
            without a DNS server, and Prysm when it is stuck at 0 peers or
            advertises a different address than it should (BEACON_P2P_HOST_DNS,
            or the WAN IP with BEACON_P2P_HOST_IP_AUTO=1, which it also keeps
            BEACON_P2P_HOST_IP in .env set to). While the validator is
            switched on, it also records the blocks it was due to propose
            (proposals.py -> proposals.json) and what it has earned in total,
            withdrawals included (earnings.py -> earnings.json), both shown
            on the control page, and emails a heads-up before each of those
            blocks and a report after it (proposal_mail.py).
            What it restarts shows in the page's history.
  proposal-email-test  sends a sample of the heads-up email.

"apply-update" only fast-forwards to what is already merged on origin/main,
then runs the repo's own scripts (pinned images only). Standard library only.
"""
import datetime as dt
import fcntl
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import proposals  # noqa: E402  (control/proposals.py, standard library only)
import proposal_mail  # noqa: E402  (control/proposal_mail.py, standard library only)
import earnings  # noqa: E402  (control/earnings.py, standard library only)
REPO = os.environ.get("NODE_CONTROL_REPO", os.path.dirname(HERE))
STATE_DIR = os.environ.get("NODE_CONTROL_STATE", "/var/lib/node-control/state")
REQ_DIR = os.environ.get("NODE_CONTROL_REQUESTS", "/var/lib/node-control/requests")
BRANCH = "main"
REMOTE = "origin"
CONTAINERS = [
    "pulse-geth", "pulse-beacon", "pulse-caddy", "pulse-control",
    "pulse-grafana", "pulse-prometheus", "pulse-node-exporter", "pulse-validator",
    "pulse-mev-boost",
]
MAX_REQUEST_BYTES = 4096
KEEP_LOGS = 30
KEEP_HISTORY = 200

ACTIONS = {
    "restart-node": "Restart the node (go-pulse + Prysm)",
    "restart-geth": "Restart go-pulse",
    "restart-beacon": "Restart Prysm",
    "check-updates": "Check for updates",
    "apply-update": "Apply update",
    "rollback": "Roll back the last update",
    "stop-node": "Stop the node (go-pulse + Prysm)",
    "start-node": "Start the node (go-pulse + Prysm)",
    "stop-validator": "Stop the validator",
    "start-validator": "Start the validator",
    "restart-validator": "Restart the validator",
    "mev-on": "Switch MEV-Boost on",
    "mev-off": "Switch MEV-Boost off",
}


# --- helpers ---------------------------------------------------------------

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def run(cmd, timeout=120, cwd=None):
    """Run a command, return (returncode, combined output)."""
    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin"
    try:
        p = subprocess.run(
            cmd, cwd=cwd or REPO, env=env, timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        return p.returncode, p.stdout
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        return 124, out + f"\n[timed out after {timeout}s]"
    except FileNotFoundError as exc:
        return 127, str(exc)


def git(*args, timeout=60):
    return run(["git", *args], timeout=timeout)


def git_out(*args):
    rc, out = git(*args)
    return out.strip() if rc == 0 else ""


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def state(name):
    return os.path.join(STATE_DIR, name)


class Busy(Exception):
    """Another node-control run holds the lock (non-blocking callers only)."""


class Lock:
    """One node-control run at a time (process and refresh share the repo)."""

    def __init__(self, wait=True):
        self.wait = wait

    def __enter__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.fh = open(state(".lock"), "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX if self.wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.fh.close()
            raise Busy
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


# --- status ---------------------------------------------------------------

PIN_RE = re.compile(r'^(GETH|BEACON)_IMAGE_PINNED="([^"]+)"', re.M)


def pins(common_sh_text):
    found = {k.lower(): v for k, v in PIN_RE.findall(common_sh_text or "")}
    # registry/path:tag@sha256:... -> tag
    return {k: v.split("@")[0].rsplit(":", 1)[-1] for k, v in found.items()}


def full_pins(common_sh_text):
    """{"geth"/"beacon": the whole pinned image, digest included} (a digest-only re-pin counts)."""
    return {k.lower(): v for k, v in PIN_RE.findall(common_sh_text or "")}


def classify(paths):
    """Which parts of the install a set of changed paths touches."""
    areas = {"node": False, "monitoring": False, "proxy": False, "control": False, "tailscale": False}
    manual = []
    for p in paths:
        # mev/: update.sh updates the sidecar (only while it's switched on).
        if p in ("docker-compose.yml", "common.sh", "mev/docker-compose.yml", "mev/lib.sh"):
            areas["node"] = True
        elif p.startswith(("monitoring/exporter/", "monitoring/uci/pulse-uci-metrics.")) or p == "monitoring/install.sh":
            manual.append("./monitoring/install.sh")
        elif p.startswith("monitoring/"):
            areas["monitoring"] = True
        elif p.startswith("proxy/"):
            areas["proxy"] = True
        elif p == "tailscale/install.sh":
            manual.append("./tailscale/install.sh")
        elif p.startswith("tailscale/"):
            areas["tailscale"] = True
        elif p.startswith("validator/") and not p.endswith(".md"):
            # Never restarted automatically: a restart costs a doppelganger wait,
            # and its checks need root. Only matters once it's switched on.
            manual.append("sudo ./validator/restart.sh (only if the validator is switched on)")
        elif p.startswith("control/systemd/") or p in ("control/install.sh", "control/mev-switch.sh"):
            manual.append("./control/install.sh")
        elif p.startswith("control/") and p not in ("control/node-control.py", "control/node-logs.py"):
            areas["control"] = True
    return areas, sorted(set(manual))


def repo_status(fetch):
    info = {"path": REPO}
    if fetch:
        rc, out = git("fetch", "--quiet", REMOTE, BRANCH, timeout=90)
        info["fetch_ok"] = rc == 0
        if rc == 0:
            info["last_fetch"] = now()
        else:
            info["fetch_error"] = out.strip()[-300:]
    previous = read_json(state("status.json"), {}) or {}
    if "last_fetch" not in info:
        info["last_fetch"] = previous.get("repo", {}).get("last_fetch")
    info["branch"] = git_out("rev-parse", "--abbrev-ref", "HEAD")
    info["head"] = git_out("rev-parse", "HEAD")
    info["head_short"] = info["head"][:7]
    info["head_subject"] = git_out("log", "-1", "--format=%s")
    info["head_date"] = git_out("log", "-1", "--format=%cs")
    info["dirty"] = bool(git_out("status", "--porcelain", "--untracked-files=no"))
    upstream = f"{REMOTE}/{BRANCH}"
    info["upstream"] = git_out("rev-parse", upstream)
    behind = git_out("rev-list", "--count", f"HEAD..{upstream}")
    ahead = git_out("rev-list", "--count", f"{upstream}..HEAD")
    info["behind"] = int(behind) if behind.isdigit() else 0
    info["ahead"] = int(ahead) if ahead.isdigit() else 0
    info["incoming"] = []
    for line in git_out("log", "--format=%h%x09%cs%x09%s", "-n", "20", f"HEAD..{upstream}").splitlines():
        sha, date, subject = (line.split("\t", 2) + ["", ""])[:3]
        info["incoming"].append({"sha": sha, "date": date, "subject": subject})
    info["pins"] = pins(git_out("show", "HEAD:common.sh"))
    info["incoming_pins"] = pins(git_out("show", f"{upstream}:common.sh")) if info["behind"] else {}
    changed = git_out("diff", "--name-only", "HEAD", upstream).splitlines() if info["behind"] else []
    areas, manual = classify(changed)
    info["incoming_areas"] = [k for k, v in areas.items() if v]
    info["incoming_clients"] = changed_clients(
        git_out("show", "HEAD:docker-compose.yml"), git_out("show", f"{upstream}:docker-compose.yml"),
        full_pins(git_out("show", "HEAD:common.sh")), full_pins(git_out("show", f"{upstream}:common.sh"))
    ) if areas["node"] else []
    info["incoming_manual"] = manual
    reasons = []
    if info["branch"] != BRANCH:
        reasons.append(f"checkout is on '{info['branch']}', not {BRANCH}")
    if info["dirty"]:
        reasons.append("the checkout has local changes")
    if info["ahead"]:
        reasons.append(f"the checkout has {info['ahead']} commit(s) not on {upstream}")
    info["can_apply"] = info["behind"] > 0 and not reasons
    info["blocked_reasons"] = reasons
    prev = (read_json(state("rollback.json"), {}) or {}).get("from")
    info["rollback_to"] = None
    if prev and prev != info["head"] and git("merge-base", "--is-ancestor", prev, "HEAD")[0] == 0:
        info["rollback_to"] = prev[:7]
    return info


def container_status():
    rc, out = run(["docker", "inspect", *CONTAINERS], timeout=30)
    result = {}
    # A container that doesn't exist (the validator while switched off) makes docker
    # append "Error: No such object" to the JSON, so decode just the array.
    try:
        items = json.JSONDecoder().raw_decode(out, out.index("["))[0] if "[" in out else []
    except ValueError:
        items = []
    for item in items:
        name = item.get("Name", "").lstrip("/")
        st = item.get("State", {})
        result[name] = {
            "status": st.get("Status"),
            "running": st.get("Running", False),
            "started_at": st.get("StartedAt"),
            "health": (st.get("Health") or {}).get("Status"),
            "restart_count": item.get("RestartCount", 0),
            "image": item.get("Config", {}).get("Image", ""),
        }
    for name in CONTAINERS:
        result.setdefault(name, {"status": "not installed", "running": False})
    return result


NODE_SERVICES = {"geth": "go-pulse", "beacon": "Prysm"}
NODE_CONTAINERS = {"geth": "pulse-geth", "beacon": "pulse-beacon"}
SERVICE_RE = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*$")


def compose_parts(text):
    """docker-compose.yml split into {service: its lines} plus "" for everything
    outside services (anchors, top-level keys). Comments and blank lines dropped."""
    parts, cur, in_services = {"": []}, "", False
    for line in (text or "").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):                  # a top-level key
            in_services, cur = line.rstrip() == "services:", ""
            parts[""].append(line)
            continue
        m = SERVICE_RE.match(line) if in_services else None
        if m:
            cur = m.group(1)
            parts.setdefault(cur, [])
        parts[cur].append(line)
    return parts


def changed_clients(old_compose, new_compose, old_pins, new_pins):
    """Node services ("geth", "beacon") an update would recreate: their compose
    section or image pin changed, or something shared by all services did."""
    a, b = compose_parts(old_compose), compose_parts(new_compose)
    if a[""] != b[""]:
        return list(NODE_SERVICES)
    return [svc for svc in NODE_SERVICES
            if a.get(svc) != b.get(svc) or (old_pins or {}).get(svc) != (new_pins or {}).get(svc)]


def clients_text(services):
    return " + ".join(NODE_SERVICES[s] for s in services) if services else "neither client"


def env_value(path, key):
    """KEY's value in a dotenv file (not executed), or ""."""
    try:
        with open(path) as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    val = ""
    for line in lines:
        m = re.match(rf"^\s*(?:export\s+)?{key}\s*=\s*(.*)$", line)
        if m:
            val = m.group(1).strip().strip('"').strip("'")
    return val


def validator_status():
    """Switched on? (validator/enable.sh's marker) and its public settings."""
    data_dir = env_value(os.path.join(REPO, ".env"), "DATA_DIR") or "/blockchain"
    marker = os.path.join(data_dir, "validator", "ENABLED")
    info = {"enabled": os.path.exists(marker), "since": None,
            "fee_recipient": env_value(os.path.join(REPO, "validator", ".env"), "FEE_RECIPIENT"),
            "restart_ready": root_can_restart_validator()}
    if info["enabled"]:
        try:
            with open(marker) as fh:
                info["since"] = fh.read().strip() or None
        except OSError:
            pass
    return info


MEV_STATUS_URL = os.environ.get("NODE_CONTROL_MEV_URL", "http://127.0.0.1:18550/eth/v1/builder/status")
# MEV-Boost on/off: this helper (not root) leaves "on <id>" / "off <id>" here; root's
# node-control-mev.service (control/mev-switch.sh) runs mev/mev.sh and writes the result.
# "restart-validator <id>" goes the same way and runs validator/restart.sh.
MEV_REQ_DIR = os.environ.get("NODE_CONTROL_MEV_REQUESTS", "/var/lib/node-control/mev-request")
MEV_OUT_DIR = os.environ.get("NODE_CONTROL_MEV_RESULTS", "/var/lib/node-control/mev-result")
ROOT_SWITCH = os.environ.get("NODE_CONTROL_ROOT_SWITCH", "/usr/local/lib/pulsechain-rpc-node/node-control-mev.sh")
MEV_WAIT = int(os.environ.get("NODE_CONTROL_MEV_WAIT", "1200"))  # Prysm's 5 min stop + validator + slack
MEV_POLL = 2
MEV_DEFAULT_RELAY = "boost-relay.vouch.run"


def root_can_restart_validator():
    """True once install.sh installed a root script that knows "restart-validator" (an older
    copy would ignore the request) and this helper can leave it requests."""
    try:
        with open(ROOT_SWITCH) as fh:
            known = "restart-validator" in fh.read()
    except OSError:
        return False
    return known and os.path.isdir(MEV_REQ_DIR) and os.access(MEV_REQ_DIR, os.W_OK)


def mev_relay_ok():
    """True when the MEV-Boost sidecar answers its status call (it checks the relay too)."""
    try:
        with urllib.request.urlopen(MEV_STATUS_URL, timeout=5) as resp:
            return 200 <= resp.status < 300
    except OSError:
        return False


def mev_status(containers):
    """MEV-Boost (mev/): switched on in .env? Sidecar up, relay reachable, beacon using it?"""
    env = os.path.join(REPO, ".env")
    relay = env_value(env, "MEV_BOOST_RELAY")
    info = {"enabled": env_value(env, "MEV_BOOST_ENABLED") == "1",
            "relay": relay.rsplit("@", 1)[-1] if relay else MEV_DEFAULT_RELAY,
            "min_bid": env_value(env, "MEV_BOOST_MIN_BID") or "2000",
            "running": bool((containers.get("pulse-mev-boost") or {}).get("running")),
            "beacon_uses": False, "validator_builder": False, "relay_ok": None,
            "switch_ready": os.path.isdir(MEV_REQ_DIR) and os.access(MEV_REQ_DIR, os.W_OK)}
    if info["running"]:
        info["relay_ok"] = mev_relay_ok()
    rc, out = run(["docker", "inspect", "-f", "{{range .Args}}{{println .}}{{end}}", "pulse-beacon"], timeout=30)
    if rc == 0:
        info["beacon_uses"] = any(a.startswith("--http-mev-relay=http") for a in out.splitlines())
    rc, out = run(["docker", "inspect", "-f", "{{range .Args}}{{println .}}{{end}}", "pulse-validator"], timeout=30)
    if rc == 0:
        info["validator_builder"] = "--enable-builder=true" in out.splitlines()
    return info


def system_status():
    info = {"reboot_required": os.path.exists("/var/run/reboot-required")}
    rc, out = run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=60)
    if rc == 0:
        inst = [l for l in out.splitlines() if l.startswith("Inst ")]
        info["apt_upgradable"] = len(inst)
        info["apt_security"] = sum(1 for l in inst if "security" in l.lower())
    try:
        with open("/proc/uptime") as fh:
            info["uptime_seconds"] = int(float(fh.read().split()[0]))
    except OSError:
        pass
    return info


def refresh(fetch=True):
    containers = container_status()
    status = {
        "generated_at": now(),
        "repo": repo_status(fetch),
        "containers": containers,
        "system": system_status(),
        "validator": validator_status(),
        "mev": mev_status(containers),
    }
    write_json(state("status.json"), status)
    return status


# --- actions ----------------------------------------------------------------

def compose(*args, timeout=900):
    return run(["docker", "compose", *args], timeout=timeout)


def followups(changed_paths, log):
    """After the checkout moved: restart what the change touched."""
    areas, manual = classify(changed_paths)
    done = []
    ok = True
    if areas["node"]:
        before = container_status()
        rc, out = run(["./update.sh"], timeout=1800)
        log.append("$ ./update.sh\n" + out)
        ok &= rc == 0
        after = container_status()
        moved = [svc for svc, name in NODE_CONTAINERS.items()
                 if before.get(name, {}).get("started_at") != after.get(name, {}).get("started_at")]
        if rc != 0:
            done.append("node update FAILED")
        elif moved:
            kept = [NODE_SERVICES[s] for s in NODE_SERVICES if s not in moved]
            done.append(f"{clients_text(moved)} restarted" + (f" ({', '.join(kept)} kept running)" if kept else ""))
        else:
            done.append("node containers unchanged (go-pulse + Prysm kept running)")
    if areas["monitoring"] and os.path.exists(os.path.join(REPO, "monitoring/.env")):
        rc, out = run(["bash", "-c", "source monitoring/lib.sh && mon_compose pull -q && ./monitoring/restart.sh"], timeout=900)
        log.append("$ monitoring pull + restart\n" + out)
        ok &= rc == 0
        done.append("monitoring restarted" if rc == 0 else "monitoring restart FAILED")
    if areas["proxy"] and os.path.exists(os.path.join(REPO, "proxy/.env")):
        rc, out = run(["bash", "-c", "source proxy/lib.sh && proxy_compose pull -q && ./proxy/restart.sh"], timeout=600)
        log.append("$ proxy pull + restart\n" + out)
        ok &= rc == 0
        done.append("HTTPS front end restarted" if rc == 0 else "HTTPS front end restart FAILED")
    if areas["tailscale"] and os.path.exists(os.path.join(REPO, "tailscale/.env")):
        rc, out = run(["bash", "-c", "source tailscale/lib.sh && ts_compose pull -q && ./tailscale/restart.sh"], timeout=300)
        log.append("$ tailscale DNS pull + restart\n" + out)
        ok &= rc == 0
        done.append("Tailscale DNS answer restarted" if rc == 0 else "Tailscale DNS restart FAILED")
    if areas["control"] and os.path.exists(os.path.join(REPO, "control/.env")):
        # Last: this restarts the control page itself.
        rc, out = run(["./control/restart.sh"], timeout=900)
        log.append("$ ./control/restart.sh\n" + out)
        ok &= rc == 0
        done.append("control page rebuilt" if rc == 0 else "control page rebuild FAILED")
    if manual:
        done.append("needs a manual step over SSH: " + ", ".join(manual))
    if not done:
        done.append("nothing needed restarting")
    return ok, done


def act_restart(services):
    def action(log):
        rc, out = compose("restart", *services)
        log.append(f"$ docker compose restart {' '.join(services)}\n" + out)
        what = " + ".join(services) if services else "go-pulse + Prysm"
        return rc == 0, (f"restarted {what}" if rc == 0 else f"restart of {what} FAILED")
    return action


def act_check_updates(log):
    info = refresh(fetch=True)["repo"]
    if not info.get("fetch_ok"):
        log.append(info.get("fetch_error", ""))
        return False, "could not reach GitHub to check for updates"
    if info["behind"]:
        log.extend(update_details(info))
        return True, f"{info['behind']} update(s) available"
    log.append(f"Up to date at {info.get('head', '')[:7]} ({info.get('head_date', '')}).")
    return True, "up to date"


AREA_NAMES = {"node": "go-pulse + Prysm", "monitoring": "monitoring", "proxy": "HTTPS front end",
              "control": "this page", "tailscale": "Tailscale DNS"}


def update_details(info):
    """What Apply update would bring in, for the check-updates log."""
    lines = [f"{info['behind']} new commit(s) on {REMOTE}/{BRANCH}:"]
    lines += [f"  {c['sha']}  {c['date']}  {c['subject']}" for c in info.get("incoming", [])]
    if info["behind"] > len(info.get("incoming", [])):
        lines.append(f"  … and {info['behind'] - len(info['incoming'])} older")
    for k, v in info.get("incoming_pins", {}).items():
        if v != info.get("pins", {}).get(k):
            lines.append(f"{'go-pulse' if k == 'geth' else 'Prysm'}: {info.get('pins', {}).get(k)} -> {v}")
    areas = info.get("incoming_areas", [])
    names = [clients_text(info.get("incoming_clients")) if a == "node" else AREA_NAMES.get(a, a) for a in areas]
    names = [n for n in names if n != "neither client"]
    lines.append("Apply update would restart: " + (", ".join(names) if names else "nothing"))
    if info.get("incoming_manual"):
        lines.append("Afterwards, over SSH: " + "  ".join(info["incoming_manual"]))
    for r in info.get("blocked_reasons", []):
        lines.append(f"Can't apply yet: {r}")
    return lines


def act_apply_update(log):
    info = repo_status(fetch=True)
    if not info.get("fetch_ok"):
        return False, "could not reach GitHub: " + info.get("fetch_error", "")[:120]
    if not info["behind"]:
        return True, "already up to date"
    if not info["can_apply"]:
        return False, "not applied: " + "; ".join(info["blocked_reasons"])
    before = info["head"]
    rc, out = git("merge", "--ff-only", f"{REMOTE}/{BRANCH}")
    log.append(f"$ git merge --ff-only {REMOTE}/{BRANCH}\n" + out)
    if rc != 0:
        return False, "fast-forward failed (nothing changed)"
    after = git_out("rev-parse", "HEAD")
    write_json(state("rollback.json"), {"from": before, "to": after, "at": now()})
    changed = git_out("diff", "--name-only", before, after).splitlines()
    ok, done = followups(changed, log)
    return ok, f"updated {before[:7]} → {after[:7]}: " + "; ".join(done)


def act_rollback(log):
    rb = read_json(state("rollback.json"), {}) or {}
    target, head = rb.get("from"), git_out("rev-parse", "HEAD")
    if not target:
        return False, "nothing to roll back to"
    if target == head or git("merge-base", "--is-ancestor", target, "HEAD")[0] != 0:
        return False, "the recorded rollback point no longer applies"
    if git_out("status", "--porcelain", "--untracked-files=no"):
        return False, "not rolled back: the checkout has local changes"
    rc, out = git("reset", "--hard", target)
    log.append(f"$ git reset --hard {target[:7]}\n" + out)
    if rc != 0:
        return False, "rollback failed (git reset)"
    changed = git_out("diff", "--name-only", target, head).splitlines()
    ok, done = followups(changed, log)
    os.remove(state("rollback.json"))
    return ok, f"rolled back {head[:7]} → {target[:7]}: " + "; ".join(done)


def act_stop(log):
    # The page asked for the password; this file drives its "stopped on purpose" banner
    # and stays until Start. The containers stay down across reboots too (compose down).
    write_json(state("stopped.json"), {"at": now()})
    rc, out = run(["./stop.sh"], timeout=600)
    log.append("$ ./stop.sh\n" + out)
    return rc == 0, ("node stopped: it stays down until Start node" if rc == 0 else "stop FAILED (see log)")


def act_start(log):
    rc, out = run(["./start.sh"], timeout=600)
    log.append("$ ./start.sh\n" + out)
    if rc != 0:
        return False, "start FAILED (see log)"
    try:
        os.remove(state("stopped.json"))
    except FileNotFoundError:
        pass
    return True, "node started"


def act_stop_validator(log):
    # validator/stop.sh clears the resume marker, so a node restart won't bring it back.
    rc, out = run(["./validator/stop.sh"], timeout=300)
    log.append("$ ./validator/stop.sh\n" + out)
    return rc == 0, ("validator stopped: it stays down until Start validator" if rc == 0 else "stop FAILED (see log)")


def act_start_validator(log):
    rc, out = run(["./validator/resume.sh"], timeout=120)
    log.append("$ ./validator/resume.sh\n" + out)
    return rc == 0, ("validator started: doppelganger wait of 2-3 epochs before it signs" if rc == 0
                     else "start FAILED (see log)")


def ask_root(word, what, command, log):
    """Leave "<word> <id>" for root's node-control-mev.service and wait for its result.
    Returns None when the command succeeded, otherwise what went wrong."""
    rid = uuid.uuid4().hex[:16]
    req = os.path.join(MEV_REQ_DIR, "request")
    tmp = os.path.join(MEV_REQ_DIR, f".request.{rid}")
    with open(tmp, "w") as fh:
        fh.write(f"{word} {rid}\n")
    os.replace(tmp, req)
    log.append(f"asked root's node-control-mev.service to run: {command} (request {rid})")
    deadline = time.time() + MEV_WAIT
    result = None
    while time.time() < deadline:
        r = read_json(os.path.join(MEV_OUT_DIR, "result.json"), {}) or {}
        if r.get("id") == rid:
            result = r
            break
        time.sleep(MEV_POLL)
    if result is None:
        try:
            os.remove(req)  # don't let it run later, unexpectedly
        except FileNotFoundError:
            pass
        return (f"{what}: no answer from node-control-mev.service in {MEV_WAIT // 60} min "
                "(check: systemctl status node-control-mev.path)")
    try:
        with open(os.path.join(MEV_OUT_DIR, f"{rid}.log")) as fh:
            log.append(f"$ {command}\n" + fh.read())
    except OSError:
        pass
    return None if result.get("rc") == 0 else f"{what} FAILED (see log)"


def act_restart_validator(log):
    if not root_can_restart_validator():
        return False, "the validator restart isn't installed yet: run ./control/install.sh once over SSH"
    problem = ask_root("restart-validator", "validator restart", "./validator/restart.sh", log)
    return problem is None, problem or "validator restarted: doppelganger wait of 2-3 epochs before it signs"


def act_mev(word):
    """Ask root's node-control-mev.service to run mev/mev.sh on|off, and wait for it."""
    def action(log):
        if not (os.path.isdir(MEV_REQ_DIR) and os.access(MEV_REQ_DIR, os.W_OK)):
            return False, "the MEV-Boost switch isn't installed yet: run ./control/install.sh once over SSH"
        problem = ask_root(word, f"MEV-Boost {word}", f"./mev/mev.sh {word} --yes", log)
        if problem:
            return False, problem
        return True, ("MEV-Boost switched on: doppelganger wait of 2-3 epochs before the validator signs" if word == "on"
                      else "MEV-Boost switched off: blocks are built here again; doppelganger wait of 2-3 epochs")
    return action


HANDLERS = {
    "restart-node": act_restart([]),
    "restart-geth": act_restart(["geth"]),
    "restart-beacon": act_restart(["beacon"]),
    "check-updates": act_check_updates,
    "apply-update": act_apply_update,
    "rollback": act_rollback,
    "stop-node": act_stop,
    "start-node": act_start,
    "stop-validator": act_stop_validator,
    "start-validator": act_start_validator,
    "restart-validator": act_restart_validator,
    "mev-on": act_mev("on"),
    "mev-off": act_mev("off"),
}
assert set(HANDLERS) == set(ACTIONS)


# --- request processing -------------------------------------------------------

ID_RE = re.compile(r"^[0-9a-f]{16,32}$")


def read_request(path):
    """Claim (delete) a request file and return a validated dict, or None."""
    try:
        if os.path.getsize(path) > MAX_REQUEST_BYTES:
            os.remove(path)
            return {"action": None, "error": "request too large"}
        with open(path) as fh:
            raw = fh.read(MAX_REQUEST_BYTES)
        os.remove(path)
    except OSError:
        return None
    try:
        req = json.loads(raw)
        if not isinstance(req, dict):
            raise ValueError
    except ValueError:
        return {"action": None, "error": "not valid JSON"}
    action = req.get("action")
    rid = str(req.get("id", ""))
    by = re.sub(r"[^A-Za-z0-9 ._:@()-]", "", str(req.get("by", "")))[:64] or "unknown"
    if not ID_RE.match(rid):
        rid = uuid.uuid4().hex[:16]
    if action not in ACTIONS:
        return {"id": rid, "action": None, "by": by, "error": f"unknown action {str(action)[:40]!r}"}
    return {"id": rid, "action": action, "by": by}


def record(entry, log_lines):
    os.makedirs(state("logs"), exist_ok=True)
    log_path = state(os.path.join("logs", f"{entry['id']}.log"))
    with open(log_path, "w") as fh:
        fh.write("\n".join(log_lines))
    os.chmod(log_path, 0o644)
    logs = sorted((os.path.join(state("logs"), f) for f in os.listdir(state("logs"))), key=os.path.getmtime)
    for old in logs[:-KEEP_LOGS]:
        os.remove(old)
    hist = state("history.jsonl")
    lines = []
    if os.path.exists(hist):
        with open(hist) as fh:
            lines = fh.read().splitlines()[-(KEEP_HISTORY - 1):]
    lines.append(json.dumps(entry))
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".tmp.")
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, hist)


def clear_interrupted():
    """A running.json left behind while we hold the lock is from an action that was
    killed (VM shutdown, helper stopped): record it as interrupted, so the page
    doesn't show it running for ever with every button disabled."""
    entry = read_json(state("running.json"))
    if not entry:
        return
    entry.update(ok=False, finished=now(),
                 summary="interrupted (the helper stopped mid-action, e.g. a reboot); "
                         "check what it changed, then run it again if needed")
    record(entry, ["The helper found this action still marked running when it next started.",
                   "Its own output was lost with the process."])
    try:
        os.remove(state("running.json"))
    except FileNotFoundError:
        pass


def process():
    clear_interrupted()
    handled = 0
    while True:
        try:
            files = sorted(
                (os.path.join(REQ_DIR, f) for f in os.listdir(REQ_DIR) if f.endswith(".json")),
                key=os.path.getmtime,
            )
        except FileNotFoundError:
            files = []
        if not files:
            break
        for path in files:
            req = read_request(path)
            if req is None:
                continue
            entry = {"id": req.get("id") or uuid.uuid4().hex[:16], "action": req.get("action"),
                     "label": ACTIONS.get(req.get("action"), "rejected request"),
                     "by": req.get("by", "unknown"), "started": now()}
            log = []
            if req.get("action") is None:
                entry.update(ok=False, summary="rejected: " + req.get("error", "invalid request"))
            else:
                write_json(state("running.json"), entry)
                try:
                    ok, summary = HANDLERS[req["action"]](log)
                except Exception as exc:  # noqa: BLE001 - always record the outcome
                    ok, summary = False, f"failed: {exc}"
                entry.update(ok=bool(ok), summary=summary)
            entry["finished"] = now()
            record(entry, log)
            try:
                os.remove(state("running.json"))
            except FileNotFoundError:
                pass
            handled += 1
        refresh(fetch=False)
    return handled


# --- watchdog -----------------------------------------------------------------
# Two ways the node failed to recover on its own after a boot where the network
# came up minutes late:
#   - Containers on the host network copy /etc/resolv.conf when they start. One
#     started before DHCP wrote a DNS server keeps an empty copy for good, so
#     Grafana couldn't look up the SMTP server and every alert email failed.
#     The Docker drop-in's wait (common.sh) only covers a short delay.
#   - Prysm started before the network worked, picked an unusable address and
#     sat at 0 peers for good, so go-pulse stopped following the chain.

RPC_URL = os.environ.get("PULSE_RPC_URL", "http://127.0.0.1:8545")
BEACON_URL = os.environ.get("PULSE_BEACON_URL", "http://127.0.0.1:3500")
HOST_RESOLV = os.environ.get("NODE_CONTROL_RESOLV", "/etc/resolv.conf")
# Never restarted for DNS: none needs it once running, and restarts cost sync
# (the validator's costs a 2-3 epoch doppelganger wait).
NODE_CLIENTS = ("pulse-geth", "pulse-beacon", "pulse-validator")
DNS_RESTART_EVERY = 3600   # at most one DNS restart per container per hour
PRYSM_ZERO_FOR = 600       # Prysm at 0 peers this long (and up this long) ...
PRYSM_RESTART_EVERY = 3600  # ... gets a restart, at most this often


def has_nameserver(text):
    return any(line.split()[:1] == ["nameserver"] for line in (text or "").splitlines())


def container_resolv(name):
    """A container's /etc/resolv.conf, read with docker cp (needs no shell in the image)."""
    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "/usr/bin:/bin") + ":/usr/sbin:/sbin"
    try:
        p = subprocess.run(["docker", "cp", f"{name}:/etc/resolv.conf", "-"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
            member = tar.next()
            fh = tar.extractfile(member) if member else None
            return fh.read().decode(errors="replace") if fh else None
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError):
        return None


def heal_dns(wd, log, t):
    """Restart running containers whose resolv.conf has no DNS server, once the host has one."""
    try:
        with open(HOST_RESOLV) as fh:
            if not has_nameserver(fh.read()):
                return []  # nothing better to give them yet
    except OSError:
        return []
    rc, out = run(["docker", "ps", "--filter", "name=^pulse-", "--format", "{{.Names}}"], timeout=30)
    if rc != 0:
        return []
    done = []
    last = wd.setdefault("dns_restarts", {})
    for name in out.split():
        if name in NODE_CLIENTS or t - last.get(name, 0) < DNS_RESTART_EVERY:
            continue
        text = container_resolv(name)
        if text is None or has_nameserver(text):
            continue
        rc, out = run(["docker", "restart", name], timeout=300)
        log.append(f"$ docker restart {name}   # started without a DNS server\n" + out)
        last[name] = t
        done.append((rc == 0, f"restarted {name}: it started without a DNS server"
                     if rc == 0 else f"restart of {name} (no DNS server) FAILED"))
    return done


def fetch_json(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.load(resp)
    except (OSError, ValueError):
        return None


def peer_counts():
    """(go-pulse peers, Prysm peers); None for a client that didn't answer."""
    el = fetch_json(RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "net_peerCount", "params": []})
    cl = fetch_json(BEACON_URL + "/eth/v1/node/peer_count")
    try:
        el = int(el["result"], 16)
    except (TypeError, KeyError, ValueError):
        el = None
    try:
        cl = int(cl["data"]["connected"])
    except (TypeError, KeyError, ValueError):
        cl = None
    return el, cl


def started_ago(started_at, t):
    """Seconds since Docker's StartedAt (RFC 3339 with nanoseconds), or 0 if unknown."""
    try:
        start = dt.datetime.strptime(started_at[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return 0
    return t - start.timestamp()


def check_prysm(wd, log, t):
    """Restart Prysm after 10 min at 0 peers while go-pulse has peers (so the network works)."""
    beacon = container_status().get("pulse-beacon", {})
    el, cl = peer_counts()
    stuck = (not os.path.exists(state("stopped.json")) and beacon.get("running")
             and started_ago(beacon.get("started_at"), t) >= PRYSM_ZERO_FOR
             and cl == 0 and (el or 0) > 0)
    if not stuck:
        wd["prysm_zero_since"] = None
        return []
    since = wd.get("prysm_zero_since") or t
    wd["prysm_zero_since"] = since
    if t - since < PRYSM_ZERO_FOR or t - wd.get("prysm_restarted", 0) < PRYSM_RESTART_EVERY:
        return []
    log.append(f"Prysm has had 0 peers for {int(t - since) // 60} min while go-pulse has {el}.")
    ok, summary = act_restart(["beacon"])(log)
    wd["prysm_restarted"], wd["prysm_zero_since"] = t, None
    return [(ok, f"Prysm stuck at 0 peers: {summary}")]


# --- Prysm's advertised address -----------------------------------------------
# Behind NAT, Prysm's own guess at its public IP once settled on the LAN IP and
# kept it: peers were told to dial 172.31.x.x, so inbound stayed at 0 for good
# while a few outbound peers made it look alive. BEACON_P2P_HOST_DNS fixes that,
# but Prysm resolves the name only at start-up, so after a WAN IP change it
# advertises the old address until restarted. This restarts it then.
ADDR_WRONG_FOR = 900        # advertised address wrong this long (and Prysm up this long) ...
ADDR_RESTART_EVERY = 3600   # ... gets a restart, at most this often
IP4_RE = re.compile(r"/ip4/([0-9.]+)/")


def is_public(ip):
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def resolve_ipv4(name):
    """The public IPv4 addresses a host name resolves to here, or None if none.
    A DNS filter's block answer (0.0.0.0, a private or documentation address such
    as CleanBrowsing's 203.0.113.250) is no answer, not a new WAN IP."""
    try:
        infos = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    return sorted({i[4][0] for i in infos if is_public(i[4][0])}) or None


# BEACON_P2P_HOST_IP_AUTO=1: no DNS name at all (a DDNS name is either on filter
# lists, or ties the home IP to a domain in public DNS). The watchdog looks up
# the WAN IP itself over HTTPS to an IP address (no DNS, so filters and port-53
# redirects can't interfere) and keeps BEACON_P2P_HOST_IP in .env at it,
# recreating Prysm when it changes.
WAN_URLS = ("https://1.1.1.1/cdn-cgi/trace", "https://1.0.0.1/cdn-cgi/trace")
WAN_CHECK_EVERY = 300   # look up the WAN IP at most this often
WAN_SET_EVERY = 900     # change .env and recreate Prysm at most this often


def wan_ipv4():
    """This network's public IPv4 address as Cloudflare sees it, or None."""
    for url in WAN_URLS:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                text = resp.read(4096).decode(errors="replace")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            if line.startswith("ip="):
                ip = line[3:].strip()
                try:
                    if ipaddress.ip_address(ip).version == 4 and is_public(ip):
                        return ip
                except ValueError:
                    pass
    return None


def set_env_value(path, key, value):
    """Set KEY=value in a dotenv file in place (keeps its owner and mode): the first
    uncommented KEY= line is replaced and any later ones dropped, else it's appended."""
    with open(path, "r+") as fh:
        lines = fh.read().splitlines()
        out, done = [], False
        for line in lines:
            if re.match(rf"^\s*(?:export\s+)?{key}\s*=", line):
                if not done:
                    out.append(f"{key}={value}")
                    done = True
                continue
            out.append(line)
        if not done:
            out.append(f"{key}={value}")
        fh.seek(0)
        fh.write("\n".join(out) + "\n")
        fh.truncate()


def wan_mode():
    """(on, pinned IP): BEACON_P2P_HOST_IP_AUTO=1 without a BEACON_P2P_HOST_DNS name."""
    envf = os.path.join(REPO, ".env")
    on = (env_value(envf, "BEACON_P2P_HOST_IP_AUTO").lower() in ("1", "true", "yes", "on")
          and not env_value(envf, "BEACON_P2P_HOST_DNS"))
    return on, env_value(envf, "BEACON_P2P_HOST_IP")


def track_wan_ip(wd, log, t):
    """Keep BEACON_P2P_HOST_IP at the WAN IP; recreate Prysm (only) when it changes."""
    on, pinned = wan_mode()
    if not on or os.path.exists(state("stopped.json")):
        return []
    if t - wd.get("wan_checked", 0) < WAN_CHECK_EVERY:
        return []
    wd["wan_checked"] = t
    wan = wan_ipv4()
    if not wan:
        return []          # no answer: change nothing
    if wan == pinned:
        wd["wan_seen"] = None
        return []
    # The same new address on two checks in a row, so one odd answer changes nothing.
    if wd.get("wan_seen") != wan:
        wd["wan_seen"] = wan
        return []
    if t - wd.get("wan_set", 0) < WAN_SET_EVERY:
        return []
    try:
        set_env_value(os.path.join(REPO, ".env"), "BEACON_P2P_HOST_IP", wan)
    except OSError as exc:
        log.append(f"Could not write BEACON_P2P_HOST_IP={wan} to .env: {exc}")
        wd["wan_set"] = t
        return [(False, f"could not write Prysm's public IP to .env: {exc}")]
    log.append(f"WAN IP {wan} (BEACON_P2P_HOST_IP was {pinned or 'not set'}); wrote it to .env.")
    rc, out = compose("up", "-d", "--no-deps", "beacon")
    log.append("$ docker compose up -d --no-deps beacon\n" + out)
    wd["wan_set"], wd["wan_seen"], wd["addr_wrong_since"] = t, None, None
    return [(rc == 0, f"Prysm's public IP set to {wan} (was {pinned or 'not set'}): "
             + ("recreated Prysm" if rc == 0 else "recreating Prysm FAILED"))]


def advertised_ipv4():
    """IPv4 addresses in Prysm's p2p/discovery addresses, or None if it didn't answer."""
    ident = fetch_json(BEACON_URL + "/eth/v1/node/identity")
    try:
        data = ident["data"]
        addrs = list(data.get("p2p_addresses") or []) + list(data.get("discovery_addresses") or [])
    except (TypeError, KeyError, AttributeError):
        return None
    return sorted({ip for a in addrs for ip in IP4_RE.findall(str(a) + "/")})


def check_prysm_address(wd, log, t):
    """Restart Prysm when it advertises an address other than what BEACON_P2P_HOST_DNS resolves to."""
    name = env_value(os.path.join(REPO, ".env"), "BEACON_P2P_HOST_DNS")
    auto, pinned = wan_mode()
    if name:
        want = resolve_ipv4(name)
    elif auto and is_public(pinned):
        name, want = "BEACON_P2P_HOST_IP", [pinned]
    else:
        wd["addr_wrong_since"] = None
        return []
    beacon = container_status().get("pulse-beacon", {})
    have = advertised_ipv4()
    # Unknown either side (DNS down, Prysm busy): no verdict, keep any running count.
    if want is None or have is None:
        return []
    wrong = (not os.path.exists(state("stopped.json")) and beacon.get("running")
             and started_ago(beacon.get("started_at"), t) >= PRYSM_ZERO_FOR
             and not set(want) & set(have))
    if not wrong:
        wd["addr_wrong_since"] = None
        return []
    since = wd.get("addr_wrong_since") or t
    wd["addr_wrong_since"] = since
    if t - since < ADDR_WRONG_FOR or t - wd.get("addr_restarted", 0) < ADDR_RESTART_EVERY:
        return []
    log.append(f"Prysm advertises {', '.join(have) or 'no IPv4 address'}, but {name} "
               f"resolves to {', '.join(want)} (for {int(t - since) // 60} min).")
    ok, summary = act_restart(["beacon"])(log)
    wd["addr_restarted"], wd["addr_wrong_since"] = t, None
    return [(ok, f"Prysm advertised {', '.join(have) or 'no IPv4 address'} instead of "
                 f"{', '.join(want)} ({name}): {summary}")]


def mail_settings():
    return proposal_mail.settings(lambda part, key: env_value(os.path.join(REPO, part, ".env"), key))


def track_proposals():
    """Record the validator's block proposals and earnings (read-only). Never fails the watchdog."""
    if not validator_status()["enabled"]:
        return
    ctl_env = os.path.join(REPO, "control", ".env")
    keys = proposals.parse_pubkeys(env_value(ctl_env, "VALIDATOR_PUBKEYS"))
    fee = env_value(os.path.join(REPO, "validator", ".env"), "FEE_RECIPIENT")
    try:
        for line in proposals.track(STATE_DIR, BEACON_URL, RPC_URL, keys, fee):
            print(f"proposals: {line}")
    except Exception as e:  # noqa: BLE001 - node busy/restarting: try again next minute
        print(f"proposals: skipped this run: {e}")
    try:
        for line in proposal_mail.run(STATE_DIR, mail_settings(), keys, time.time()):
            print(f"proposals: {line}")
    except Exception as e:  # noqa: BLE001 - an email problem must not stop the watchdog
        print(f"proposals: emails skipped this run: {e}")
    try:
        for line in earnings.track(STATE_DIR, BEACON_URL, RPC_URL, keys):
            print(f"earnings: {line}")
    except Exception as e:  # noqa: BLE001 - node busy/restarting: try again next minute
        print(f"earnings: skipped this run: {e}")


def watchdog(t=None):
    t = time.time() if t is None else t
    wd = read_json(state("watchdog.json"), {}) or {}
    log = []
    done = heal_dns(wd, log, t) + check_prysm(wd, log, t)
    if not done:  # one Prysm restart per turn is plenty
        done = track_wan_ip(wd, log, t)
    if not done:
        done = check_prysm_address(wd, log, t)
    write_json(state("watchdog.json"), wd)
    track_proposals()
    if done:
        entry = {"id": uuid.uuid4().hex[:16], "action": "watchdog", "label": "Watchdog",
                 "by": "watchdog", "started": now(), "finished": now(),
                 "ok": all(ok for ok, _ in done), "summary": "; ".join(s for _, s in done)}
        record(entry, log)
        print(entry["summary"])
    return done


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "watchdog":
        # Skip a turn while an action runs (an update restarts things on purpose).
        try:
            with Lock(wait=False):
                watchdog()
        except Busy:
            pass
        return 0
    if cmd == "proposal-email-test":
        keys = proposals.parse_pubkeys(env_value(os.path.join(REPO, "control", ".env"), "VALIDATOR_PUBKEYS"))
        ok, message = proposal_mail.test_email(mail_settings(), keys, time.time())
        print(message)
        return 0 if ok else 1
    with Lock():
        if cmd == "process":
            process()
        elif cmd == "refresh":
            clear_interrupted()  # the page's buttons are disabled while it shows
            refresh(fetch=True)
        else:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
