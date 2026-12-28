"""Control page for a pulsechain-rpc-node host.

Shows node health and offers a fixed set of actions. It has no Docker access
and no write access to the repo: an action becomes a small JSON request file
that node-control (a systemd service on the host) carries out.
"""
import base64
import collections
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

import sandwich

# Served at the site root and before sign-in: Safari fetches these without the session, and other
# pages (e.g. a links dashboard) look for /favicon.ico.
HOME_SCREEN_FILES = {
    "favicon.ico": "image/vnd.microsoft.icon",
    "apple-touch-icon.png": "image/png",
    "icon-512.png": "image/png",
    "manifest.webmanifest": "application/manifest+json",
}

STATE_DIR = os.environ.get("CONTROL_STATE_DIR", "/state")
REQ_DIR = os.environ.get("CONTROL_REQUESTS_DIR", "/requests")
CHAIN_FS = os.environ.get("CONTROL_CHAIN_FS", "/chainfs")
RPC_URL = os.environ.get("CONTROL_RPC_URL", "http://127.0.0.1:8545")
BEACON_URL = os.environ.get("CONTROL_BEACON_URL", "http://127.0.0.1:3500")
PROM_URL = os.environ.get("CONTROL_PROMETHEUS_URL", "http://127.0.0.1:9090")
PUBLIC_HOSTNAME = os.environ.get("PUBLIC_HOSTNAME", "")
# Read-only health report the hypervisor pushes in (control/host-report-setup.sh). Optional.
HOST_REPORT = os.environ.get("CONTROL_HOST_REPORT", "/host-report/report.txt")
HOST_REPORT_STALE = int(os.environ.get("CONTROL_HOST_REPORT_STALE_MIN", "35")) * 60

# Same list node-control accepts. Descriptions are shown on the confirm screen.
ACTIONS = {
    "restart-node": ("Restart the node",
                     "Restarts go-pulse and Prysm. Wallets lose the connection for a minute or two; "
                     "go-pulse may take up to 5 minutes to shut down cleanly."),
    "restart-geth": ("Restart go-pulse", "Restarts only the execution client (go-pulse)."),
    "restart-beacon": ("Restart Prysm", "Restarts only the beacon client (Prysm)."),
    "check-updates": ("Check for updates", "Fetches the fork's main branch from GitHub. Changes nothing."),
    "apply-update": ("Apply update",
                     "Fast-forwards to what is merged on GitHub main, then restarts only what the "
                     "update touches (pinned images only)."),
    "rollback": ("Roll back", "Returns to the version before the last update and restarts what it touches."),
    "stop-node": ("Stop the node",
                  "Stops go-pulse and Prysm and leaves them stopped, even across a reboot, until you press "
                  "Start node. Wallets using this RPC stop working, the downtime counts against uptime (over an "
                  "hour resets the uptime counter), and Grafana will email a node-down alert."),
    "start-node": ("Start the node", "Starts go-pulse and Prysm. They catch up with the chain within a few minutes."),
    "stop-validator": ("Stop the validator",
                       "Stops the validator client and leaves it stopped, even across a reboot or a node restart, "
                       "until you press Start validator. While it's down it misses every attestation and loses a "
                       "little balance (about what it would earn), and Grafana emails a validator-down alert. "
                       "The node keeps running. This is not an exit."),
    "start-validator": ("Start the validator",
                        "Starts the validator client again. Doppelganger protection makes it wait 2-3 epochs "
                        "(about 10-16 minutes) before it signs."),
    "restart-validator": ("Restart the validator",
                          "Recreates the validator client, so a new version from an update or a changed setting in "
                          "validator/.env takes effect. The start checks run first; if one fails, nothing is stopped. "
                          "Afterwards every key waits 2-3 epochs (about 10-16 minutes, doppelganger protection) before it "
                          "signs, and misses those attestations. The node keeps running."),
    "mev-on": ("Switch MEV-Boost on",
               "Starts the MEV-Boost sidecar and checks the relay answers (if it doesn't, nothing changes). Then Prysm "
               "restarts (about a minute; go-pulse keeps running) and the validator restarts and waits 2-3 epochs "
               "(about 10-16 minutes, doppelganger protection) before it signs again: a few attestations are missed. Proposals then take a "
               "builder's block through the relay when it pays more than building here."),
    "mev-off": ("Switch MEV-Boost off",
                "Prysm stops using the relay and builds every block here again (about a minute's restart; go-pulse "
                "keeps running), the validator restarts and waits 2-3 epochs (about 10-16 minutes, doppelganger protection) before it signs "
                "again, and the sidecar stops. Use it if the relay misbehaves; switch back on any time."),
}

# Actions that ask for the control page password again on the confirm screen.
REAUTH_ACTIONS = {"stop-node", "stop-validator", "restart-validator", "mev-on", "mev-off"}
# Actions that keep the validator from signing for a while: their confirm screen says whether
# one of our blocks is due soon (validator_timing).
TIMING_ACTIONS = {"stop-validator", "restart-validator", "mev-on", "mev-off"}
# What can still run while the node is stopped on purpose.
WHILE_STOPPED = {"start-node", "check-updates"}

# Wallet network settings shown on the page (PulseChain mainnet).
CHAIN = {"name": "PulseChain", "chain_id": 369, "symbol": "PLS", "decimals": 18,
         "explorer": "https://ipfs.scan.pulsechain.com"}
# Where block / transaction links go: <EXPLORER>/block/<n>, <EXPLORER>/tx/<hash>.
# Default: PulseChain's explorer on IPFS. scan.pulsechain.com is only a landing page now (links into
# it lose the block/tx); ipfs.scan.pulsechain.com redirects /block/<n> to the current IPFS build's
# #/block/<n>. A self-hosted copy of that build routes with "#/" and loads its scripts by relative
# paths, so give it with /# at the end (https://scan.example.com/#), or the links open a blank page.
EXPLORER = (os.environ.get("CONTROL_EXPLORER_URL") or CHAIN["explorer"]).rstrip("/")


def _display_zone(name):
    """CONTROL_TIMEZONE (an IANA name like America/New_York) -> zone for the times shown; blank or unknown = UTC."""
    name = (name or "").strip()
    if not name:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"CONTROL_TIMEZONE={name!r} is not a known time zone; showing UTC", flush=True)
        return timezone.utc


ZONE = _display_zone(os.environ.get("CONTROL_TIMEZONE"))

# Node uptime, from the Prometheus recording rules in monitoring/.
READINESS_QUERIES = {
    "ready": "pulse:ready",
    "synced": "pulse:synced",
    "peers_ok": "pulse:peers_ok",
    "clock_ok": "pulse:clock_ok",
    # Same expression as the dashboard's "Days without an outage" tile (tests/test_monitoring.sh checks).
    "clean_days": "(time() - max(pulse:clean_since)) / 86400",
    "clean_since": "max(pulse:clean_since)",
    "ready_pct": "avg_over_time(pulse:ready[30d]) * 100",
    "uptime_pct": "avg_over_time(pulse:both_up[30d]) * 100",
    "downtime_min": "round((1 - avg_over_time(pulse:both_up[30d])) * count_over_time(pulse:both_up[30d]))",
    "outages": "ceil(changes(pulse:both_up[30d]) / 2)",
    "history_days": "count_over_time(pulse:ready[30d]) / 1440",
    "inbound_avg": "avg_over_time(pulse:inbound_peers[30d])",
}

# The validator card, from Prometheus (monitoring/). Same expressions as the Validator dashboard.
VALIDATOR_QUERIES = {
    "status": "max(validator_statuses)",
    "balance": "sum(validator_balance)",
    "lag_slots": "clamp_min(scalar((floor((time() - max(pulse_cl_genesis_time_seconds)) / max(pulse_cl_seconds_per_slot)) or max(pulse_cl_head_slot))) - max(validator_last_attested_slot), 0)",
    "refusals": "(sum(validator_attestations_rejected_total) or vector(0)) + (sum(validator_proposals_rejected_total) or vector(0))",
    "target_24h": "avg(avg_over_time(validator_correctly_voted_target[24h]))",
    "attested_24h": "sum(increase(validator_successful_attestations[24h]))",
}
# Per-key numbers for the card's table once there's more than one validator. Prysm labels
# every validator_* series with the full public key (validator/client/metrics.go).
VALIDATOR_KEY_QUERIES = {
    "status": "validator_statuses",
    "balance": "validator_balance",
    "last_attested": "validator_last_attested_slot",
    "target_24h": "avg_over_time(validator_correctly_voted_target[24h])",
}
CURRENT_SLOT_QUERY = ("floor((time() - max(pulse_cl_genesis_time_seconds)) / max(pulse_cl_seconds_per_slot))"
                      " or max(pulse_cl_head_slot)")
VALIDATOR_STATUS = {0: "Unknown", 1: "Deposited", 2: "Pending", 3: "Active", 4: "Exiting", 5: "Slashing",
                    6: "Exited", 7: "Invalid", 8: "Partially deposited"}
# Doppelganger protection waits 2-3 epochs (32 slots x 10 s) after each start: the longest it can take.
SLOT_SECONDS = 10
DOPPELGANGER_SECONDS = 3 * 32 * SLOT_SECONDS
# An attestation counts as signed since the start only when it's at least this much newer: the numbers
# can be over a minute old (60 s cache, 15 s scrapes), which makes one from before look more recent.
SIGNED_MARGIN_SECONDS = 120

# On-chain key check (Validator card): the beacon state plus recent deposit-contract events.
# Keys and the expected withdrawal address come from control/.env; both are public.
DEPOSIT_CONTRACT = os.environ.get("CONTROL_DEPOSIT_CONTRACT", "0x3693693693693693693693693693693693693693")
DEPOSIT_EVENT_TOPIC = "0x649bbc62d0e31342afea4e5cd82d4049e7e1ee912fc0889aa790803be39038c5"  # DepositEvent(bytes,bytes,bytes,bytes,bytes)
# The beacon state picks up a deposit only after the eth1 follow distance and a voting period
# (up to about 12 h on PulseChain), so also scan the deposit contract over the last ~3.5 days.
DEPOSIT_SCAN_BLOCKS = 30_000
PUBKEY_RE = re.compile(r"0x[0-9a-f]{96}")
ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
CHECK_PUBKEYS = [k for k in re.split(r"[\s,]+", os.environ.get("VALIDATOR_PUBKEYS", "").strip().lower()) if PUBKEY_RE.fullmatch(k)]
CHECK_ADDRESS = os.environ.get("VALIDATOR_WITHDRAWAL_ADDRESS", "").strip()
# MEV-Boost check (/validator/mev): the sidecar's status call, and the gas limit
# the validator should register (--suggested-gas-limit, VALIDATOR_GAS_LIMIT).
MEV_STATUS_URL = os.environ.get("CONTROL_MEV_STATUS_URL", "http://127.0.0.1:18550/eth/v1/builder/status")
MEV_GAS_LIMIT = os.environ.get("CONTROL_MEV_GAS_LIMIT", "45000000")
RELAY_HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
# Beacon API validator statuses, in words.
BEACON_STATUS_TEXT = {
    "pending_initialized": ("Pending", "Deposit processed; waiting to become eligible for activation."),
    "pending_queued": ("Pending", "In the activation queue."),
    "active_ongoing": ("Active", "Attesting normally."),
    "active_exiting": ("Exiting", "A voluntary exit is in progress."),
    "active_slashed": ("Slashed", "Slashed and being removed."),
    "exited_unslashed": ("Exited", "Exited; waiting for the balance to become withdrawable."),
    "exited_slashed": ("Exited (slashed)", "Exited after being slashed."),
    "withdrawal_possible": ("Withdrawable", "The balance will be swept to the withdrawal address."),
    "withdrawal_done": ("Withdrawn", "The balance has been swept to the withdrawal address."),
}

# Console: containers whose recent logs node-logs keeps in STATE_DIR/live.
CONSOLE_LOGS = {"geth": ("go-pulse", "pulse-geth"), "beacon": ("Prysm", "pulse-beacon"),
                "validator": ("Validator", "pulse-validator")}
# A proposed block's transactions page lists at most this many.
BLOCK_TX_LIMIT = 2000

LOGIN_WINDOW = 15 * 60
LOGIN_MAX_PER_IP = 5
LOGIN_MAX_TOTAL = 20


def _decode_hash(value):
    # Stored base64-encoded in .env so Compose never sees the "$" in werkzeug hashes.
    if not value:
        return ""
    try:
        return base64.b64decode(value.encode(), validate=True).decode()
    except ValueError:
        return ""


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("CONTROL_SECRET_KEY") or secrets.token_hex(32),
        PASSWORD_HASH=_decode_hash(os.environ.get("CONTROL_PASSWORD_HASH", "")),
        SESSION_COOKIE_NAME="__Host-control",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=30 * 24 * 3600,
        MAX_CONTENT_LENGTH=16 * 1024,
        TRUSTED_HOSTS=[h for h in (PUBLIC_HOSTNAME, "127.0.0.1", "localhost") if h],
    )
    if config:
        app.config.update(config)
    app.add_template_filter(fmt_bytes, "bytes")
    app.add_template_filter(fmt_num, "num")
    app.add_template_filter(fmt_ago, "ago")
    app.add_template_filter(fmt_day, "day")
    app.add_template_filter(fmt_pls, "pls")
    app.add_template_filter(fmt_time, "when")
    app.add_template_filter(fmt_stamp, "stamp")
    app.add_template_filter(fmt_clock, "clock")
    app.add_template_filter(fmt_until, "until")
    # Caddy on 127.0.0.1 is the only client; trust its one X-Forwarded-For hop.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    failures = collections.defaultdict(collections.deque)
    failures_lock = threading.Lock()

    def too_many_failures(ip):
        cutoff = time.time() - LOGIN_WINDOW
        with failures_lock:
            for q in list(failures.values()):
                while q and q[0] < cutoff:
                    q.popleft()
            total = sum(len(q) for q in failures.values())
            return len(failures[ip]) >= LOGIN_MAX_PER_IP or total >= LOGIN_MAX_TOTAL

    def note_failure(ip):
        with failures_lock:
            failures[ip].append(time.time())

    # --- request guards --------------------------------------------------
    @app.before_request
    def guards():
        # Untrusted Host or unknown path: let Flask answer with its 400/404.
        if request.routing_exception is not None or request.endpoint in ("healthz", "static", "home_screen_file"):
            return None
        if request.method == "POST":
            token = session.get("csrf")
            sent = request.form.get("csrf", "")
            if not token or not hmac.compare_digest(token, sent):
                abort(400, "Your session expired. Go back, reload the page and try again.")
        if request.endpoint not in ("login",) and not session.get("auth"):
            # Data endpoints answer 401 (scripts send you to sign in); pages redirect.
            if request.endpoint in ("api_status", "api_validator_timing", "console_lines") or request.path.startswith("/fragment/"):
                abort(401)
            return redirect(url_for("login"))
        return None

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        if request.endpoint not in ("static", "home_screen_file"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def inject():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return {"csrf": session["csrf"], "hostname": PUBLIC_HOSTNAME or request.host, "ACTIONS": ACTIONS,
                "REAUTH_ACTIONS": REAUTH_ACTIONS, "TIMING_ACTIONS": TIMING_ACTIONS, "CHAIN": CHAIN, "CHECK_PUBKEYS": CHECK_PUBKEYS,
                "DEPOSIT_CONTRACT": DEPOSIT_CONTRACT, "EXPLORER": EXPLORER}

    # --- routes ------------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/<any(" + ", ".join(f'"{n}"' for n in HOME_SCREEN_FILES) + "):name>")
    def home_screen_file(name):
        return send_from_directory(app.static_folder, name, mimetype=HOME_SCREEN_FILES[name], max_age=86400)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            ip = request.remote_addr or "?"
            if too_many_failures(ip):
                return render_template("login.html", error="Too many attempts. Wait 15 minutes and try again."), 429
            pw_hash = app.config["PASSWORD_HASH"]
            password = request.form.get("password", "")
            if pw_hash and password and check_password_hash(pw_hash, password):
                session.clear()
                session.permanent = True
                session["auth"] = True
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("index"))
            note_failure(ip)
            error = "Wrong password." if pw_hash else "No password is set yet. Run ./control/set-password.sh on the node."
        return render_template("login.html", error=error), (401 if error else 200)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        return render_template("dashboard.html", s=collect_status(), message=session.pop("message", None))

    @app.get("/fragment/status")
    def fragment_status():
        return render_template("_status.html", s=collect_status())

    @app.get("/api/status")
    def api_status():
        return jsonify(collect_status())

    @app.get("/api/validator-timing")
    def api_validator_timing():
        return jsonify(validator_timing())

    @app.post("/action/<name>")
    def action(name):
        if name not in ACTIONS:
            abort(404)
        s = collect_status()
        if request.form.get("confirmed") != "yes":
            return render_template("confirm.html", name=name, s=s)
        ip = request.remote_addr or "?"
        if name in REAUTH_ACTIONS:
            if too_many_failures(ip):
                app.logger.warning("%s refused for %s: too many password attempts", name, ip)
                return render_template("confirm.html", name=name, s=s,
                                       error="Too many attempts. Wait 15 minutes and try again."), 429
            pw_hash = app.config["PASSWORD_HASH"]
            password = request.form.get("password", "")
            if not (pw_hash and password and check_password_hash(pw_hash, password)):
                note_failure(ip)
                app.logger.warning("%s refused for %s: wrong password", name, ip)
                return render_template("confirm.html", name=name, s=s, error="Wrong password."), 401
        problem = action_blocked(name, s)
        if problem:
            session["message"] = ("error", problem)
            return redirect(url_for("index"))
        submit_request(name, ip)
        session["message"] = ("ok", f"{ACTIONS[name][0]}: started. This page updates as it runs.")
        return redirect(url_for("index"))

    @app.get("/validator/check")
    def validator_check():
        mode = "status" if request.args.get("mode") == "status" else "deposits"
        asked = request.args.get("pubkey", "").strip().lower()
        if asked and not asked.startswith("0x"):
            asked = "0x" + asked
        if asked and not PUBKEY_RE.fullmatch(asked):
            return render_template("validator_check.html", mode=mode, reports=[], asked=asked,
                                   error="That isn't a validator public key (0x followed by 96 hex characters)."), 400
        keys = [asked] if asked else CHECK_PUBKEYS
        expected = CHECK_ADDRESS or (((collect_status().get("helper") or {}).get("validator") or {}).get("fee_recipient") or "")
        reports = [chain_check(k, expected) for k in keys]
        return render_template("validator_check.html", mode=mode, reports=reports, asked=asked,
                               expected=expected, expected_from="control/.env" if CHECK_ADDRESS else "fee recipient")

    @app.get("/validator/mev")
    def validator_mev():
        s = collect_status()
        return render_template("mev_check.html", r=mev_check(s), busy=bool(s.get("running") or s.get("queued")))

    @app.get("/validator/proposals")
    def validator_proposals():
        return render_template("proposals.html", **proposals_context())

    @app.get("/fragment/proposals")
    def fragment_proposals():
        return render_template("_proposals.html", **proposals_context())

    @app.get("/validator/block/<int:number>")
    def validator_block(number):
        p = read_proposals()
        mine = next((x for x in p["proposals"] if x.get("block_number") == number), None)
        if not mine:
            abort(404)  # only blocks this validator proposed
        try:
            ours = (collect_status().get("validator") or {}).get("fee_recipient") or ""
            block = proposed_block(number, builder=bool(mine.get("builder")), ours=ours)
            error = None
        except Exception as e:  # noqa: BLE001
            block, error = None, str(e) or e.__class__.__name__
        return render_template("block.html", p=mine, b=block, error=error)

    @app.get("/host")
    def host():
        return render_template("host.html", r=host_report(full=True))

    @app.get("/console")
    def console():
        return render_template("console.html", logs=CONSOLE_LOGS)

    @app.get("/console/<name>.json")
    def console_lines(name):
        if name not in CONSOLE_LOGS:
            abort(404)
        try:
            after = int(request.args.get("after", "0"))
        except ValueError:
            after = 0
        return jsonify(read_live_log(CONSOLE_LOGS[name][1], after))

    @app.get("/log/<rid>")
    def log(rid):
        if not re.fullmatch(r"[0-9a-f]{16,32}", rid):
            abort(404)
        path = os.path.join(STATE_DIR, "logs", f"{rid}.log")
        try:
            with open(path) as fh:
                text = fh.read()[-20000:]
        except OSError:
            abort(404)
        entry = next((e for e in read_history(200) if e.get("id") == rid), {})
        return render_template("log.html", text=text, entry=entry)

    return app


# --- hypervisor report ---------------------------------------------------------

_REPORT_LINE = re.compile(r"^  ([✓!✗]) (.*)$")
_REPORT_KIND = {"✓": "ok", "!": "warn", "✗": "bad"}


def parse_host_report(text):
    """Split a pve-menu report into header lines and sections of (kind, text) lines.

    Check lines look like "  ✓ text" / "  ! text" / "  ✗ text"; anything else is info.
    The "Summary" section holds the issues of the whole run.
    """
    header, sections, cur = [], [], None
    for line in text.splitlines():
        m = re.match(r"^== (.+?) ==$", line.strip())
        if m:
            cur = {"title": m.group(1), "lines": []}
            sections.append(cur)
            continue
        if cur is None:
            if line.strip():
                header.append(line.strip())
            continue
        c = _REPORT_LINE.match(line)
        cur["lines"].append((_REPORT_KIND[c.group(1)], c.group(2)) if c else ("info", line))
    for sec in sections:  # no trailing blank lines
        while sec["lines"] and sec["lines"][-1] == ("info", ""):
            sec["lines"].pop()
    summary = next((sec for sec in sections if sec["title"] == "Summary"), None)
    issues = [ln for ln in (summary["lines"] if summary else []) if ln[0] in ("warn", "bad")]
    return header, sections, issues, summary is not None


def host_report(full=False):
    """The hypervisor's last report for the Host card, or None if none has arrived."""
    try:
        with open(HOST_REPORT, encoding="utf-8", errors="replace") as fh:
            text = fh.read(262144)
        received = os.path.getmtime(HOST_REPORT)
    except OSError:
        return None
    header, sections, issues, complete = parse_host_report(text)
    generated = None
    for line in header:
        if line.startswith("generated "):
            try:
                generated = datetime.fromisoformat(line.split(" ", 1)[1]).timestamp()
            except ValueError:
                pass
    at = min(t for t in (generated, received) if t is not None)
    age = max(0, int(time.time() - at))
    r = {"at": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds"), "age": age,
         "stale": age > HOST_REPORT_STALE,
         "header": [h for h in header if not h.startswith(("#", "generated "))],
         "issues": issues, "bad": sum(1 for k, _ in issues if k == "bad"),
         "warn": sum(1 for k, _ in issues if k == "warn")}
    if not complete:
        r["level"], r["headline"] = "yellow", "Report incomplete (no summary)"
    elif r["bad"]:
        r["level"], r["headline"] = "red", f"{r['bad']} problem{'s' if r['bad'] != 1 else ''}"
    elif r["warn"]:
        r["level"], r["headline"] = "yellow", f"{r['warn']} to look at"
    else:
        r["level"], r["headline"] = "green", "Everything checked looks fine"
    if r["stale"]:
        r["level"] = "red" if r["level"] == "red" else "yellow"
        r["headline"] = f"No report for {fmt_age(age)}: the hypervisor may be down or not sending. Last: " + r["headline"].lower()
    if full:
        r["sections"] = sections
    return r


def fmt_age(secs):
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if secs >= size:
            return f"{secs // size} {unit}"
    return f"{secs} s"


# --- status --------------------------------------------------------------------

_cache = {"at": 0.0, "data": None}
_cache_lock = threading.Lock()
_readiness_cache = {"at": 0.0, "data": None}


INBOUND_EL_QUERY = 'max(p2p_peers_inbound{job="go-pulse"})'


def prom_scalar(expr):
    """First value of an instant query, or None (no data / Prometheus not installed)."""
    q = urllib.request.quote(expr)
    res = _get_json(f"{PROM_URL}/api/v1/query?query={q}")["data"]["result"]
    return float(res[0]["value"][1]) if res else None


def readiness():
    """Uptime numbers; None when monitoring isn't installed. Cached 60 s."""
    if _readiness_cache["data"] is not None and time.time() - _readiness_cache["at"] < 60:
        return _readiness_cache["data"] or None
    data = {}
    try:
        for key, expr in READINESS_QUERIES.items():
            data[key] = prom_scalar(expr)
    except Exception:  # noqa: BLE001 - Prometheus not installed or not answering
        data = {}
    if data and data.get("ready") is None:
        data = {}  # recording rules not loaded yet
    _readiness_cache.update(at=time.time(), data=data)
    return data or None


_validator_cache = {"at": 0.0, "data": None}
_validator_keys_cache = {"at": 0.0, "data": None}


def validator_metrics():
    """Validator numbers from Prometheus; {} when there are none. Cached 60 s."""
    if _validator_cache["data"] is not None and time.time() - _validator_cache["at"] < 60:
        return _validator_cache["data"]
    data = {}
    try:
        for key, expr in VALIDATOR_QUERIES.items():
            data[key] = prom_scalar(expr)
    except Exception:  # noqa: BLE001 - monitoring not installed or not answering
        data = {}
    _validator_cache.update(at=time.time(), data=data)
    return data


def prom_by_pubkey(expr):
    """{pubkey: value} from an instant query whose series carry a pubkey label."""
    q = urllib.request.quote(expr)
    res = _get_json(f"{PROM_URL}/api/v1/query?query={q}")["data"]["result"]
    return {r["metric"]["pubkey"].lower(): float(r["value"][1]) for r in res if r.get("metric", {}).get("pubkey")}


def validator_key_rows():
    """One row per validator key (status, balance, last attestation, target votes), in
    VALIDATOR_PUBKEYS order, then any other key the client reports. [] when Prometheus
    doesn't answer. Cached 60 s."""
    if _validator_keys_cache["data"] is not None and time.time() - _validator_keys_cache["at"] < 60:
        return _validator_keys_cache["data"]
    try:
        found = {key: prom_by_pubkey(expr) for key, expr in VALIDATOR_KEY_QUERIES.items()}
        current = prom_scalar(CURRENT_SLOT_QUERY)
    except Exception:  # noqa: BLE001 - monitoring not installed or not answering
        found, current = {}, None
    keys = list(CHECK_PUBKEYS) + sorted({k for vals in found.values() for k in vals} - set(CHECK_PUBKEYS))
    known = (read_json(os.path.join(STATE_DIR, "earnings.json"), {}) or {}).get("validators") or {}
    rows = []
    for pk in keys:
        row = {"pubkey": pk, "short": pk[:8] + "…" + pk[-4:], "index": (known.get(pk) or {}).get("index")}
        for key in VALIDATOR_KEY_QUERIES:
            row[key] = found.get(key, {}).get(pk)
        st = row["status"]
        row["status_text"] = VALIDATOR_STATUS.get(int(st)) if st is not None else None
        last = row.pop("last_attested")
        row["lag_slots"] = max(0.0, current - last) if current is not None and last else None
        if not row["balance"]:
            row["balance"] = None  # Prysm reports 0 for a key the beacon doesn't know yet
        rows.append(row)
    if not found and not current:
        rows = []
    _validator_keys_cache.update(at=time.time(), data=rows)
    return rows


def keys_summary(rows):
    """'2 attesting' or '1 attesting · 1 pending' for the card's headline."""
    counts = {}
    for r in rows:
        name = "attesting" if r["status_text"] == "Active" else (r["status_text"] or "unknown").lower()
        counts[name] = counts.get(name, 0) + 1
    order = sorted(counts, key=lambda n: (n != "attesting", n))
    return " · ".join(f"{counts[n]} {n}" for n in order)


def signed_since_start(started_at, rows, metrics):
    """True once every active key has attested since the client started, so the doppelganger wait is
    over. An attestation from before the start doesn't count, and neither does a missing number."""
    age = _age_seconds(started_at)
    lags = [r["lag_slots"] for r in rows if r["status_text"] == "Active"] if rows else (
        [metrics.get("lag_slots")] if metrics.get("status") == 3 else [])
    return age is not None and bool(lags) and all(
        lag is not None and lag * SLOT_SECONDS + SIGNED_MARGIN_SECONDS < age for lag in lags)


def validator_state(s):
    """What the Validator card shows: off / stopped / waiting / attesting, plus numbers."""
    helper = s.get("helper") or {}
    v = dict(helper.get("validator") or {})
    if not helper.get("validator"):
        return None  # helper too old to report it
    c = helper.get("containers", {}).get("pulse-validator", {})
    v["exists"] = c.get("status") not in (None, "not installed")
    v["running"] = bool(c.get("running"))
    v["started_at"] = c.get("started_at")
    found = validator_metrics() if v.get("enabled") else {}
    v["has_metrics"] = any(val is not None for val in found.values())
    v["metrics"] = {key: found.get(key) for key in VALIDATOR_QUERIES}
    status = v["metrics"].get("status")
    v["status_text"] = VALIDATOR_STATUS.get(int(status)) if status is not None else None
    rows = validator_key_rows() if v.get("enabled") else []
    v["key_rows"] = rows if len(rows) > 1 else []
    v["keys_summary"] = keys_summary(rows) if v["key_rows"] else None
    v["keys_all_active"] = bool(v["key_rows"]) and all(r["status_text"] == "Active" for r in v["key_rows"])
    v["mev"] = helper.get("mev")  # None from a helper too old to report it
    v["proposals"] = read_proposals() if v.get("enabled") else None
    v["earnings"] = read_earnings() if v.get("enabled") else None
    if not v.get("enabled"):
        v["state"] = "off"
    elif not v["running"]:
        v["state"] = "stopped"
    elif ((_age_seconds(v["started_at"]) or DOPPELGANGER_SECONDS) < DOPPELGANGER_SECONDS
          and not signed_since_start(v["started_at"], rows, v["metrics"])):
        v["state"] = "doppelganger"
    else:
        v["state"] = "running"
    return v


def _age_seconds(iso):
    """Seconds since a Docker timestamp (nanosecond fractions are dropped), or None."""
    try:
        t = datetime.fromisoformat(re.sub(r"\.\d+", "", iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - t).total_seconds()


def _post_json(url, method):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": []}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.load(r)["result"]


def _get_json(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def _rpc(method, params, timeout=15):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC_URL, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        reply = json.load(r)
    if "error" in reply:
        raise RuntimeError(reply["error"].get("message", "RPC error"))
    return reply["result"]


# --- MEV-Boost check -------------------------------------------------------------
# Read-only: the helper's snapshot (mev/ switched on? sidecar, Prysm, validator flags),
# the sidecar's status call now, and the relay's public data API for our keys.

def sidecar_ok():
    try:
        with urllib.request.urlopen(MEV_STATUS_URL, timeout=5) as r:
            return 200 <= r.status < 300
    except OSError:
        return False


def relay_get(host, path, timeout=10):
    """GET https://<relay host><path> as JSON; None when the relay has no such record."""
    try:
        return _get_json(f"https://{host}{path}", timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return None
        raise


def mev_check(s):
    """Everything the MEV-Boost check page shows, with a list of problems."""
    helper = s.get("helper") or {}
    m = helper.get("mev")
    out = {"reported": m is not None, "mev": m or {}, "as_of": helper.get("generated_at"),
           "fee_recipient": (helper.get("validator") or {}).get("fee_recipient") or "",
           "gas_limit": MEV_GAS_LIMIT, "validators": [], "problems": [], "warnings": []}
    if m is None:
        out["problems"].append("The node-control helper doesn't report MEV-Boost yet (update it with Apply update).")
        return out
    on = bool(m.get("enabled"))
    out["sidecar_now"] = sidecar_ok()
    if on:
        if not out["sidecar_now"]:
            out["problems"].append("The sidecar doesn't answer, or can't reach the relay: blocks are built locally until it does.")
        if not m.get("beacon_uses"):
            out["problems"].append("Prysm isn't using MEV-Boost. Run sudo ./mev/mev.sh on again.")
        if not m.get("validator_builder"):
            out["problems"].append("The validator isn't registering with the relay (--enable-builder is off). Run sudo ./mev/mev.sh on again.")
    elif m.get("running"):
        out["warnings"].append("Switched off, but the sidecar is still running. sudo ./mev/mev.sh off stops it.")
    host = m.get("relay") or ""
    if not RELAY_HOST_RE.fullmatch(host):
        out["problems"].append("The relay's address in .env (MEV_BOOST_RELAY) doesn't look like a host name.")
        return out
    out["relay"] = host
    want_fee = out["fee_recipient"].lower()
    for pk in CHECK_PUBKEYS:
        k = {"pubkey": pk}
        try:
            reg = relay_get(host, f"/relay/v1/data/validator_registration?pubkey={pk}")
            msg = (reg or {}).get("message") or {}
            if msg:
                k["registration"] = {"fee_recipient": msg.get("fee_recipient", ""), "gas_limit": str(msg.get("gas_limit", "")),
                                     "time": _num(msg.get("timestamp") or 0)}
                k["fee_ok"] = bool(want_fee) and msg.get("fee_recipient", "").lower() == want_fee
                k["gas_ok"] = str(msg.get("gas_limit", "")) == MEV_GAS_LIMIT
                if want_fee and not k["fee_ok"]:
                    out["problems"].append(f"The relay has a different fee recipient for {pk[:10]}… than the validator's.")
                if not k["gas_ok"]:
                    out["warnings"].append(f"Registered gas limit {msg.get('gas_limit')} for {pk[:10]}…, expected {MEV_GAS_LIMIT}.")
            elif on:
                out["problems"].append(f"The relay has no registration for {pk[:10]}… yet (it comes once per epoch after the validator starts signing).")
            dl = relay_get(host, f"/relay/v1/data/bidtraces/proposer_payload_delivered?proposer_pubkey={pk}&limit=10") or []
            k["delivered"] = [{"slot": _num(d.get("slot") or 0), "block": _num(d.get("block_number") or 0),
                               "value_wei": _num(d.get("value") or 0), "txs": _num(d.get("num_tx") or 0),
                               "builder": d.get("builder_pubkey", "")} for d in dl if isinstance(d, dict)]
        except Exception as e:  # noqa: BLE001 - relay down or unreachable from here
            k["error"] = str(e) or e.__class__.__name__
            out["problems" if on else "warnings"].append(f"Couldn't ask the relay ({host}): {k['error']}")
        out["validators"].append(k)
    if not CHECK_PUBKEYS:
        out["warnings"].append("No validator key to look up at the relay: add VALIDATOR_PUBKEYS=0x… to control/.env.")
    return out


# --- block proposals -----------------------------------------------------------
# node-control's watchdog writes STATE_DIR/proposals.json (control/proposals.py).

def proposals_context():
    """The Block proposals page and its 15 s refresh (/fragment/proposals) render the same data."""
    s = collect_status()
    return {"p": read_proposals(), "v": s.get("validator") or {}, "now": s.get("now")}


def validator_label(x):
    """'#1', '#2', ... for a proposal: its key's place in VALIDATOR_PUBKEYS. A key not listed
    there shows its validator index, or — when that isn't recorded either."""
    pk = str(x.get("pubkey") or "").lower()
    if pk in CHECK_PUBKEYS:
        return f"#{CHECK_PUBKEYS.index(pk) + 1}"
    return str(x["index"]) if x.get("index") is not None else "—"


def proposal_score(proposed):
    """Blocks and PLS per validator: every key in VALIDATOR_PUBKEYS (also with none yet), then
    any other that proposed."""
    score = {f"#{i}": {"label": f"#{i}", "index": None, "blocks": 0, "paid_wei": 0}
             for i in range(1, len(CHECK_PUBKEYS) + 1)}
    for x in proposed:
        r = score.setdefault(x["label"], {"label": x["label"], "index": None, "blocks": 0, "paid_wei": 0})
        r["blocks"] += 1
        r["paid_wei"] += int(x.get("tips_wei") or 0)
        if x.get("index") is not None:
            r["index"] = x["index"]
    return list(score.values())


def read_proposals():
    """The proposal record, newest first, with totals. Empty when there is none yet."""
    data = read_json(os.path.join(STATE_DIR, "proposals.json"), {}) or {}
    rows = sorted((x for x in data.get("proposals") or [] if isinstance(x, dict)),
                  key=lambda x: x.get("slot", 0), reverse=True)
    for x in rows:
        x["label"] = validator_label(x)
    proposed = [x for x in rows if x.get("status") == "proposed"]
    # tips_wei: a local block's tips, or a builder block's payment to us (proposals.py).
    tips = sum(int(x.get("tips_wei") or 0) for x in proposed)
    now = time.time()
    upcoming = sorted([x for x in (data.get("upcoming") or []) if x.get("time", 0) > now - 30]
                      + [x for x in rows if x.get("status") == "scheduled" and x.get("time", 0) > now - 30],
                      key=lambda x: x.get("slot", 0))
    updated = data.get("updated")
    return {"exists": bool(data), "proposals": rows, "proposed": len(proposed),
            "missed": sum(1 for x in rows if x.get("status") == "missed"),
            "txs": sum(x.get("txs") or 0 for x in proposed), "tips_wei": tips,
            "builder": sum(1 for x in proposed if x.get("builder")), "score": proposal_score(proposed),
            "upcoming": upcoming, "gaps": data.get("gaps") or [], "note": data.get("note"),
            "updated": updated, "stale": bool(updated) and now - updated > 600,
            "bad_recipient": [x for x in proposed if x.get("recipient_ok") is False]}


# --- a good moment to stop or restart the validator --------------------------------
# Block duties are known for the current and the next epoch only (5-11 minutes), so the best
# moment is right after an epoch starts with none of ours in either. Advice only: nothing waits for it.
TIMING_FRESH_SECONDS = 60   # this long into an epoch still counts as "just started"
TIMING_MAX_LAG_SLOTS = 8    # further behind than this, Prysm's duties aren't worth trusting
_timing_cache = {"spec": None, "duties": None}


def _timing_spec():
    """(genesis time, seconds per slot, slots per epoch); fixed for the chain, so asked once."""
    if _timing_cache["spec"] is None:
        cfg = _get_json(BEACON_URL + "/eth/v1/config/spec")["data"]
        genesis = _get_json(BEACON_URL + "/eth/v1/beacon/genesis")["data"]
        _timing_cache["spec"] = (int(genesis["genesis_time"]), int(cfg["SECONDS_PER_SLOT"]), int(cfg["SLOTS_PER_EPOCH"]))
    return _timing_cache["spec"]


def _timing_duties(epoch, keys, now):
    """Our slots in this epoch and the next: sorted [(slot, validator index)]. Kept 10 s, never
    into another epoch (the next epoch's duties can still change until it starts)."""
    hit = _timing_cache["duties"]
    if hit and hit[0] == (epoch, keys) and 0 <= now - hit[1] < 10:
        return hit[2]
    found = sorted((int(d["slot"]), d.get("validator_index"))
                   for e in (epoch, epoch + 1)
                   for d in _get_json(f"{BEACON_URL}/eth/v1/validator/duties/proposer/{e}")["data"]
                   if d["pubkey"].lower() in keys)
    _timing_cache["duties"] = ((epoch, keys), now, found)
    return found


def _span(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    return f"{m} min {s} s" if m else f"{s} s"


def validator_timing(now=None):
    """Is now a good moment to take the validator down? {"state": good|wait|due|unknown, "title", "text"}
    for the confirm screens, plus "seconds" for the card's countdown: to the block when one is due,
    otherwise to the next epoch (None when unknown)."""
    now = time.time() if now is None else now

    def unknown(why):
        return {"state": "unknown", "title": "Can't tell if a block is due.", "text": why, "seconds": None}
    keys = frozenset(CHECK_PUBKEYS) | {r["pubkey"].lower() for r in validator_key_rows()}
    if not keys:
        return unknown("Set VALIDATOR_PUBKEYS in control/.env to see it here.")
    try:
        genesis, per_slot, per_epoch = _timing_spec()
        sync = _get_json(BEACON_URL + "/eth/v1/node/syncing")["data"]
        slot = int(now - genesis) // per_slot
        if sync.get("is_syncing") or slot - int(sync["head_slot"]) > TIMING_MAX_LAG_SLOTS:
            return unknown("Prysm is catching up with the chain.")
        epoch = slot // per_epoch
        duties = _timing_duties(epoch, keys, now)
    except Exception:  # noqa: BLE001 - Prysm down, restarting or answering something unexpected
        return unknown("Prysm isn't answering.")
    start = lambda s: genesis + s * per_slot  # noqa: E731
    # A slot stays "due" until the one after it is over, so the block has time to get out.
    due = [(s, idx) for s, idx in duties if s >= slot - 1]
    if due:
        s, idx = due[0]
        who = f" for #{idx}" if idx else ""
        when = datetime.fromtimestamp(start(s), ZONE).strftime("%H:%M:%S %Z")
        left = start(s) - now
        text = f"{when}{who}, in {_span(left)}. Wait until it's done." if left > 0 else f"{when}{who}, right now. Wait until it's done."
        return {"state": "due", "title": "Block due:", "text": text, "seconds": max(0, int(left))}
    into = now - start(epoch * per_epoch)
    to_next = int(start((epoch + 1) * per_epoch) - now)
    if into < TIMING_FRESH_SECONDS:
        clear = (start((epoch + 2) * per_epoch) - now) // 60
        return {"state": "good", "seconds": to_next, "title": "Good time now:",
                "text": f"a new epoch just started and no block of yours is due for at least {int(clear)} minutes."}
    return {"state": "wait", "seconds": to_next, "title": "Better to wait:",
            "text": f"nothing is scheduled, but you'll see further ahead when the next epoch starts, in "
                    f"{_span(to_next)}."}


# --- earnings ------------------------------------------------------------------
# node-control's watchdog writes STATE_DIR/earnings.json (control/earnings.py):
# earned = finalized balance - principal + all withdrawals so far, plus hourly samples.
GWEI = 10**9
RECENT_DAYS = 7


def _rate(earned_gwei, seconds, principal_gwei):
    """(PLS per day in wei, APR %) over a span, or (None, None) when too short."""
    if seconds < 3600 or not principal_gwei:
        return None, None
    seconds = int(seconds)
    return earned_gwei * GWEI * 86400 // seconds, earned_gwei * 86400 * 365 / seconds / principal_gwei * 100


def next_sweep(withdrawals, now):
    """When the withdrawal sweep should next reach the validator: the last withdrawal plus the
    usual gap (median of the last 10). None with fewer than two withdrawals. A sweep a little
    overdue is shown as due (the scan only counts finalized blocks, ~10 min behind); one long
    overdue rolls on by whole gaps."""
    times = [w["time"] for w in withdrawals[-11:] if w.get("time")]
    gaps = sorted(b - a for a, b in zip(times, times[1:]) if b > a)
    if not gaps:
        return None
    gap = gaps[len(gaps) // 2]
    at = times[-1] + gap
    if now - at > 1800:
        at += gap * (int((now - at) // gap) + 1)
    return at


def _recent(samples, as_of, earned, principal, pick):
    """(PLS/day in wei, APR %, days) from the sample nearest RECENT_DAYS ago, once a day of samples
    exists; pick(sample) gives that sample's earned gwei, or None when it doesn't have the key."""
    older = [x for x in samples if as_of - x["t"] >= 86400 and pick(x) is not None]
    if not older:
        return None, None, None
    base = min(older, key=lambda x: abs((as_of - x["t"]) - RECENT_DAYS * 86400))
    per_day, apr = _rate(earned - int(pick(base)), as_of - base["t"], principal)
    return per_day, apr, round((as_of - base["t"]) / 86400)


def _key_earnings(pk, v, data, now):
    """One validator's line in the per-validator table."""
    as_of = data.get("as_of") or now
    earned, principal = int(v["earned_gwei"]), int(v.get("principal_gwei") or 0)
    since = v.get("activation_time") or as_of
    idx = v.get("index")
    mine = [w for w in data.get("withdrawals") or [] if w.get("index") == idx]
    row = {"pubkey": pk, "short": pk[:8] + "…" + pk[-4:], "index": idx, "since": since,
           "earned_wei": earned * GWEI, "withdrawn_wei": int(v.get("withdrawn_gwei") or 0) * GWEI,
           "withdrawal_count": v.get("withdrawal_count") or 0, "principal_gwei": principal,
           "next_sweep": next_sweep(mine, now)}
    row["per_day_wei"], row["apr"] = _rate(earned, as_of - since, principal)
    row["recent_per_day_wei"], row["recent_apr"], row["recent_days"] = _recent(
        data.get("samples") or [], as_of, earned, principal, lambda x: (x.get("by") or {}).get(str(idx)))
    return row


def read_earnings():
    """Lifetime earnings and rates for the Validator card. {"exists": False} until there are any.
    With two or more counted validators, "key_rows" holds one row each (not "keys": Jinja would
    find the dict method), and the combined rate is the
    sum of their own rates (each since its own activation), so a newer key doesn't dilute it."""
    data = read_json(os.path.join(STATE_DIR, "earnings.json"), {}) or {}
    now = time.time()
    updated = data.get("updated")
    out = {"exists": bool(data), "note": data.get("note"), "updated": updated,
           "stale": bool(updated) and now - updated > 600, "ready": False, "key_rows": []}
    if not data.get("caught_up") or data.get("earned_gwei") is None:
        if data.get("progress_pct") is not None:
            out["progress_pct"] = data["progress_pct"]
        else:  # written by an older earnings.py
            start, nxt, fin = data.get("start_block"), data.get("next_block"), data.get("finalized_block")
            if start is not None and nxt is not None and fin and fin >= start:
                out["progress_pct"] = min(100, int((nxt - start) * 100 / max(1, fin - start + 1)))
        return out
    earned = int(data["earned_gwei"])
    principal = int(data.get("principal_gwei") or 0)
    as_of = data.get("as_of") or now
    since = data.get("activation_time") or as_of
    withdrawals = data.get("withdrawals") or []
    out.update(ready=True, earned_wei=earned * GWEI, withdrawn_wei=int(data.get("withdrawn_gwei") or 0) * GWEI,
               withdrawal_count=data.get("withdrawal_count") or 0, as_of=as_of, since=since,
               last_withdrawal=dict(withdrawals[-1], wei=int(withdrawals[-1]["gwei"]) * GWEI) if withdrawals else None)
    out["days"] = (as_of - since) / 86400
    keys = [_key_earnings(pk, v, data, now) for pk, v in (data.get("validators") or {}).items()
            if v.get("earned_gwei") is not None]
    keys.sort(key=lambda r: (r["index"] is None, r["index"] or 0))
    if len(keys) > 1:
        out["key_rows"] = keys

        def combined(per_day_key):
            # A key too new for a rate of its own (under an hour, or under a day for the recent
            # rate) is left out of both the sum and the principal until it has one.
            have = [r for r in keys if r[per_day_key] is not None]
            base = sum(r["principal_gwei"] for r in have)
            if not have or not base:
                return None, None
            total = sum(r[per_day_key] for r in have)
            return total, total / GWEI * 365 / base * 100
        out["per_day_wei"], out["apr"] = combined("per_day_wei")
        out["recent_per_day_wei"], out["recent_apr"] = combined("recent_per_day_wei")
        days = [r["recent_days"] for r in keys if r["recent_days"] is not None]
        out["recent_days"] = max(days) if out["recent_per_day_wei"] is not None and days else None
        return out
    out["next_sweep"] = next_sweep(withdrawals, now)
    out["per_day_wei"], out["apr"] = _rate(earned, as_of - since, principal)
    out["recent_per_day_wei"], out["recent_apr"], out["recent_days"] = _recent(
        data.get("samples") or [], as_of, earned, principal, lambda x: x["earned_gwei"])
    return out


def proposed_block(number, builder=False, ours=""):
    """One block's transactions with what each paid the fee recipient (tip), the builder's
    payment to us (a builder block), and any sandwich trades (control/app/sandwich.py)."""
    blk = _rpc("eth_getBlockByNumber", [hex(number), True])
    if not blk:
        raise RuntimeError("go-pulse doesn't have this block")
    base_fee = _num(blk.get("baseFeePerGas") or 0)
    receipt_list = _rpc("eth_getBlockReceipts", [hex(number)]) or []
    receipts = {r["transactionHash"]: r for r in receipt_list}
    found = sandwich.find(blk.get("transactions") or [], receipt_list)
    role = sandwich.roles(found)
    miner = (blk.get("miner") or "").lower()
    txs, tips = [], 0
    last = len(blk.get("transactions") or []) - 1
    for i, tx in enumerate(blk.get("transactions") or []):
        r = receipts.get(tx.get("hash")) or {}
        gas = _num(r.get("gasUsed") or 0)
        price = _num(r.get("effectiveGasPrice") or tx.get("gasPrice") or 0)
        tip = gas * max(0, price - base_fee)
        tips += tip
        txs.append({"hash": tx.get("hash"), "from": tx.get("from"), "to": tx.get("to"),
                    "created": r.get("contractAddress") if not tx.get("to") else None,
                    "value_wei": _num(tx.get("value") or 0), "gas_used": gas, "tip_wei": tip,
                    "ok": _num(r["status"]) == 1 if "status" in r else None,
                    "role": role.get(tx.get("hash")),
                    # The same rule as builder_payment_wei in control/proposals.py.
                    "payment": bool(builder and ours)
                    and ((tx.get("from") or "").lower() == miner or i == last)
                    and r.get("status") in (None, "0x1")
                    and (tx.get("to") or "").lower() == ours.lower() and _num(tx.get("value") or 0) > 0,
                    "method": (tx.get("input") or "0x")[:10] if len(tx.get("input") or "0x") >= 10 else ""})
    return {"number": number, "hash": blk.get("hash"), "time": _num(blk.get("timestamp") or 0),
            "miner": blk.get("miner"), "gas_used": _num(blk.get("gasUsed") or 0),
            "gas_limit": _num(blk.get("gasLimit") or 0), "base_fee": base_fee,
            "count": len(txs), "txs": txs[:BLOCK_TX_LIMIT], "tips_wei": tips,
            "burned_wei": base_fee * _num(blk.get("gasUsed") or 0), "sandwiches": found,
            "flagged": sum(1 for t in txs[BLOCK_TX_LIMIT:] if t["role"])}


# --- on-chain key check --------------------------------------------------------

def parse_deposit_log(data):
    """Decode DepositEvent data: five ABI-encoded byte strings."""
    raw = bytes.fromhex(data[2:] if data.startswith("0x") else data)

    def field(i):
        off = int.from_bytes(raw[32 * i:32 * i + 32], "big")
        n = int.from_bytes(raw[off:off + 32], "big")
        return raw[off + 32:off + 32 + n]

    return {"pubkey": "0x" + field(0).hex(), "withdrawal_credentials": "0x" + field(1).hex(),
            "amount_gwei": int.from_bytes(field(2), "little"), "index": int.from_bytes(field(4), "little")}


def withdrawal_target(wc):
    """(kind, address or None) for 0x-prefixed withdrawal credentials."""
    wc = (wc or "").lower()
    if len(wc) == 66 and wc.startswith("0x01") and wc[4:26] == "0" * 22:
        return "0x01 (execution address)", "0x" + wc[26:]
    if wc.startswith("0x00"):
        return "0x00 (BLS key, no address yet)", None
    return f"{wc[:4]} (unrecognised)", None


def recent_deposits(pubkey):
    """Deposit-contract events for this key in the last DEPOSIT_SCAN_BLOCKS blocks."""
    head = _num(_rpc("eth_blockNumber", []))
    start = max(0, head - DEPOSIT_SCAN_BLOCKS)
    logs = _rpc("eth_getLogs", [{"address": DEPOSIT_CONTRACT, "topics": [DEPOSIT_EVENT_TOPIC],
                                 "fromBlock": hex(start), "toBlock": hex(head)}])
    found = []
    for log in logs:
        d = parse_deposit_log(log["data"])
        if d["pubkey"] == pubkey:
            d["block"] = _num(log["blockNumber"]); d["tx"] = log.get("transactionHash")
            found.append(d)
    return found, start, head


def beacon_validator(pubkey):
    """The validator's entry in the head beacon state, or None if the chain doesn't know the key."""
    url = f"{BEACON_URL}/eth/v1/beacon/states/head/validators?id={pubkey}"
    try:
        data = _get_json(url, timeout=15).get("data") or []
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return data[0] if data else None


def chain_check(pubkey, expected=""):
    """Everything the check page shows for one key, plus a verdict (level, headline, detail)."""
    exp = expected.lower() if ADDRESS_RE.fullmatch(expected or "") else ""
    r = {"pubkey": pubkey, "expected": expected if exp else ""}

    def wc_info(wc):
        kind, addr = withdrawal_target(wc)
        return {"raw": wc, "kind": kind, "address": addr,
                "matches": (addr == exp) if (exp and addr) else None}

    try:
        v = beacon_validator(pubkey)
        if v:
            val = v.get("validator") or {}
            label, detail = BEACON_STATUS_TEXT.get(v.get("status"), (v.get("status") or "Unknown", ""))
            r["beacon"] = {"index": v.get("index"), "status": v.get("status"), "label": label, "detail": detail,
                           "balance_pls": _num(v.get("balance", 0)) / 1e9,
                           "effective_pls": _num(val.get("effective_balance", 0)) / 1e9,
                           "slashed": bool(val.get("slashed")),
                           "eligibility_epoch": val.get("activation_eligibility_epoch"),
                           "activation_epoch": val.get("activation_epoch"),
                           "exit_epoch": val.get("exit_epoch"),
                           "withdrawal": wc_info(val.get("withdrawal_credentials"))}
        else:
            r["beacon"] = None
    except Exception as e:  # noqa: BLE001
        r["beacon_error"] = str(e) or e.__class__.__name__
    try:
        found, start, head = recent_deposits(pubkey)
        r["recent"] = [dict(d, withdrawal=wc_info(d["withdrawal_credentials"]), amount_pls=d["amount_gwei"] / 1e9)
                       for d in found]
        r["scanned"] = (start, head)
    except Exception as e:  # noqa: BLE001
        r["recent_error"] = str(e) or e.__class__.__name__

    b, recent = r.get("beacon"), r.get("recent") or []
    mismatched = [w for w in ([b["withdrawal"]] if b else []) + [d["withdrawal"] for d in recent] if w["matches"] is False]
    if mismatched:
        r["verdict"] = ("red", "Withdrawal credentials don't match your address",
                        "A deposit for this key pays out somewhere else. Don't deposit; read the details below.")
    elif b:
        r["verdict"] = ("red" if b["slashed"] else "green", f"On chain: {b['label']}", b["detail"])
    elif recent:
        r["verdict"] = ("yellow", "Deposit seen, not processed yet",
                        "The deposit contract has it; the beacon chain adds it after the eth1 follow distance "
                        "(up to about 12 hours), then the key shows as Pending.")
    elif "beacon_error" in r:
        r["verdict"] = ("yellow", "Couldn't check the beacon state", r["beacon_error"])
    elif "recent_error" in r:
        r["verdict"] = ("yellow", "No deposit in the beacon state, but the recent-deposit scan failed", r["recent_error"])
    else:
        r["verdict"] = ("green", "No deposit for this key yet",
                        "Neither the beacon state nor the last ~3.5 days of deposit-contract events know this key.")
    return r


def _num(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        return int(v, 16) if v.startswith("0x") else int(v)
    return 0


def read_json(path, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def read_history(n=10):
    try:
        with open(os.path.join(STATE_DIR, "history.jsonl")) as fh:
            lines = fh.read().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def read_live_log(container, after=0):
    """Lines newer than `after` from node-logs' file for a container."""
    path = os.path.join(STATE_DIR, "live", f"{container}.log")
    try:
        with open(path) as fh:
            head = fh.readline()
            lines = fh.read().splitlines()
        updated = os.path.getmtime(path)
    except OSError:
        return {"seq": 0, "lines": [], "missing": True}
    m = re.match(r"#seq (\d+)", head)
    seq = int(m.group(1)) if m else len(lines)
    first = seq - len(lines) + 1
    if after < first - 1 or after > seq:  # gap, or the helper restarted: send everything
        new = lines
        reset = True
    else:
        new = lines[after - first + 1:] if after >= first else lines
        reset = False
    return {"seq": seq, "lines": new, "reset": reset, "age": max(0, int(time.time() - updated))}


def pending_requests():
    try:
        return [f for f in os.listdir(REQ_DIR) if f.endswith(".json")]
    except OSError:
        return []


def inbound_peers(el, cl):
    """Inbound peers (other nodes that dialled us: proof the port forwards work), shown beside
    each client's peer count. go-pulse's comes from Prometheus (p2p_peers_inbound), Prysm's
    from its own peer list filtered to inbound connections. None when either can't be asked."""
    el["inbound"] = cl["inbound"] = None
    if el.get("up"):
        try:
            v = prom_scalar(INBOUND_EL_QUERY)
            el["inbound"] = int(v) if v is not None else None
        except Exception:  # noqa: BLE001 - monitoring not installed or not answering
            pass
    if cl.get("up"):
        try:
            r = _get_json(BEACON_URL + "/eth/v1/node/peers?state=connected&direction=inbound")
            cl["inbound"] = _num((r.get("meta") or {}).get("count", len(r.get("data") or [])))
        except Exception:  # noqa: BLE001
            pass


def collect_status():
    with _cache_lock:
        if _cache["data"] and time.time() - _cache["at"] < 3:
            return _cache["data"]
    s = {"now": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    el = {"up": False}
    try:
        syncing = _post_json(RPC_URL, "eth_syncing")
        el["peers"] = _num(_post_json(RPC_URL, "net_peerCount"))
        if syncing is False:
            el["syncing"] = False
            el["current"] = el["highest"] = _num(_post_json(RPC_URL, "eth_blockNumber"))
        else:
            el["syncing"] = True
            el["current"] = _num(syncing.get("currentBlock", 0))
            el["highest"] = _num(syncing.get("highestBlock", 0))
            el["accounts"] = _num(syncing.get("syncedAccounts", 0))
            el["healed"] = _num(syncing.get("healedTrienodes", 0))
            el["healing_pending"] = _num(syncing.get("healingTrienodes", 0))
        el["up"] = True
    except Exception:  # noqa: BLE001
        pass
    if el.get("highest"):
        el["percent"] = min(100.0, 100.0 * el["current"] / el["highest"])
    el["phase"] = sync_phase(el)
    s["el"] = el

    cl = {"up": False}
    try:
        d = _get_json(BEACON_URL + "/eth/v1/node/syncing")["data"]
        cl.update(up=True, syncing=bool(d.get("is_syncing")), el_offline=bool(d.get("el_offline")),
                  head_slot=_num(d.get("head_slot", 0)), distance=_num(d.get("sync_distance", 0)))
        cl["peers"] = _num(_get_json(BEACON_URL + "/eth/v1/node/peer_count")["data"].get("connected", 0))
    except Exception:  # noqa: BLE001
        pass
    s["cl"] = cl
    inbound_peers(el, cl)

    # Healing progress (trie nodes per minute) while in the final state phase.
    if el.get("phase") == "state":
        try:
            heal = prom_scalar("rate(pulse_el_snap_healed_trienodes[10m]) * 60")
            if heal is not None:
                s["heal_per_min"] = heal
        except Exception:  # noqa: BLE001
            pass

    # Blocks per second over 30 min, from Prometheus (if monitoring is installed).
    try:
        q = urllib.request.quote("rate(pulse_el_current_block[30m])")
        res = _get_json(f"{PROM_URL}/api/v1/query?query={q}")["data"]["result"]
        rate = float(res[0]["value"][1]) if res else 0.0
        s["blocks_per_min"] = rate * 60
        if el.get("syncing") and rate > 0 and el.get("highest", 0) > el.get("current", 0):
            s["eta_hours"] = (el["highest"] - el["current"]) / rate / 3600
    except Exception:  # noqa: BLE001
        pass

    try:
        st = os.statvfs(CHAIN_FS)
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        s["disk"] = {"total": total, "free": free, "used_pct": 100.0 * (total - free) / total if total else 0}
    except OSError:
        s["disk"] = None

    helper = read_json(os.path.join(STATE_DIR, "status.json"))
    s["helper"] = helper
    s["running"] = read_json(os.path.join(STATE_DIR, "running.json"))
    s["stopped"] = read_json(os.path.join(STATE_DIR, "stopped.json"))
    s["queued"] = len(pending_requests())
    s["history"] = read_history(8)
    s["readiness"] = readiness()
    s["validator"] = validator_state(s)
    s["host"] = host_report()
    s["health"] = health(s)
    with _cache_lock:
        _cache.update(at=time.time(), data=s)
    return s


def sync_phase(el):
    """Where go-pulse is in its sync, in words the page can use.

    synced    eth_syncing is false
    starting  no target yet (waiting for the beacon node / downloading headers)
    blocks    downloading blocks (current < highest)
    state     all blocks in, finishing the state download and healing (final step);
              current can briefly read above highest here, which is normal
    """
    if not el.get("up"):
        return "down"
    if not el.get("syncing"):
        return "synced"
    if not el.get("highest"):
        return "starting"
    if el.get("current", 0) < el["highest"]:
        return "blocks"
    return "state"


PHASE_TEXT = {
    "starting": "syncing (waiting for the chain head)",
    "state": "syncing (blocks done, healing state: final step)",
}


def health(s):
    """(level, headline) for the banner: green / yellow / red."""
    el, cl, disk, helper = s["el"], s["cl"], s.get("disk"), s.get("helper") or {}
    problems, warnings = [], []
    if s.get("stopped"):
        return ("red", f"Node stopped on purpose ({fmt_ago(s['stopped'].get('at'))}). "
                       "It stays down until you press Start node.")
    v = s.get("validator") or {}
    vm = v.get("metrics") or {}
    if v.get("state") == "stopped":
        problems.append("validator switched on but not running (it's missing attestations)")
    if vm.get("refusals"):
        problems.append("validator slashing protection refused to sign")
    if vm.get("status") is not None and 4 <= vm["status"] <= 6:
        problems.append(f"validator is {VALIDATOR_STATUS.get(int(vm['status']), '?').lower()}")
    if v.get("state") == "running" and vm.get("status") == 3 and (vm.get("lag_slots") or 0) > 128:
        problems.append("validator is missing attestations")
    if v.get("state") == "running":
        # With several keys the combined numbers hide one key falling behind: check each.
        for r in v.get("key_rows") or []:
            if r["status_text"] == "Active" and (r["lag_slots"] or 0) > 128:
                name = f"#{r['index']}" if r.get("index") is not None else r["short"]
                problems.append(f"validator {name} is missing attestations")
    if (v.get("proposals") or {}).get("bad_recipient"):
        problems.append("a block the validator proposed paid a different fee recipient")
    if not el.get("up"):
        problems.append("go-pulse is not answering")
    if not cl.get("up"):
        problems.append("Prysm is not answering")
    containers = helper.get("containers", {})
    for name in ("pulse-geth", "pulse-beacon"):
        c = containers.get(name)
        if c and not c.get("running"):
            problems.append(f"{name} is {c.get('status')}")
    if disk and disk["used_pct"] >= 90:
        problems.append(f"chain disk {disk['used_pct']:.0f}% full")
    if el.get("up") and el.get("syncing"):
        phase = el.get("phase") or sync_phase(el)
        warnings.append(PHASE_TEXT.get(phase, f"syncing ({el.get('percent', 0):.1f}% of blocks)"))
    if el.get("up") and el.get("peers", 0) < 5:
        warnings.append("few go-pulse peers")
    if cl.get("up") and cl.get("peers", 0) < 5:
        warnings.append("few Prysm peers")
    if cl.get("up") and cl.get("el_offline") and el.get("up") and not el.get("syncing"):
        warnings.append("Prysm reports go-pulse offline")
    if disk and 85 <= disk["used_pct"] < 90:
        warnings.append(f"chain disk {disk['used_pct']:.0f}% full")
    if helper.get("repo", {}).get("behind"):
        warnings.append("update available")
    if not helper:
        warnings.append("node-control helper not reporting")
    if problems:
        return ("red", "; ".join(problems))
    if warnings:
        return ("yellow", "; ".join(warnings))
    return ("green", "Synced and healthy")


def action_blocked(name, s):
    if s.get("running") or s.get("queued"):
        return "Another action is still running. Wait for it to finish."
    if not s.get("helper"):
        return "The node-control helper isn't reporting, so nothing would carry this out. Check ./control/status.sh."
    repo = s["helper"].get("repo", {})
    if s.get("stopped") and name not in WHILE_STOPPED:
        return "The node is stopped on purpose. Press Start node first."
    if name == "stop-node" and s.get("stopped"):
        return "The node is already stopped."
    if name in ("stop-validator", "start-validator", "restart-validator"):
        v = s.get("validator") or {}
        if not v.get("enabled") or not v.get("exists"):
            return "The validator isn't switched on. Switching it on is done over SSH: sudo ./validator/enable.sh"
        if name == "stop-validator" and not v.get("running"):
            return "The validator is already stopped."
        if name == "start-validator" and v.get("running"):
            return "The validator is already running."
        if name == "restart-validator" and not v.get("running"):
            return "The validator is stopped. Press Start the validator instead."
        if name == "restart-validator" and not v.get("restart_ready"):
            return "The validator restart isn't installed yet. Run ./control/install.sh once over SSH."
    if name in ("mev-on", "mev-off"):
        m = s["helper"].get("mev")
        if m is None:
            return "The node-control helper doesn't report MEV-Boost yet. Apply update first."
        if not m.get("switch_ready"):
            return "The MEV-Boost switch isn't installed yet. Run ./control/install.sh once over SSH."
        fully_on = m.get("enabled") and m.get("running") and m.get("beacon_uses") and m.get("validator_builder")
        if name == "mev-on" and fully_on:
            return "MEV-Boost is already on."
        if name == "mev-off" and not (m.get("enabled") or m.get("running") or m.get("beacon_uses") or m.get("validator_builder")):
            return "MEV-Boost is already off."
    if name == "apply-update":
        if not repo.get("behind"):
            return "Already up to date. Use Check for updates first."
        if not repo.get("can_apply"):
            return "Can't apply: " + "; ".join(repo.get("blocked_reasons") or ["unknown reason"])
    if name == "rollback" and not repo.get("rollback_to"):
        return "There is no update to roll back."
    return None


def submit_request(name, ip):
    rid = uuid.uuid4().hex[:16]
    req = {"id": rid, "action": name, "by": f"web ({ip})",
           "requested_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = os.path.join(REQ_DIR, f".{rid}.tmp")
    final = os.path.join(REQ_DIR, f"{int(time.time())}-{rid}.json")
    old = os.umask(0o007)
    try:
        with open(tmp, "w") as fh:
            json.dump(req, fh)
    finally:
        os.umask(old)
    os.replace(tmp, final)
    with _cache_lock:
        _cache["data"] = None
    return rid


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit in ("GB", "TB") else f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_num(n):
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "—"


def fmt_day(epoch):
    """Unix seconds -> YYYY-MM-DD (in ZONE), or "—"."""
    try:
        return datetime.fromtimestamp(float(epoch), ZONE).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"


def fmt_pls(wei):
    """Wei -> PLS for people: 1,234.56 / 0.0123 / 0."""
    try:
        pls = int(wei) / 10**18
    except (TypeError, ValueError):
        return "—"
    if pls == 0:
        return "0"
    if pls >= 1:
        return f"{pls:,.2f}"
    text = f"{pls:.6f}".rstrip("0").rstrip(".")
    return "<0.000001" if text == "0" else text


def fmt_time(epoch):
    """Unix seconds -> "2026-12-04 12:12 EST" (in ZONE), or "—"."""
    try:
        return datetime.fromtimestamp(float(epoch), ZONE).strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"


def _parse_iso(iso):
    """ISO time from the helper (UTC, maybe without an offset) -> aware datetime in ZONE, or None."""
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(ZONE)


def fmt_stamp(iso):
    """ISO time -> "2026-12-04 12:12:05 EST"; unparseable text is shown as it is."""
    if not iso:
        return "—"
    t = _parse_iso(iso)
    return t.strftime("%Y-%m-%d %H:%M:%S %Z") if t else iso


def fmt_clock(iso):
    """ISO time -> "12:12:05 EST" (time of day only)."""
    if not iso:
        return "—"
    t = _parse_iso(iso)
    return t.strftime("%H:%M:%S %Z") if t else iso


def fmt_until(epoch, now=None):
    """Unix seconds in the near future -> "21:40 · in 2 h 4 min" (in ZONE; date added if not
    today), or "due now" once it has passed."""
    try:
        epoch = float(epoch)
        when = datetime.fromtimestamp(epoch, ZONE)
    except (TypeError, ValueError, OverflowError, OSError):
        return "—"
    now = time.time() if now is None else now
    secs = int(epoch - now)
    if secs <= 0:
        return "due now"
    today = datetime.fromtimestamp(now, ZONE).date()
    clock = when.strftime("%H:%M") if when.date() == today else when.strftime("%m-%d %H:%M")
    h, m = secs // 3600, (secs % 3600) // 60
    left = f"{h} h {m} min" if h else (f"{m} min" if m else "under a minute")
    return f"{clock} · in {left}"


def fmt_ago(iso):
    if not iso:
        return "—"
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    secs = int((datetime.now(timezone.utc) - t).total_seconds())
    if secs < 0 or t.year < 2000:
        return "—"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if secs >= size:
            return f"{secs // size} {unit} ago"
    return f"{secs} s ago"


app = create_app()
