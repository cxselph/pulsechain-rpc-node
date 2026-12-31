"""proposal_mail.py: what is emailed, once each, without a mail server."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import proposal_mail as pm  # noqa: E402

PK1, PK2 = "0x" + "ab" * 48, "0x" + "cd" * 48
NOW = 1_798_333_200  # 2026-12-26 20:00:00 EST
ENV = {("monitoring", "GF_SMTP_ENABLED"): "true", ("monitoring", "GF_SMTP_HOST"): "mail.example.com:587",
       ("monitoring", "GF_SMTP_STARTTLS_POLICY"): "MandatoryStartTLS",
       ("monitoring", "GF_SMTP_USER"): "u", ("monitoring", "GF_SMTP_PASSWORD"): "secret",
       ("monitoring", "GF_SMTP_FROM_ADDRESS"): "node@example.com",
       ("monitoring", "ALERT_EMAIL_TO"): "a@example.com, b@example.com",
       ("control", "PUBLIC_HOSTNAME"): "rpc.example.com", ("control", "CONTROL_TIMEZONE"): "America/New_York"}


def cfg(**control):
    env = {**ENV, **{("control", k): v for k, v in control.items()}}
    return pm.settings(lambda part, key: env.get((part, key), ""))


class ProposalMailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sent, self.down = [], False

    def sender(self, _cfg, subject, body):
        if self.down:
            raise OSError("no DNS")
        self.sent.append((subject, body))

    def go(self, proposals=(), upcoming=(), now=NOW, c=None):
        with open(os.path.join(self.tmp, "proposals.json"), "w") as fh:
            json.dump({"proposals": list(proposals), "upcoming": list(upcoming)}, fh)
        return pm.run(self.tmp, c or cfg(), [PK1, PK2], now, self.sender)

    def duty(self, slot=500, t=NOW + 400, **extra):
        return {"slot": slot, "time": t, "pubkey": PK1, "index": "115174", **extra}

    def done(self, slot=500, t=NOW + 10, **extra):
        return self.duty(slot, t, **{"status": "proposed", "block_number": 28408499, "txs": 197,
                                     "tips_wei": str(429815_740000000000000000), "recipient_ok": True, **extra})

    def test_heads_up_once_from_upcoming_through_scheduled(self):
        self.go(upcoming=[self.duty()])
        self.go(proposals=[self.duty(status="scheduled")], now=NOW + 60)
        self.assertEqual(len(self.sent), 1)
        subject, body = self.sent[0]
        self.assertEqual(subject, "Block due at " + pm.when(NOW + 400, "America/New_York") + ": validator #1 (115174)")
        self.assertIn("EST", subject)
        self.assertIn("6 min 40 s", body)
        self.assertIn("https://gaswithfriends.com", body)

    def test_no_heads_up_when_too_late(self):
        self.go(proposals=[self.duty(t=NOW + 5, status="scheduled")])
        self.assertEqual(self.sent, [])

    def test_report_after_heads_up(self):
        self.go(upcoming=[self.duty()])
        self.go(proposals=[self.done(t=NOW + 400, builder=True)], now=NOW + 460)
        self.go(proposals=[self.done(t=NOW + 400, builder=True)], now=NOW + 520)
        self.assertEqual(len(self.sent), 2)
        subject, body = self.sent[1]
        self.assertEqual(subject, "Block 28,408,499 proposed by validator #1 (115174): 429,815.74 PLS")
        self.assertIn("197", body)
        self.assertIn("a builder (MEV-Boost)", body)
        self.assertIn("https://rpc.example.com/validator/block/28408499", body)

    def test_missed(self):
        self.go()
        self.go(proposals=[self.duty(t=NOW + 10, pubkey=PK2, index=None, status="missed", reason="no block")], now=NOW + 90)
        self.assertEqual(self.sent[0][0], "MISSED block: validator #2")
        self.assertIn("no block", self.sent[0][1])

    def test_unknown_amount_and_wrong_recipient(self):
        self.go()
        self.go(proposals=[self.done(1, tips_error="timeout", tips_wei=None),
                           self.done(2, recipient_ok=False, fee_recipient="0xdead")], now=NOW + 90)
        self.assertIn("amount not read", self.sent[0][0])
        self.assertIn("PAID ANOTHER FEE RECIPIENT", self.sent[1][0])
        self.assertIn("0xdead", self.sent[1][1])

    def test_history_is_not_emailed(self):
        self.go(proposals=[self.done(t=NOW - 3600)])
        self.assertEqual(self.sent, [])

    def test_failed_send_is_retried(self):
        self.down = True
        self.assertIn("will try again", self.go(upcoming=[self.duty()])[0])
        self.down = False
        self.go(upcoming=[self.duty()], now=NOW + 60)
        self.assertEqual(len(self.sent), 1)

    def test_modes(self):
        self.go(upcoming=[self.duty()], c=cfg(CONTROL_PROPOSAL_EMAILS="after"))
        self.go(upcoming=[self.duty()], c=cfg(CONTROL_PROPOSAL_EMAILS="off"))
        self.assertEqual(self.sent, [])
        self.assertIn("isn't", self.go(upcoming=[self.duty()], c=cfg(CONTROL_PROPOSAL_EMAILS="nope"))[0])
        # Off, a block, on again: the block in between is not reported.
        self.go(proposals=[self.done(t=NOW + 10)], now=NOW + 600)
        self.assertEqual(self.sent, [])

    def test_nothing_without_smtp_settings(self):
        c = cfg(); c["host"] = ""
        self.assertEqual(self.go(upcoming=[self.duty()], c=c), [])
        self.assertEqual(self.sent, [])
        self.assertFalse(pm.test_email(c, [PK1], NOW, self.sender)[0])

    def test_test_email_says_so(self):
        self.assertTrue(pm.test_email(cfg(), [PK1], NOW, self.sender)[0])
        self.assertTrue(self.sent[0][0].startswith("TEST, no block is due"))

    def test_password_only_after_starttls(self):
        with mock.patch.object(pm.smtplib, "SMTP") as smtp:
            conn = smtp.return_value
            conn.__enter__.return_value = conn
            pm.send(cfg(), "s", "b")
            names = [c[0] for c in conn.method_calls]
            self.assertLess(names.index("starttls"), names.index("login"))
            self.assertEqual(conn.send_message.call_args[0][0]["To"], "a@example.com, b@example.com")
            conn.reset_mock()
            conn.starttls.side_effect = pm.smtplib.SMTPNotSupportedError("no TLS")
            with self.assertRaises(pm.smtplib.SMTPNotSupportedError):
                pm.send(cfg(), "s", "b")
            conn.login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
