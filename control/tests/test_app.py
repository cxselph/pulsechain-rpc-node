"""Control page web app: auth, CSRF, rate limit, actions -> request files."""
import json
import os
import re
import stat
import sys
import tempfile
import time
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))

import control  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

PASSWORD = "correct horse battery staple"
BASE = "https://rpc.home.example.com"


def fake_status(**over):
    s = {
        "now": "2026-10-17T20:00:00+00:00",
        "el": {"up": True, "syncing": True, "current": 100, "highest": 200, "peers": 30, "percent": 50.0, "phase": "blocks"},
        "cl": {"up": True, "syncing": False, "el_offline": True, "head_slot": 7, "distance": 0, "peers": 20},
        "disk": {"total": 2_500_000_000_000, "free": 2_000_000_000_000, "used_pct": 20.0},
        "helper": {"repo": {"behind": 0, "can_apply": False, "pins": {"geth": "v3.3.0", "beacon": "v2.3.0"},
                            "head_short": "abc1234", "rollback_to": None, "blocked_reasons": []},
                   "containers": {"pulse-geth": {"running": True, "status": "running"}}, "system": {}},
        "running": None, "queued": 0, "history": [],
        "readiness": {"ready": 0.0, "synced": 0.0, "peers_ok": 1.0, "clock_ok": 1.0, "clean_days": 0.0, "clean_since": 1_764_000_000.0, "ready_pct": 99.2,
                      "uptime_pct": 99.9, "downtime_min": 12.0, "outages": 1.0, "history_days": 3.5, "inbound_avg": 4.2},
    }
    for k, v in over.items():
        s[k] = v
    if "validator" not in over:
        s["validator"] = control.validator_state(s)
    s["health"] = control.health(s)
    return s


def with_validator(enabled=True, running=True, started_at="2026-10-17T10:00:00.123456789Z", mev=None, keys=None, **metrics):
    """fake_status with the helper reporting a validator (and Prometheus answering with metrics)."""
    control.validator_metrics = lambda: dict(metrics)
    control.validator_key_rows = lambda: [dict(k) for k in (keys or [])]
    helper = fake_status()["helper"]
    helper["validator"] = {"enabled": enabled, "since": "2026-10-17T09:00:00Z" if enabled else None,
                           "fee_recipient": "0x000000000000000000000000000000000000dEaD"}
    helper["containers"]["pulse-validator"] = ({"running": running, "status": "running" if running else "exited",
                                                "started_at": started_at} if enabled else
                                               {"running": False, "status": "not installed"})
    if mev is not None:
        helper["mev"] = mev
    return fake_status(helper=helper)


def swap_log(pool, log_index, token0_in):
    """A Uniswap-V2 Swap event: 10 of one token in, 9 of the other out."""
    amounts = (10, 0, 0, 9) if token0_in else (0, 10, 9, 0)
    return {"address": pool, "logIndex": hex(log_index), "topics": [
        "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822", "0x" + "00" * 32, "0x" + "00" * 32],
        "data": "0x" + "".join(f"{a:064x}" for a in amounts)}


VALIDATOR_TARGET = "avg_over_time(validator_correctly_voted_target[24h])"


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state"); os.makedirs(os.path.join(self.state, "logs"))
        self.req = os.path.join(self.tmp, "requests"); os.makedirs(self.req)
        control.STATE_DIR, control.REQ_DIR = self.state, self.req
        self._orig_report = control.HOST_REPORT
        control.HOST_REPORT = os.path.join(self.tmp, "no-report.txt")
        self.status = fake_status()
        self._orig = control.collect_status
        self._orig_vm = control.validator_metrics
        self._orig_keys = control.validator_key_rows
        control.collect_status = lambda: self.status
        self.app = control.create_app({
            "TESTING": True, "SECRET_KEY": "test-secret",
            "PASSWORD_HASH": generate_password_hash(PASSWORD), "TRUSTED_HOSTS": ["rpc.home.example.com"],
        })
        self.c = self.app.test_client()

    def tearDown(self):
        control.collect_status = self._orig
        control.validator_metrics = self._orig_vm
        control.validator_key_rows = self._orig_keys
        control.HOST_REPORT = self._orig_report

    def csrf(self, path="/login"):
        html = self.c.get(path, base_url=BASE).get_data(as_text=True)
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def login(self, pw=PASSWORD):
        return self.c.post("/login", base_url=BASE, data={"csrf": self.csrf(), "password": pw})

    def requests(self):
        return [f for f in os.listdir(self.req) if f.endswith(".json")]

    # --- auth -----------------------------------------------------------------
    def test_pages_require_login(self):
        r = self.c.get("/", base_url=BASE)
        self.assertEqual(r.status_code, 302); self.assertIn("/login", r.location)
        self.assertEqual(self.c.get("/api/status", base_url=BASE).status_code, 401)
        self.assertEqual(self.c.get("/fragment/status", base_url=BASE).status_code, 401)
        self.assertEqual(self.c.get("/fragment/proposals", base_url=BASE).status_code, 401)

    def test_home_screen_files_are_public(self):
        for path, ctype in (("/favicon.ico", "image/vnd.microsoft.icon"),
                            ("/apple-touch-icon.png", "image/png"), ("/icon-512.png", "image/png"),
                            ("/manifest.webmanifest", "application/manifest+json"),
                            ("/static/favicon.svg", "image/svg+xml"), ("/static/favicon-32.png", "image/png")):
            r = self.c.get(path, base_url=BASE)  # signed out
            self.assertEqual(r.status_code, 200, path); self.assertEqual(r.mimetype, ctype, path)
        m = json.loads(self.c.get("/manifest.webmanifest", base_url=BASE).get_data(as_text=True))
        self.assertEqual(m["display"], "standalone"); self.assertLessEqual(len(m["short_name"]), 12)
        # Only those exact files: pages and data still need sign-in.
        self.assertEqual(self.c.get("/", base_url=BASE).status_code, 302)
        self.assertEqual(self.c.get("/api/status", base_url=BASE).status_code, 401)
        self.assertEqual(self.c.get("/app.css", base_url=BASE).status_code, 404)  # nothing else at the root
        login = self.c.get("/login", base_url=BASE).get_data(as_text=True)  # iOS may add it from the sign-in page
        self.assertIn('rel="apple-touch-icon"', login); self.assertIn('rel="manifest"', login)

    def test_login_post_needs_csrf(self):
        r = self.c.post("/login", base_url=BASE, data={"password": PASSWORD})
        self.assertEqual(r.status_code, 400)

    def test_wrong_then_right_password_and_cookie_flags(self):
        self.assertEqual(self.login("nope").status_code, 401)
        r = self.login()
        self.assertEqual(r.status_code, 302)
        cookie = [h for h in r.headers.getlist("Set-Cookie") if h.startswith("__Host-control=")][-1]
        for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertEqual(self.c.get("/", base_url=BASE).status_code, 200)

    def test_rate_limit_blocks_even_the_right_password(self):
        for _ in range(control.LOGIN_MAX_PER_IP):
            self.assertEqual(self.login("wrong").status_code, 401)
        self.assertEqual(self.login().status_code, 429)

    def test_no_password_configured(self):
        self.app.config["PASSWORD_HASH"] = ""
        r = self.login()
        self.assertEqual(r.status_code, 401)
        self.assertIn("set-password.sh", r.get_data(as_text=True))

    def test_untrusted_host_rejected(self):
        self.assertEqual(self.c.get("/login", base_url="https://evil.example").status_code, 400)

    def test_logout_needs_csrf(self):
        self.login()
        self.assertEqual(self.c.post("/logout", base_url=BASE).status_code, 400)

    def test_security_headers(self):
        r = self.c.get("/login", base_url=BASE)
        self.assertIn("script-src 'self'", r.headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["Cache-Control"], "no-store")

    # --- dashboard + actions ---------------------------------------------------
    def test_dashboard_renders_status(self):
        self.login()
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Downloading blocks", html); self.assertIn("v3.3.0", html); self.assertIn("Attention", html)
        self.assertNotIn("style=", html)  # CSP forbids inline styles
        self.assertIn("Restart go-pulse", html); self.assertNotIn(">Apply update<", html)

    def test_action_needs_confirmation_then_writes_one_request(self):
        self.login()
        tok = self.csrf("/")
        r = self.c.post("/action/restart-geth", base_url=BASE, data={"csrf": tok})
        self.assertEqual(r.status_code, 200); self.assertIn("Restart go-pulse?", r.get_data(as_text=True))
        self.assertEqual(self.requests(), [])
        r = self.c.post("/action/restart-geth", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(r.status_code, 302)
        files = self.requests(); self.assertEqual(len(files), 1)
        path = os.path.join(self.req, files[0])
        with open(path) as fh:
            req = json.load(fh)
        self.assertEqual(req["action"], "restart-geth"); self.assertRegex(req["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode) & 0o007, 0)  # not world-readable
        # A second action while one is queued is refused.
        self.status = fake_status(queued=1)
        self.c.post("/action/restart-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(len(self.requests()), 1)
        self.assertIn("still running", self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_stop_needs_password_start_does_not(self):
        self.login()
        tok = self.csrf("/")
        self.assertIn("Stop the node", self.c.get("/", base_url=BASE).get_data(as_text=True))
        html = self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertIn('name="password"', html)                           # confirm screen asks for it
        r = self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(r.status_code, 401); self.assertEqual(self.requests(), [])
        r = self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": "nope"})
        self.assertEqual(r.status_code, 401); self.assertIn("Wrong password", r.get_data(as_text=True))
        self.assertEqual(self.requests(), [])
        r = self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": PASSWORD})
        self.assertEqual(r.status_code, 302); self.assertEqual(len(self.requests()), 1)
        for f in self.requests():
            os.remove(os.path.join(self.req, f))
        # Start: confirm screen without a password field, then straight through.
        self.status = fake_status(stopped={"at": "2026-10-17T19:00:00+00:00"})
        html = self.c.post("/action/start-node", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertNotIn('name="password"', html)
        r = self.c.post("/action/start-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(r.status_code, 302); self.assertEqual(len(self.requests()), 1)

    def test_stop_password_counts_toward_lockout(self):
        self.login()
        tok = self.csrf("/")
        for _ in range(control.LOGIN_MAX_PER_IP):
            self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": "x"})
        r = self.c.post("/action/stop-node", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": PASSWORD})
        self.assertEqual(r.status_code, 429); self.assertEqual(self.requests(), [])

    def test_stopped_banner_and_buttons(self):
        self.login()
        self.status = fake_status(stopped={"at": "2026-10-17T19:00:00+00:00"})
        self.assertEqual(self.status["health"][0], "red")
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("stopped on purpose", html); self.assertIn("Start the node", html)
        self.assertNotIn("Stop the node", html); self.assertNotIn("Restart go-pulse", html)
        tok = self.csrf("/")
        self.c.post("/action/restart-geth", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(self.requests(), [])                            # refused while stopped
        # Stopped over SSH (no stopped.json): Start is offered, Stop isn't.
        st = fake_status(); st["helper"]["containers"] = {"pulse-geth": {"running": False, "status": "not installed"},
                                                           "pulse-beacon": {"running": False, "status": "not installed"}}
        self.status = st
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Start the node", html); self.assertNotIn("Stop the node", html)

    # --- on-chain key check -------------------------------------------------------
    PK = "0x" + "ab" * 48
    ADDR = "0xea4225FC2DfC4c51B351bFdfAD2E1Dc9Fe64894d"

    @staticmethod
    def deposit_log(pubkey, address, amount_gwei=32_000_000 * 10**9, index=7, block=1000):
        """An ABI-encoded DepositEvent, as eth_getLogs returns it."""
        wc = bytes.fromhex("01" + "00" * 11 + address[2:].lower())
        fields = [bytes.fromhex(pubkey[2:]), wc, amount_gwei.to_bytes(8, "little"), b"\x11" * 96, index.to_bytes(8, "little")]
        head, tail = b"", b""
        for f in fields:
            head += (5 * 32 + len(tail)).to_bytes(32, "big")
            tail += len(f).to_bytes(32, "big") + f + b"\x00" * (-len(f) % 32)
        return {"data": "0x" + (head + tail).hex(), "blockNumber": hex(block), "transactionHash": "0x" + "cd" * 32}

    def fake_chain(self, beacon=None, logs=(), beacon_fail=False, rpc_fail=False):
        """Point the check at canned answers instead of the node."""
        seen = {}
        orig_get, orig_rpc = control._get_json, control._rpc

        def get_json(url, timeout=3):
            seen["beacon_url"] = url
            if beacon_fail:
                raise OSError("connection refused")
            if beacon == 404:
                raise control.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return {"data": [beacon] if beacon else []}

        def rpc(method, params, timeout=15):
            if rpc_fail:
                raise OSError("rpc down")
            if method == "eth_blockNumber":
                return hex(100_000)
            seen["logs_filter"] = params[0]
            return list(logs)
        control._get_json, control._rpc = get_json, rpc
        self.addCleanup(setattr, control, "_get_json", orig_get)
        self.addCleanup(setattr, control, "_rpc", orig_rpc)
        return seen

    def beacon_entry(self, status="active_ongoing", address=None, slashed=False):
        wc = "0x01" + "00" * 11 + (address or self.ADDR)[2:].lower()
        return {"index": "4242", "status": status, "balance": "32000001000000000",
                "validator": {"pubkey": self.PK, "withdrawal_credentials": wc, "effective_balance": "32000000000000000",
                              "slashed": slashed, "activation_eligibility_epoch": "10", "activation_epoch": "12",
                              "exit_epoch": "18446744073709551615"}}

    def test_parse_deposit_log_and_withdrawal_target(self):
        d = control.parse_deposit_log(self.deposit_log(self.PK, self.ADDR)["data"])
        self.assertEqual(d["pubkey"], self.PK)
        self.assertEqual(d["amount_gwei"], 32_000_000 * 10**9); self.assertEqual(d["index"], 7)
        self.assertEqual(control.withdrawal_target(d["withdrawal_credentials"]),
                         ("0x01 (execution address)", self.ADDR.lower()))
        self.assertIsNone(control.withdrawal_target("0x00" + "11" * 31)[1])

    def test_check_no_deposit_yet(self):
        seen = self.fake_chain(beacon=None, logs=[self.deposit_log("0x" + "cd" * 48, self.ADDR)])  # someone else's key
        r = control.chain_check(self.PK, self.ADDR)
        self.assertEqual(r["verdict"][:2], ("green", "No deposit for this key yet"))
        self.assertIsNone(r["beacon"]); self.assertEqual(r["recent"], [])
        self.assertIn("?id=" + self.PK, seen["beacon_url"])
        f = seen["logs_filter"]
        self.assertEqual(f["address"], control.DEPOSIT_CONTRACT); self.assertEqual(f["topics"], [control.DEPOSIT_EVENT_TOPIC])
        self.assertEqual(int(f["fromBlock"], 16), 100_000 - control.DEPOSIT_SCAN_BLOCKS)
        self.fake_chain(beacon=404)  # Prysm may answer 404 for an unknown key
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][0], "green")

    def test_check_front_run_deposit_is_red(self):
        self.fake_chain(logs=[self.deposit_log(self.PK, "0x" + "66" * 20)])
        r = control.chain_check(self.PK, self.ADDR)
        self.assertEqual(r["verdict"][:2], ("red", "Withdrawal credentials don't match your address"))
        self.assertIs(r["recent"][0]["withdrawal"]["matches"], False)

    def test_check_own_deposit_pending_then_active(self):
        self.fake_chain(logs=[self.deposit_log(self.PK, self.ADDR)])
        r = control.chain_check(self.PK, self.ADDR)
        self.assertEqual(r["verdict"][:2], ("yellow", "Deposit seen, not processed yet"))
        self.assertIs(r["recent"][0]["withdrawal"]["matches"], True)
        self.fake_chain(beacon=self.beacon_entry("pending_queued"))
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][:2], ("green", "On chain: Pending"))
        self.fake_chain(beacon=self.beacon_entry("active_ongoing"))
        r = control.chain_check(self.PK, self.ADDR.lower())
        self.assertEqual(r["verdict"][:2], ("green", "On chain: Active"))
        self.assertEqual(r["beacon"]["index"], "4242"); self.assertIs(r["beacon"]["withdrawal"]["matches"], True)
        self.fake_chain(beacon=self.beacon_entry("active_ongoing", address="0x" + "66" * 20))
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][0], "red")
        self.fake_chain(beacon=self.beacon_entry("active_slashed", slashed=True))
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][0], "red")

    def test_check_errors_are_yellow_not_green(self):
        self.fake_chain(beacon_fail=True)
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][:2], ("yellow", "Couldn't check the beacon state"))
        self.fake_chain(rpc_fail=True)
        self.assertEqual(control.chain_check(self.PK, self.ADDR)["verdict"][0], "yellow")

    def test_check_without_expected_address_does_not_compare(self):
        self.fake_chain(beacon=self.beacon_entry("active_ongoing", address="0x" + "66" * 20))
        r = control.chain_check(self.PK, "")
        self.assertEqual(r["verdict"][:2], ("green", "On chain: Active")); self.assertIsNone(r["beacon"]["withdrawal"]["matches"])

    def test_check_page(self):
        self.assertEqual(self.c.get("/validator/check", base_url=BASE).status_code, 302)  # signed out
        self.login()
        self.fake_chain(beacon=self.beacon_entry("pending_initialized"))
        orig = (control.CHECK_PUBKEYS, control.CHECK_ADDRESS)
        self.addCleanup(lambda: setattr(control, "CHECK_PUBKEYS", orig[0]) or setattr(control, "CHECK_ADDRESS", orig[1]))
        control.CHECK_PUBKEYS, control.CHECK_ADDRESS = [self.PK], self.ADDR
        html = self.c.get("/validator/check?mode=status", base_url=BASE).get_data(as_text=True)
        for text in ("Validator status on chain", "On chain: Pending", self.PK, "pending_initialized", "4242",
                     "32,000,001 PLS", self.ADDR.lower(), "matches", "control/.env"):
            self.assertIn(text, html)
        html = self.c.get("/validator/check", base_url=BASE).get_data(as_text=True)
        self.assertIn("Deposits for the validator key", html)
        r = self.c.get("/validator/check?pubkey=0x1234", base_url=BASE)
        self.assertEqual(r.status_code, 400); self.assertIn("isn&#39;t a validator public key", r.get_data(as_text=True))
        other = "cd" * 48  # pasted without 0x
        self.fake_chain(beacon=None)
        html = self.c.get(f"/validator/check?pubkey={other}", base_url=BASE).get_data(as_text=True)
        self.assertIn("0x" + other, html); self.assertIn("No deposit for this key yet", html)
        control.CHECK_PUBKEYS = []
        html = self.c.get("/validator/check", base_url=BASE).get_data(as_text=True)
        self.assertIn("No validator key to check", html)

    def test_check_buttons_on_validator_card(self):
        self.login()
        self.status = with_validator(enabled=False)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Check deposits", html); self.assertIn("Check status &amp; withdrawal", html)
        self.assertIn('href="/validator/check?mode=status"', html)
        self.status = with_validator(status=3.0)
        self.assertIn("Check deposits", self.c.get("/", base_url=BASE).get_data(as_text=True))

    # --- validator card ----------------------------------------------------------
    def test_no_validator_card_without_helper_report(self):
        self.login()
        self.assertNotIn('id="validator"', self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_validator_switched_off(self):
        self.login()
        self.status = with_validator(enabled=False)
        self.assertEqual(self.status["validator"]["state"], "off")
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Switched off", html); self.assertIn("sudo ./validator/enable.sh", html)
        self.assertNotIn("Stop the validator", html); self.assertNotIn("Start the validator", html)
        self.assertNotIn("validator", self.status["health"][1])
        tok = self.csrf("/")
        r = self.c.post("/action/start-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(r.status_code, 302); self.assertEqual(self.requests(), [])
        self.assertIn("isn&#39;t switched on", self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_validator_attesting_and_stop_needs_password(self):
        self.login()
        self.status = with_validator(status=3.0, balance=32000123.4, lag_slots=12.0, refusals=0.0,
                                     target_24h=0.991, attested_24h=270.0)
        v = self.status["validator"]
        self.assertEqual((v["state"], v["status_text"]), ("running", "Active"))
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        for text in ("Attesting", "32,000,123 PLS", "12 slots ago", "99.1%", "270 attestations",
                     "0x000000000000000000000000000000000000dEaD", "Stop the validator"):
            self.assertIn(text, html)
        self.assertNotIn("Start the validator", html)

    def key_row(self, pk_char, index, status, balance, lag, target):
        pk = "0x" + pk_char * 96
        return {"pubkey": pk, "short": pk[:8] + "…" + pk[-4:], "index": index, "status": status,
                "status_text": control.VALIDATOR_STATUS.get(int(status)) if status is not None else None,
                "balance": balance, "lag_slots": lag, "target_24h": target}

    def test_one_key_keeps_the_single_layout(self):
        self.login()
        self.status = with_validator(status=3.0, balance=32000123.4, lag_slots=2.0,
                                     keys=[self.key_row("a", 115174, 3.0, 32000123.4, 2.0, 1.0)])
        self.assertEqual(self.status["validator"]["key_rows"], [])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Attesting", html); self.assertNotIn("table class=\"list keys\"", html)

    def test_two_keys_one_pending(self):
        self.login()
        rows = [self.key_row("a", 115174, 3.0, 32000161.0, 3.0, 0.998), self.key_row("b", None, 1.0, None, None, None)]
        self.status = with_validator(status=3.0, balance=32000161.0, lag_slots=3.0, attested_24h=270.0, keys=rows)
        v = self.status["validator"]
        self.assertEqual(v["keys_summary"], "1 attesting · 1 deposited")
        self.assertFalse(v["keys_all_active"])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        for text in ("2 validators · 1 attesting · 1 deposited", "#115174", "Deposited", "32,000,161", "3 slots ago",
                     "99.8%", "0xbbbbbb…bbbb", "mode=status&amp;pubkey=0x" + "b" * 96, "270 attestations (24 h, all keys)"):
            self.assertIn(text, html)
        self.assertNotIn("missing attestations", self.status["health"][1])  # a pending key is no problem

    def test_two_keys_one_behind_is_flagged(self):
        self.login()
        rows = [self.key_row("a", 115174, 3.0, 32000161.0, 2.0, 1.0), self.key_row("b", 120001, 3.0, 31999990.0, 300.0, 0.4)]
        self.status = with_validator(status=3.0, balance=64000151.0, lag_slots=2.0, keys=rows)
        self.assertEqual(self.status["validator"]["keys_summary"], "2 attesting")
        self.assertIn("validator #120001 is missing attestations", self.status["health"][1])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("300 slots ago", html)

    def test_key_rows_from_prometheus(self):
        a, b = "0x" + "a" * 96, "0x" + "b" * 96
        series = {"validator_statuses": {a: 3.0, b: 1.0}, "validator_balance": {a: 32000161.0, b: 0.0},
                  "validator_last_attested_slot": {a: 995.0}, VALIDATOR_TARGET: {a: 1.0}}
        orig = (control.prom_by_pubkey, control.prom_scalar, control.CHECK_PUBKEYS)
        try:
            control.prom_by_pubkey = lambda expr: series.get(expr, {})
            control.prom_scalar = lambda expr: 1000.0
            control.CHECK_PUBKEYS = [b, a]
            control._validator_keys_cache.update(at=0.0, data=None)
            with open(os.path.join(self.state, "earnings.json"), "w") as fh:
                json.dump({"validators": {a: {"index": 115174, "activation_epoch": 352107}}}, fh)
            rows = self._orig_keys()
        finally:
            control.prom_by_pubkey, control.prom_scalar, control.CHECK_PUBKEYS = orig
            control._validator_keys_cache.update(at=0.0, data=None)
        self.assertEqual([r["pubkey"] for r in rows], [b, a])  # VALIDATOR_PUBKEYS order
        self.assertEqual((rows[1]["index"], rows[1]["status_text"], rows[1]["lag_slots"]), (115174, "Active", 5.0))
        self.assertEqual((rows[0]["index"], rows[0]["status_text"], rows[0]["balance"], rows[0]["lag_slots"]), (None, "Deposited", None, None))

    def test_last_attestation_wording(self):
        self.login()
        for lag, text in ((0.0, "this slot"), (1.0, "1 slot ago"), (3.0, "3 slots ago")):
            self.status = with_validator(status=3.0, lag_slots=lag)
            html = self.c.get("/", base_url=BASE).get_data(as_text=True)
            self.assertIn(text, html, lag)
        tok = self.csrf("/")
        html = self.c.post("/action/stop-validator", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertIn('name="password"', html); self.assertIn("not an exit", html)
        r = self.c.post("/action/stop-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": "no"})
        self.assertEqual(r.status_code, 401); self.assertEqual(self.requests(), [])
        r = self.c.post("/action/stop-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": PASSWORD})
        self.assertEqual(r.status_code, 302); self.assertEqual(len(self.requests()), 1)
        with open(os.path.join(self.req, self.requests()[0])) as fh:
            self.assertEqual(json.load(fh)["action"], "stop-validator")

    def test_restart_validator_button(self):
        self.login()
        page = lambda: self.c.get("/", base_url=BASE).get_data(as_text=True)  # noqa: E731
        button = r'<button (disabled)?\s*>Restart the validator</button>'
        # Root script not installed (or too old): greyed out, says how, and refused.
        self.status = with_validator(status=3.0)
        html = page(); self.assertEqual(re.search(button, html).group(1), "disabled")
        self.assertIn("Restart needs a one-time", html)
        self.assertIn("isn't installed", control.action_blocked("restart-validator", self.status))
        self.status["validator"]["restart_ready"] = True
        html = page(); self.assertIsNone(re.search(button, html).group(1))
        self.assertNotIn("Restart needs a one-time", html); self.assertIn("Stop the validator", html)
        self.assertIsNone(control.action_blocked("restart-validator", self.status))
        tok = self.csrf("/")
        html = self.c.post("/action/restart-validator", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertIn('name="password"', html); self.assertIn("Yes, restart the validator", html)
        r = self.c.post("/action/restart-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": "no"})
        self.assertEqual(r.status_code, 401); self.assertEqual(self.requests(), [])
        r = self.c.post("/action/restart-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": PASSWORD})
        self.assertEqual(r.status_code, 302)
        with open(os.path.join(self.req, self.requests()[0])) as fh:
            self.assertEqual(json.load(fh)["action"], "restart-validator")
        # Stopped: Start only.
        self.status = with_validator(running=False)
        self.status["validator"]["restart_ready"] = True
        self.assertNotIn("/action/restart-validator", page())
        self.assertIn("Press Start", control.action_blocked("restart-validator", self.status))

    def test_validator_timing(self):
        ours, other = "0x" + "a" * 96, "0x" + "b" * 96
        genesis, epoch = 1_000_000, 100  # 10 s slots, 32 per epoch
        t0 = genesis + epoch * 320
        duties, asked, lag, syncing = {}, [], [0], [False]

        def beacon(url, timeout=3):
            asked.append(url)
            if url.endswith("/config/spec"):
                return {"data": {"SECONDS_PER_SLOT": "10", "SLOTS_PER_EPOCH": "32"}}
            if url.endswith("/beacon/genesis"):
                return {"data": {"genesis_time": str(genesis)}}
            if url.endswith("/node/syncing"):
                return {"data": {"head_slot": str((clock[0] - genesis) // 10 - lag[0]), "is_syncing": syncing[0]}}
            return {"data": [{"pubkey": pk, "validator_index": i, "slot": str(s)}
                             for pk, i, s in duties.get(int(url.rsplit("/", 1)[1]), [])]}
        orig = (control._get_json, control.CHECK_PUBKEYS, control.validator_key_rows)
        clock = [t0]

        def ask(at, fresh=True):
            clock[0] = at
            if fresh:
                control._timing_cache["duties"] = None
            return control.validator_timing(at)
        try:
            control._get_json, control.CHECK_PUBKEYS = beacon, [ours]
            control.validator_key_rows = lambda: []
            control._timing_cache.update(spec=None, duties=None)
            duties[100] = [(other, "7", 3205)]  # someone else's block doesn't count
            r = ask(t0 + 5); self.assertEqual(r["state"], "good"); self.assertIn("at least 10 minutes", r["text"])
            self.assertEqual(r["seconds"], 315)  # to the next epoch
            self.assertEqual(ask(t0 + 59)["state"], "good")
            r = ask(t0 + 190); self.assertEqual(r["state"], "wait"); self.assertIn("in 2 min 10 s", r["text"])
            self.assertEqual(r["seconds"], 130)
            # Ours in the next epoch: due, even right after an epoch starts.
            duties[101] = [(ours, "115174", 3240)]
            r = ask(t0 + 5); self.assertEqual(r["state"], "due")
            self.assertIn("for #115174, in 6 min 35 s", r["text"]); self.assertEqual(r["seconds"], 395)  # to the block
            self.assertEqual(ask(t0 + 405)["seconds"], 0)
            # Still due during its slot and the one after, then over.
            self.assertIn("right now", ask(t0 + 400)["text"]); self.assertEqual(ask(t0 + 419)["state"], "due")
            self.assertEqual(ask(t0 + 420)["state"], "wait")
            # A key only the client reports counts too.
            control.CHECK_PUBKEYS, control.validator_key_rows = [], lambda: [{"pubkey": ours}]
            self.assertEqual(ask(t0 + 5)["state"], "due")
            # Duties are kept a few seconds, but never into the next epoch.
            duties.clear(); ask(t0 + 315); n = len([u for u in asked if "duties" in u])
            ask(t0 + 318, fresh=False); self.assertEqual(len([u for u in asked if "duties" in u]), n)
            duties[102] = [(ours, "115174", 3270)]
            self.assertEqual(ask(t0 + 321, fresh=False)["state"], "due")
            # Anything doubtful is "unknown", never "good".
            duties.clear(); lag[0] = 9
            self.assertIn("catching up", ask(t0 + 5)["text"]); self.assertIsNone(ask(t0 + 5)["seconds"])
            lag[0], syncing[0] = 0, True
            self.assertEqual(ask(t0 + 5)["state"], "unknown")
            control._get_json = lambda url, timeout=3: (_ for _ in ()).throw(OSError("down"))
            r = ask(t0 + 5); self.assertEqual(r["state"], "unknown"); self.assertIn("isn't answering", r["text"])
            control.validator_key_rows = lambda: []
            self.assertIn("VALIDATOR_PUBKEYS", ask(t0 + 5)["text"])
        finally:
            control._get_json, control.CHECK_PUBKEYS, control.validator_key_rows = orig
            control._timing_cache.update(spec=None, duties=None)

    def test_timing_line_on_confirm_screens(self):
        self.assertEqual(self.c.get("/api/validator-timing", base_url=BASE).status_code, 401)  # signed out
        self.login()
        self.assertEqual(self.c.get("/api/validator-timing", base_url=BASE).status_code, 200)
        self.status = with_validator(status=3.0)
        tok = self.csrf("/")
        shown = lambda name: 'id="timing"' in self.c.post(  # noqa: E731
            f"/action/{name}", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        for name in control.ACTIONS:
            self.assertEqual(shown(name), name in ("stop-validator", "restart-validator", "mev-on", "mev-off"), name)
        def card():
            on = {'id="card-timing"' in self.c.get(url, base_url=BASE).get_data(as_text=True)
                  for url in ("/", "/validator/proposals")}
            self.assertEqual(len(on), 1, "the card and the proposals page agree")
            return on.pop()
        self.assertTrue(card())
        self.status = with_validator(running=False)  # nothing signing, nothing to time
        self.assertFalse(card())
        self.assertFalse(shown("mev-on"))

    def test_validator_stopped_is_a_problem_and_start_needs_no_password(self):
        self.login()
        self.status = with_validator(running=False)
        self.assertEqual(self.status["validator"]["state"], "stopped")
        self.assertEqual(self.status["health"][0], "red")
        self.assertIn("validator switched on but not running", self.status["health"][1])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Start the validator", html); self.assertNotIn("Stop the validator", html)
        tok = self.csrf("/")
        html = self.c.post("/action/start-validator", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertNotIn('name="password"', html)
        r = self.c.post("/action/start-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(r.status_code, 302); self.assertEqual(len(self.requests()), 1)
        for f in self.requests():
            os.remove(os.path.join(self.req, f))
        # Not while the node is stopped on purpose.
        st = with_validator(running=False); st["stopped"] = {"at": "2026-10-17T19:00:00+00:00"}
        self.status = st
        self.c.post("/action/start-validator", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(self.requests(), [])

    def test_validator_doppelganger_and_problems(self):
        from datetime import datetime, timedelta, timezone
        just = (datetime.now(timezone.utc) - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        st = with_validator(started_at=just, status=3.0, lag_slots=400.0)
        self.assertEqual(st["validator"]["state"], "doppelganger")
        self.assertNotIn("missing attestations", st["health"][1])  # expected during the wait
        st = with_validator(status=3.0, lag_slots=400.0)
        self.assertIn("validator is missing attestations", st["health"][1])
        st = with_validator(status=5.0)
        self.assertEqual(st["health"][0], "red"); self.assertIn("validator is slashing", st["health"][1])
        st = with_validator(status=3.0, refusals=1.0)
        self.assertIn("slashing protection refused", st["health"][1])
        self.assertIsNone(control._age_seconds("garbage"))
        self.assertLess(abs(control._age_seconds(just) - 180), 5)

    def test_validator_doppelganger_ends_at_first_attestation(self):
        from datetime import datetime, timedelta, timezone

        def up(minutes):
            return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")

        def key(n, lag, status="Active"):
            return {"pubkey": "0x" + f"{n:096x}", "short": f"0x{n}", "index": n, "status": 3.0, "balance": 32e6,
                    "target_24h": 1.0, "status_text": status, "lag_slots": lag}

        def state(minutes, keys=None, **metrics):
            return with_validator(started_at=up(minutes), keys=keys, **metrics)["validator"]["state"]
        # Up 12 minutes (72 slots), both signed since: the wait is over before the 16 minutes are.
        self.assertEqual(state(12, [key(1, 9.0), key(2, 15.0)], status=3.0), "running")
        # One key hasn't signed since the start, or its number is missing: still waiting.
        self.assertEqual(state(12, [key(1, 9.0), key(2, 75.0)], status=3.0), "doppelganger")
        self.assertEqual(state(12, [key(1, 9.0), key(2, None)], status=3.0), "doppelganger")
        # A key that isn't active yet has nothing to sign, so it doesn't hold the others back.
        self.assertEqual(state(12, [key(1, 9.0), key(2, None, "Pending")], status=3.0), "running")
        self.assertEqual(state(12, [key(1, None, "Pending"), key(2, None, "Pending")], status=2.0), "doppelganger")
        # Just restarted: the last attestation is from before, even if old numbers make it look newer.
        self.assertEqual(state(1, [key(1, 3.0), key(2, 5.0)], status=3.0), "doppelganger")
        # One validator, from the card's own numbers; nothing to go on means the full wait.
        self.assertEqual(state(12, status=3.0, lag_slots=4.0), "running")
        self.assertEqual(state(12, status=3.0, lag_slots=80.0), "doppelganger")
        self.assertEqual(state(12), "doppelganger")
        self.assertEqual(state(17), "running")
        self.status = with_validator(started_at=up(12), keys=[key(1, 9.0), key(2, 15.0)], status=3.0)
        self.login()
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("2 validators", html); self.assertNotIn("Doppelganger wait", html)

    def test_action_csrf_and_unknown(self):
        self.login()
        self.assertEqual(self.c.post("/action/restart-geth", base_url=BASE, data={"confirmed": "yes"}).status_code, 400)
        tok = self.csrf("/")
        self.assertEqual(self.c.post("/action/rm-rf", base_url=BASE, data={"csrf": tok, "confirmed": "yes"}).status_code, 404)
        self.assertEqual(self.requests(), [])

    def test_apply_update_only_when_available(self):
        self.login()
        tok = self.csrf("/")
        self.c.post("/action/apply-update", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(self.requests(), [])
        self.assertIn("Already up to date", self.c.get("/", base_url=BASE).get_data(as_text=True))
        repo = dict(self.status["helper"]["repo"], behind=2, can_apply=True,
                    incoming=[{"sha": "def5678", "date": "2026-10-20", "subject": "Bump go-pulse"}])
        self.status = fake_status(helper=dict(self.status["helper"], repo=repo))
        self.assertIn(">Apply update<", self.c.get("/", base_url=BASE).get_data(as_text=True))
        self.c.post("/action/apply-update", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(len(self.requests()), 1)

    def test_no_helper_disables_actions(self):
        self.status = fake_status(helper=None)
        self.login()
        tok = self.csrf("/")
        self.c.post("/action/restart-geth", base_url=BASE, data={"csrf": tok, "confirmed": "yes"})
        self.assertEqual(self.requests(), [])

    def test_log_route_only_accepts_ids(self):
        self.login()
        rid = "0123456789abcdef"
        with open(os.path.join(self.state, "logs", f"{rid}.log"), "w") as fh:
            fh.write("hello log")
        self.assertIn("hello log", self.c.get(f"/log/{rid}", base_url=BASE).get_data(as_text=True))
        for bad in ("..%2f..%2fetc%2fpasswd", "ZZZZ", "0123456789abcdeg"):
            self.assertEqual(self.c.get(f"/log/{bad}", base_url=BASE).status_code, 404)

    # --- wallet settings + readiness ---------------------------------------------
    def test_wallet_settings_card(self):
        self.login()
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Wallet settings", html)
        for text in ("<code>369</code>", "<code>https://rpc.home.example.com</code>", "<code>PLS</code>", "wss://rpc.home.example.com",
                     "https://ipfs.scan.pulsechain.com", 'data-copy="369"', 'data-chain-id="0x171"', "Add to MetaMask"):
            self.assertIn(text, html)
        self.assertNotIn("style=", html)

    def test_readiness_card(self):
        self.login()
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("<h2>Uptime</h2>", html); self.assertNotIn("Validator readiness", html)
        self.assertIn('<span class="bad">0.0 days</span>', html); self.assertIn("not ready", html)
        self.assertIn("since 2025-11-24", html); self.assertNotIn("of 30 clean days", html)
        self.assertIn("99.90%", html); self.assertNotIn("goal", html)
        self.assertRegex(html, r'<dd class="bad">99\.20%'); self.assertIn("12 min down, 1 outage", html)
        self.assertIn("3.5 of 30 days recorded", html)
        # What "ready" means sits behind the ⓘ instead of a paragraph under the card
        self.assertRegex(html, r'<span class="info" tabindex="0"[^>]*data-tip="Ready = synced, go-pulse ≥ 25')
        self.assertNotIn('<p class="hint">Ready =', html); self.assertIn('href="/grafana/d/pulse-validator-readiness"', html)
        # It sits in the top grid next to Version (2 columns wide), so the Validator card is higher up.
        grid = html.index('<div class="grid overview">')
        depth, i = 0, grid
        for m in re.finditer(r"<(/?)div\b", html[grid:]):
            depth += -1 if m.group(1) else 1
            if depth == 0:
                i = grid + m.start()
                break
        self.assertLess(html.index('<section class="card span2" id="uptime">'), i)
        # Past a week it's green, and it keeps counting past 30 (no cap).
        self.status = fake_status(readiness=dict(self.status["readiness"], clean_days=41.26, history_days=30.0))
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn('<span class="good">41.3 days</span>', html); self.assertNotIn("days recorded", html)
        self.status = fake_status(readiness=None)
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("./monitoring/install.sh", html)

    def test_readiness_queries(self):
        orig = control.prom_scalar
        try:
            control._readiness_cache.update(at=0.0, data=None)
            control.prom_scalar = lambda expr: {"pulse:ready": 1.0}.get(expr, 2.0)
            r = control.readiness()
            self.assertEqual(r["ready"], 1.0); self.assertEqual(r["uptime_pct"], 2.0)
            self.assertEqual(set(r), set(control.READINESS_QUERIES))
            # Prometheus missing -> None (and cached, not retried on every refresh)
            control._readiness_cache.update(at=0.0, data=None)
            def boom(expr):
                raise OSError("connection refused")
            control.prom_scalar = boom
            self.assertIsNone(control.readiness())
            # Rules not loaded yet (pulse:ready has no data) -> None
            control._readiness_cache.update(at=0.0, data=None)
            control.prom_scalar = lambda expr: None
            self.assertIsNone(control.readiness())
        finally:
            control.prom_scalar = orig
            control._readiness_cache.update(at=0.0, data=None)

    # --- block proposals --------------------------------------------------------------
    FEE = "0x000000000000000000000000000000000000dead"

    def write_proposals(self, proposals, **extra):
        data = {"updated": int(time.time()), "checked_epoch": 100, "proposals": proposals}
        data.update(extra)
        with open(os.path.join(self.state, "proposals.json"), "w") as fh:
            json.dump(data, fh)

    def proposed(self, slot, number, txs=3, tips=2 * 10**18, ok=True):
        return {"slot": slot, "epoch": slot // 32, "time": 1_764_000_000 + slot, "status": "proposed",
                "block_number": number, "txs": txs, "gas_used": 15_000_000, "gas_limit": 30_000_000,
                "tips_wei": str(tips), "fee_recipient": self.FEE if ok else "0x" + "66" * 20, "recipient_ok": ok}

    def test_card_without_proposals_yet(self):
        self.login()
        self.status = with_validator(status=3.0)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Blocks proposed", html); self.assertIn("Not checked yet", html)
        self.write_proposals([])
        self.status = with_validator(status=3.0)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("None yet", html)
        self.status = with_validator(enabled=False)
        self.assertNotIn("Blocks proposed", self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_card_and_list_show_proposals(self):
        self.login()
        future = int(time.time()) + 300
        self.write_proposals([self.proposed(3210, 25_000_000),
                              {"slot": 3300, "status": "missed", "time": 1_764_003_300, "reason": "no block at this slot"},
                              {"slot": 9999, "status": "scheduled", "time": future}],
                             gaps=[[101, 109]])
        self.status = with_validator(status=3.0)
        p = self.status["validator"]["proposals"]
        self.assertEqual((p["proposed"], p["missed"], p["txs"], p["tips_wei"]), (1, 1, 3, 2 * 10**18))
        self.assertEqual([u["slot"] for u in p["upcoming"]], [9999])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn('href="/validator/block/25000000"', html)
        self.assertIn("2.00 PLS", html); self.assertIn("1 missed", html); self.assertIn("slot 9,999", html)
        self.assertNotIn("fee recipient", self.status["health"][1])
        html = self.c.get("/validator/proposals", base_url=BASE).get_data(as_text=True)
        self.assertIn("25,000,000", html); self.assertIn("no block at this slot", html)
        self.assertIn("101–109", html); self.assertIn("50%", html)
        self.assertIn('data-src="/fragment/proposals"', html)  # refreshes itself (app.js)

    def test_graffiti_on_card_and_list(self):
        self.login()
        row = self.proposed(3210, 25_000_000)
        row["graffiti"] = "<b>hi</b> there"
        self.write_proposals([row, self.proposed(3100, 24_999_890)])  # the second has none recorded yet
        self.status = with_validator(status=3.0)
        for url in ("/", "/validator/proposals"):
            html = self.c.get(url, base_url=BASE).get_data(as_text=True)
            self.assertIn("&lt;b&gt;hi&lt;/b&gt; there", html, url)  # shown, and escaped

    def test_list_names_the_validator(self):
        self.login()
        one, two, other = "0x" + "a1" * 48, "0x" + "b2" * 48, "0x" + "c3" * 48
        orig = control.CHECK_PUBKEYS
        self.addCleanup(setattr, control, "CHECK_PUBKEYS", orig)
        control.CHECK_PUBKEYS = [one, two]
        self.write_proposals([
            dict(self.proposed(3400, 25_000_100), pubkey=two, index="222", builder=True),
            dict(self.proposed(3300, 25_000_050), pubkey=one, index="111", graffiti="a long graffiti text"),
            {"slot": 3200, "status": "missed", "time": 1_764_003_200, "reason": "no block", "pubkey": two, "index": "222"},
            dict(self.proposed(3100, 25_000_000), pubkey=other, index="333"),
            self.proposed(3000, 24_999_900)])  # neither key nor index recorded
        self.assertEqual([x["label"] for x in control.read_proposals()["proposals"]], ["#2", "#1", "#2", "333", "—"])
        html = self.c.get("/fragment/proposals", base_url=BASE).get_data(as_text=True)
        self.assertIn('<span class="warn" title="validator 222, block by a builder (MEV-Boost)">#2</span>', html)
        self.assertIn('<span title="validator 111, block built here">#1</span>', html)
        self.assertIn('<span title="validator 222">#2</span>', html)  # the missed one
        self.assertIn('title="a long graffiti text"', html)
        # The scoreboard: missed slots don't count, unlisted validators come last.
        score = control.read_proposals()["score"]
        self.assertEqual([(r["label"], r["blocks"], r["index"]) for r in score],
                         [("#1", 1, "111"), ("#2", 1, "222"), ("333", 1, "333"), ("—", 1, None)])
        self.assertEqual(score[0]["paid_wei"], 2 * 10**18)
        self.assertIn('class="score"', html)
        self.write_proposals([dict(self.proposed(3300, 25_000_050), pubkey=one, index="111")])
        self.assertEqual([r["blocks"] for r in control.read_proposals()["score"]], [1, 0])  # #2 has none yet
        control.CHECK_PUBKEYS = [one]  # one validator: nothing to compare, no scoreboard
        self.assertNotIn('class="score"', self.c.get("/fragment/proposals", base_url=BASE).get_data(as_text=True))

    def test_proposals_page_refresh_shows_new_duty(self):
        self.login()
        self.write_proposals([self.proposed(3210, 25_000_000)])
        html = self.c.get("/fragment/proposals", base_url=BASE).get_data(as_text=True)
        self.assertIn("25,000,000", html); self.assertNotIn("Scheduled", html)
        self.assertNotIn("<h1>", html); self.assertIn("refreshes on its own", html)  # the block only, not the page
        # The watchdog finds a duty after the page was opened: the next refresh shows it.
        self.write_proposals([self.proposed(3210, 25_000_000)],
                             upcoming=[{"slot": 9999, "pubkey": "0x" + "ab" * 48, "time": int(time.time()) + 300}])
        html = self.c.get("/fragment/proposals", base_url=BASE).get_data(as_text=True)
        self.assertIn("Scheduled", html); self.assertIn("slot 9,999", html)

    # --- network card ------------------------------------------------------------------
    def test_inbound_peers_lookup(self):
        asked = []
        orig_get, orig_prom = control._get_json, control.prom_scalar
        self.addCleanup(setattr, control, "_get_json", orig_get)
        self.addCleanup(setattr, control, "prom_scalar", orig_prom)
        control._get_json = lambda url, timeout=3: asked.append(url) or {"data": [{}] * 3, "meta": {"count": 23}}
        control.prom_scalar = lambda expr: asked.append(expr) or 18.0
        el, cl = {"up": True}, {"up": True}
        control.inbound_peers(el, cl)
        self.assertEqual((el["inbound"], cl["inbound"]), (18, 23))
        self.assertIn("direction=inbound", asked[1]); self.assertIn("state=connected", asked[1])
        self.assertEqual(asked[0], control.INBOUND_EL_QUERY)
        # No meta: count the list. Monitoring down: go-pulse's is just left out.
        control._get_json = lambda url, timeout=3: {"data": [{}] * 4}
        control.prom_scalar = lambda expr: (_ for _ in ()).throw(OSError("no prometheus"))
        control.inbound_peers(el, cl)
        self.assertEqual((el["inbound"], cl["inbound"]), (None, 4))
        # A client that's down isn't asked.
        asked.clear()
        control.prom_scalar = lambda expr: asked.append(expr) or 1.0
        control.inbound_peers({"up": False}, {"up": False})
        self.assertEqual(asked, [])

    def test_network_card_shows_inbound(self):
        self.login()
        self.status["el"]["inbound"], self.status["cl"]["inbound"] = 18, 23
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("· 18 in</span>", html); self.assertIn("· 23 in</span>", html)
        self.status["el"]["inbound"] = self.status["cl"]["inbound"] = None
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertNotIn(" in</span>", html)

    # --- earnings ----------------------------------------------------------------------
    def write_earnings(self, **data):
        with open(os.path.join(self.state, "earnings.json"), "w") as fh:
            json.dump(dict({"updated": int(time.time())}, **data), fh)

    def test_card_earnings_states(self):
        self.login()
        self.status = with_validator(status=3.0)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("Earnings", html); self.assertIn("Not counted yet", html)
        self.write_earnings(start_block=1000, next_block=1250, finalized_block=1999, caught_up=False)
        self.status = with_validator(status=3.0)
        self.assertIn("Counting past withdrawals: 25%", self.c.get("/", base_url=BASE).get_data(as_text=True))
        self.status = with_validator(enabled=False)
        self.assertNotIn("Earnings", self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_card_shows_total_and_rates(self):
        self.login()
        g = 10**9
        day = 86400
        act = 1_764_900_000
        as_of = act + 10 * day
        # 10 days at 7,300 PLS/day; the last 7 days a little faster (7,400/day).
        earned_7d_ago = 73_000 - 7 * 7_400
        self.write_earnings(caught_up=True, activation_time=act, as_of=as_of, principal_gwei=str(32_000_000 * g),
                            earned_gwei=str(73_000 * g), withdrawn_gwei=str(71_000 * g), withdrawal_count=34,
                            withdrawals=[{"block": 5, "time": as_of - 3600, "gwei": str(2_050 * g)}],
                            samples=[{"t": as_of - 7 * day, "earned_gwei": str(earned_7d_ago * g)},
                                     {"t": as_of - 3 * 3600, "earned_gwei": str(72_900 * g)}])
        self.write_proposals([self.proposed(3210, 25_000_000)])
        self.status = with_validator(status=3.0)
        e = self.status["validator"]["earnings"]
        self.assertEqual(e["earned_wei"], 73_000 * 10**18)
        self.assertEqual(e["per_day_wei"], 7_300 * 10**18)
        self.assertAlmostEqual(e["apr"], 7_300 * 365 / 32_000_000 * 100)
        self.assertEqual((e["recent_days"], e["recent_per_day_wei"]), (7, 7_400 * 10**18))
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("73,002.00 PLS</strong>", html); self.assertIn("73,000.00 rewards + 2.00 tips", html)
        self.assertNotIn("PLS in tips", html)  # the Proposed line no longer repeats the total
        self.assertIn("71,000.00 PLS in 34 withdrawals", html); self.assertIn("last 2,050.00 PLS", html)
        self.assertIn("7,300.00 PLS/day · 8.33% APR since activation", html)
        self.assertIn("last 7 days: 7,400.00 PLS/day · 8.44%", html)

    def test_next_sweep_from_usual_gap(self):
        gap = 28_200  # ~7 h 50 min
        ws = [{"time": 1_000_000 + i * gap} for i in range(12)]
        ws[5]["time"] += 600  # one late sweep doesn't move the median
        last = ws[-1]["time"]
        self.assertEqual(control.next_sweep(ws, last + 60), last + gap)
        self.assertEqual(control.next_sweep(ws, last + gap + 900), last + gap)  # just overdue: due
        self.assertEqual(control.next_sweep(ws, last + 3 * gap + 100), last + 4 * gap)  # long overdue: rolls on
        self.assertIsNone(control.next_sweep(ws[:1], last))
        self.assertIsNone(control.next_sweep([], last))

    def test_until_text(self):
        now = time.time()
        self.assertEqual(control.fmt_until(now - 5, now), "due now")
        self.assertTrue(control.fmt_until(now + 2 * 3600 + 4 * 60 + 30, now).endswith("in 2 h 4 min"))
        self.assertTrue(control.fmt_until(now + 35 * 60 + 10, now).endswith("in 35 min"))
        self.assertEqual(control.fmt_until(None, now), "—")

    def test_card_next_sweep_info_tip_and_layout(self):
        self.login()
        now = int(time.time())
        g, gap = 10**9, 28_200
        ws = [{"block": i, "time": now - 3600 - (5 - i) * gap, "gwei": str(2_350 * g)} for i in range(6)]
        self.write_earnings(caught_up=True, activation_time=now - 10 * 86400, as_of=now, principal_gwei=str(32_000_000 * g),
                            earned_gwei=str(73_000 * g), withdrawn_gwei=str(71_000 * g), withdrawal_count=6,
                            withdrawals=ws, samples=[])
        gen = datetime.fromtimestamp(now - 120).astimezone().isoformat(timespec="seconds")
        self.write_report(self.REPORT.format(gen=gen), age=60)
        self.status = with_validator(status=3.0)
        self.status["host"] = control.host_report()  # collect_status() is faked here
        self.assertEqual(self.status["validator"]["earnings"]["next_sweep"], ws[-1]["time"] + gap)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("<dt>Withdrawn</dt>", html); self.assertNotIn("<details", html)  # one key: no table, nothing folded
        self.assertIn("<dt>Next sweep</dt>", html); self.assertRegex(html, r"in 6 h (49|50) min")
        self.assertIn('data-tip="Rewards = balance minus the 32M principal', html)
        self.assertNotIn('<p class="hint">Rewards =', html)  # the explanation lives in the tip now
        # Host sits in the top grid after Uptime; the Validator card follows the grid on its own.
        grid = html.index('<div class="grid overview">')
        depth = 0
        for m in re.finditer(r"<(/?)div\b", html[grid:]):
            depth += -1 if m.group(1) else 1
            if depth == 0:
                end = grid + m.start()
                break
        self.assertLess(html.index('id="uptime"'), html.index('id="host"'))
        self.assertLess(html.index('id="host"'), end)
        self.assertGreater(html.index('id="validator"'), end)
        self.assertNotIn("grid pair", html)

    def two_key_earnings(self, act2_days=3, samples=True):
        """#1 active 10 days at 7,300/day, #2 active act2_days at 7,200/day, both partly withdrawn."""
        g, day, gap = 10**9, 86400, 28_200
        now = int(time.time())
        pk1, pk2 = "0x" + "ab" * 48, "0x" + "cd" * 48
        e1, e2 = 73_000, int(7_200 * act2_days)
        ws = ([{"block": i, "time": now - 3600 - (5 - i) * gap, "index": 115174, "gwei": str(2_350 * g)} for i in range(6)]
              + [{"block": 100 + i, "time": now - 600 - (2 - i) * gap, "index": 130000, "gwei": str(2_300 * g)} for i in range(3)])
        ws.sort(key=lambda w: w["time"])
        smp = []
        if samples:
            smp = [{"t": now - 7 * day, "earned_gwei": "0", "by": {"115174": str((73_000 - 7 * 7_400) * g)}},
                   {"t": now - 2 * day, "earned_gwei": "0",
                    "by": {"115174": str((73_000 - 2 * 7_400) * g), "130000": str((e2 - 2 * 7_250) * g)}}]
        self.write_earnings(caught_up=True, activation_time=now - 10 * day, as_of=now,
                            principal_gwei=str(64_000_000 * g), earned_gwei=str((e1 + e2) * g),
                            withdrawn_gwei=str(80_000 * g), withdrawal_count=9, withdrawals=ws, samples=smp,
                            validators={pk1: {"index": 115174, "activation_epoch": 1, "activation_time": now - 10 * day,
                                              "earned_gwei": str(e1 * g), "principal_gwei": str(32_000_000 * g),
                                              "withdrawn_gwei": str(14_100 * g), "withdrawal_count": 6},
                                        pk2: {"index": 130000, "activation_epoch": 2,
                                              "activation_time": now - int(act2_days * day),
                                              "earned_gwei": str(e2 * g), "principal_gwei": str(32_000_000 * g),
                                              "withdrawn_gwei": str(6_900 * g), "withdrawal_count": 3}})
        return now, gap, ws

    def test_card_earnings_per_validator(self):
        self.login()
        now, gap, ws = self.two_key_earnings()
        self.status = with_validator(status=3.0)
        e = self.status["validator"]["earnings"]
        self.assertEqual([k["index"] for k in e["key_rows"]], [115174, 130000])
        k1, k2 = e["key_rows"]
        self.assertEqual(k1["per_day_wei"], 7_300 * 10**18)
        self.assertEqual(k2["per_day_wei"], 7_200 * 10**18)
        # Combined: each key's own rate added up, over 64M; not 7 days of #2 diluting #1's 10.
        self.assertEqual(e["per_day_wei"], 14_500 * 10**18)
        self.assertAlmostEqual(e["apr"], 14_500 * 365 / 64_000_000 * 100)
        self.assertEqual(k1["recent_days"], 7); self.assertEqual(k2["recent_days"], 2)
        self.assertEqual(k2["recent_per_day_wei"], 7_250 * 10**18)
        self.assertEqual(e["recent_per_day_wei"], (7_400 + 7_250) * 10**18)
        # Next sweep per key from that key's own withdrawals, shown in the table only.
        last1 = max(w["time"] for w in ws if w["index"] == 115174)
        last2 = max(w["time"] for w in ws if w["index"] == 130000)
        self.assertEqual(k1["next_sweep"], last1 + gap); self.assertEqual(k2["next_sweep"], last2 + gap)
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("14,500.00 PLS/day · 8.27% APR since activation", html)
        self.assertIn("<th class=\"num\">Rewards</th>", html)
        self.assertIn(">#130000</td>", html); self.assertIn('<td class="num">21,600</td>', html); self.assertIn("8.21%", html)
        self.assertNotIn("<dt>Next sweep</dt>", html)
        # The totals are folded away under the table.
        more = html[html.index('<details class="more" id="earnings-more">'):html.index("</details>")]
        self.assertIn("<dt>Withdrawn</dt>", more); self.assertIn("<dt>Combined rate</dt>", more)
        self.assertEqual(html.count("<dt>Withdrawn</dt>"), 1); self.assertNotIn("<dt>Rate</dt>", html)
        self.assertIn("each one&#39;s own rate", html)

    def test_card_earnings_new_second_key(self):
        self.login()
        self.two_key_earnings(act2_days=0.01, samples=False)  # #2 active ~15 minutes
        self.status = with_validator(status=3.0)
        e = self.status["validator"]["earnings"]
        self.assertIsNone(e["key_rows"][1]["per_day_wei"])
        self.assertEqual(e["per_day_wei"], 7_300 * 10**18)  # #2 left out until it has a rate
        self.assertAlmostEqual(e["apr"], 7_300 * 365 / 32_000_000 * 100)
        self.assertIsNone(e["recent_per_day_wei"])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn(">#130000</td>", html)

    def test_card_earnings_one_key_has_no_table(self):
        self.login()
        now = int(time.time())
        g = 10**9
        self.write_earnings(caught_up=True, activation_time=now - 10 * 86400, as_of=now, principal_gwei=str(32_000_000 * g),
                            earned_gwei=str(73_000 * g), withdrawn_gwei="0", withdrawal_count=0, withdrawals=[], samples=[],
                            validators={"0x" + "ab" * 48: {"index": 115174, "activation_epoch": 1, "earned_gwei": str(73_000 * g),
                                                           "principal_gwei": str(32_000_000 * g)}})
        self.status = with_validator(status=3.0)
        self.assertEqual(self.status["validator"]["earnings"]["key_rows"], [])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertNotIn("<th class=\"num\">Rewards</th>", html)
        self.assertIn("7,300.00 PLS/day · 8.33% APR since activation", html)

    def test_card_progress_from_tracker(self):
        self.login()
        self.write_earnings(start_block=1000, next_block=1999, finalized_block=1999, caught_up=False, progress_pct=40)
        self.status = with_validator(status=3.0)
        self.assertIn("Counting past withdrawals: 40%", self.c.get("/", base_url=BASE).get_data(as_text=True))

    def test_card_rate_waits_for_a_day_of_samples(self):
        self.login()
        now = int(time.time())
        self.write_earnings(caught_up=True, activation_time=now - 7200, as_of=now, principal_gwei=str(32_000_000 * 10**9),
                            earned_gwei=str(600 * 10**9), withdrawn_gwei="0", withdrawal_count=0, withdrawals=[],
                            samples=[{"t": now, "earned_gwei": str(600 * 10**9)}])
        self.status = with_validator(status=3.0)
        e = self.status["validator"]["earnings"]
        self.assertIsNotNone(e["per_day_wei"]); self.assertIsNone(e["recent_per_day_wei"])
        html = self.c.get("/", base_url=BASE).get_data(as_text=True)
        self.assertIn("0 withdrawals", html); self.assertNotIn("last 1 day", html)

    def test_wrong_fee_recipient_is_red(self):
        self.login()
        self.write_proposals([self.proposed(3210, 25_000_000, ok=False)])
        self.status = with_validator(status=3.0)
        self.assertEqual(self.status["health"][0], "red")
        self.assertIn("different fee recipient", self.status["health"][1])
        self.assertIn("Fee recipient mismatch", self.c.get("/validator/proposals", base_url=BASE).get_data(as_text=True))

    def test_block_page_lists_transactions(self):
        self.assertEqual(self.c.get("/validator/block/25000000", base_url=BASE).status_code, 302)  # signed out
        self.login()
        self.write_proposals([dict(self.proposed(3210, 25_000_000), graffiti="hello there")])
        a, b = "0x" + "a1" * 20, "0x" + "b2" * 20
        blk = {"hash": "0x" + "ee" * 32, "timestamp": hex(1_764_000_000), "miner": self.FEE, "baseFeePerGas": hex(100),
               "gasUsed": hex(63000), "gasLimit": hex(30_000_000), "transactions": [
                   {"hash": "0x" + "01" * 32, "from": a, "to": b, "value": hex(5 * 10**18), "input": "0xa9059cbb" + "00" * 64},
                   {"hash": "0x" + "02" * 32, "from": b, "to": None, "value": "0x0", "input": "0x6080"}]}
        receipts = [{"transactionHash": "0x" + "01" * 32, "gasUsed": hex(21000), "effectiveGasPrice": hex(150), "status": "0x1"},
                    {"transactionHash": "0x" + "02" * 32, "gasUsed": hex(42000), "effectiveGasPrice": hex(100), "status": "0x0",
                     "contractAddress": a}]
        calls = []
        orig = control._rpc
        self.addCleanup(setattr, control, "_rpc", orig)

        def rpc(method, params, timeout=15):
            calls.append((method, params))
            return blk if method == "eth_getBlockByNumber" else receipts
        control._rpc = rpc
        html = self.c.get("/validator/block/25000000", base_url=BASE).get_data(as_text=True)
        self.assertIn("<dt>Graffiti</dt><dd>hello there</dd>", html)
        self.assertEqual(calls[0], ("eth_getBlockByNumber", [hex(25_000_000), True]))
        self.assertIn("0xa1a1a1…a1a1", html); self.assertIn("new contract", html); self.assertIn("failed", html)
        self.assertIn("0xa9059cbb", html); self.assertIn("5.00", html)
        self.assertIn(f"/tx/0x{'01' * 32}", html)
        b_ = control.proposed_block(25_000_000)
        self.assertEqual(b_["tips_wei"], 21000 * 50); self.assertEqual(b_["burned_wei"], 100 * 63000)
        # Only blocks this validator proposed.
        self.assertEqual(self.c.get("/validator/block/1", base_url=BASE).status_code, 404)
        control._rpc = lambda *a, **k: (_ for _ in ()).throw(OSError("go-pulse down"))
        self.assertIn("go-pulse down", self.c.get("/validator/block/25000000", base_url=BASE).get_data(as_text=True))

    def test_card_mev_line(self):
        self.login()
        on = {"enabled": True, "running": True, "relay_ok": True, "beacon_uses": True,
              "relay": "boost-relay.vouch.run", "min_bid": "2000"}
        cases = [(None, None),
                 ({"enabled": False, "running": False}, "off"),
                 (dict(on), "boost-relay.vouch.run · min bid 2000 PLS"),
                 (dict(on, relay_ok=False), "on, relay not reachable"),
                 (dict(on, running=False), "the sidecar isn't running"),
                 (dict(on, beacon_uses=False), "Prysm isn't using it yet")]
        for mev, want in cases:
            self.status = with_validator(status=3.0, mev=mev)
            html = self.c.get("/", base_url=BASE).get_data(as_text=True)
            if want is None:
                self.assertNotIn("MEV-Boost", html)  # helper too old to report it
            else:
                self.assertIn("MEV-Boost", html); self.assertIn(want, html)

    def test_mev_check_page(self):
        self.assertEqual(self.c.get("/validator/mev", base_url=BASE).status_code, 302)  # signed out
        self.login()
        pk = "0x91" + "ab" * 47
        for name, val in (("CHECK_PUBKEYS", [pk]), ("sidecar_ok", lambda: True), ("_get_json", None)):
            self.addCleanup(setattr, control, name, getattr(control, name))
            if val is not None:
                setattr(control, name, val)
        on = {"enabled": True, "running": True, "relay_ok": True, "beacon_uses": True, "validator_builder": True,
              "relay": "boost-relay.vouch.run", "min_bid": "2000"}
        asked = []
        relay = {"reg": {"message": {"fee_recipient": "0x000000000000000000000000000000000000dEaD",
                                     "gas_limit": "45000000", "timestamp": "1797597395", "pubkey": pk}},
                 "delivered": [{"slot": "11400000", "block_number": "28340000", "value": str(16_000 * 10**18),
                                "num_tx": "88", "builder_pubkey": "0xb6bba85e62f6d743"}]}

        def get_json(url, timeout=3):
            asked.append(url)
            if "validator_registration" in url:
                if relay["reg"] is None:
                    raise control.urllib.error.HTTPError(url, 400, "no registration", {}, None)
                return relay["reg"]
            return relay["delivered"]
        control._get_json = get_json

        # All good: green banner, registration matches, the delivered block links to its page.
        self.status = with_validator(status=3.0, mev=dict(on))
        html = self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True)
        self.assertIn("MEV-Boost is working", html); self.assertIn("matches the validator", html)
        self.assertIn("45,000,000", html); self.assertIn("as expected", html)
        self.assertIn('href="/validator/block/28340000"', html); self.assertIn("16,000.00", html)
        self.assertTrue(asked[0].startswith(f"https://boost-relay.vouch.run/relay/v1/data/validator_registration?pubkey={pk}"))
        self.assertIn("Check MEV-Boost", self.c.get("/", base_url=BASE).get_data(as_text=True))  # always linked
        # Problems: sidecar silent, validator not registering, wrong fee recipient, 30M gas.
        control.sidecar_ok = lambda: False
        relay["reg"]["message"].update(fee_recipient="0x" + "66" * 20, gas_limit="30000000")
        self.status = with_validator(status=3.0, mev=dict(on, validator_builder=False))
        html = self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True)
        self.assertIn("3 problems", html); self.assertIn("doesn&#39;t answer", html)
        self.assertIn("--enable-builder is off", html); self.assertIn("different fee recipient", html)
        self.assertIn("expected 45,000,000", html)
        # No registration yet; the relay itself down.
        control.sidecar_ok = lambda: True
        relay["reg"] = None
        self.status = with_validator(status=3.0, mev=dict(on))
        self.assertIn("no registration for", self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True))
        control._get_json = lambda url, timeout=3: (_ for _ in ()).throw(OSError("relay down"))
        self.assertIn("Couldn&#39;t ask the relay", self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True))
        # Off: no problems, just a note; a sidecar left running is a warning.
        self.status = with_validator(status=3.0, mev={"enabled": False, "running": True, "relay": "boost-relay.vouch.run",
                                                       "min_bid": "2000"})
        html = self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True)
        self.assertIn("MEV-Boost is off", html); self.assertIn("still running", html); self.assertNotIn("problem", html)
        # A strange relay address from .env is never put in a URL.
        control._get_json = get_json; asked.clear()
        self.status = with_validator(status=3.0, mev=dict(on, relay="evil.example/x?"))
        self.assertIn("look like a host name", self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True))
        self.assertEqual(asked, [])
        # A helper too old to report MEV-Boost.
        self.status = with_validator(status=3.0)
        self.assertIn("doesn&#39;t report MEV-Boost", self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True))

    def test_mev_on_off_buttons(self):
        self.login()
        self.addCleanup(setattr, control, "sidecar_ok", control.sidecar_ok)
        self.addCleanup(setattr, control, "CHECK_PUBKEYS", control.CHECK_PUBKEYS)
        control.sidecar_ok, control.CHECK_PUBKEYS = (lambda: True), []
        on = {"enabled": True, "running": True, "relay_ok": True, "beacon_uses": True, "validator_builder": True,
              "relay": "boost-relay.vouch.run", "min_bid": "2000", "switch_ready": True}
        off = {"enabled": False, "running": False, "beacon_uses": False, "validator_builder": False,
               "relay": "boost-relay.vouch.run", "min_bid": "2000", "switch_ready": True}
        page = lambda: self.c.get("/validator/mev", base_url=BASE).get_data(as_text=True)  # noqa: E731
        # On: only Switch off. Off: only Switch on. Half on (validator not registering): both.
        self.status = with_validator(status=3.0, mev=dict(on))
        html = page(); self.assertIn("/action/mev-off", html); self.assertNotIn("/action/mev-on", html)
        self.status = with_validator(status=3.0, mev=dict(off))
        html = page(); self.assertIn("/action/mev-on", html); self.assertNotIn("/action/mev-off", html)
        self.status = with_validator(status=3.0, mev=dict(on, validator_builder=False))
        html = page(); self.assertIn("Switch on again", html); self.assertIn("/action/mev-off", html)
        # Not installed yet: buttons disabled, with the one-time step.
        self.status = with_validator(status=3.0, mev=dict(off, switch_ready=False))
        html = page(); self.assertIn("./control/install.sh", html); self.assertIn("disabled", html)
        # Switching asks for the password; a wrong one sends nothing.
        self.status = with_validator(status=3.0, mev=dict(on))
        tok = self.csrf("/validator/mev")
        html = self.c.post("/action/mev-off", base_url=BASE, data={"csrf": tok}).get_data(as_text=True)
        self.assertIn('name="password"', html); self.assertIn("doppelganger", html)
        r = self.c.post("/action/mev-off", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": "no"})
        self.assertEqual(r.status_code, 401); self.assertEqual(self.requests(), [])
        # Blocked: already on / already off / not installed.
        for mev, name, why in ((on, "mev-on", "already on"), (off, "mev-off", "already off"),
                               (dict(off, switch_ready=False), "mev-on", "isn't installed")):
            self.assertIn(why, control.action_blocked(name, with_validator(status=3.0, mev=dict(mev))))
        self.assertIsNone(control.action_blocked("mev-off", with_validator(status=3.0, mev=dict(on))))
        r = self.c.post("/action/mev-off", base_url=BASE, data={"csrf": tok, "confirmed": "yes", "password": PASSWORD})
        self.assertEqual(r.status_code, 302); self.assertEqual(len(self.requests()), 1)
        with open(os.path.join(self.req, self.requests()[0])) as fh:
            self.assertEqual(json.load(fh)["action"], "mev-off")

    def test_builder_block_with_a_sandwich(self):
        self.login()
        builder, pool = "0x" + "b1" * 20, "0x" + "70" * 20
        bot, user, router = "0x" + "a1" * 20, "0x" + "c3" * 20, "0x" + "e4" * 20
        row = dict(self.proposed(3210, 25_000_000, txs=4, tips=7 * 10**18), builder=True,
                   fee_recipient=builder, block_tips_wei=str(3 * 10**18))
        self.write_proposals([row])
        self.status = with_validator(status=3.0)
        self.assertEqual(self.status["validator"]["proposals"]["builder"], 1)
        self.assertNotIn("fee recipient", self.status["health"][1])  # a builder block is not a mismatch
        html = self.c.get("/validator/proposals", base_url=BASE).get_data(as_text=True)
        self.assertIn("Paid to you", html); self.assertIn("1 block by a builder", html)
        self.assertNotIn("Fee recipient mismatch", html)
        h = lambda i: "0x" + f"{i:02x}" * 32  # noqa: E731
        blk = {"hash": "0x" + "ee" * 32, "timestamp": hex(1_764_000_000), "miner": builder, "baseFeePerGas": hex(100),
               "gasUsed": hex(84000), "gasLimit": hex(45_000_000), "transactions": [
                   {"hash": h(1), "from": bot, "to": router, "value": "0x0", "input": "0x38ed1739"},
                   {"hash": h(2), "from": user, "to": "0x" + "f5" * 20, "value": "0x0", "input": "0x8218b58f"},
                   {"hash": h(3), "from": bot, "to": router, "value": "0x0", "input": "0x5c11d795"},
                   {"hash": h(4), "from": builder, "to": self.FEE, "value": hex(7 * 10**18), "input": "0x"}]}
        receipts = [{"transactionHash": h(1), "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1",
                     "logs": [swap_log(pool, 0, True)]},
                    {"transactionHash": h(2), "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1",
                     "logs": [swap_log(pool, 1, True)]},
                    {"transactionHash": h(3), "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1",
                     "logs": [swap_log(pool, 2, False)]},
                    {"transactionHash": h(4), "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1", "logs": []}]
        orig = control._rpc
        self.addCleanup(setattr, control, "_rpc", orig)
        control._rpc = lambda method, params, timeout=15: blk if method == "eth_getBlockByNumber" else receipts
        html = self.c.get("/validator/block/25000000", base_url=BASE).get_data(as_text=True)
        self.assertIn("1 sandwich trade in this block", html)
        self.assertIn("A builder built this block", html)
        self.assertIn("Paid to you", html); self.assertIn("7.00 PLS", html)
        self.assertIn("builder → you", html)
        self.assertIn("front-run", html); self.assertIn("back-run", html); self.assertIn("sandwiched", html)
        self.assertIn("the builder's", html); self.assertNotIn("not your fee recipient", html)
        b = control.proposed_block(25_000_000, builder=True, ours=self.FEE)
        self.assertEqual([t["role"] for t in b["txs"]], ["front-run", "victim", "back-run", None])
        self.assertEqual([t["payment"] for t in b["txs"]], [False, False, False, True])
        # Paid from a second builder address: still marked as the last transaction, not anywhere else.
        blk["transactions"][3]["from"] = "0x" + "b2" * 20
        blk["transactions"][0].update(to=self.FEE, value=hex(5))
        b = control.proposed_block(25_000_000, builder=True, ours=self.FEE)
        self.assertEqual([t["payment"] for t in b["txs"]], [False, False, False, True])
        # A local block: no payment marker, no sandwich banner when there is none.
        receipts[1]["logs"] = []
        b = control.proposed_block(25_000_000, builder=False, ours=self.FEE)
        self.assertEqual(b["sandwiches"], []); self.assertFalse(any(t["payment"] for t in b["txs"]))

    def test_explorer_links(self):
        self.login()
        self.write_proposals([self.proposed(3210, 25_000_000)])
        orig_rpc, orig_exp = control._rpc, control.EXPLORER
        self.addCleanup(setattr, control, "_rpc", orig_rpc)
        self.addCleanup(setattr, control, "EXPLORER", orig_exp)
        control._rpc = lambda method, params, timeout=15: (
            {"hash": "0x" + "ee" * 32, "transactions": [{"hash": "0x" + "01" * 32, "from": "0x" + "a1" * 20, "to": None}]}
            if method == "eth_getBlockByNumber" else [])
        # Default: the IPFS explorer, which redirects /block/<n> to its latest build (not the landing page).
        html = self.c.get("/validator/block/25000000", base_url=BASE).get_data(as_text=True)
        self.assertIn('href="https://ipfs.scan.pulsechain.com/block/25000000"', html)
        self.assertIn(f'href="https://ipfs.scan.pulsechain.com/tx/0x{"01" * 32}"', html)
        self.assertNotIn("//scan.pulsechain.com", html)
        # A self-hosted copy routes with #/.
        control.EXPLORER = "https://scan.example.com/#"
        html = self.c.get("/validator/block/25000000", base_url=BASE).get_data(as_text=True)
        self.assertIn('href="https://scan.example.com/#/block/25000000"', html)
        self.assertIn(f'href="https://scan.example.com/#/tx/0x{"01" * 32}"', html)

    def test_fmt_pls(self):
        self.assertEqual(control.fmt_pls(0), "0")
        self.assertEqual(control.fmt_pls("1234560000000000000000"), "1,234.56")
        self.assertEqual(control.fmt_pls(12_300_000_000_000_000), "0.0123")
        self.assertEqual(control.fmt_pls(None), "—")
        self.assertEqual(control.fmt_pls(1_050_000), "<0.000001")

    def test_validator_console_tab(self):
        self.login()
        self.write_live("pulse-validator", 2, ["level=info msg=\"Submitted new attestations\"", "x"])
        self.assertEqual(self.c.get("/console/validator.json", base_url=BASE).get_json()["seq"], 2)

    # --- console --------------------------------------------------------------------
    def write_live(self, container, seq, lines):
        os.makedirs(os.path.join(self.state, "live"), exist_ok=True)
        with open(os.path.join(self.state, "live", f"{container}.log"), "w") as fh:
            fh.write(f"#seq {seq}\n" + "\n".join(lines) + "\n")

    def test_console_requires_login_and_renders(self):
        self.assertEqual(self.c.get("/console", base_url=BASE).status_code, 302)
        self.assertEqual(self.c.get("/console/geth.json", base_url=BASE).status_code, 401)
        self.login()
        html = self.c.get("/console", base_url=BASE).get_data(as_text=True)
        self.assertIn('data-tabs="geth,beacon,validator"', html); self.assertIn("go-pulse", html); self.assertIn("Prysm", html)
        self.assertIn('data-tab="validator"', html); self.assertIn('id="console-filter-label"', html)
        self.assertNotIn("style=", html)
        self.assertIn('<main class="wide">', html)          # console uses the whole window width
        self.assertIn('id="console-wrap"', html); self.assertIn('id="console-full"', html)
        self.assertNotIn('class="wide"', self.c.get("/", base_url=BASE).get_data(as_text=True))  # dashboard stays narrow

    def test_console_incremental_lines(self):
        self.login()
        self.write_live("pulse-geth", 10, [f"line {i}" for i in range(6, 11)])  # lines 6..10
        d = self.c.get("/console/geth.json", base_url=BASE).get_json()
        self.assertEqual(d["seq"], 10); self.assertEqual(d["lines"][0], "line 6"); self.assertEqual(len(d["lines"]), 5)
        d = self.c.get("/console/geth.json?after=8", base_url=BASE).get_json()
        self.assertEqual(d["lines"], ["line 9", "line 10"]); self.assertFalse(d["reset"])
        d = self.c.get("/console/geth.json?after=10", base_url=BASE).get_json()
        self.assertEqual(d["lines"], [])
        d = self.c.get("/console/geth.json?after=2", base_url=BASE).get_json()   # fell behind the window
        self.assertTrue(d["reset"]); self.assertEqual(len(d["lines"]), 5)
        d = self.c.get("/console/geth.json?after=99", base_url=BASE).get_json()  # helper restarted (seq went back)
        self.assertTrue(d["reset"])
        d = self.c.get("/console/geth.json?after=abc", base_url=BASE).get_json()
        self.assertEqual(len(d["lines"]), 5)

    def test_console_missing_and_unknown(self):
        self.login()
        self.assertTrue(self.c.get("/console/beacon.json", base_url=BASE).get_json()["missing"])
        for bad in ("caddy", "..%2fstatus", "pulse-geth"):
            self.assertEqual(self.c.get(f"/console/{bad}.json", base_url=BASE).status_code, 404)

    def test_console_does_not_render_log_html(self):
        self.login()
        self.write_live("pulse-geth", 1, ['<script>alert(1)</script> INFO x'])
        r = self.c.get("/console/geth.json", base_url=BASE)
        self.assertEqual(r.mimetype, "application/json")
        self.assertEqual(r.get_json()["lines"], ['<script>alert(1)</script> INFO x'])  # data, rendered with textContent

    # --- sync phases ------------------------------------------------------------------
    def test_sync_phases(self):
        base = {"up": True, "peers": 30}
        self.assertEqual(control.sync_phase({"up": False}), "down")
        self.assertEqual(control.sync_phase(dict(base, syncing=False, current=5, highest=5)), "synced")
        self.assertEqual(control.sync_phase(dict(base, syncing=True, current=0, highest=0)), "starting")
        self.assertEqual(control.sync_phase(dict(base, syncing=True, current=100, highest=200)), "blocks")
        # The screenshot case: all blocks in, current briefly above highest, still healing.
        self.assertEqual(control.sync_phase(dict(base, syncing=True, current=27825980, highest=27825849)), "state")

    def test_healing_phase_wording(self):
        el = {"up": True, "syncing": True, "current": 27825980, "highest": 27825849, "peers": 150, "percent": 100.0,
              "accounts": 287243768, "healed": 1599660, "healing_pending": 4200}
        el["phase"] = control.sync_phase(el)
        self.status = fake_status(el=el, heal_per_min=5321.7)
        self.assertEqual(self.status["health"], ("yellow", "syncing (blocks done, healing state: final step)"))
        self.login()
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("Final step: healing state", html); self.assertIn("all in", html)
        self.assertIn("1,599,660 trie nodes fixed", html); self.assertIn("5,321/min", html); self.assertIn("4,200 queued", html)
        self.assertNotIn("27,825,980 of 27,825,849", html); self.assertNotIn("100.0%", html)

    def test_blocks_phase_unchanged(self):
        self.login()
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("Downloading blocks", html); self.assertIn("100 of 200", html); self.assertIn("50.0%", html)

    # --- host (hypervisor) report --------------------------------------------------
    REPORT = """#pve-host-report 1
generated {gen}
pve · up 3 days · guests 3/3 running · UPS OL 100% 73 min
last drive check: 2026-11-06, 3 days ago

== Host ==
    pve-manager/9.2.26 · kernel 7.0.14-28-pve
  ✓ running the newest installed kernel
  ! 4 package updates pending (apt list --upgradable)

== Guests ==
  ✓ 100 plex running
  ✗ 101 rpc: status: stopped
  ✓ <b>not html</b>

== Summary ==
  ! 4 package updates pending (apt list --upgradable)
  ✗ 101 rpc: status: stopped

== Before a host reboot or shutdown ==
    1. Plex: check the DVR schedule.
"""

    def write_report(self, text, age=60):
        path = os.path.join(self.tmp, "report.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        t = time.time() - age
        os.utime(path, (t, t))
        control.HOST_REPORT = path
        return path

    def test_host_report_parse_and_card(self):
        gen = datetime.fromtimestamp(time.time() - 120).astimezone().isoformat(timespec="seconds")
        self.write_report(self.REPORT.format(gen=gen), age=60)
        r = control.host_report()
        self.assertEqual((r["level"], r["bad"], r["warn"]), ("red", 1, 1))
        self.assertFalse(r["stale"]); self.assertGreaterEqual(r["age"], 115)  # generated time wins over the file time
        self.assertEqual(r["header"][0], "pve · up 3 days · guests 3/3 running · UPS OL 100% 73 min")
        self.status["host"] = r
        self.login()
        html = self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True)
        self.assertIn("Host (hypervisor)", html); self.assertIn("1 problem", html)
        self.assertIn("101 rpc: status: stopped", html); self.assertIn('href="/host"', html)
        page = self.c.get("/host", base_url=BASE).get_data(as_text=True)
        self.assertIn("Before a host reboot or shutdown", page); self.assertIn("pve-manager/9.2.26", page)
        self.assertIn("&lt;b&gt;not html&lt;/b&gt;", page); self.assertNotIn("<b>not html</b>", page)

    def test_host_report_clean_stale_missing(self):
        self.write_report("pve\n\n== Summary ==\n  ✓ everything checked looks fine\n", age=10)  # no generated line
        self.assertEqual(control.host_report()["level"], "green")
        self.write_report("x\n\n== Summary ==\n  ✓ everything checked looks fine\n", age=control.HOST_REPORT_STALE + 60)
        r = control.host_report()
        self.assertTrue(r["stale"]); self.assertEqual(r["level"], "yellow"); self.assertIn("No report for", r["headline"])
        self.write_report("cut off mid-run\n== Host ==\n  ✓ fine\n", age=10)
        self.assertEqual(control.host_report()["headline"], "Report incomplete (no summary)")
        control.HOST_REPORT = os.path.join(self.tmp, "missing.txt")
        self.assertIsNone(control.host_report())
        self.login()
        self.assertNotIn("Host (hypervisor)", self.c.get("/fragment/status", base_url=BASE).get_data(as_text=True))
        self.assertIn("No report has arrived yet", self.c.get("/host", base_url=BASE).get_data(as_text=True))

    def test_host_page_requires_login(self):
        r = self.c.get("/host", base_url=BASE)
        self.assertEqual(r.status_code, 302); self.assertIn("/login", r.location)

    # --- health -----------------------------------------------------------------
    def test_health_levels(self):
        synced = {"up": True, "syncing": False, "current": 5, "highest": 5, "peers": 30}
        cl_ok = {"up": True, "syncing": False, "el_offline": False, "peers": 20}
        s = fake_status(el=synced, cl=cl_ok)
        self.assertEqual(control.health(s)[0], "green")
        self.assertEqual(control.health(fake_status(el={"up": False}))[0], "red")
        s = fake_status(el=synced, cl=cl_ok, disk={"total": 1, "free": 0, "used_pct": 95.0})
        self.assertEqual(control.health(s)[0], "red")


class TimeZoneTests(unittest.TestCase):
    def tearDown(self):
        control.ZONE = control._display_zone(None)

    def test_default_is_utc(self):
        self.assertEqual(control._display_zone(""), control.timezone.utc)
        self.assertEqual(control._display_zone("Not/AZone"), control.timezone.utc)
        self.assertEqual(control.fmt_time(1765000000), "2025-12-06 05:46 UTC")

    def test_eastern(self):
        control.ZONE = control._display_zone("America/New_York")
        self.assertEqual(control.fmt_time(1765000000), "2025-12-06 00:46 EST")
        self.assertEqual(control.fmt_day(1765000000), "2025-12-06")
        self.assertEqual(control.fmt_day(1764999000), "2025-12-06")
        self.assertEqual(control.fmt_day(1764997000), "2025-12-05")  # 23:56 EST, still the 5th
        self.assertEqual(control.fmt_time(1752000000), "2025-07-08 14:40 EDT")  # summer time
        self.assertEqual(control.fmt_stamp("2025-12-06T05:46:40+00:00"), "2025-12-06 00:46:40 EST")
        self.assertEqual(control.fmt_stamp("2025-12-06T05:46:40"), "2025-12-06 00:46:40 EST")
        self.assertEqual(control.fmt_clock("2025-12-06T05:46:40Z"), "00:46:40 EST")
        self.assertEqual(control.fmt_stamp("not a time"), "not a time")
        self.assertEqual(control.fmt_stamp(None), "—")


if __name__ == "__main__":
    unittest.main()
