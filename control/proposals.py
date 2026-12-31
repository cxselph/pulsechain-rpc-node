"""proposals: keep a record of the blocks the validator was due to propose.

Run by node-control's watchdog every minute while the validator is switched on.
Read-only towards the node: it only asks this node's own APIs.

  1. Prysm's proposer duties (GET /eth/v1/validator/duties/proposer/<epoch>) for
     every epoch since the last run, matched against VALIDATOR_PUBKEYS in
     control/.env. Duties for the next epoch are kept as "upcoming" only: they
     can still change until that epoch starts.
  2. Once a duty's slot is a few slots old (and Prysm is synced), the block at
     that slot (GET /eth/v2/beacon/blocks/<slot>): its execution payload gives
     the block number, transaction count and fee recipient, and its body the
     graffiti. No block, or one by another proposer, means the proposal was
     missed. Proposals recorded before graffiti was kept get it filled in.
  3. go-pulse's receipts for that block (eth_getBlockReceipts) give the priority
     fees (tips) the fee recipient earned: gasUsed x (effectiveGasPrice - baseFee).
  4. A block whose fee recipient isn't ours came from a builder (MEV-Boost): the
     builder keeps the tips and pays us with a transfer to our fee recipient:
     from its own fee recipient, or from any address as the block's last
     transaction (some builders pay from a second address). Those transfers are
     what the proposal earned (stored as tips_wei, like a local block's tips). A
     block that pays someone else and has no such transfer is the red "paid
     another fee recipient" case. Blocks flagged under an older version of this
     rule, or whose payment couldn't be read, are checked again.

Writes STATE_DIR/proposals.json for the control page. Standard library only.
"""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request

KEEP = 500             # proposals kept in the file
BACKFILL_EPOCHS = 270  # after a gap (VM off, long update), look back this far (~1 day at 32 x 10 s)
EPOCHS_PER_RUN = 20    # past epochs asked per run (each may make Prysm replay state)
GRAFFITI_PER_RUN = 5   # older proposals whose graffiti is filled in per run
PAYMENT_RULE = 2       # version of the builder-payment rule; flagged blocks are checked once per version
RECHECKS_PER_RUN = 5   # flagged blocks checked again per run
SETTLE_SLOTS = 3       # resolve a slot only once it is this many slots behind the head
PUBKEY_RE = re.compile(r"0x[0-9a-f]{96}")
FAR_FUTURE = 2**64 - 1


class NotFound(Exception):
    pass


def http_json(url, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise NotFound(url) from e
        raise


def rpc(url, method, params):
    reply = http_json(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if "error" in reply:
        raise RuntimeError(f"{method}: {reply['error'].get('message', 'RPC error')}")
    return reply["result"]


def parse_pubkeys(text):
    return [k for k in re.split(r"[\s,]+", (text or "").strip().lower()) if PUBKEY_RE.fullmatch(k)]


def write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def builder_payment_wei(txs, receipts, builder, ours):
    """Value the builder paid our fee recipient: successful transfers from the block's fee
    recipient, plus the block's last transaction whoever sent it (some builders collect
    tips on one address and pay from another). 0 when there are none.
    control/app/control.py marks the same transactions on the block page."""
    txs = txs or []
    ok = {r.get("transactionHash"): r.get("status") in (None, "0x1") for r in receipts or []}
    total = 0
    for i, tx in enumerate(txs):
        if ((tx.get("to") or "").lower() == ours
                and ((tx.get("from") or "").lower() == builder or i == len(txs) - 1)
                and ok.get(tx.get("hash"), True)):
            total += int(tx.get("value") or "0x0", 16)
    return total


def graffiti_text(block):
    """The block's graffiti (32 bytes, zero-padded) as printable text; "" when there is none."""
    try:
        raw = bytes.fromhex(((block.get("body") or {}).get("graffiti") or "").removeprefix("0x"))
    except ValueError:
        return ""
    text = raw.rstrip(b"\0").decode("utf-8", "replace")
    return "".join(c if c.isprintable() else " " for c in text).strip()


def tips_wei(receipts, base_fee):
    """Priority fees paid to the fee recipient: sum of gasUsed x (effectiveGasPrice - baseFee)."""
    total = 0
    for r in receipts:
        gas = int(r.get("gasUsed", "0x0"), 16)
        price = int(r.get("effectiveGasPrice", "0x0"), 16)
        total += gas * max(0, price - base_fee)
    return total


class Tracker:
    def __init__(self, path, beacon_url, rpc_url, pubkeys, fee_recipient=""):
        self.path = path
        self.beacon = beacon_url.rstrip("/")
        self.rpc_url = rpc_url
        self.pubkeys = set(pubkeys)
        self.fee_recipient = (fee_recipient or "").lower()
        self.data = read_json(path)
        self.log = []

    # --- chain facts ---------------------------------------------------------
    def spec(self):
        s = self.data.get("spec")
        if not s:
            genesis = http_json(f"{self.beacon}/eth/v1/beacon/genesis")["data"]
            cfg = http_json(f"{self.beacon}/eth/v1/config/spec")["data"]
            s = {"genesis_time": int(genesis["genesis_time"]),
                 "seconds_per_slot": int(cfg.get("SECONDS_PER_SLOT", 12)),
                 "slots_per_epoch": int(cfg.get("SLOTS_PER_EPOCH", 32))}
            self.data["spec"] = s
        return s

    def slot_time(self, slot):
        s = self.spec()
        return s["genesis_time"] + slot * s["seconds_per_slot"]

    def duties(self, epoch):
        """Our scheduled slots in an epoch: [(slot, pubkey, validator index)]."""
        d = http_json(f"{self.beacon}/eth/v1/validator/duties/proposer/{epoch}")
        return [(int(x["slot"]), x["pubkey"].lower(), x.get("validator_index"))
                for x in d.get("data") or [] if x.get("pubkey", "").lower() in self.pubkeys]

    # --- one run ---------------------------------------------------------------
    def run(self, now=None):
        now = time.time() if now is None else now
        sync = http_json(f"{self.beacon}/eth/v1/node/syncing")["data"]
        if sync.get("is_syncing"):
            self.data["note"] = "Prysm is syncing; proposals are checked once it has caught up."
            self.save(now)
            return self.log
        self.data.pop("note", None)
        head = int(sync["head_slot"])
        spe = self.spec()["slots_per_epoch"]
        current = head // spe
        props = {int(p["slot"]): p for p in self.data.get("proposals", [])}

        # 1. Duties for epochs not checked yet (oldest first), then the next epoch as a preview.
        checked = self.data.get("checked_epoch")
        if checked is None or checked > current:
            checked = current - 1  # first run: start now, nothing to look back at
        start = max(checked + 1, current - BACKFILL_EPOCHS)
        if start > checked + 1:
            self.add_gap(checked + 1, start - 1)
        for epoch in range(start, min(current, start + EPOCHS_PER_RUN - 1) + 1):
            try:
                found = self.duties(epoch)
            except Exception as e:  # noqa: BLE001 - e.g. Prysm won't serve an old epoch
                if epoch < current:
                    # Don't retry each old epoch (every try can take a timeout): give up on
                    # the backlog, note it as unwatched, and carry on from the current epoch.
                    self.add_gap(epoch, current - 1)
                    self.log.append(f"proposer duties for epochs {epoch}-{current - 1} unavailable: {e}")
                    self.data["checked_epoch"] = current - 1
                    return self.run_from_current(now, head, current, props)
                raise
            self.add_duties(props, epoch, found)
        return self.finish(now, head, current, props)

    def run_from_current(self, now, head, current, props):
        self.add_duties(props, current, self.duties(current))
        return self.finish(now, head, current, props)

    def add_duties(self, props, epoch, found):
        for slot, pk, idx in found:
            if slot not in props:
                props[slot] = {"slot": slot, "epoch": epoch, "pubkey": pk, "index": idx,
                               "time": self.slot_time(slot), "status": "scheduled"}
                self.log.append(f"proposal scheduled at slot {slot}")
        self.data["checked_epoch"] = epoch

    def finish(self, now, head, current, props):
        try:
            nxt = self.duties(current + 1)
        except Exception:  # noqa: BLE001 - next-epoch duties are only a preview
            nxt = []
        self.data["upcoming"] = [{"slot": slot, "pubkey": pk, "index": idx, "time": self.slot_time(slot)}
                                 for slot, pk, idx in nxt if slot not in props]

        # 2-3. Resolve scheduled slots that are far enough behind the head.
        for slot in sorted(props):
            p = props[slot]
            if p["status"] == "scheduled" and slot <= head - SETTLE_SLOTS:
                self.resolve(p)
        self.recheck_flagged(props)
        self.fill_graffiti(props)
        self.data["proposals"] = [props[s] for s in sorted(props)][-KEEP:]
        self.data["head_slot"] = head
        self.save(now)
        return self.log

    def fill_graffiti(self, props):
        """Proposals recorded before graffiti was kept: read it from their blocks, newest first."""
        todo = [p for _, p in sorted(props.items(), reverse=True)
                if p["status"] == "proposed" and "graffiti" not in p]
        for p in todo[:GRAFFITI_PER_RUN]:
            try:
                p["graffiti"] = graffiti_text(
                    http_json(f"{self.beacon}/eth/v2/beacon/blocks/{p['slot']}")["data"]["message"])
            except NotFound:
                p["graffiti"] = None  # Prysm no longer has the block: don't ask again
            except Exception as e:  # noqa: BLE001 - only decoration: try again next run
                self.log.append(f"graffiti at slot {p['slot']} unavailable: {e}")
                return

    def recheck_flagged(self, props):
        """Blocks recorded as paying someone else, not yet checked under the current rule."""
        todo = [p for _, p in sorted(props.items(), reverse=True)
                if p["status"] == "proposed" and p.get("recipient_ok") is False
                and p.get("payment_rule") != PAYMENT_RULE]
        for p in todo[:RECHECKS_PER_RUN]:
            try:
                self.read_payment(p)
            except Exception as e:  # noqa: BLE001 - stays flagged: try again next run
                self.log.append(f"payment for block {p.get('block_number')} unavailable: {e}")
                return
            if p.get("builder"):
                self.log.append(f"block {p['block_number']} at slot {p['slot']}: found the builder's payment, no longer flagged")

    def read_payment(self, p, base_fee=None):
        """The block's tips and, when it names another fee recipient, the builder's payment to us."""
        number, recipient = hex(p["block_number"]), p.get("fee_recipient") or ""
        other = bool(self.fee_recipient and recipient and recipient != self.fee_recipient)
        receipts = rpc(self.rpc_url, "eth_getBlockReceipts", [number]) if p["txs"] else []
        blk = {}
        if p["txs"] and (other or base_fee is None):
            blk = rpc(self.rpc_url, "eth_getBlockByNumber", [number, True])
            if not blk or receipts is None:
                raise RuntimeError("go-pulse doesn't have this block")
        if base_fee is None:
            base_fee = int(blk.get("baseFeePerGas") or "0x0", 16)
        tips = tips_wei(receipts, base_fee)
        p["tips_wei"] = str(tips)
        if other:
            paid = builder_payment_wei(blk.get("transactions"), receipts, recipient, self.fee_recipient)
            if paid:
                # A builder block: the builder kept the tips and paid us this instead.
                p.update(builder=True, tips_wei=str(paid), block_tips_wei=str(tips), recipient_ok=True)
            p["payment_rule"] = PAYMENT_RULE
        p.pop("tips_error", None)

    def resolve(self, p):
        try:
            block = http_json(f"{self.beacon}/eth/v2/beacon/blocks/{p['slot']}")["data"]["message"]
        except NotFound:
            p.update(status="missed", reason="no block at this slot in the canonical chain")
            self.log.append(f"proposal at slot {p['slot']} MISSED")
            return
        if p.get("index") is not None and str(block.get("proposer_index")) != str(p["index"]):
            p.update(status="missed", reason=f"the block at this slot is by validator {block.get('proposer_index')}")
            self.log.append(f"proposal at slot {p['slot']} MISSED (other proposer)")
            return
        payload = (block.get("body") or {}).get("execution_payload") or {}
        number = int(payload.get("block_number", 0))
        recipient = (payload.get("fee_recipient") or "").lower()
        p.update(status="proposed", graffiti=graffiti_text(block), block_number=number, block_hash=payload.get("block_hash"),
                 txs=len(payload.get("transactions") or []), gas_used=int(payload.get("gas_used", 0)),
                 gas_limit=int(payload.get("gas_limit", 0)), fee_recipient=recipient,
                 recipient_ok=(recipient == self.fee_recipient) if self.fee_recipient else None)
        base_fee = int(payload.get("base_fee_per_gas", 0))
        try:
            self.read_payment(p, base_fee)
        except Exception as e:  # noqa: BLE001 - the block is recorded; tips just stay unknown
            p["tips_error"] = str(e) or e.__class__.__name__
        kind = " by a builder" if p.get("builder") else ""
        self.log.append(f"proposed block {number} at slot {p['slot']}{kind} ({p['txs']} transactions)")

    def add_gap(self, first, last):
        gaps = self.data.setdefault("gaps", [])
        if gaps and gaps[-1][1] == first - 1:
            gaps[-1][1] = last
        else:
            gaps.append([first, last])
        del gaps[:-20]

    def save(self, now):
        self.data["updated"] = int(now)
        write_json(self.path, self.data)


def track(state_dir, beacon_url, rpc_url, pubkeys, fee_recipient=""):
    """One run; returns log lines. Raises when the node can't be asked (caller logs it)."""
    if not pubkeys:
        return []
    return Tracker(os.path.join(state_dir, "proposals.json"), beacon_url, rpc_url, pubkeys, fee_recipient).run()
