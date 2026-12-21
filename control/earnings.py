"""earnings: what the validator has earned in total, withdrawals included.

The balance alone resets every time the beacon chain sweeps the amount above
the 32M principal to the withdrawal address, so:

    earned = balance - principal + everything already withdrawn

Run by node-control's watchdog every minute while the validator is switched on.
Read-only towards the node: it only asks this node's own APIs.

  1. Prysm: the validator's index, activation epoch and status
     (GET /eth/v1/beacon/states/finalized/validators/<pubkey>).
  2. go-pulse: every execution block from the activation block onwards
     (eth_getBlockByNumber, batched). Each block lists its beacon-chain
     withdrawals (validatorIndex, address, amount in gwei); ours are added up.
     The first run reads the whole backlog in chunks over several minutes.
  3. Only finalized blocks are counted, and the balance is read from the same
     finalized state, so a withdrawal is never counted twice or missed and a
     reorg can't change the total. The numbers lag the head by ~2 epochs.
  4. An hourly sample of the total, so the page can show the recent rate.
  5. Everything is counted per key as well as combined (validators.<pubkey>), so
     a second validator gets its own rate, APR and next sweep. A key that becomes
     active later starts at its own activation block.

A full exit pays the principal back as a withdrawal: the formula still gives
the rewards only. Writes STATE_DIR/earnings.json. Standard library only.
"""
import os
import time

from proposals import FAR_FUTURE, NotFound, http_json, read_json, write_json

BATCH = 100              # blocks per JSON-RPC batch
RUN_SECONDS = 30         # stop scanning after this long; the next minute carries on
SAMPLE_EVERY = 3600      # one sample of the total per hour
KEEP_SAMPLE_DAYS = 60
KEEP_WITHDRAWALS = 100    # newest withdrawals of all keys together (next-sweep estimate)
DEFAULT_PRINCIPAL_GWEI = 32_000_000 * 10**9
COUNTERS = ("withdrawn_gwei", "withdrawal_count", "balance_gwei", "principal_gwei", "earned_gwei")


def rpc_batch(url, calls):
    """[(method, params)] -> results in the same order. Raises on any error."""
    body = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
    reply = http_json(url, body, timeout=30)
    if not isinstance(reply, list):
        raise RuntimeError((reply or {}).get("error", {}).get("message", "batch request refused"))
    by_id = {r.get("id"): r for r in reply}
    out = []
    for i, (m, _) in enumerate(calls):
        r = by_id.get(i) or {}
        if "error" in r or r.get("result") is None:
            raise RuntimeError(f"{m}: {(r.get('error') or {}).get('message', 'no result')}")
        out.append(r["result"])
    return out


class Earnings:
    def __init__(self, path, beacon_url, rpc_url, pubkeys, clock=time.monotonic):
        self.path = path
        self.beacon = beacon_url.rstrip("/")
        self.rpc_url = rpc_url
        self.pubkeys = list(pubkeys)
        self.clock = clock
        self.data = read_json(path)
        self.log = []

    def spec(self):
        s = self.data.get("spec")
        if not s:
            genesis = http_json(f"{self.beacon}/eth/v1/beacon/genesis")["data"]
            cfg = http_json(f"{self.beacon}/eth/v1/config/spec")["data"]
            s = {"genesis_time": int(genesis["genesis_time"]),
                 "seconds_per_slot": int(cfg.get("SECONDS_PER_SLOT", 12)),
                 "slots_per_epoch": int(cfg.get("SLOTS_PER_EPOCH", 32)),
                 "max_effective_gwei": int(cfg.get("MAX_EFFECTIVE_BALANCE", DEFAULT_PRINCIPAL_GWEI))}
            self.data["spec"] = s
        return s

    def slot_time(self, slot):
        s = self.spec()
        return s["genesis_time"] + slot * s["seconds_per_slot"]

    def validator(self, key, state="finalized"):
        try:
            return http_json(f"{self.beacon}/eth/v1/beacon/states/{state}/validators/{key}")["data"]
        except NotFound:
            return None

    # --- one run -------------------------------------------------------------
    def run(self, now=None):
        now = time.time() if now is None else now
        started = self.clock()
        spec = self.spec()
        vals = self.data.setdefault("validators", {})

        # 1. Index and activation epoch for each key (fixed once known).
        for pk in self.pubkeys:
            v = vals.get(pk)
            if v and v.get("activation_epoch") is not None:
                continue
            info = self.validator(pk)
            if info is None:
                continue  # not in the finalized state yet (deposit still pending)
            epoch = int(info["validator"]["activation_epoch"])
            vals[pk] = {"index": int(info["index"]),
                        "activation_epoch": None if epoch == FAR_FUTURE else epoch}
        self.migrate()

        # 2. Which keys count: listed, and activated at or before the finalized slot (a key
        #    queued for activation already has its epoch, but nothing to count yet).
        fin = http_json(f"{self.beacon}/eth/v2/beacon/blocks/finalized")["data"]["message"]
        fin_slot = int(fin["slot"])
        fin_block = int(fin["body"]["execution_payload"]["block_number"])
        spe = spec["slots_per_epoch"]
        active = {pk: v for pk, v in vals.items() if pk in self.pubkeys and v.get("activation_epoch") is not None
                  and v["activation_epoch"] * spe <= fin_slot}
        for pk, v in vals.items():
            if pk not in active and "start_block" in v:
                # No longer listed: forget its counts, so listing it again recounts it from activation.
                for k in COUNTERS + ("start_block", "backfill", "activation_time"):
                    v.pop(k, None)
        if not active:
            self.data["note"] = "Not active yet: earnings are counted from activation."
            return self.save(now)
        self.data.pop("note", None)

        # 3. A key counted for the first time starts at its activation block. If the shared scan
        #    is already past that block, the gap is read again for that key alone (backfill).
        for pk, v in active.items():
            if "start_block" in v:
                continue
            start = self.start_block(v["activation_epoch"] * spe, fin_slot)
            if start is None:
                continue  # activation block not finalized yet
            v.update(start_block=start, activation_time=self.slot_time(v["activation_epoch"] * spe),
                     withdrawn_gwei="0", withdrawal_count=0)
            if "next_block" not in self.data:
                self.data.update(next_block=start, start_block=start, withdrawals=[])
                self.log.append(f"counting withdrawals from block {start}")
            elif start < self.data["next_block"]:
                v["backfill"] = [start, self.data["next_block"] - 1]
                self.log.append(f"validator {v['index']}: re-reading blocks {start}-{self.data['next_block'] - 1}")
            if start < self.data["start_block"]:
                self.data["start_block"] = start
        counted = {pk: v for pk, v in active.items() if "start_block" in v}
        if not counted:
            return self.save(now)
        self.data["activation_time"] = min(v["activation_time"] for v in counted.values())
        recent = self.data["withdrawals"]

        # 4. Backfills first (one key each), then the shared scan, both up to RUN_SECONDS.
        for v in counted.values():
            while v.get("backfill") and self.clock() - started < RUN_SECONDS:
                lo, hi = v["backfill"]
                last = min(hi, lo + BATCH - 1)
                self.count(lo, last, {v["index"]: v}, recent)
                v["backfill"] = [last + 1, hi] if last < hi else None
            if not v.get("backfill"):
                v.pop("backfill", None)
        by_index = {v["index"]: v for v in counted.values()}
        nxt = self.data["next_block"]
        while nxt <= fin_block and self.clock() - started < RUN_SECONDS:
            last = min(fin_block, nxt + BATCH - 1)
            self.count(nxt, last, by_index, recent)
            nxt = last + 1
            self.data["next_block"] = nxt
        recent.sort(key=lambda w: (w["block"], w["index"]))
        del recent[:-KEEP_WITHDRAWALS]
        self.data["finalized_block"] = fin_block
        todo = max(0, fin_block - nxt + 1) + sum(v["backfill"][1] - v["backfill"][0] + 1
                                                   for v in counted.values() if v.get("backfill"))
        caught_up = todo == 0
        self.data["caught_up"] = caught_up
        total = max(1, fin_block - self.data["start_block"] + 1)
        self.data["progress_pct"] = max(0, min(100, int((total - todo) * 100 / total)))
        if not caught_up:
            self.log.append(f"{todo} blocks still to read (finalized block {fin_block})")
            return self.save(now)

        # 5. Balances from the same finalized state, then the totals, per key and combined.
        principal_each = spec["max_effective_gwei"]
        for pk, v in counted.items():
            info = self.validator(pk)
            bal = int(info["balance"]) if info else 0
            v.update(balance_gwei=str(bal), principal_gwei=str(principal_each),
                     earned_gwei=str(bal - principal_each + int(v["withdrawn_gwei"])))
        def total_of(k):
            return sum(int(v[k]) for v in counted.values())
        earned = total_of("earned_gwei")
        at = self.slot_time(fin_slot)
        self.data.update(balance_gwei=str(total_of("balance_gwei")), principal_gwei=str(total_of("principal_gwei")),
                         earned_gwei=str(earned), withdrawn_gwei=str(total_of("withdrawn_gwei")),
                         withdrawal_count=total_of("withdrawal_count"), as_of=at, finalized_slot=fin_slot)
        samples = self.data.setdefault("samples", [])
        if not samples or at - samples[-1]["t"] >= SAMPLE_EVERY:
            samples.append({"t": at, "earned_gwei": str(earned),
                            "by": {str(v["index"]): v["earned_gwei"] for v in counted.values()}})
            cutoff = at - KEEP_SAMPLE_DAYS * 86400
            samples[:] = [x for x in samples if x["t"] >= cutoff]
        return self.save(now)

    def count(self, first, last, by_index, recent):
        """Add the withdrawals in blocks first..last to the keys in by_index ({index: entry})."""
        blocks = rpc_batch(self.rpc_url, [("eth_getBlockByNumber", [hex(n), False]) for n in range(first, last + 1)])
        for blk in blocks:
            for w in blk.get("withdrawals") or []:
                v = by_index.get(int(w["validatorIndex"], 16))
                if v is None:
                    continue
                amount = int(w["amount"], 16)
                v["withdrawn_gwei"] = str(int(v["withdrawn_gwei"]) + amount)
                v["withdrawal_count"] += 1
                recent.append({"block": int(blk["number"], 16), "time": int(blk["timestamp"], 16),
                               "index": v["index"], "address": w.get("address"), "gwei": str(amount)})

    def migrate(self):
        """earnings.json from before per-key counts (one total for every key). With one counted key
        the total is that key's; with more, the counts start over (a few minutes of reading)."""
        d = self.data
        if "next_block" not in d or any("start_block" in v for v in d["validators"].values()):
            return
        old = [v for v in d["validators"].values() if v.get("activation_epoch") is not None]
        if len(old) == 1 and d.get("start_block") is not None and "withdrawn_gwei" in d:
            v = old[0]
            v.update(start_block=d["start_block"], withdrawn_gwei=d["withdrawn_gwei"],
                     withdrawal_count=d.get("withdrawal_count") or 0,
                     activation_time=self.slot_time(v["activation_epoch"] * self.spec()["slots_per_epoch"]))
            for x in d.get("samples") or []:
                x.setdefault("by", {str(v["index"]): x["earned_gwei"]})
            self.log.append(f"per-validator counts: kept the total for validator {v['index']}")
            return
        for k in ("next_block", "start_block", "withdrawn_gwei", "withdrawals", "withdrawal_count", "samples",
                  "earned_gwei", "caught_up"):
            d.pop(k, None)
        self.log.append("per-validator counts: recounting withdrawals from activation")

    def start_block(self, activation_slot, fin_slot):
        """The first execution block at or after the activation slot (skips empty slots)."""
        for slot in range(activation_slot, min(activation_slot + 64, fin_slot) + 1):
            try:
                blk = http_json(f"{self.beacon}/eth/v2/beacon/blocks/{slot}")["data"]["message"]
            except NotFound:
                continue
            return int(blk["body"]["execution_payload"]["block_number"])
        return None

    def save(self, now):
        self.data["updated"] = int(now)
        write_json(self.path, self.data)
        return self.log


def track(state_dir, beacon_url, rpc_url, pubkeys):
    """One run; returns log lines. Raises when the node can't be asked (caller logs it)."""
    if not pubkeys:
        return []
    return Earnings(os.path.join(state_dir, "earnings.json"), beacon_url, rpc_url, pubkeys).run()
