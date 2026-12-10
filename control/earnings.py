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
KEEP_WITHDRAWALS = 50
DEFAULT_PRINCIPAL_GWEI = 32_000_000 * 10**9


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
        active = {pk: v for pk, v in vals.items() if pk in self.pubkeys and v.get("activation_epoch") is not None}
        if not active:
            self.data["note"] = "Not active yet: earnings are counted from activation."
            return self.save(now)
        self.data.pop("note", None)
        indices = {v["index"] for v in active.values()}
        first_epoch = min(v["activation_epoch"] for v in active.values())
        self.data["activation_time"] = self.slot_time(first_epoch * spec["slots_per_epoch"])

        # 2. Where to scan from and to.
        fin = http_json(f"{self.beacon}/eth/v2/beacon/blocks/finalized")["data"]["message"]
        fin_slot = int(fin["slot"])
        fin_block = int(fin["body"]["execution_payload"]["block_number"])
        if "next_block" not in self.data:
            start = self.start_block(first_epoch * spec["slots_per_epoch"], fin_slot)
            if start is None:
                return self.save(now)  # activation not finalized yet
            self.data.update(next_block=start, start_block=start, withdrawn_gwei="0", withdrawals=[],
                             withdrawal_count=0)
            self.log.append(f"counting withdrawals from block {start}")

        # 3. Scan finalized blocks for our withdrawals.
        nxt = self.data["next_block"]
        withdrawn = int(self.data["withdrawn_gwei"])
        recent = self.data["withdrawals"]
        while nxt <= fin_block and self.clock() - started < RUN_SECONDS:
            last = min(fin_block, nxt + BATCH - 1)
            blocks = rpc_batch(self.rpc_url, [("eth_getBlockByNumber", [hex(n), False]) for n in range(nxt, last + 1)])
            for blk in blocks:
                for w in blk.get("withdrawals") or []:
                    if int(w["validatorIndex"], 16) in indices:
                        amount = int(w["amount"], 16)
                        withdrawn += amount
                        self.data["withdrawal_count"] += 1
                        recent.append({"block": int(blk["number"], 16), "time": int(blk["timestamp"], 16),
                                       "index": int(w["validatorIndex"], 16), "address": w.get("address"),
                                       "gwei": str(amount)})
            nxt = last + 1
            self.data.update(next_block=nxt, withdrawn_gwei=str(withdrawn))
        del recent[:-KEEP_WITHDRAWALS]
        self.data["finalized_block"] = fin_block
        caught_up = nxt > fin_block
        self.data["caught_up"] = caught_up
        if not caught_up:
            self.log.append(f"scanned to block {nxt - 1} of {fin_block}")
            return self.save(now)

        # 4. Balance from the same finalized state, then the total.
        balance = 0
        for pk in active:
            info = self.validator(pk)
            balance += int(info["balance"]) if info else 0
        principal = spec["max_effective_gwei"] * len(active)
        earned = balance - principal + withdrawn
        at = self.slot_time(fin_slot)
        self.data.update(balance_gwei=str(balance), principal_gwei=str(principal), earned_gwei=str(earned),
                         as_of=at, finalized_slot=fin_slot)
        samples = self.data.setdefault("samples", [])
        if not samples or at - samples[-1]["t"] >= SAMPLE_EVERY:
            samples.append({"t": at, "earned_gwei": str(earned)})
            cutoff = at - KEEP_SAMPLE_DAYS * 86400
            samples[:] = [x for x in samples if x["t"] >= cutoff]
        return self.save(now)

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
