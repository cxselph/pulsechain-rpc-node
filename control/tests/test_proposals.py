"""proposals.py against a fake beacon node and go-pulse (no network)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import proposals as pr  # noqa: E402

PK = "0x" + "ab" * 48
OTHER = "0x" + "cd" * 48
FEE = "0x" + "11" * 20
GENESIS = 1_683_000_000


class FakeNode:
    """Answers the URLs proposals.py asks; slot -> block, epoch -> duties."""

    def __init__(self):
        self.head = 3200          # epoch 100
        self.syncing = False
        self.duties = {}          # epoch -> [(slot, pubkey, index)]
        self.blocks = {}          # slot -> block message
        self.receipts = {}        # block number -> receipts
        self.full = {}            # block number -> eth_getBlockByNumber(n, true)
        self.fail_old_duties = False
        self.calls = []

    def __call__(self, url, body=None, timeout=15):
        self.calls.append(url if body is None else body["method"])
        if body is not None:
            n = int(body["params"][0], 16)
            if body["method"] == "eth_getBlockByNumber":
                return {"result": self.full.get(n)}
            assert body["method"] == "eth_getBlockReceipts"
            return {"result": self.receipts.get(n, [])}
        path = url.split("3500", 1)[1]
        if path == "/eth/v1/node/syncing":
            return {"data": {"head_slot": str(self.head), "is_syncing": self.syncing}}
        if path == "/eth/v1/beacon/genesis":
            return {"data": {"genesis_time": str(GENESIS)}}
        if path == "/eth/v1/config/spec":
            return {"data": {"SECONDS_PER_SLOT": "10", "SLOTS_PER_EPOCH": "32"}}
        if path.startswith("/eth/v1/validator/duties/proposer/"):
            epoch = int(path.rsplit("/", 1)[1])
            if self.fail_old_duties and epoch < self.head // 32:
                raise RuntimeError("epoch too old")
            return {"data": [{"slot": str(s), "pubkey": pk, "validator_index": str(i)}
                             for s, pk, i in self.duties.get(epoch, [])]}
        if path.startswith("/eth/v2/beacon/blocks/"):
            slot = int(path.rsplit("/", 1)[1])
            if slot not in self.blocks:
                raise pr.NotFound(url)
            return {"data": {"message": self.blocks[slot]}}
        raise AssertionError(url)


def block(proposer, number, txs=2, recipient=FEE, base_fee=100, graffiti=b""):
    return {"proposer_index": str(proposer), "body": {"graffiti": "0x" + graffiti.ljust(32, b"\0").hex(), "execution_payload": {
        "block_number": str(number), "block_hash": "0x" + "ee" * 32, "fee_recipient": recipient,
        "transactions": ["0x02"] * txs, "gas_used": "42000", "gas_limit": "30000000",
        "base_fee_per_gas": str(base_fee)}}}


class ProposalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.node = FakeNode()
        self.orig = pr.http_json
        pr.http_json = self.node

    def tearDown(self):
        pr.http_json = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_once(self, now=GENESIS + 40_000):
        return pr.track(self.tmp, "http://127.0.0.1:3500", "http://127.0.0.1:8545", [PK], FEE)

    def data(self):
        with open(os.path.join(self.tmp, "proposals.json")) as fh:
            return json.load(fh)

    def test_scheduled_then_proposed_with_tips(self):
        self.node.duties[100] = [(3210, PK, 77), (3211, OTHER, 5)]
        self.run_once()
        d = self.data()
        self.assertEqual([(p["slot"], p["status"]) for p in d["proposals"]], [(3210, "scheduled")])
        self.assertEqual(d["proposals"][0]["time"], GENESIS + 32100)
        # The slot passes and our block is there.
        self.node.head = 3215
        self.node.blocks[3210] = block(77, 25_000_000)
        self.node.receipts[25_000_000] = [
            {"gasUsed": hex(21000), "effectiveGasPrice": hex(150)},   # tip 50/gas
            {"gasUsed": hex(21000), "effectiveGasPrice": hex(100)},   # no tip
        ]
        log = self.run_once()
        p = self.data()["proposals"][0]
        self.assertEqual(p["status"], "proposed")
        self.assertEqual((p["block_number"], p["txs"], p["tips_wei"], p["recipient_ok"]),
                         (25_000_000, 2, str(21000 * 50), True))
        self.assertIn("proposed block 25000000 at slot 3210 (2 transactions)", log)

    def test_missed_and_other_proposer_and_wrong_recipient(self):
        self.node.duties[100] = [(3201, PK, 77), (3202, PK, 77), (3203, PK, 77)]
        self.run_once()
        self.node.head = 3210
        self.node.blocks[3202] = block(99, 1)                       # someone else's block
        self.node.blocks[3203] = block(77, 2, txs=0, recipient="0x" + "66" * 20)
        self.run_once()
        by = {p["slot"]: p for p in self.data()["proposals"]}
        self.assertEqual(by[3201]["status"], "missed")
        self.assertEqual(by[3202]["status"], "missed")
        self.assertIn("validator 99", by[3202]["reason"])
        self.assertEqual((by[3203]["status"], by[3203]["recipient_ok"], by[3203]["tips_wei"]), ("proposed", False, "0"))
        self.assertNotIn("eth_getBlockReceipts", self.node.calls)  # empty block: no receipts call

    def test_builder_block_counts_the_builder_payment(self):
        builder = "0x" + "b1" * 20
        self.node.duties[100] = [(3201, PK, 77), (3202, PK, 77)]
        self.run_once()
        self.node.head = 3210
        # 3201: a MEV-Boost block. The builder keeps the tips and pays us in its last transaction.
        self.node.blocks[3201] = block(77, 5, txs=3, recipient=builder)
        self.node.receipts[5] = [{"transactionHash": "0xa", "gasUsed": hex(21000), "effectiveGasPrice": hex(150), "status": "0x1"},
                                 {"transactionHash": "0xb", "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1"},
                                 {"transactionHash": "0xc", "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1"}]
        self.node.full[5] = {"transactions": [
            {"hash": "0xa", "from": "0x" + "22" * 20, "to": FEE, "value": hex(10**18)},  # someone else paying us: not the builder
            {"hash": "0xb", "from": builder.upper().replace("0X", "0x"), "to": "0x" + "33" * 20, "value": hex(1)},
            {"hash": "0xc", "from": builder, "to": FEE.upper().replace("0X", "0x"), "value": hex(7 * 10**18)}]}
        # 3202: pays someone else and has no transfer to us.
        self.node.blocks[3202] = block(77, 6, txs=1, recipient=builder)
        self.node.receipts[6] = [{"transactionHash": "0xd", "gasUsed": hex(21000), "effectiveGasPrice": hex(150), "status": "0x1"}]
        self.node.full[6] = {"transactions": [{"hash": "0xd", "from": builder, "to": FEE, "value": hex(5), "x": 0}]}
        self.node.receipts[6][0]["status"] = "0x0"   # the transfer failed: it paid nothing
        log = self.run_once()
        by = {p["slot"]: p for p in self.data()["proposals"]}
        b = by[3201]
        self.assertEqual((b["builder"], b["recipient_ok"], b["tips_wei"], b["block_tips_wei"]),
                         (True, True, str(7 * 10**18), str(21000 * 50)))
        self.assertIn("proposed block 5 at slot 3201 by a builder (3 transactions)", log)
        self.assertNotIn("builder", by[3202])
        self.assertEqual((by[3202]["recipient_ok"], by[3202]["tips_wei"]), (False, str(21000 * 50)))

    def second_address_block(self):
        # Block 28,401,598 (2026-12-25): tips to one builder address, our payment, last in
        # the block, from another.
        tips_to, payer = "0xcc67db0d9fb851667104a779dfc47dea9550e0d6", "0xbeb2b23ddaaf6dcc650a9e7370b04686ce1dd968"
        self.node.duties[100] = [(3201, PK, 77)]
        self.node.head = 3210
        self.node.blocks[3201] = block(77, 28_401_598, txs=2, recipient=tips_to)
        self.node.receipts[28_401_598] = [
            {"transactionHash": "0xa", "gasUsed": hex(21000), "effectiveGasPrice": hex(150), "status": "0x1"},
            {"transactionHash": "0xb", "gasUsed": hex(21000), "effectiveGasPrice": hex(100), "status": "0x1"}]
        self.node.full[28_401_598] = {"baseFeePerGas": hex(100), "transactions": [
            {"hash": "0xa", "from": "0x" + "22" * 20, "to": FEE, "value": hex(10**18)},  # not last, not the builder
            {"hash": "0xb", "from": payer, "to": FEE, "value": hex(11573053556111057821600)}]}

    def test_builder_paying_from_a_second_address(self):
        self.second_address_block()
        self.run_once()
        p = self.data()["proposals"][0]
        self.assertEqual((p["builder"], p["recipient_ok"], p["tips_wei"], p["block_tips_wei"]),
                         (True, True, "11573053556111057821600", str(21000 * 50)))

    def test_last_transaction_to_someone_else_stays_flagged(self):
        self.second_address_block()
        self.node.full[28_401_598]["transactions"][1]["to"] = "0x" + "33" * 20
        self.run_once()
        p = self.data()["proposals"][0]
        self.assertNotIn("builder", p)
        self.assertEqual((p["recipient_ok"], p["tips_wei"]), (False, str(21000 * 50)))
        before = len(self.node.calls)
        self.run_once()
        self.assertNotIn("eth_getBlockReceipts", self.node.calls[before:], "checked once per rule")

    def test_flagged_block_is_checked_again(self):
        self.second_address_block()
        self.run_once()
        d = self.data()                                 # as the older version recorded it
        p = d["proposals"][0]
        for k in ("builder", "block_tips_wei", "payment_rule"):
            del p[k]
        p.update(recipient_ok=False, tips_wei=str(21000 * 50))
        pr.write_json(os.path.join(self.tmp, "proposals.json"), d)
        full = self.node.full.pop(28_401_598)           # go-pulse can't answer: stays flagged
        self.run_once()
        self.assertFalse(self.data()["proposals"][0]["recipient_ok"])
        self.node.full[28_401_598] = full
        log = self.run_once()
        p = self.data()["proposals"][0]
        self.assertEqual((p["builder"], p["recipient_ok"], p["tips_wei"], p["block_tips_wei"]),
                         (True, True, "11573053556111057821600", str(21000 * 50)))
        self.assertTrue([x for x in log if "no longer flagged" in x])

    def test_graffiti_recorded_and_filled_in_for_older_proposals(self):
        slots = list(range(3201, 3208))
        self.node.duties[100] = [(s, PK, 77) for s in slots]
        self.node.head = 3215
        for s in slots:
            self.node.blocks[s] = block(77, s, txs=0, graffiti=b"hello \xf0\x9f\x92\x9c")
        self.node.blocks[3207] = block(77, 3207, txs=0)
        self.run_once()
        got = {p["slot"]: p["graffiti"] for p in self.data()["proposals"]}
        self.assertEqual((got[3201], got[3207]), ("hello \U0001f49c", ""))
        # A record from before graffiti was kept: filled in a few per run, newest first.
        d = self.data()
        for p in d["proposals"]:
            del p["graffiti"]
        pr.write_json(os.path.join(self.tmp, "proposals.json"), d)
        del self.node.blocks[3206]                      # Prysm no longer has this one
        self.run_once()
        rows = {p["slot"]: p for p in self.data()["proposals"]}
        self.assertEqual(sorted(s for s in rows if "graffiti" in rows[s]), slots[-pr.GRAFFITI_PER_RUN:])
        self.assertIsNone(rows[3206]["graffiti"])
        self.assertEqual(rows[3206]["status"], "proposed")
        self.run_once()
        self.assertTrue(all("graffiti" in p for p in self.data()["proposals"]))
        before = len(self.node.calls)
        self.run_once()
        self.assertFalse([c for c in self.node.calls[before:] if "/blocks/" in c], "asks once per block")

    def test_graffiti_text(self):
        g = lambda raw: pr.graffiti_text({"body": {"graffiti": "0x" + raw.hex()}})  # noqa: E731
        self.assertEqual(g(b"vouch.run" + b"\0" * 23), "vouch.run")
        self.assertEqual(g(b"a\nb\xff" + b"\0" * 28), "a b\ufffd")
        self.assertEqual((g(b"\0" * 32), pr.graffiti_text({}), pr.graffiti_text({"body": {"graffiti": "zz"}})), ("", "", ""))

    def test_waits_for_settle_and_sync(self):
        self.node.duties[100] = [(3210, PK, 77)]
        self.node.head = 3211
        self.run_once()
        self.assertEqual(self.data()["proposals"][0]["status"], "scheduled")  # only 1 slot old
        self.node.syncing = True
        self.node.head = 3300
        self.run_once()
        d = self.data()
        self.assertEqual(d["proposals"][0]["status"], "scheduled")
        self.assertIn("syncing", d["note"])

    def test_next_epoch_is_only_a_preview(self):
        self.node.duties[101] = [(3240, PK, 77)]
        self.run_once()
        d = self.data()
        self.assertEqual(d["proposals"], [])
        self.assertEqual([u["slot"] for u in d["upcoming"]], [3240])
        self.assertEqual(d["checked_epoch"], 100)

    def test_backfill_after_gap(self):
        self.run_once()                     # checked through epoch 100
        self.node.head = 32 * 110 + 5       # 10 epochs later
        self.node.duties[104] = [(32 * 104 + 7, PK, 77)]
        self.node.blocks[32 * 104 + 7] = block(77, 9, txs=0)
        self.run_once()
        d = self.data()
        self.assertEqual(d["checked_epoch"], 110)
        self.assertEqual(d["proposals"][0]["status"], "proposed")
        self.assertNotIn("gaps", d)

    def test_old_duties_unavailable_marks_gap_once(self):
        self.run_once()
        self.node.head = 32 * 110 + 5
        self.node.fail_old_duties = True
        self.node.duties[110] = [(32 * 110 + 20, PK, 77)]
        before = len(self.node.calls)
        log = self.run_once()
        d = self.data()
        self.assertEqual(d["gaps"], [[101, 109]])
        self.assertEqual(d["checked_epoch"], 110)
        self.assertEqual(d["proposals"][0]["slot"], 32 * 110 + 20)
        duty_calls = [c for c in self.node.calls[before:] if "duties" in c]
        self.assertLessEqual(len(duty_calls), 3, "gives up on the backlog after one failure")
        self.assertTrue(any("unavailable" in l for l in log))

    def test_long_gap_beyond_backfill(self):
        self.run_once()
        self.node.head = 32 * (100 + pr.BACKFILL_EPOCHS + 50)
        self.run_once()
        d = self.data()
        self.assertEqual(d["gaps"], [[101, 149]])          # older than the look-back window
        self.assertEqual(d["checked_epoch"], 150 + pr.EPOCHS_PER_RUN - 1)  # catches up a bit per run

    def test_no_keys_does_nothing(self):
        self.assertEqual(pr.track(self.tmp, "http://x:3500", "http://x:8545", [], FEE), [])
        self.assertEqual(self.node.calls, [])

    def test_parse_pubkeys_and_tips(self):
        self.assertEqual(pr.parse_pubkeys(f" {PK.upper().replace('0X', '0x')}, junk ,{OTHER}"), [PK, OTHER])
        self.assertEqual(pr.tips_wei([{"gasUsed": "0x2", "effectiveGasPrice": "0x5"}], 7), 0)  # never negative


if __name__ == "__main__":
    unittest.main()
