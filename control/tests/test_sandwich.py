"""control/app/sandwich.py on hand-made blocks (no network, no Flask)."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import sandwich  # noqa: E402

POOL, POOL2 = "0x" + "70" * 20, "0x" + "71" * 20
BOT, USER, USER2 = "0x" + "a1" * 20, "0x" + "c3" * 20, "0x" + "c4" * 20
ROUTER, BOTC = "0x" + "e4" * 20, "0x" + "b0" * 20


def v2(pool, idx, token0_in):
    amounts = (10, 0, 0, 9) if token0_in else (0, 10, 9, 0)
    return {"address": pool, "logIndex": hex(idx), "topics": [sandwich.V2_SWAP, "0x" + "00" * 32, "0x" + "00" * 32],
            "data": "0x" + "".join(f"{a:064x}" for a in amounts)}


def v3(pool, idx, a0, a1):
    word = lambda v: f"{v % (1 << 256):064x}"  # noqa: E731  two's complement
    return {"address": pool, "logIndex": hex(idx), "topics": [sandwich.V3_SWAP, "0x" + "00" * 32, "0x" + "00" * 32],
            "data": "0x" + word(a0) + word(a1) + "00" * 96}


def block(rows):
    """rows: (from, to, [logs], status) -> (txs, receipts)."""
    txs, receipts = [], []
    for i, (frm, to, logs, *st) in enumerate(rows):
        h = "0x" + f"{i + 1:02x}" * 32
        txs.append({"hash": h, "from": frm, "to": to})
        receipts.append({"transactionHash": h, "status": st[0] if st else "0x1", "logs": logs})
    return txs, receipts


class SandwichTest(unittest.TestCase):
    def test_classic_same_sender(self):
        txs, rc = block([(BOT, ROUTER, [v2(POOL, 0, True)]), (USER, ROUTER, [v2(POOL, 1, True)]),
                         (BOT, ROUTER, [v2(POOL, 2, False)])])
        found = sandwich.find(txs, rc)
        self.assertEqual(len(found), 1)
        s = found[0]
        self.assertEqual((s["front"], s["back"], s["victims"], s["attacker"]), (txs[0]["hash"], txs[2]["hash"], [txs[1]["hash"]], BOT))
        self.assertEqual(sandwich.roles(found), {txs[0]["hash"]: "front-run", txs[1]["hash"]: "victim", txs[2]["hash"]: "back-run"})

    def test_bot_contract_with_two_senders(self):
        txs, rc = block([(BOT, BOTC, [v2(POOL, 0, True)]), (USER, ROUTER, [v2(POOL, 1, True)]),
                         ("0x" + "a2" * 20, BOTC, [v2(POOL, 2, False)])])
        self.assertEqual(len(sandwich.find(txs, rc)), 1)

    def test_two_router_users_are_not_a_sandwich(self):
        # Different senders through the same public router, with a router user in between.
        txs, rc = block([(USER, ROUTER, [v2(POOL, 0, True)]), (USER2, ROUTER, [v2(POOL, 1, True)]),
                         (BOT, ROUTER, [v2(POOL, 2, False)])])
        self.assertEqual(sandwich.find(txs, rc), [])

    def test_needs_a_victim_in_the_same_direction_on_the_same_pool(self):
        for victim in (v2(POOL, 1, False), v2(POOL2, 1, True)):
            txs, rc = block([(BOT, ROUTER, [v2(POOL, 0, True)]), (USER, ROUTER, [victim]),
                             (BOT, ROUTER, [v2(POOL, 2, False)])])
            self.assertEqual(sandwich.find(txs, rc), [], victim)
        # The victim's own sender is the attacker: just one trader.
        txs, rc = block([(BOT, ROUTER, [v2(POOL, 0, True)]), (BOT, ROUTER, [v2(POOL, 1, True)]),
                         (BOT, ROUTER, [v2(POOL, 2, False)])])
        self.assertEqual(sandwich.find(txs, rc), [])

    def test_failed_transactions_are_ignored(self):
        txs, rc = block([(BOT, ROUTER, [v2(POOL, 0, True)]), (USER, ROUTER, [v2(POOL, 1, True)], "0x0"),
                         (BOT, ROUTER, [v2(POOL, 2, False)])])
        self.assertEqual(sandwich.find(txs, rc), [])

    def test_v3_pools(self):
        txs, rc = block([(BOT, BOTC, [v3(POOL, 0, 5, -4)]), (USER, ROUTER, [v3(POOL, 1, 5, -4)]),
                         (BOT, BOTC, [v3(POOL, 2, -5, 6)])])
        self.assertEqual(len(sandwich.find(txs, rc)), 1)
        self.assertIsNone(sandwich.swap_direction(v3(POOL, 0, 5, 4)))  # not a one-way swap
        self.assertIsNone(sandwich.swap_direction({"topics": ["0x" + "12" * 32]}))
        self.assertIsNone(sandwich.swap_direction({"topics": [sandwich.V2_SWAP], "data": "0xzz"}))

    def test_empty_block(self):
        self.assertEqual(sandwich.find([], []), [])
        self.assertEqual(sandwich.roles([]), {})


if __name__ == "__main__":
    unittest.main()
