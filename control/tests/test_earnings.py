"""earnings.py against a fake beacon node and go-pulse (no network)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import earnings as ea  # noqa: E402
import proposals as pr  # noqa: E402

PK = "0x" + "ab" * 48
INDEX = 115174
OTHER_INDEX = 7
GENESIS = 1_683_000_000
PRINCIPAL = 32_000_000 * 10**9
ACT_EPOCH = 10          # activation slot 320
ACT_BLOCK = 1000        # execution block at slot 320


class FakeNode:
    def __init__(self):
        self.fin_slot = 640
        self.fin_block = 1250
        self.balance = PRINCIPAL + 500 * 10**9
        self.activation = ACT_EPOCH
        self.known = True
        self.withdrawals = {}      # block number -> [(validator index, gwei)]
        self.empty_slots = {320}   # first slot after activation has no block
        self.batches = []

    def __call__(self, url, body=None, timeout=15):
        if body is not None:
            assert isinstance(body, list)
            self.batches.append(len(body))
            out = []
            for call in body:
                assert call["method"] == "eth_getBlockByNumber"
                n = int(call["params"][0], 16)
                assert n <= self.fin_block, "scanned past the finalized block"
                out.append({"id": call["id"], "result": {
                    "number": hex(n), "timestamp": hex(GENESIS + n * 10),
                    "withdrawals": [{"validatorIndex": hex(i), "address": "0x" + "11" * 20, "amount": hex(g)}
                                    for i, g in self.withdrawals.get(n, [])]}})
            return list(reversed(out))  # batch replies may come back in any order
        path = url.split("3500", 1)[1]
        if path == "/eth/v1/beacon/genesis":
            return {"data": {"genesis_time": str(GENESIS)}}
        if path == "/eth/v1/config/spec":
            return {"data": {"SECONDS_PER_SLOT": "10", "SLOTS_PER_EPOCH": "32", "MAX_EFFECTIVE_BALANCE": str(PRINCIPAL)}}
        if path == f"/eth/v1/beacon/states/finalized/validators/{PK}":
            if not self.known:
                raise pr.NotFound(url)
            return {"data": {"index": str(INDEX), "balance": str(self.balance),
                             "validator": {"activation_epoch": str(self.activation)}}}
        if path == "/eth/v2/beacon/blocks/finalized":
            return {"data": {"message": {"slot": str(self.fin_slot),
                                         "body": {"execution_payload": {"block_number": str(self.fin_block)}}}}}
        if path.startswith("/eth/v2/beacon/blocks/"):
            slot = int(path.rsplit("/", 1)[1])
            if slot in self.empty_slots:
                raise pr.NotFound(url)
            return {"data": {"message": {"slot": str(slot), "body": {"execution_payload": {
                "block_number": str(ACT_BLOCK + slot - 321)}}}}}
        raise AssertionError(url)


class EarningsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.node = FakeNode()
        self._orig = ea.http_json
        ea.http_json = self.node

    def tearDown(self):
        ea.http_json = self._orig
        shutil.rmtree(self.dir)

    def run_once(self, clock=None):
        kw = {"clock": clock} if clock else {}
        return ea.Earnings(os.path.join(self.dir, "earnings.json"), "http://127.0.0.1:3500",
                           "http://127.0.0.1:8545", [PK], **kw).run(now=1_800_000_000)

    def data(self):
        with open(os.path.join(self.dir, "earnings.json")) as fh:
            return json.load(fh)

    def test_not_on_chain_or_not_active_yet(self):
        self.node.known = False
        self.run_once()
        self.assertIn("Not active yet", self.data()["note"])
        self.node.known, self.node.activation = True, pr.FAR_FUTURE
        self.run_once()
        self.assertIn("Not active yet", self.data()["note"])
        self.assertNotIn("earned_gwei", self.data())

    def test_counts_withdrawals_and_balance(self):
        self.node.withdrawals = {999: [(INDEX, 9 * 10**9)],                  # before activation: not scanned
                                 1005: [(INDEX, 2000 * 10**9), (OTHER_INDEX, 5 * 10**9)],
                                 1200: [(INDEX, 2100 * 10**9)],
                                 1250: [(INDEX, 100 * 10**9)],                 # the finalized block itself
                                 1251: [(INDEX, 7 * 10**9)]}                   # not finalized: not counted
        self.run_once()
        d = self.data()
        self.assertEqual(d["start_block"], ACT_BLOCK)  # empty activation slot skipped
        self.assertTrue(d["caught_up"])
        self.assertEqual(int(d["withdrawn_gwei"]), 4200 * 10**9)
        self.assertEqual(d["withdrawal_count"], 3)
        self.assertEqual(int(d["earned_gwei"]), 4700 * 10**9)  # 500 above principal + 4200 withdrawn
        self.assertEqual(d["activation_time"], GENESIS + 320 * 10)
        self.assertEqual(d["as_of"], GENESIS + 640 * 10)
        self.assertEqual(len(d["samples"]), 1)
        self.assertTrue(all(n <= ea.BATCH for n in self.node.batches))

        # Next minute: only the new finalized blocks; a withdrawal moves balance into "withdrawn".
        self.node.fin_slot, self.node.fin_block = 650, 1260
        self.node.withdrawals[1255] = [(INDEX, 500 * 10**9)]
        self.node.balance = PRINCIPAL + 30 * 10**9
        self.node.batches.clear()
        self.run_once()
        d = self.data()
        self.assertEqual(self.node.batches, [10])  # 1251..1260
        self.assertEqual(int(d["earned_gwei"]), (30 + 4200 + 7 + 500) * 10**9)
        self.assertEqual(len(d["samples"]), 1)  # under an hour since the last sample

    def test_backlog_spread_over_runs(self):
        self.node.fin_block = 1000 + 5 * ea.BATCH - 1
        self.node.withdrawals = {1000 + 4 * ea.BATCH: [(INDEX, 50 * 10**9)]}
        ticks = iter(range(0, 10_000, 10))  # each clock() call is 10 s later: 2 batches a run
        self.run_once(clock=lambda: next(ticks))
        d = self.data()
        self.assertFalse(d["caught_up"])
        self.assertNotIn("earned_gwei", d)
        self.assertEqual(d["next_block"], 1000 + 2 * ea.BATCH)
        for _ in range(3):
            ticks = iter(range(0, 10_000, 10))
            self.run_once(clock=lambda: next(ticks))
        d = self.data()
        self.assertTrue(d["caught_up"])
        self.assertEqual(int(d["withdrawn_gwei"]), 50 * 10**9)
        self.assertEqual(int(d["earned_gwei"]), 550 * 10**9)

    def test_failed_batch_changes_nothing(self):
        self.run_once()
        before = self.data()
        self.node.fin_block += 50

        def broken(url, body=None, timeout=15):
            if body is not None:
                return {"jsonrpc": "2.0", "error": {"message": "batch too large"}}
            return FakeNode.__call__(self.node, url, body, timeout)
        ea.http_json = broken
        with self.assertRaises(RuntimeError):
            self.run_once()
        self.assertEqual(self.data()["next_block"], before["next_block"])

    def test_full_exit_counts_rewards_only(self):
        self.node.withdrawals = {1100: [(INDEX, PRINCIPAL + 800 * 10**9)]}
        self.node.balance = 0
        self.run_once()
        self.assertEqual(int(self.data()["earned_gwei"]), 800 * 10**9)

    def test_no_keys_does_nothing(self):
        self.assertEqual(ea.track(self.dir, "http://127.0.0.1:3500", "http://127.0.0.1:8545", []), [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "earnings.json")))


PK2 = "0x" + "cd" * 48
INDEX2 = 120000


class TwoKeyNode(FakeNode):
    """FakeNode with a second key that activates later (epoch ACT2_EPOCH)."""
    def __init__(self):
        super().__init__()
        self.balance2 = PRINCIPAL + 40 * 10**9
        self.activation2 = None   # None = not on the beacon chain yet

    def __call__(self, url, body=None, timeout=15):
        if body is None and url.endswith(f"/eth/v1/beacon/states/finalized/validators/{PK2}"):
            if self.activation2 is None:
                raise pr.NotFound(url)
            return {"data": {"index": str(INDEX2), "balance": str(self.balance2),
                             "validator": {"activation_epoch": str(self.activation2)}}}
        return super().__call__(url, body, timeout)


class TwoValidatorTest(EarningsTest):
    def setUp(self):
        super().setUp()
        self.node = TwoKeyNode()
        ea.http_json = self.node

    def run_keys(self, keys=(PK, PK2)):
        return ea.Earnings(os.path.join(self.dir, "earnings.json"), "http://127.0.0.1:3500",
                           "http://127.0.0.1:8545", list(keys)).run(now=1_800_000_000)

    def test_second_key_counted_from_its_activation(self):
        self.node.withdrawals = {1005: [(INDEX, 2000 * 10**9)]}
        self.run_keys()                                   # #2 not on chain yet
        d = self.data()
        self.assertEqual(int(d["earned_gwei"]), 2500 * 10**9)
        self.assertNotIn(PK2, d["validators"])

        # #2 deposited and queued: activation epoch known but after the finalized slot.
        self.node.activation2 = 30                        # slot 960 > finalized 640
        self.run_keys()
        d = self.data()
        self.assertEqual(d["validators"][PK2]["activation_epoch"], 30)
        self.assertNotIn("start_block", d["validators"][PK2])
        self.assertEqual(d["principal_gwei"], str(PRINCIPAL))  # still one principal

        # Finality passes #2's activation (an hour later, so a new sample is taken); the shared
        # scan picks #2 up from its own activation block.
        self.node.fin_slot, self.node.fin_block = 1000, 1700
        self.node.withdrawals[1641] = [(INDEX2, 3 * 10**9)]   # slot 961 -> block 1640 + 1
        self.node.withdrawals[1650] = [(INDEX, 2100 * 10**9)]
        self.run_keys()
        d = self.data()
        v1, v2 = d["validators"][PK], d["validators"][PK2]
        self.assertTrue(d["caught_up"])
        self.assertEqual(v2["start_block"], ACT_BLOCK + 960 - 321)
        self.assertEqual(v2["activation_time"], GENESIS + 960 * 10)
        self.assertEqual(int(v1["withdrawn_gwei"]), 4100 * 10**9)
        self.assertEqual(int(v2["withdrawn_gwei"]), 3 * 10**9)
        self.assertEqual(int(v1["earned_gwei"]), 4600 * 10**9)
        self.assertEqual(int(v2["earned_gwei"]), 43 * 10**9)
        self.assertEqual(int(d["earned_gwei"]), 4643 * 10**9)
        self.assertEqual(d["principal_gwei"], str(2 * PRINCIPAL))
        self.assertEqual(d["withdrawal_count"], 3)
        self.assertEqual(d["activation_time"], GENESIS + 320 * 10)
        self.assertEqual(d["samples"][-1]["by"], {str(INDEX): str(4600 * 10**9), str(INDEX2): str(43 * 10**9)})
        self.assertEqual([w["index"] for w in d["withdrawals"]], [INDEX, INDEX2, INDEX])

    def test_key_listed_late_is_backfilled_alone(self):
        self.node.activation2 = ACT_EPOCH                 # both active since slot 320
        self.node.withdrawals = {1005: [(INDEX, 2000 * 10**9), (INDEX2, 70 * 10**9)]}
        self.run_keys([PK])                               # only #1 listed
        self.assertEqual(int(self.data()["earned_gwei"]), 2500 * 10**9)
        self.node.fin_slot, self.node.fin_block = 650, 1260
        self.run_keys()                                   # #2 listed now
        d = self.data()
        self.assertEqual(int(d["validators"][PK2]["withdrawn_gwei"]), 70 * 10**9)
        self.assertEqual(int(d["validators"][PK]["withdrawn_gwei"]), 2000 * 10**9)  # not counted twice
        self.assertNotIn("backfill", d["validators"][PK2])
        self.assertEqual(int(d["earned_gwei"]), (2500 + 110) * 10**9)
        self.run_keys([PK])                               # unlisted again: dropped from the totals
        d = self.data()
        self.assertEqual(int(d["earned_gwei"]), 2500 * 10**9)
        self.assertNotIn("start_block", d["validators"][PK2])

    def test_migrates_single_key_file(self):
        old = {"spec": {"genesis_time": GENESIS, "seconds_per_slot": 10, "slots_per_epoch": 32,
                        "max_effective_gwei": PRINCIPAL},
               "validators": {PK: {"index": INDEX, "activation_epoch": ACT_EPOCH}},
               "next_block": 1251, "start_block": ACT_BLOCK, "withdrawn_gwei": str(4200 * 10**9),
               "withdrawal_count": 3, "withdrawals": [{"block": 1200, "time": 1, "index": INDEX, "gwei": "1"}],
               "samples": [{"t": GENESIS + 640 * 10, "earned_gwei": str(4700 * 10**9)}], "caught_up": True}
        with open(os.path.join(self.dir, "earnings.json"), "w") as fh:
            json.dump(old, fh)
        self.node.fin_slot, self.node.fin_block = 650, 1260
        self.node.batches.clear()
        log = self.run_keys()
        d = self.data()
        self.assertEqual(self.node.batches, [10])          # no recount
        self.assertIn("kept the total", " ".join(log))
        self.assertEqual(int(d["validators"][PK]["withdrawn_gwei"]), 4200 * 10**9)
        self.assertEqual(int(d["earned_gwei"]), 4700 * 10**9)
        self.assertEqual(d["samples"][0]["by"], {str(INDEX): str(4700 * 10**9)})

    def test_migrates_multi_key_file_by_recounting(self):
        old = {"validators": {PK: {"index": INDEX, "activation_epoch": ACT_EPOCH},
                              PK2: {"index": INDEX2, "activation_epoch": ACT_EPOCH}},
               "next_block": 1251, "start_block": ACT_BLOCK, "withdrawn_gwei": "5", "withdrawal_count": 1,
               "withdrawals": [], "caught_up": True}
        with open(os.path.join(self.dir, "earnings.json"), "w") as fh:
            json.dump(old, fh)
        self.node.activation2 = ACT_EPOCH
        self.node.withdrawals = {1005: [(INDEX, 2000 * 10**9), (INDEX2, 70 * 10**9)]}
        self.run_keys()
        d = self.data()
        self.assertEqual(int(d["validators"][PK]["withdrawn_gwei"]), 2000 * 10**9)
        self.assertEqual(int(d["validators"][PK2]["withdrawn_gwei"]), 70 * 10**9)
        self.assertEqual(int(d["withdrawn_gwei"]), 2070 * 10**9)


if __name__ == "__main__":
    unittest.main()
