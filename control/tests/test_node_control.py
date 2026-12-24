"""node-control helper against real temporary git repos, with fake docker/update.sh."""
import datetime as dt
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("node_control", os.path.join(HERE, "..", "node-control.py"))
nc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nc)

COMMON = 'GETH_IMAGE_PINNED="registry.gitlab.com/pulsechaincom/go-pulse:{g}@sha256:aa"\n' \
         'BEACON_IMAGE_PINNED="registry.gitlab.com/pulsechaincom/prysm-pulse/beacon-chain:{b}@sha256:bb"\n'


def sh(cmd, cwd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)


class NodeControlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        self.repo = os.path.join(self.tmp, "repo")
        self.work = os.path.join(self.tmp, "upstream-work")  # where "merged PRs" are made
        self.state = os.path.join(self.tmp, "state")
        self.req = os.path.join(self.tmp, "requests")
        self.calls = os.path.join(self.tmp, "calls.log")
        os.makedirs(self.state); os.makedirs(self.req)
        git_env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                   "GIT_COMMITTER_EMAIL": "t@t"}
        os.environ.update(git_env)
        sh(["git", "init", "-q", "--bare", "-b", "main", self.origin], self.tmp)
        sh(["git", "clone", "-q", self.origin, self.work], self.tmp)
        self.write("common.sh", COMMON.format(g="v3.3.0", b="v2.3.0"))
        self.write("docker-compose.yml", "services: {}\n")
        self.write("update.sh", f'#!/bin/sh\necho "update.sh ran" >> "{self.calls}"\necho pulled\n', mode=0o755)
        self.write("control/restart.sh", f'#!/bin/sh\necho "control restart" >> "{self.calls}"\n', mode=0o755)
        self.write("monitoring/prometheus/prometheus.yml", "global: {}\n")
        self.commit("initial")
        sh(["git", "clone", "-q", self.origin, self.repo], self.tmp)
        # Fake docker: log the call; `inspect` returns no containers.
        bindir = os.path.join(self.tmp, "bin"); os.makedirs(bindir)
        with open(os.path.join(bindir, "docker"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "docker $*" >> "{self.calls}"\n'
                     'if [ "$1" = inspect ]; then echo "[]"; exit 1; fi\nexit 0\n')
        os.chmod(os.path.join(bindir, "docker"), 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + self.old_path
        nc.REPO, nc.STATE_DIR, nc.REQ_DIR = self.repo, self.state, self.req

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers --------------------------------------------------------------
    def write(self, rel, text, mode=0o644, root=None):
        path = os.path.join(root or self.work, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        os.chmod(path, mode)

    def commit(self, msg):
        sh(["git", "add", "-A"], self.work)
        sh(["git", "commit", "-q", "-m", msg], self.work)
        sh(["git", "push", "-q", "origin", "main"], self.work)

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout.strip()

    def request(self, action, rid="00000000000000a1", raw=None):
        with open(os.path.join(self.req, f"1-{rid}.json"), "w") as fh:
            fh.write(raw if raw is not None else json.dumps({"id": rid, "action": action, "by": "test"}))

    def history(self):
        with open(os.path.join(self.state, "history.jsonl")) as fh:
            return [json.loads(l) for l in fh.read().splitlines()]

    def calls_log(self):
        if not os.path.exists(self.calls):
            return ""
        with open(self.calls) as fh:
            return fh.read()

    # --- tests ----------------------------------------------------------------
    def test_refresh_up_to_date(self):
        s = nc.refresh(fetch=True)
        r = s["repo"]
        self.assertTrue(r["fetch_ok"]); self.assertEqual(r["behind"], 0); self.assertFalse(r["can_apply"])
        self.assertEqual(r["pins"], {"geth": "v3.3.0", "beacon": "v2.3.0"})
        self.assertTrue(os.path.exists(os.path.join(self.state, "status.json")))

    def test_apply_update_then_rollback(self):
        before = self.head()
        self.write("common.sh", COMMON.format(g="v3.4.0", b="v2.3.0")); self.commit("Bump go-pulse to v3.4.0")
        r = nc.refresh(fetch=True)["repo"]
        self.assertEqual(r["behind"], 1); self.assertTrue(r["can_apply"])
        self.assertEqual(r["incoming_pins"]["geth"], "v3.4.0"); self.assertEqual(r["incoming_areas"], ["node"])
        self.assertEqual(r["incoming_clients"], ["geth"])
        self.assertEqual(r["incoming"][0]["subject"], "Bump go-pulse to v3.4.0")

        self.request("apply-update"); nc.process()
        after = self.head()
        self.assertNotEqual(after, before)
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("node containers unchanged", h["summary"])  # fake docker: nothing moved
        self.assertIn("update.sh ran", self.calls_log())
        with open(os.path.join(self.state, "status.json")) as fh:
            status = json.load(fh)
        self.assertEqual(status["repo"]["behind"], 0); self.assertEqual(status["repo"]["rollback_to"], before[:7])
        self.assertEqual(os.listdir(self.req), [])

        open(self.calls, "w").close()
        self.request("rollback", rid="00000000000000a2"); nc.process()
        self.assertEqual(self.head(), before)
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("rolled back", h["summary"])
        self.assertIn("update.sh ran", self.calls_log())
        self.assertFalse(os.path.exists(os.path.join(self.state, "rollback.json")))
        with open(os.path.join(self.state, "status.json")) as fh:
            self.assertEqual(json.load(fh)["repo"]["behind"], 1)

    def test_interrupted_action_is_cleared(self):
        """A VM shutdown killed Apply update mid-way; its running.json kept every
        button disabled. The next refresh or request records it as interrupted."""
        with open(os.path.join(self.state, "running.json"), "w") as fh:
            json.dump({"id": "d76fc09249c04aeb", "action": "apply-update", "label": "Apply update",
                       "by": "web", "started": "2026-11-28T19:43:45+00:00"}, fh)
        self.assertEqual(nc.main(["node-control.py", "refresh"]), 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "running.json")))
        h = self.history()[-1]
        self.assertEqual((h["id"], h["ok"]), ("d76fc09249c04aeb", False))
        self.assertIn("interrupted", h["summary"])
        # Nothing left over: a normal request afterwards records only itself.
        self.request("check-updates"); nc.process()
        self.assertEqual([e["action"] for e in self.history()], ["apply-update", "check-updates"])

    def test_check_updates_logs_details(self):
        self.request("check-updates"); nc.process()
        h = self.history()[-1]
        self.assertEqual(h["summary"], "up to date")
        with open(os.path.join(self.state, "logs", f"{h['id']}.log")) as fh:
            self.assertIn("Up to date at", fh.read())
        self.write("common.sh", COMMON.format(g="v3.4.0", b="v2.3.0")); self.commit("Bump go-pulse to v3.4.0")
        self.write("control/app/control.py", "# new\n"); self.commit("Page tweak")
        self.write("control/install.sh", "#!/bin/sh\n"); self.commit("New unit")
        self.request("check-updates", rid="00000000000000c2"); nc.process()
        h = self.history()[-1]
        self.assertEqual(h["summary"], "3 update(s) available")
        with open(os.path.join(self.state, "logs", f"{h['id']}.log")) as fh:
            log = fh.read()
        for want in ("3 new commit(s) on origin/main:", "Bump go-pulse to v3.4.0", "Page tweak",
                     "go-pulse: v3.3.0 -> v3.4.0", "Apply update would restart: go-pulse, this page",
                     "Afterwards, over SSH: ./control/install.sh"):
            self.assertIn(want, log)

    def test_apply_blocked_by_local_changes(self):
        self.write("common.sh", COMMON.format(g="v3.4.0", b="v2.3.0")); self.commit("bump")
        self.write("docker-compose.yml", "services: {edited: {}}\n", root=self.repo)
        before = self.head()
        self.request("apply-update"); nc.process()
        h = self.history()[-1]
        self.assertFalse(h["ok"]); self.assertIn("local changes", h["summary"])
        self.assertEqual(self.head(), before); self.assertNotIn("update.sh", self.calls_log())

    def test_monitoring_only_change_skips_node_restart(self):
        self.write("monitoring/prometheus/prometheus.yml", "global: {scrape_interval: 30s}\n"); self.commit("tune")
        self.request("apply-update"); nc.process()
        h = self.history()[-1]
        self.assertTrue(h["ok"]); self.assertIn("nothing needed restarting", h["summary"])
        self.assertNotIn("update.sh", self.calls_log())

    def test_control_change_rebuilds_page_when_installed(self):
        self.write("control/.env", "PUBLIC_HOSTNAME=rpc.home.example.com\n", root=self.repo)  # installed (gitignored in real repo)
        self.write("control/app/control.py", "# new\n"); self.commit("page tweak")
        r = nc.refresh(fetch=True)["repo"]
        self.assertEqual(r["incoming_areas"], ["control"])
        # control/.env is untracked, so the checkout is still clean.
        self.request("apply-update"); nc.process()
        self.assertIn("control restart", self.calls_log())

    def test_manual_steps_reported(self):
        areas, manual = nc.classify(["monitoring/exporter/pulse-node-metrics.py", "control/systemd/x.service",
                                     "tailscale/install.sh"])
        self.assertEqual(manual, ["./control/install.sh", "./monitoring/install.sh", "./tailscale/install.sh"])
        self.assertFalse(any(areas.values()))
        # The cable modem helper is installed by monitoring/install.sh; its other files only restart monitoring.
        areas, manual = nc.classify(["monitoring/uci/pulse-uci-metrics.py", "monitoring/uci/pulse-uci-metrics.timer"])
        self.assertEqual(manual, ["./monitoring/install.sh"]); self.assertFalse(any(areas.values()))
        areas, manual = nc.classify(["monitoring/uci/README.md"])
        self.assertTrue(areas["monitoring"]); self.assertEqual(manual, [])
        areas, manual = nc.classify(["tailscale/Corefile"])
        self.assertTrue(areas["tailscale"]); self.assertEqual(manual, [])
        # The validator is never restarted by an update, only flagged.
        areas, manual = nc.classify(["validator/docker-compose.yml", "validator/README.md"])
        self.assertFalse(any(areas.values()))
        self.assertEqual(manual, ["sudo ./validator/restart.sh (only if the validator is switched on)"])
        # mev/: update.sh updates the sidecar (when switched on); the docs change nothing.
        areas, manual = nc.classify(["mev/docker-compose.yml"])
        self.assertTrue(areas["node"]); self.assertEqual(manual, [])
        areas, manual = nc.classify(["mev/lib.sh", "mev/mev.sh"])
        self.assertTrue(areas["node"]); self.assertEqual(manual, [])
        # The root switch is a copy installed by control/install.sh.
        areas, manual = nc.classify(["control/mev-switch.sh"])
        self.assertFalse(any(areas.values())); self.assertEqual(manual, ["./control/install.sh"])
        # node-logs.py re-executes itself; it must not trigger a page rebuild.
        areas, manual = nc.classify(["control/node-logs.py"])
        self.assertFalse(any(areas.values())); self.assertEqual(manual, [])

    def test_stop_then_start(self):
        for name in ("stop.sh", "start.sh"):
            self.write(name, f'#!/bin/sh\necho "{name} ran" >> "{self.calls}"\n', mode=0o755, root=self.repo)
        self.request("stop-node"); nc.process()
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("stays down until Start node", h["summary"])
        self.assertIn("stop.sh ran", self.calls_log())
        self.assertTrue(os.path.exists(os.path.join(self.state, "stopped.json")))
        self.request("start-node", rid="00000000000000d2"); nc.process()
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("start.sh ran", self.calls_log())
        self.assertFalse(os.path.exists(os.path.join(self.state, "stopped.json")))

    def test_stop_then_start_validator(self):
        for name in ("validator/stop.sh", "validator/resume.sh"):
            self.write(name, f'#!/bin/sh\necho "{name} ran" >> "{self.calls}"\n', mode=0o755, root=self.repo)
        self.request("stop-validator"); nc.process()
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("stays down until Start validator", h["summary"])
        self.assertIn("validator/stop.sh ran", self.calls_log())
        self.request("start-validator", rid="00000000000000d3"); nc.process()
        h = self.history()[-1]
        self.assertTrue(h["ok"], h); self.assertIn("doppelganger", h["summary"])
        self.assertIn("validator/resume.sh ran", self.calls_log())
        # The node's own stop marker is untouched by either.
        self.assertFalse(os.path.exists(os.path.join(self.state, "stopped.json")))

    def test_validator_status(self):
        data = os.path.join(self.tmp, "chain")
        self.write(".env", f"DATA_DIR={data}\n", root=self.repo)
        self.write("validator/.env", 'FEE_RECIPIENT="0x000000000000000000000000000000000000dEaD"\n', root=self.repo)
        v = nc.validator_status()
        self.assertEqual((v["enabled"], v["since"]), (False, None))
        self.assertEqual(v["fee_recipient"], "0x000000000000000000000000000000000000dEaD")
        self.write("validator/ENABLED", "2026-10-25T20:00:00Z\n", root=data)
        v = nc.validator_status()
        self.assertEqual((v["enabled"], v["since"]), (True, "2026-10-25T20:00:00Z"))
        self.assertIn("validator", nc.refresh(fetch=False))

    def test_mev_status(self):
        # Off: no settings, no sidecar, beacon without a relay (fake docker inspect fails).
        m = nc.mev_status({})
        self.assertEqual((m["enabled"], m["running"], m["beacon_uses"], m["relay_ok"], m["validator_builder"]),
                         (False, False, False, None, False))
        self.assertEqual((m["relay"], m["min_bid"]), ("boost-relay.vouch.run", "2000"))
        # On: .env says so, the sidecar runs, the beacon was started with the relay flag.
        self.write(".env", "MEV_BOOST_ENABLED=1\nMEV_BOOST_MIN_BID=5000\n"
                   "MEV_BOOST_RELAY=https://0xabc@relay.example\n", root=self.repo)
        bindir = os.path.dirname(shutil.which("docker"))
        with open(os.path.join(bindir, "docker"), "w") as fh:
            fh.write('#!/bin/sh\nprintf -- "--pulsechain\\n--http-mev-relay=http://127.0.0.1:18550\\n--enable-builder=true\\n"\n')
        nc.MEV_STATUS_URL = "http://127.0.0.1:9/nothing-listens-here"
        m = nc.mev_status({"pulse-mev-boost": {"running": True}})
        self.assertEqual((m["enabled"], m["running"], m["beacon_uses"], m["relay_ok"], m["validator_builder"]),
                         (True, True, True, False, True))
        self.assertEqual((m["relay"], m["min_bid"]), ("relay.example", "5000"))
        self.assertIn("mev", nc.refresh(fetch=False))

    def test_mev_switch_through_root_service(self):
        import threading
        req_dir, out_dir = os.path.join(self.tmp, "mev-request"), os.path.join(self.tmp, "mev-result")
        orig = (nc.MEV_REQ_DIR, nc.MEV_OUT_DIR, nc.MEV_WAIT, nc.MEV_POLL)
        self.addCleanup(lambda: setattr(nc, "MEV_REQ_DIR", orig[0]) or setattr(nc, "MEV_OUT_DIR", orig[1])
                        or setattr(nc, "MEV_WAIT", orig[2]) or setattr(nc, "MEV_POLL", orig[3]))
        nc.MEV_REQ_DIR, nc.MEV_OUT_DIR, nc.MEV_WAIT, nc.MEV_POLL = req_dir, out_dir, 5, 0.05
        # Not installed: fails at once with the fix.
        ok, summary = nc.act_mev("on")([])
        self.assertFalse(ok); self.assertIn("./control/install.sh", summary)
        self.assertFalse(nc.mev_status({})["switch_ready"])
        os.makedirs(req_dir); os.makedirs(out_dir)
        self.assertTrue(nc.mev_status({})["switch_ready"])

        def fake_root(rc, seen):
            """Plays node-control-mev.service: take the request, write the log and result."""
            path = os.path.join(req_dir, "request")
            for _ in range(200):
                if os.path.exists(path):
                    word, rid = open(path).read().split()
                    os.remove(path)
                    seen.append(word)
                    with open(os.path.join(out_dir, f"{rid}.log"), "w") as fh:
                        fh.write(f"MEV-Boost is {word}.\n")
                    with open(os.path.join(out_dir, "result.json"), "w") as fh:
                        json.dump({"id": rid, "word": word, "rc": rc}, fh)
                    return
                time.sleep(0.02)

        for word, rc in (("on", 0), ("off", 0), ("on", 1)):
            seen, log = [], []
            t = threading.Thread(target=fake_root, args=(rc, seen)); t.start()
            ok, summary = nc.act_mev(word)(log)
            t.join()
            self.assertEqual(seen, [word])
            self.assertEqual(ok, rc == 0, summary)
            self.assertIn(f"MEV-Boost is {word}.", "\n".join(log))
            self.assertIn("FAILED" if rc else ("switched " + word), summary)
        # Restart validator goes the same way, but only once the installed root script knows it.
        orig_switch = nc.ROOT_SWITCH
        self.addCleanup(lambda: setattr(nc, "ROOT_SWITCH", orig_switch))
        nc.ROOT_SWITCH = os.path.join(self.tmp, "installed-switch.sh")
        for old in (None, "^(on|off) "):
            if old:
                with open(nc.ROOT_SWITCH, "w") as fh:
                    fh.write(old)
            self.assertFalse(nc.validator_status()["restart_ready"])
            ok, summary = nc.act_restart_validator([])
            self.assertFalse(ok); self.assertIn("./control/install.sh", summary)
            self.assertFalse(os.path.exists(os.path.join(req_dir, "request")))
        shutil.copy(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mev-switch.sh"), nc.ROOT_SWITCH)
        self.assertTrue(nc.validator_status()["restart_ready"])
        for rc in (0, 1):
            seen, log = [], []
            t = threading.Thread(target=fake_root, args=(rc, seen)); t.start()
            ok, summary = nc.HANDLERS["restart-validator"](log)
            t.join()
            self.assertEqual(seen, ["restart-validator"]); self.assertEqual(ok, rc == 0, summary)
            self.assertIn("FAILED" if rc else "doppelganger", summary)
            self.assertIn("$ ./validator/restart.sh", "\n".join(log))
        # Nobody answers: gives up and withdraws the request so it can't run later.
        nc.MEV_WAIT = 0.3
        ok, summary = nc.act_mev("off")([])
        self.assertFalse(ok); self.assertIn("no answer", summary)
        self.assertFalse(os.path.exists(os.path.join(req_dir, "request")))

    def test_container_status_survives_a_missing_container(self):
        # docker inspect prints the containers it found, then an error for the rest.
        bindir = os.path.dirname(shutil.which("docker"))
        with open(os.path.join(bindir, "docker"), "w") as fh:
            fh.write('#!/bin/sh\necho \'[{"Name": "/pulse-geth", "State": {"Status": "running", "Running": true}}]\'\n'
                     'echo "Error: No such object: pulse-validator" >&2\nexit 1\n')
        c = nc.container_status()
        self.assertTrue(c["pulse-geth"]["running"])
        self.assertEqual(c["pulse-validator"]["status"], "not installed")

    def test_restart_actions_call_compose(self):
        self.request("restart-geth"); nc.process()
        self.assertIn("docker compose restart geth", self.calls_log())
        self.request("restart-node", rid="00000000000000b2"); nc.process()
        self.assertTrue(self.history()[-1]["ok"])

    def test_bad_requests_rejected_and_removed(self):
        self.request(None, rid="c1", raw="{not json")
        self.request(None, rid="c2", raw=json.dumps({"action": "rm -rf /", "id": "x"}))
        self.request(None, rid="c3", raw="x" * (nc.MAX_REQUEST_BYTES + 10))
        nc.process()
        summaries = [h["summary"] for h in self.history()]
        self.assertEqual(len(summaries), 3)
        self.assertTrue(all(s.startswith("rejected") for s in summaries), summaries)
        self.assertEqual(os.listdir(self.req), [])
        self.assertNotIn("docker compose", self.calls_log())

    def test_rollback_without_update(self):
        self.request("rollback"); nc.process()
        h = self.history()[-1]
        self.assertFalse(h["ok"]); self.assertIn("nothing to roll back", h["summary"])


COMPOSE = """x-logging: &default-logging
  driver: json-file
services:
  # go-pulse
  geth:
    image: ${GETH_IMAGE}
    command:
      - --cache=1024
  # ---- Prysm
  beacon:
    image: ${BEACON_IMAGE}
    command:
      - --p2p-max-peers=150
"""


class ChangedClientsTest(unittest.TestCase):
    PINS = {"geth": "go-pulse:v3.3.0@sha256:aa", "beacon": "beacon-chain:v2.3.0@sha256:bb"}

    def changed(self, new, new_pins=None):
        return nc.changed_clients(COMPOSE, new, self.PINS, new_pins or self.PINS)

    def test_only_the_edited_client(self):
        self.assertEqual(self.changed(COMPOSE.replace("--p2p-max-peers=150", "--p2p-max-peers=150\n      - --p2p-host-dns=x")), ["beacon"])
        self.assertEqual(self.changed(COMPOSE.replace("--cache=1024", "--cache=2048")), ["geth"])

    def test_comments_and_blank_lines_restart_nothing(self):
        self.assertEqual(self.changed(COMPOSE.replace("# go-pulse", "# go-pulse, reworded\n\n")), [])
        self.assertEqual(self.changed(COMPOSE.replace("# ---- Prysm", "  # Prysm, new note")), [])

    def test_shared_settings_restart_both(self):
        self.assertEqual(self.changed(COMPOSE.replace("driver: json-file", "driver: local")), ["geth", "beacon"])

    def test_image_pin_change_even_digest_only(self):
        pins = dict(self.PINS, beacon="beacon-chain:v2.3.0@sha256:cc")
        self.assertEqual(self.changed(COMPOSE, pins), ["beacon"])

    def test_new_service_alone_restarts_neither_client(self):
        self.assertEqual(self.changed(COMPOSE + "  extra:\n    image: x\n"), [])

    def test_report_names_what_restarted(self):
        """followups compares the clients' start times before and after update.sh."""
        seq = iter([{"pulse-geth": {"started_at": "A"}, "pulse-beacon": {"started_at": "B"}},
                    {"pulse-geth": {"started_at": "A"}, "pulse-beacon": {"started_at": "C"}}])
        old_cs, old_run = nc.container_status, nc.run
        try:
            nc.container_status = lambda: next(seq)
            nc.run = lambda cmd, timeout=120, cwd=None: (0, "ok")
            ok, done = nc.followups(["docker-compose.yml"], [])
        finally:
            nc.container_status, nc.run = old_cs, old_run
        self.assertTrue(ok)
        self.assertEqual(done, ["Prysm restarted (go-pulse kept running)"])


class WatchdogTest(unittest.TestCase):
    """The watchdog with a fake docker: containers' resolv.conf files and Prysm's start time."""

    T = 1_800_000_000  # "now" in the tests

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state"); os.makedirs(self.state)
        self.dock = os.path.join(self.tmp, "docker-state"); os.makedirs(self.dock)
        self.calls = os.path.join(self.tmp, "calls.log")
        bindir = os.path.join(self.tmp, "bin"); os.makedirs(bindir)
        # ps: names in docker-state/ps; cp: tar of docker-state/<name>/resolv.conf;
        # inspect: docker-state/inspect.json; anything else: logged, succeeds.
        with open(os.path.join(bindir, "docker"), "w") as fh:
            fh.write(f'#!/bin/sh\nD="{self.dock}"\necho "docker $*" >> "{self.calls}"\n'
                     'case "$1" in\n'
                     '  ps) cat "$D/ps" ;;\n'
                     '  cp) n="${2%%:*}"; [ -f "$D/$n/resolv.conf" ] || exit 1; COPYFILE_DISABLE=1 tar -cf - -C "$D/$n" resolv.conf ;;\n'
                     '  inspect) cat "$D/inspect.json" ;;\n'
                     'esac\nexit 0\n')
        os.chmod(os.path.join(bindir, "docker"), 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + self.old_path
        self.host_resolv = os.path.join(self.tmp, "resolv.conf")
        self.write(self.host_resolv, "# dhcpcd\nnameserver 192.0.2.53\n")
        nc.STATE_DIR, nc.REPO, nc.HOST_RESOLV = self.state, self.tmp, self.host_resolv
        self.old_peers = nc.peer_counts
        self.peers = (50, 40)
        nc.peer_counts = lambda: self.peers
        self.old_resolve, self.old_adv = nc.resolve_ipv4, nc.advertised_ipv4
        self.resolved, self.advertised = ["198.51.100.7"], ["198.51.100.7"]
        nc.resolve_ipv4 = lambda name: self.resolved
        nc.advertised_ipv4 = lambda: self.advertised
        self.old_wan, self.wan = nc.wan_ipv4, "198.51.100.7"
        self.old_is_public = nc.is_public
        nc.wan_ipv4 = lambda: self.wan
        self.containers({}, beacon_started=self.T - 3600)

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        nc.peer_counts = self.old_peers
        nc.resolve_ipv4, nc.advertised_ipv4 = self.old_resolve, self.old_adv
        nc.wan_ipv4 = self.old_wan
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def containers(self, resolv, beacon_started, beacon_running=True):
        """resolv: {name: resolv.conf text}; every name is listed as running."""
        self.write(os.path.join(self.dock, "ps"), "".join(f"{n}\n" for n in resolv))
        for name, text in resolv.items():
            self.write(os.path.join(self.dock, name, "resolv.conf"), text)
        started = dt.datetime.fromtimestamp(beacon_started, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        self.write(os.path.join(self.dock, "inspect.json"), json.dumps(
            [{"Name": "/pulse-beacon", "State": {"Running": beacon_running, "StartedAt": started}}]))

    def calls_log(self):
        if not os.path.exists(self.calls):
            return ""
        with open(self.calls) as fh:
            return fh.read()

    def history(self):
        path = os.path.join(self.state, "history.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(l) for l in fh.read().splitlines()]

    # --- DNS ---------------------------------------------------------------------
    def test_restarts_container_without_dns_but_not_node_clients(self):
        empty = "# Generated by Docker Engine.\n# Overrides: []\n"
        self.containers({"pulse-grafana": empty, "pulse-caddy": "nameserver 192.0.2.53\n",
                         "pulse-geth": empty, "pulse-beacon": empty, "pulse-validator": empty},
                        beacon_started=self.T - 3600)
        done = nc.watchdog(self.T)
        self.assertEqual(done, [(True, "restarted pulse-grafana: it started without a DNS server")])
        log = self.calls_log()
        self.assertIn("docker restart pulse-grafana", log)
        for name in ("pulse-caddy", "pulse-geth", "pulse-beacon", "pulse-validator"):
            self.assertNotIn(f"docker restart {name}", log)
        h = self.history()[-1]
        self.assertEqual((h["action"], h["by"], h["ok"]), ("watchdog", "watchdog", True))
        # Still empty a minute later (say the restart didn't help): no restart loop.
        self.assertEqual(nc.watchdog(self.T + 60), [])
        self.assertEqual(self.calls_log().count("docker restart pulse-grafana"), 1)
        # An hour later it tries again.
        self.assertEqual(len(nc.watchdog(self.T + 3601)), 1)

    def test_no_dns_restart_while_host_has_no_dns_either(self):
        self.write(self.host_resolv, "# dhcpcd: no lease yet\n")
        self.containers({"pulse-grafana": "# empty\n"}, beacon_started=self.T - 3600)
        self.assertEqual(nc.watchdog(self.T), [])
        self.assertNotIn("docker restart", self.calls_log())
        self.assertEqual(self.history(), [])

    # --- Prysm -------------------------------------------------------------------
    def test_prysm_restarted_after_ten_minutes_at_zero_peers(self):
        self.peers = (50, 0)
        self.assertEqual(nc.watchdog(self.T), [])            # starts counting
        self.assertEqual(nc.watchdog(self.T + 300), [])      # 5 min: not yet
        done = nc.watchdog(self.T + 600)
        self.assertEqual(len(done), 1); self.assertTrue(done[0][0])
        self.assertIn("Prysm stuck at 0 peers", done[0][1])
        self.assertIn("docker compose restart beacon", self.calls_log())
        # Still at 0 afterwards: no second restart within the hour.
        for m in range(11, 60):
            nc.watchdog(self.T + m * 60)
        self.assertEqual(self.calls_log().count("compose restart beacon"), 1)

    def test_prysm_peers_coming_back_resets_the_count(self):
        self.peers = (50, 0); nc.watchdog(self.T)
        self.peers = (50, 3); nc.watchdog(self.T + 300)
        self.peers = (50, 0); nc.watchdog(self.T + 400)
        self.assertEqual(nc.watchdog(self.T + 700), [])      # only 5 min since it dropped again
        self.assertNotIn("compose restart", self.calls_log())

    def test_prysm_left_alone_when_not_its_fault(self):
        cases = {
            "go-pulse has no peers either (network down)": dict(peers=(0, 0)),
            "go-pulse not answering": dict(peers=(None, 0)),
            "Prysm not answering": dict(peers=(50, None)),
            # Up 1 min at the start, so still under 10 min at the last check below.
            "Prysm only just started": dict(peers=(50, 0), started=self.T - 60, minutes=8),
            "Prysm container stopped": dict(peers=(50, 0), running=False),
            "node stopped on purpose": dict(peers=(50, 0), stopped=True),
        }
        for why, c in cases.items():
            with self.subTest(why):
                for f in ("watchdog.json", "stopped.json", "../calls.log"):
                    if os.path.exists(os.path.join(self.state, f)):
                        os.remove(os.path.join(self.state, f))
                if c.get("stopped"):
                    self.write(os.path.join(self.state, "stopped.json"), "{}")
                self.peers = c["peers"]
                self.containers({}, beacon_started=c.get("started", self.T - 3600),
                                beacon_running=c.get("running", True))
                for m in range(0, c.get("minutes", 30)):
                    nc.watchdog(self.T + m * 60)
                self.assertNotIn("compose restart", self.calls_log())

    # --- Prysm's advertised address ----------------------------------------------
    def set_dns(self, name="node.ddns.example"):
        self.write(os.path.join(self.tmp, ".env"), f"BEACON_P2P_HOST_DNS={name}\n")

    def test_prysm_restarted_when_it_advertises_the_lan_ip(self):
        self.set_dns()
        self.advertised = ["192.168.1.10"]
        self.assertEqual(nc.watchdog(self.T), [])            # starts counting
        self.assertEqual(nc.watchdog(self.T + 600), [])      # 10 min: not yet
        done = nc.watchdog(self.T + 900)
        self.assertEqual(len(done), 1); self.assertTrue(done[0][0])
        self.assertIn("Prysm advertised 192.168.1.10 instead of 198.51.100.7 (node.ddns.example)",
                      self.history()[-1]["summary"])
        self.assertIn("docker compose restart beacon", self.calls_log())
        for m in range(16, 75):                              # no second restart within the hour
            nc.watchdog(self.T + m * 60)
        self.assertEqual(self.calls_log().count("compose restart beacon"), 1)

    def test_prysm_restarted_after_a_wan_ip_change(self):
        self.set_dns()
        self.resolved = ["203.0.113.9"]                      # DDNS moved; Prysm still has the old IP
        for m in range(0, 16):
            nc.watchdog(self.T + m * 60)
        self.assertEqual(self.calls_log().count("compose restart beacon"), 1)

    def test_prysm_address_left_alone(self):
        cases = {
            "no BEACON_P2P_HOST_DNS set": dict(dns=None, adv=["192.168.1.10"]),
            "advertised address matches": dict(adv=["192.168.1.10", "198.51.100.7"]),
            "name doesn't resolve (DNS problem, not Prysm's)": dict(res=None, adv=["192.168.1.10"]),
            "Prysm not answering": dict(adv=None),
            "Prysm only just started": dict(adv=["192.168.1.10"], started=self.T - 60, minutes=20),
            "node stopped on purpose": dict(adv=["192.168.1.10"], stopped=True),
        }
        for why, c in cases.items():
            with self.subTest(why):
                for f in ("watchdog.json", "stopped.json", "../calls.log", "../.env"):
                    if os.path.exists(os.path.join(self.state, f)):
                        os.remove(os.path.join(self.state, f))
                if c.get("dns", "x") is not None:
                    self.set_dns()
                if c.get("stopped"):
                    self.write(os.path.join(self.state, "stopped.json"), "{}")
                self.resolved = c.get("res", ["198.51.100.7"])
                self.advertised = c["adv"]
                self.containers({}, beacon_started=c.get("started", self.T - 3600))
                for m in range(0, c.get("minutes", 30)):
                    nc.watchdog(self.T + m * 60)
                self.assertNotIn("compose restart", self.calls_log())

    def test_block_answers_are_not_a_wan_ip_change(self):
        """2026-11-28: the DDNS name resolved to 0.0.0.0 (a DNS filter's block answer)
        and Prysm was restarted for it. Such answers count as no answer."""
        nc.resolve_ipv4 = self.old_resolve
        old = nc.socket.getaddrinfo
        try:
            for answer in ("0.0.0.0", "192.168.1.10", "203.0.113.250", "127.0.0.1"):
                nc.socket.getaddrinfo = lambda *a, ip=answer, **k: [(2, 1, 6, "", (ip, 0))]
                self.assertIsNone(nc.resolve_ipv4("node.ddns.example"), answer)
            nc.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("0.0.0.0", 0)), (2, 1, 6, "", ("1.1.1.1", 0))]
            self.assertEqual(nc.resolve_ipv4("node.ddns.example"), ["1.1.1.1"])
            # And end to end: a blocked name never restarts Prysm.
            nc.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("0.0.0.0", 0))]
            self.set_dns(); self.advertised = ["192.168.1.10", "1.1.1.1"]
            for m in range(0, 90):
                nc.watchdog(self.T + m * 60)
            self.assertNotIn("compose restart", self.calls_log())
        finally:
            nc.socket.getaddrinfo = old

    # --- WAN IP mode (BEACON_P2P_HOST_IP_AUTO=1, no DNS name) ----------------------
    # The real check only accepts public addresses; the fake returns test ones as given.
    def env_text(self):
        with open(os.path.join(self.tmp, ".env")) as fh:
            return fh.read()

    def test_wan_mode_first_switch_on_pins_the_ip(self):
        self.write(os.path.join(self.tmp, ".env"), "# my settings\nHTTP_ADDR=127.0.0.1\nBEACON_P2P_HOST_IP_AUTO=1\n")
        self.assertEqual(nc.watchdog(self.T), [])                    # seen once: wait
        self.assertEqual(nc.watchdog(self.T + 60), [])               # not checked again yet
        done = nc.watchdog(self.T + 300)                             # same answer 5 min later
        self.assertEqual(done, [(True, "Prysm's public IP set to 198.51.100.7 (was not set): recreated Prysm")])
        self.assertEqual(self.env_text(), "# my settings\nHTTP_ADDR=127.0.0.1\nBEACON_P2P_HOST_IP_AUTO=1\n"
                                          "BEACON_P2P_HOST_IP=198.51.100.7\n")
        log = self.calls_log()
        self.assertIn("docker compose up -d --no-deps beacon", log)
        self.assertNotRegex(log, r"(restart|up|stop)[^\n]*geth")   # go-pulse never touched
        for m in range(6, 120):                                      # steady: nothing more
            nc.watchdog(self.T + m * 60)
        self.assertEqual(self.calls_log().count("compose up"), 1)

    def test_wan_mode_follows_a_wan_change(self):
        self.write(os.path.join(self.tmp, ".env"), "BEACON_P2P_HOST_IP_AUTO=1\nBEACON_P2P_HOST_IP=198.51.100.7\n")
        self.assertEqual(nc.watchdog(self.T), [])
        self.wan = "203.0.113.9"
        self.assertEqual(nc.watchdog(self.T + 300), [])
        done = nc.watchdog(self.T + 600)
        self.assertEqual(done[0][1], "Prysm's public IP set to 203.0.113.9 (was 198.51.100.7): recreated Prysm")
        self.assertIn("BEACON_P2P_HOST_IP=203.0.113.9\n", self.env_text())
        self.assertNotIn("198.51.100.7", self.env_text())

    def test_wan_mode_ignores_one_odd_answer_and_no_answer(self):
        self.write(os.path.join(self.tmp, ".env"), "BEACON_P2P_HOST_IP_AUTO=1\nBEACON_P2P_HOST_IP=198.51.100.7\n")
        self.wan = "203.0.113.9"; nc.watchdog(self.T)                 # odd once ...
        self.wan = "198.51.100.7"; nc.watchdog(self.T + 300)          # ... then back
        self.wan = None
        for m in range(10, 60):                                       # Cloudflare unreachable
            nc.watchdog(self.T + m * 60)
        self.assertNotIn("compose up", self.calls_log())
        self.assertIn("BEACON_P2P_HOST_IP=198.51.100.7", self.env_text())

    def test_wan_mode_left_alone(self):
        cases = {
            "mode off": "BEACON_P2P_HOST_IP=198.51.100.7\n",
            "a DNS name is set (that mode wins)": "BEACON_P2P_HOST_IP_AUTO=1\nBEACON_P2P_HOST_DNS=node.ddns.example\n",
            "node stopped on purpose": "BEACON_P2P_HOST_IP_AUTO=1\n",
        }
        for why, env in cases.items():
            with self.subTest(why):
                for f in ("watchdog.json", "stopped.json", "../calls.log"):
                    if os.path.exists(os.path.join(self.state, f)):
                        os.remove(os.path.join(self.state, f))
                self.write(os.path.join(self.tmp, ".env"), env)
                if why == "node stopped on purpose":
                    self.write(os.path.join(self.state, "stopped.json"), "{}")
                self.wan = "203.0.113.9"
                for m in range(0, 30):
                    nc.watchdog(self.T + m * 60)
                self.assertNotIn("compose up", self.calls_log())
                self.assertEqual(self.env_text(), env)

    def test_wan_mode_restarts_prysm_advertising_something_else(self):
        """With the IP pinned, the address check compares against it (no DNS involved)."""
        self.write(os.path.join(self.tmp, ".env"), "BEACON_P2P_HOST_IP_AUTO=1\nBEACON_P2P_HOST_IP=198.51.100.7\n")
        nc.is_public = lambda ip: True   # test addresses stand in for public ones
        try:
            self.advertised = ["192.168.1.10"]
            for m in range(0, 16):
                nc.watchdog(self.T + m * 60)
        finally:
            nc.is_public = self.old_is_public
        self.assertEqual(self.calls_log().count("compose restart beacon"), 1)
        self.assertIn("instead of 198.51.100.7 (BEACON_P2P_HOST_IP)", self.history()[-1]["summary"])

    def test_wan_ipv4_reads_cloudflare_trace(self):
        nc.wan_ipv4 = self.old_wan
        old = nc.urllib.request.urlopen

        class Resp:
            def __init__(self, body): self.body = body
            def read(self, n): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False
        try:
            nc.urllib.request.urlopen = lambda url, timeout=5: Resp(b"fl=1\nh=1.1.1.1\nip=1.1.1.1\nts=1\n")
            self.assertEqual(nc.wan_ipv4(), "1.1.1.1")
            for body in (b"ip=192.168.1.10\n", b"ip=2001:db8::1\n", b"ip=0.0.0.0\n", b"no ip here\n"):
                nc.urllib.request.urlopen = lambda url, timeout=5, b=body: Resp(b)
                self.assertIsNone(nc.wan_ipv4(), body)
            def down(url, timeout=5):
                raise OSError("unreachable")
            nc.urllib.request.urlopen = down
            self.assertIsNone(nc.wan_ipv4())
        finally:
            nc.urllib.request.urlopen = old

    def test_set_env_value_keeps_the_rest(self):
        path = os.path.join(self.tmp, "x.env")
        self.write(path, "# BEACON_P2P_HOST_IP=example\nA=1\nBEACON_P2P_HOST_IP=1\nB=2\nBEACON_P2P_HOST_IP=2\n")
        os.chmod(path, 0o600)
        nc.set_env_value(path, "BEACON_P2P_HOST_IP", "9")
        with open(path) as fh:
            self.assertEqual(fh.read(), "# BEACON_P2P_HOST_IP=example\nA=1\nBEACON_P2P_HOST_IP=9\nB=2\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_advertised_ipv4_reads_the_identity_endpoint(self):
        nc.advertised_ipv4 = self.old_adv
        old = nc.fetch_json
        try:
            nc.fetch_json = lambda url, body=None: {"data": {
                "p2p_addresses": ["/ip4/192.168.1.10/tcp/13000/p2p/16Uiu2HAm"],
                "discovery_addresses": ["/ip4/198.51.100.7/udp/12000/p2p/16Uiu2HAm"]}}
            self.assertEqual(nc.advertised_ipv4(), ["192.168.1.10", "198.51.100.7"])
            nc.fetch_json = lambda url, body=None: None
            self.assertIsNone(nc.advertised_ipv4())
        finally:
            nc.fetch_json = old

    def test_skips_while_an_action_holds_the_lock(self):
        self.peers = (50, 0)
        with nc.Lock():
            self.assertEqual(nc.main(["node-control.py", "watchdog"]), 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "watchdog.json")))


if __name__ == "__main__":
    unittest.main()
