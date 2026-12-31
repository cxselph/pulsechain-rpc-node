"""proposal_mail: emails about the validator's block proposals.

Run by node-control's watchdog every minute, right after proposals.py, from the
record that keeps (proposals.json):

  before  a heads-up as soon as one of our blocks is scheduled. Proposer duties
          are only known for the current and the next epoch, so that is about
          5 to 11 minutes ahead at most. Sent from here rather than through
          Grafana, whose polling steps would use up several of those minutes.
  after   a report once the block's slot has passed: block, transactions, what
          it earned, or that it was MISSED.

Uses the SMTP settings the alert emails use (GF_SMTP_* and ALERT_EMAIL_TO in
monitoring/.env); without them nothing is sent. CONTROL_PROPOSAL_EMAILS in
control/.env picks both (blank), before, after or off.

What was sent is kept in STATE_DIR/proposal-mail.json, so each email goes out
once. A failed send is tried again the next minute. Standard library only.
"""
import datetime as dt
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from zoneinfo import ZoneInfo

from proposals import read_json, write_json

STATE_FILE = "proposal-mail.json"
MIN_NOTICE = 20        # seconds: no heads-up for a block due sooner than this
KEEP_SENT = 1000       # sent slots remembered per kind (more than proposals.py keeps)
SMTP_TIMEOUT = 15
WATCH_URL = "https://gaswithfriends.com"
MODES = {"": ("before", "after"), "both": ("before", "after"), "before": ("before",),
         "after": ("after",), "off": ()}


def settings(env):
    """Mail settings from env(file, key), file being "monitoring" or "control"."""
    def mon(key):
        return env("monitoring", key)
    mode = env("control", "CONTROL_PROPOSAL_EMAILS").lower()
    return {
        "mode": mode,
        "enabled": mon("GF_SMTP_ENABLED").lower() == "true",
        "host": mon("GF_SMTP_HOST"), "user": mon("GF_SMTP_USER"), "password": mon("GF_SMTP_PASSWORD"),
        "tls": mon("GF_SMTP_STARTTLS_POLICY"),
        "from": mon("GF_SMTP_FROM_ADDRESS"), "from_name": mon("GF_SMTP_FROM_NAME") or "PulseChain node",
        "to": [a.strip() for a in mon("ALERT_EMAIL_TO").replace(";", ",").split(",") if a.strip()],
        "page": env("control", "PUBLIC_HOSTNAME"), "timezone": env("control", "CONTROL_TIMEZONE"),
    }


def configured(cfg):
    return bool(cfg["enabled"] and cfg["host"] and cfg["from"] and cfg["to"])


def send(cfg, subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg["from_name"], cfg["from"]))
    msg["To"] = ", ".join(cfg["to"])
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=cfg["from"].rsplit("@", 1)[-1])
    msg.set_content(body)
    host, _, port = cfg["host"].partition(":")
    port = int(port or 587)
    tls = ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT, context=tls)
    else:
        smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
    with smtp:
        # Unless TLS is explicitly switched off, a server without it is an error:
        # the password never goes out in the clear.
        if port != 465 and cfg["tls"] != "NoStartTLS":
            smtp.starttls(context=tls)
        if cfg["user"]:
            smtp.login(cfg["user"], cfg["password"])
        smtp.send_message(msg)


# --- wording -----------------------------------------------------------------

def when(ts, zone, date=False):
    try:
        tz = ZoneInfo(zone or "UTC")
    except Exception:  # noqa: BLE001 - unknown zone name or no tz database
        tz = dt.timezone.utc
    t = dt.datetime.fromtimestamp(ts, tz)
    clock = f"{t.hour % 12 or 12}:{t:%M:%S %p %Z}"
    return f"{t:%a %b} {t.day}, {clock}" if date else clock


def pls(wei):
    cents = (int(wei) + 5 * 10**15) // 10**16
    return f"{cents // 100:,}.{cents % 100:02d} PLS"


def name(p, pubkeys):
    """'validator #1 (115174)': the key's place in VALIDATOR_PUBKEYS, as on the control page."""
    pk, idx = (p.get("pubkey") or "").lower(), p.get("index")
    if pk in pubkeys:
        return f"validator #{pubkeys.index(pk) + 1}" + (f" ({idx})" if idx is not None else "")
    return f"validator {idx if idx is not None else pk[:14]}"


def footer(cfg, path):
    return f"\nControl page: https://{cfg['page']}{path}\n" if cfg["page"] else ""


def heads_up(p, pubkeys, cfg, now):
    who, at = name(p, pubkeys), when(p["time"], cfg["timezone"])
    left = max(0, int(p["time"] - now))
    away = f"{left // 60} min {left % 60} s" if left >= 60 else f"{left} s"
    subject = f"Block due at {at}: {who}"
    body = (f"{who[0].upper()}{who[1:]} is due to propose a block at {at},\n"
            f"about {away} after this email was sent (slot {p['slot']:,}).\n\n"
            f"Watch it: {WATCH_URL}\n" + footer(cfg, "/validator/proposals"))
    return subject, body


def report(p, pubkeys, cfg):
    who, at = name(p, pubkeys), when(p["time"], cfg["timezone"], date=True)
    if p["status"] == "missed":
        return (f"MISSED block: {who}",
                f"{who[0].upper()}{who[1:]} was due to propose a block and it is not on the chain.\n\n"
                f"Due:     {at}\nSlot:    {p['slot']:,}\nReason:  {p.get('reason') or 'unknown'}\n"
                + footer(cfg, "/validator/proposals"))
    number = p.get("block_number") or 0
    known = p.get("tips_wei") is not None and not p.get("tips_error")
    earned = pls(p["tips_wei"]) if known else "amount not read"
    wrong = p.get("recipient_ok") is False
    subject = f"Block {number:,} proposed by {who}: " + ("PAID ANOTHER FEE RECIPIENT" if wrong else earned)
    if wrong:
        earned = f"nothing found for us; the block paid {p.get('fee_recipient')}"
    lines = [f"{who[0].upper()}{who[1:]} proposed block {number:,}.", "",
             f"Earned:        {earned}" + (" (builder's payment)" if p.get("builder") else " (tips)" if known and not wrong else ""),
             f"Transactions:  {p.get('txs') or 0:,}",
             f"Built by:      {'a builder (MEV-Boost)' if p.get('builder') else 'another fee recipient' if wrong else 'this node'}",
             f"Time:          {at}", f"Slot:          {p['slot']:,}"]
    if p.get("graffiti"):
        lines.append(f"Graffiti:      {p['graffiti']}")
    lines += ["", "The chain's own reward for proposing comes on top; it is part of the validator's",
              "balance, not of this amount."]
    return subject, "\n".join(lines) + "\n" + footer(cfg, f"/validator/block/{number}")


# --- one run -------------------------------------------------------------------

def run(state_dir, cfg, pubkeys, now, sender=None):
    """Send what is due; returns log lines."""
    if cfg["mode"] not in MODES:
        return [f"CONTROL_PROPOSAL_EMAILS={cfg['mode']} isn't both, before, after or off: no emails sent"]
    kinds = MODES[cfg["mode"]]
    path = os.path.join(state_dir, STATE_FILE)
    if not kinds or not configured(cfg):
        # Forget the start time, so switching emails on later doesn't report old blocks.
        if os.path.exists(path):
            os.remove(path)
        return []
    sender = sender or send
    sent = read_json(path)
    if "since" not in sent:  # first run: blocks before it are history, not news
        sent = {"since": int(now), "before": [], "after": []}
        write_json(path, sent)
    data = read_json(os.path.join(state_dir, "proposals.json"))
    rows = data.get("proposals") or []
    due = []
    for p in sorted(rows + (data.get("upcoming") or []), key=lambda p: p["slot"]):
        status = p.get("status", "scheduled")  # "upcoming" entries have no status yet
        if status == "scheduled":
            if p["time"] >= now + MIN_NOTICE:
                due.append(("before", p))
        elif status in ("proposed", "missed") and p["time"] >= sent["since"]:
            due.append(("after", p))
    log = []
    for kind, p in due:
        if p["slot"] in sent[kind]:
            continue
        if kind in kinds:
            subject, body = heads_up(p, pubkeys, cfg, now) if kind == "before" else report(p, pubkeys, cfg)
            try:
                sender(cfg, subject, body)
            except Exception as e:  # noqa: BLE001 - no DNS, server busy, bad login: next minute
                log.append(f"email for slot {p['slot']} not sent, will try again: {e}")
                break
            log.append(f"emailed: {subject}")
        # A kind that is switched off counts as handled, so switching it on sends no backlog.
        sent[kind] = (sent[kind] + [p["slot"]])[-KEEP_SENT:]
        write_json(path, sent)
    return log


def test_email(cfg, pubkeys, now, sender=None):
    """A sample heads-up, to check the settings without waiting for a block."""
    if not configured(cfg):
        return False, "no email settings: fill in GF_SMTP_* and ALERT_EMAIL_TO in monitoring/.env"
    sample = {"slot": 0, "time": now + 360, "pubkey": pubkeys[0] if pubkeys else ""}
    subject, body = heads_up(sample, pubkeys, cfg, now)
    try:
        (sender or send)(cfg, "TEST, no block is due: " + subject, "This is only a test. No block is due.\n\n" + body)
    except Exception as e:  # noqa: BLE001
        return False, f"not sent: {e}"
    return True, "test email sent to the ALERT_EMAIL_TO address"
