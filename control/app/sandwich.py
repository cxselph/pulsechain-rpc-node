"""sandwich: spot sandwich trades in one block, from its transactions and receipts.

A sandwich: on one pool, a trader buys just before someone else's trade in the
same direction (pushing the price up for them) and sells right after it. In a
builder block (MEV-Boost) this is the kind of thing a proposer signs without
seeing it first, so the block page points it out.

Same rules as the read-only scan of 2026-12-18 (MEV-SCAN-2026-12-18.md in the
project notes), applied to one block:
  - Uniswap-V2-style and V3-style Swap events (PulseX, 9mm, ...), grouped by pool
    and ordered by log index.
  - front F and back B: different transactions, opposite directions;
  - victim V: between them, same direction as F, a different transaction;
  - F and B from the same sender, or through the same contract that the victim
    did not call (so two ordinary users of a public router don't count);
  - the victim's sender is not the attacker.
It is a lower bound: multi-pool sandwiches, and bots that change both sender and
contract between front and back, are not caught. Standard library only.
"""

V2_SWAP = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
V3_SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"


def _int256(word):
    v = int(word, 16)
    return v - (1 << 256) if v >> 255 else v


def swap_direction(log):
    """0 (token0 in), 1 (token1 in), or None for a log that isn't a plain one-way swap."""
    topics = log.get("topics") or []
    if not topics or topics[0] not in (V2_SWAP, V3_SWAP):
        return None
    data = (log.get("data") or "0x")[2:]
    words = [data[i:i + 64] for i in range(0, len(data), 64)]
    try:
        if topics[0] == V2_SWAP:
            a0in, a1in, a0out, a1out = (int(w, 16) for w in words[:4])
            if a0in and a1out and not a1in:
                return 0
            if a1in and a0out and not a0in:
                return 1
            return None
        a0, a1 = _int256(words[0]), _int256(words[1])
    except (ValueError, IndexError):
        return None
    if a0 > 0 > a1:
        return 0
    if a1 > 0 > a0:
        return 1
    return None


def find(txs, receipts):
    """Sandwiches in a block: [{"pool", "front", "back", "victims", "attacker", "via"}].

    txs: the block's transactions (hash, from, to), receipts: its receipts (logs).
    """
    meta = {t.get("hash"): ((t.get("from") or "").lower(), (t.get("to") or "").lower()) for t in txs or []}
    pools = {}
    for r in receipts or []:
        if r.get("status") not in (None, "0x1"):
            continue
        for log in r.get("logs") or []:
            d = swap_direction(log)
            if d is None:
                continue
            pools.setdefault((log.get("address") or "").lower(), []).append(
                (int(log.get("logIndex") or "0x0", 16), r.get("transactionHash"), d))
    found = []
    for pool, swaps in pools.items():
        swaps.sort()
        used_fronts = set()
        for i, (_, f_tx, f_dir) in enumerate(swaps):
            if f_tx in used_fronts or f_tx not in meta:
                continue
            f_from, f_to = meta[f_tx]
            for k in range(i + 2, len(swaps)):
                _, b_tx, b_dir = swaps[k]
                if b_dir == f_dir or b_tx == f_tx or b_tx not in meta:
                    continue
                b_from, b_to = meta[b_tx]
                same_sender = f_from == b_from
                same_bot = f_to and f_to == b_to
                if not (same_sender or same_bot):
                    continue
                victims = []
                for _, v_tx, v_dir in swaps[i + 1:k]:
                    if v_dir != f_dir or v_tx in (f_tx, b_tx) or v_tx not in meta or v_tx in victims:
                        continue
                    v_from, v_to = meta[v_tx]
                    if v_from in (f_from, b_from):
                        continue
                    if not same_sender and v_to == f_to:
                        continue  # same public contract as the "attacker": two ordinary users
                    victims.append(v_tx)
                if victims:
                    found.append({"pool": pool, "front": f_tx, "back": b_tx, "victims": victims,
                                  "attacker": f_from, "via": f_to})
                    used_fronts.add(f_tx)
                    break  # the nearest matching back-run
    return found


def roles(sandwiches):
    """tx hash -> "front-run" / "victim" / "back-run", for marking a transaction list."""
    out = {}
    for s in sandwiches:
        out.setdefault(s["front"], "front-run")
        out.setdefault(s["back"], "back-run")
        for v in s["victims"]:
            out.setdefault(v, "victim")
    return out
