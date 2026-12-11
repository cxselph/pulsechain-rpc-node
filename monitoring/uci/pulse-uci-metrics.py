#!/usr/bin/env python3
"""Write a UniFi Cable Internet (UCI) modem's DOCSIS status as Prometheus metrics.

Optional, for a UCI behind a UniFi gateway (UDM). Run by pulse-uci-metrics.timer;
set up with monitoring/uci/setup.sh. See monitoring/uci/README.md.

How it gets the data, read-only:
  The UCI sends its full status (channel tables, DOCSIS event log) to the UDM every
  few seconds as an encrypted UniFi "inform" (HTTP POST /inform on TCP 8080). This
  helper SSHes to the UDM with a dedicated key whose only allowed command is
  udm-capture.sh (a bounded tcpdump of that traffic), reads the packet capture
  until it holds one complete inform, decrypts it with the UCI's inform key and
  writes the numbers for node_exporter's textfile collector. Nothing is sent to the
  modem, and the UDM's settings aren't touched.

Credentials (systemd LoadCredential=, from /etc/pulse-uci, root-only):
  ssh_key      the dedicated SSH private key
  known_hosts  the UDM's pinned SSH host key
  authkey      the UCI's inform key (32 hex characters)
Settings (EnvironmentFile=/etc/pulse-uci/uci.conf): UDM_HOST, UDM_USER.

Based on the approach of Ryan Robb's uci-inform-exporter (MIT licence, see NOTICE).
Needs python3-cryptography (Debian package) once configured; standard library otherwise.
"""
import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

OUT_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/pulse-uci-metrics")
CRED_DIR = os.environ.get("CREDENTIALS_DIRECTORY", "")
UDM_HOST = os.environ.get("UDM_HOST", "")
UDM_USER = os.environ.get("UDM_USER", "root")
# Tests only: read this pcap file instead of capturing over SSH, and pretend it's this time.
TEST_PCAP = os.environ.get("PULSE_UCI_TEST_PCAP", "")
TEST_NOW = os.environ.get("PULSE_UCI_TEST_NOW", "")
OUT_FILE = "pulse_uci.prom"
STATE_FILE = "state.json"
# The UDM side stops tcpdump after 60 s; give up a little later.
CAPTURE_DEADLINE = 75
SEEN_EVENTS_KEEP = 500
# Some informs leave out a few channel rows (seen on a UCI: 22-28 of its 29 downstream
# SC-QAM rows, varying from minute to minute). A channel missing from one read keeps its
# last values for this long, so the counts and graphs don't jump; a channel that is really
# gone drops out after it. Matches the downstream alert's 15 min.
HOLD_SECONDS = 15 * 60


# --- packet capture -> TCP payload streams ------------------------------------------

def pcap_packets(blob):
    """(timestamp, link-layer type, packet bytes) for each complete record in a pcap."""
    if len(blob) < 24:
        return
    magic = blob[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        endian = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        endian = ">"
    else:
        raise ValueError("not a pcap stream")
    linktype = struct.unpack_from(endian + "I", blob, 20)[0] & 0x0FFFFFFF
    pos = 24
    while pos + 16 <= len(blob):
        sec, _, incl, _ = struct.unpack_from(endian + "IIII", blob, pos)
        if pos + 16 + incl > len(blob):
            return  # record still arriving
        yield sec, linktype, blob[pos + 16:pos + 16 + incl]
        pos += 16 + incl


def network_layer(linktype, pkt):
    """(ethertype, payload) for Ethernet (with 802.1Q tags) and Linux cooked captures."""
    if linktype == 1:  # Ethernet
        if len(pkt) < 14:
            return None, b""
        etype, off = struct.unpack_from("!H", pkt, 12)[0], 14
        while etype in (0x8100, 0x88A8) and len(pkt) >= off + 4:
            etype, off = struct.unpack_from("!H", pkt, off + 2)[0], off + 4
        return etype, pkt[off:]
    if linktype == 113 and len(pkt) >= 16:  # Linux SLL
        return struct.unpack_from("!H", pkt, 14)[0], pkt[16:]
    if linktype == 276 and len(pkt) >= 20:  # Linux SLL2
        return struct.unpack_from("!H", pkt, 0)[0], pkt[20:]
    return None, b""


def tcp_segments(blob):
    """Yield ((src, sport, dst, dport), seq, payload, timestamp) for TCP over IPv6 or IPv4."""
    for ts, linktype, pkt in pcap_packets(blob):
        etype, ip = network_layer(linktype, pkt)
        if etype == 0x86DD and len(ip) >= 40 and ip[6] == 6:
            src = socket.inet_ntop(socket.AF_INET6, ip[8:24])
            dst = socket.inet_ntop(socket.AF_INET6, ip[24:40])
            end = 40 + struct.unpack_from("!H", ip, 4)[0]
            tcp = ip[40:end]
        elif etype == 0x0800 and len(ip) >= 20 and ip[9] == 6:
            ihl = (ip[0] & 0x0F) * 4
            src = socket.inet_ntop(socket.AF_INET, ip[12:16])
            dst = socket.inet_ntop(socket.AF_INET, ip[16:20])
            tcp = ip[ihl:struct.unpack_from("!H", ip, 2)[0]]
        else:
            continue
        if len(tcp) < 20:
            continue
        sport, dport, seq = struct.unpack_from("!HHI", tcp, 0)
        data = tcp[(tcp[12] >> 4) * 4:]
        if data:
            yield (src, sport, dst, dport), seq, data, ts


def tcp_streams(blob):
    """Reassembled client payload per TCP connection, in order: [(first timestamp, bytes)].

    Retransmitted segments are dropped; reassembly stops at the first gap."""
    streams = {}
    for key, seq, data, ts in tcp_segments(blob):
        s = streams.setdefault(key, {"base": seq, "ts": ts, "segs": {}})
        s["segs"].setdefault((seq - s["base"]) % 2**32, data)
    out = []
    for s in streams.values():
        buf, expect = bytearray(), 0
        for off in sorted(s["segs"]):
            data = s["segs"][off]
            if off > expect:
                break
            if off + len(data) > expect:
                buf += data[expect - off:]
                expect = off + len(data)
        out.append((s["ts"], bytes(buf)))
    return sorted(out)


# --- HTTP POST /inform -> decrypted JSON --------------------------------------------

def inform_frames(raw):
    """Each complete TNBU frame POSTed to /inform in one reassembled TCP stream."""
    pos = 0
    while True:
        start = raw.find(b"POST /inform", pos)
        if start < 0:
            return
        head_end = raw.find(b"\r\n\r\n", start)
        if head_end < 0:
            return
        length = None
        for line in raw[start:head_end].split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        body = raw[head_end + 4:head_end + 4 + (length or 0)]
        if length is None or len(body) < length:
            return
        yield body
        pos = head_end + 4 + length


def decode_inform(frame, key):
    """Decrypt and decompress one TNBU inform frame. Raises ValueError if it can't."""
    if len(frame) < 40 or frame[:4] != b"TNBU":
        raise ValueError("not an inform frame")
    flags = struct.unpack_from("!H", frame, 14)[0]
    iv = frame[16:32]
    length = struct.unpack_from("!I", frame, 36)[0]
    payload = frame[40:40 + length]
    if flags & 0x01:  # encrypted
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from cryptography.hazmat.primitives import padding
        except ImportError as e:
            raise RuntimeError("python3-cryptography is not installed (sudo apt install python3-cryptography)") from e
        try:
            if flags & 0x08:  # AES-GCM, the 40-byte header is authenticated
                payload = AESGCM(key).decrypt(iv, payload, frame[:40])
            else:  # AES-CBC with PKCS#7 padding (older firmware)
                dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
                unpad = padding.PKCS7(128).unpadder()
                payload = unpad.update(dec.update(payload) + dec.finalize()) + unpad.finalize()
        except Exception as e:
            raise ValueError("decrypt failed (wrong inform key? it changes when the UCI is re-adopted)") from e
    if flags & 0x04:
        raise ValueError("snappy-compressed inform is not supported")
    if flags & 0x02:
        payload = zlib.decompress(payload)
    return json.loads(payload)


def latest_inform(blob, key):
    """The newest decodable UCI inform in a capture, or None. Raises the last decode error if
    there were frames but none decoded."""
    found, error = None, None
    for _, raw in tcp_streams(blob):
        for frame in inform_frames(raw):
            try:
                doc = decode_inform(frame, key)
            except ValueError as e:
                error = e
                continue
            if isinstance(doc, dict) and ("ds_table" in doc or "us_table" in doc):
                found = doc
    if found is None and error is not None:
        raise error
    return found


# --- capture over SSH ----------------------------------------------------------------

def capture(key):
    """Run the UDM's capture command and stop as soon as one complete inform has arrived."""
    if TEST_PCAP:
        with open(TEST_PCAP, "rb") as f:
            return latest_inform(f.read(), key)
    workdir = tempfile.mkdtemp(prefix="pulse-uci-")
    # ssh insists on a private key file only its user can read.
    key_copy = os.path.join(workdir, "id")
    with open(os.path.join(CRED_DIR, "ssh_key"), "rb") as src, \
            os.fdopen(os.open(key_copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as dst:
        dst.write(src.read())
    cmd = [
        "ssh", "-F", "/dev/null", "-T",
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
        "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + os.path.join(CRED_DIR, "known_hosts"),
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
        "-i", key_copy, "-l", UDM_USER, UDM_HOST, "capture",  # the UDM ignores the command (forced)
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    blob, err, deadline = b"", None, time.monotonic() + CAPTURE_DEADLINE
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], 2)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            blob += chunk
            try:
                doc = latest_inform(blob, key)
            except ValueError as e:
                err = e
                continue
            if doc is not None:
                return doc
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        stderr = proc.stderr.read().decode(errors="replace").strip()
        os.unlink(key_copy)
        os.rmdir(workdir)
    if err is not None:
        raise err
    if not blob:
        raise RuntimeError("ssh to the UDM returned no capture: " + (stderr[-300:] or "no output"))
    raise RuntimeError(f"no complete inform within {CAPTURE_DEADLINE} s ({len(blob)} bytes captured)")


# --- metrics -------------------------------------------------------------------------

TABLES = [
    ("ds_table", "down", "scqam"),
    ("ofdm_table", "down", "ofdm"),
    ("us_table", "up", "scqam"),
    ("ofdma_table", "up", "ofdma"),
]


def num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def labels(**kv):
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kv.items()) + "}"


def fmt(v):
    return str(int(v)) if float(v).is_integer() else repr(round(float(v), 3))


def event_kind(line):
    if "T3 time-out" in line:
        return "t3"
    if "T4 time-out" in line:
        return "t4"
    if "[Critical]" in line:
        return "critical"
    return "other"


def assigned(row):
    """False for the modem's unassigned placeholder rows: 0 MHz (downstream, OFDM/OFDMA), or
    upstream slots of type "unknown" with no power and no ranging offset (shown at 10.0 MHz)."""
    freq = num(row.get("freq"))
    if not freq or freq <= 0:
        return False
    if str(row.get("type", "")).strip().lower() == "unknown":
        return False
    if "offset" in row and not num(row.get("offset")) and not num(row.get("pwr")):
        return False
    return True


def is_locked(row):
    return str(row.get("state", "")).strip() == "Locked"


def merge_channels(state, doc, now):
    """The channels to report: every assigned row in this inform, plus rows seen within
    HOLD_SECONDS that this inform left out (or sent as a placeholder), with their last values.
    Updates state["channels"]. Returns (rows, raw), where rows is a list of
    (table, direction, kind, row, held) and raw counts this inform's rows per
    (direction, kind): {"reported": n, "placeholder": n}."""
    known = state.setdefault("channels", {})
    raw, seen_now = {}, set()
    for table, direction, kind in TABLES:
        r = raw.setdefault((direction, kind), {"reported": 0, "placeholder": 0})
        table_rows = doc.get(table) or []
        locked_freqs = {num(row.get("freq")) for row in table_rows if assigned(row) and is_locked(row)}
        for row in table_rows:
            r["reported"] += 1
            key = f"{table}|{row.get('ch_id', '')}"
            if not assigned(row):
                r["placeholder"] += 1
                continue
            if not is_locked(row) and num(row.get("freq")) in locked_freqs:
                # A second, unlocked row at a frequency another row has locked: after a
                # re-registration (2026-12-11) the UCI filled its spare downstream slot with
                # a working channel's frequency and power. Not a channel the modem lost.
                r["placeholder"] += 1
                known.pop(key, None)
                continue
            known[key] = {"seen": now, "row": row}
            seen_now.add(key)
    rows = []
    for table, direction, kind in TABLES:
        for key in sorted((k for k in known if k.split("|", 1)[0] == table),
                          key=lambda k: (len(k), k)):
            entry = known[key]
            if key not in seen_now and now - entry["seen"] > HOLD_SECONDS:
                del known[key]
                continue
            rows.append((table, direction, kind, entry["row"], key not in seen_now))
    return rows, raw


def channel_metrics(rows):
    """Metric lines for the channels merge_channels() chose."""
    m = {"locked": [], "power": [], "snr": [], "codewords": [], "assigned": {}, "locked_n": {}, "held": {}}
    for _table, direction, kind, row, held in rows:
        freq = num(row.get("freq"))
        lab = dict(direction=direction, type=kind, channel=row.get("ch_id", ""), frequency_mhz=f"{freq:g}")
        locked = 1 if is_locked(row) else 0
        key = (direction, kind)
        m["assigned"][key] = m["assigned"].get(key, 0) + 1
        m["locked_n"][key] = m["locked_n"].get(key, 0) + locked
        m["held"][key] = m["held"].get(key, 0) + (1 if held else 0)
        m["locked"].append(f"pulse_uci_channel_locked{labels(**lab)} {locked}")
        pwr = num(row.get("pwr"))
        if pwr is not None:
            m["power"].append(f"pulse_uci_channel_power_dbmv{labels(**lab)} {fmt(pwr)}")
        snr = num(row.get("snr"))
        if direction == "down" and snr:
            # The UCI reports SC-QAM SNR as a negative number; the physical value is its size.
            m["snr"].append(f"pulse_uci_channel_snr_db{labels(**lab)} {fmt(abs(snr))}")
        for field, name in (("correctable", "corrected"), ("uncorrectable", "uncorrectable")):
            v = num(row.get(field))
            if v is not None:
                m["codewords"].append(f"pulse_uci_channel_codewords_total{labels(**lab, kind=name)} {fmt(v)}")
    return m


def render(state, doc, now, merged=None):
    out = []

    def metric(name, help_text, mtype, lines):
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {mtype}")
        out.extend(lines)

    metric("pulse_uci_configured", "1 when the UCI monitor is set up (monitoring/uci/setup.sh).", "gauge",
           [f"pulse_uci_configured {1 if state.get('configured') else 0}"])
    if not state.get("configured"):
        return "\n".join(out) + "\n"
    metric("pulse_uci_last_run_timestamp_seconds", "When the helper last ran.", "gauge",
           [f"pulse_uci_last_run_timestamp_seconds {int(now)}"])
    metric("pulse_uci_last_run_ok", "1 if the last run decoded an inform from the UCI.", "gauge",
           [f"pulse_uci_last_run_ok {1 if doc is not None else 0}"])
    metric("pulse_uci_last_success_timestamp_seconds",
           "When an inform was last decoded (set to the setup time until the first one).", "gauge",
           [f"pulse_uci_last_success_timestamp_seconds {int(state['last_success'])}"])
    metric("pulse_uci_docsis_events_total", "DOCSIS event-log lines seen, by kind (t3, t4, critical, other).",
           "counter", [f"pulse_uci_docsis_events_total{labels(kind=k)} {v}" for k, v in sorted(state["events"].items())])
    if doc is None:
        return "\n".join(out) + "\n"

    ci = doc.get("ci_state_table") or {}
    metric("pulse_uci_docsis_operational", "1 while the modem's DOCSIS state is Operational.", "gauge",
           [f"pulse_uci_docsis_operational {1 if ci.get('ci_state') == 'Operational' else 0}"])
    up = num(doc.get("uptime"))
    if up is not None:
        metric("pulse_uci_uptime_seconds", "Modem uptime.", "gauge", [f"pulse_uci_uptime_seconds {fmt(up)}"])
    metric("pulse_uci_info", "Modem model, firmware and DOCSIS mode.", "gauge",
           [f"pulse_uci_info{labels(model=doc.get('model_display') or doc.get('model', ''), firmware=doc.get('version', ''), docsis_mode=ci.get('ci_mode', ''), reinit_reason=ci.get('ci_reinit_reason', ''))} 1"])
    rows, raw = merged if merged is not None else merge_channels(state, doc, now)
    ch = channel_metrics(rows)
    metric("pulse_uci_channel_locked", "1 if the channel is locked. Placeholder rows are left out; a channel missing from a read keeps its last value up to 15 min.",
           "gauge", ch["locked"])
    metric("pulse_uci_channel_power_dbmv", "Downstream receive / upstream transmit power per channel.", "gauge",
           ch["power"])
    metric("pulse_uci_channel_snr_db", "Downstream SNR/MER per channel.", "gauge", ch["snr"])
    metric("pulse_uci_channel_codewords_total", "Downstream codewords corrected / uncorrectable (resets when the modem restarts).",
           "counter", ch["codewords"])
    keys = sorted(set(ch["assigned"]))
    metric("pulse_uci_channels_assigned", "Assigned channels per direction and type.", "gauge",
           [f"pulse_uci_channels_assigned{labels(direction=d, type=t)} {ch['assigned'][(d, t)]}" for d, t in keys])
    metric("pulse_uci_channels_locked", "Locked channels per direction and type.", "gauge",
           [f"pulse_uci_channels_locked{labels(direction=d, type=t)} {ch['locked_n'][(d, t)]}" for d, t in keys])
    metric("pulse_uci_channels_held",
           f"Channels missing from this read, shown with their last values (kept up to {HOLD_SECONDS // 60} min).",
           "gauge", [f"pulse_uci_channels_held{labels(direction=d, type=t)} {ch['held'][(d, t)]}" for d, t in keys])
    metric("pulse_uci_inform_rows",
           "Rows in this read's channel tables: all reported, and those left out as unassigned placeholders.",
           "gauge", [f"pulse_uci_inform_rows{labels(direction=d, type=t, kind=k)} {raw[(d, t)][k]}"
                     for d, t in sorted(raw) for k in ("reported", "placeholder")])
    return "\n".join(out) + "\n"


def count_events(state, doc):
    seen = state["seen"]
    for line in (doc.get("ev_log_docsis") or "").splitlines():
        line = line.strip()
        if not line or line in seen:
            continue
        seen.append(line)
        kind = event_kind(line)
        state["events"][kind] = state["events"].get(kind, 0) + 1
    del seen[:-SEEN_EVENTS_KEEP]


def write_atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def load_state(now):
    try:
        with open(os.path.join(OUT_DIR, STATE_FILE)) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state.setdefault("events", {k: 0 for k in ("t3", "t4", "critical", "other")})
    state.setdefault("seen", [])
    state.setdefault("last_success", now)
    return state


def read_authkey():
    with open(os.path.join(CRED_DIR, "authkey")) as f:
        key = bytes.fromhex(f.read().strip())
    if len(key) not in (16, 32):
        raise ValueError("the inform key should be 32 hex characters")
    return key


def main():
    now = float(TEST_NOW) if TEST_NOW else time.time()
    os.makedirs(OUT_DIR, exist_ok=True)
    state = load_state(now)
    configured = bool(TEST_PCAP) or bool(CRED_DIR and UDM_HOST and os.path.exists(os.path.join(CRED_DIR, "authkey")))
    state["configured"] = configured
    doc = None
    if not configured:
        state["last_success"] = now  # so the stale alert counts from when it was set up
    else:
        try:
            doc = capture(read_authkey())
            if doc is None:
                raise RuntimeError("no inform from the UCI in the capture")
        except Exception as e:  # report and carry on; the stale alert catches a lasting failure
            print(f"pulse-uci-metrics: {e}", file=sys.stderr)
    merged = None
    if doc is not None:
        state["last_success"] = now
        count_events(state, doc)
        ci = doc.get("ci_state_table") or {}
        merged = merge_channels(state, doc, now)
        rows = merged[0]
        locked = sum(1 for r in rows if str(r[3].get("state", "")).strip() == "Locked")
        held = sum(1 for r in rows if r[4])
        note = f" ({held} held from earlier reads)" if held else ""
        print(f"pulse-uci-metrics: {ci.get('ci_state', '?')}, {locked}/{len(rows)} channels locked{note}")
    write_atomic(os.path.join(OUT_DIR, OUT_FILE), render(state, doc, now, merged))
    write_atomic(os.path.join(OUT_DIR, STATE_FILE), json.dumps(state))
    # A failed capture isn't a failed unit: the metrics and the stale alert report it.
    return 0


if __name__ == "__main__":
    sys.exit(main())
