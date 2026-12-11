# Cable modem monitor (UniFi Cable Internet), optional

If the node's internet comes through a **UniFi Cable Internet (UCI)** modem behind a UniFi gateway (UDM, UDM Pro/SE, UCG…), this reads the modem's DOCSIS status every minute into Prometheus. You get a **Cable modem (UCI)** dashboard in Grafana and email alerts for the line problems that show up as packet loss:

| Alert | When |
|---|---|
| Cable modem: an upstream channel is not locked | 10 min |
| Cable modem: a downstream channel is not locked | 15 min |
| Cable modem: upstream power too high | above 50 dBmV for 15 min |
| Cable modem: T3/T4 timeouts | 10 or more in 30 min |
| Cable modem is not online (critical) | DOCSIS not Operational for 5 min |
| Cable modem monitor stopped | nothing decoded for 30 min |

Alert emails go out over the same internet connection. During a partial outage (packet loss) they usually still arrive; during a full outage they arrive once it's back.

## How it works (read-only)

The UCI already sends its full status (every channel's lock, power, SNR and error counts, plus its DOCSIS event log) to the UDM every few seconds, as an encrypted UniFi "inform" message (HTTP to the UDM on TCP 8080). Every minute, `pulse-uci-metrics` on this VM:

1. SSHes to the UDM with a **dedicated key** that can run exactly one thing: `udm-capture.sh`, a 60-second `tcpdump` limited to the UCI's inform traffic (forced command, `restrict`, only from this VM's address).
2. Reads the capture until it holds one complete inform (usually a few seconds), then hangs up.
3. Decrypts it with the UCI's **inform key**, and writes the numbers for node_exporter (`/var/lib/pulse-uci-metrics/pulse_uci.prom`).

Nothing is sent to the modem and no UniFi setting is changed. The helper runs as a throwaway systemd user with a read-only system and can reach no address except the UDM. The UDM's SSH host key is pinned (you compare the fingerprint once). The SSH key and the inform key are kept root-only in `/etc/pulse-uci/` and passed to the helper as systemd credentials. The metrics contain no MAC addresses or serial numbers.

Based on the approach of Ryan Robb's [uci-inform-exporter](https://gitlab.com/robry84/uci-inform-exporter) (MIT; see `NOTICE`), reimplemented here as a systemd helper: no container image or pip packages, the host key pinned, and a channel that is no longer reported dropped after 15 minutes.

## Set up

You need: SSH access to the UDM as root, and the node's monitoring stack installed (`./monitoring/install.sh`, which also installs this helper, switched off).

**1. Turn on SSH on the UniFi console.** UniFi OS → Settings → Control Plane → Console → **SSH** (under Advanced), with a long random password. SSH is only reachable from your LAN; never port-forward it.

Then check the VM can reach it: `nc -vz -w5 <UDM> 22` on the VM. **If it times out while ping works**, the zone-based firewall is blocking it: a VM in a zone other than Internal (a DMZ, for example) can't open connections to the Gateway zone by default. Add one policy in UniFi Network (Settings → Policy Engine / Firewall → Create Policy): **Allow**, IPv4, **TCP 22**, source zone = the VM's zone **limited to the VM's IP**, destination zone **Gateway**, above that zone's "Block All Traffic". Then run the UDM steps below from the VM (`ssh root@<UDM>`), since your computer may still be blocked; the repository is on the VM too.

**2. Find the UCI's interface and address** (SSH session on the UDM):

```bash
timeout 60 tcpdump -i any -nn -c 3 'ip6 and tcp dst port 8080'
```

Lines look like `eth8 In IP6 fe80::xxxx:xxff:fexx:xxxx.41562 > fe80::….8080`. The interface (`eth8` here, the WAN port the UCI is on) is `IFACE`, and the first address (the UCI's, usually `fe80::…`) is `UCI_ADDR`. If nothing shows, try without `ip6 and` (some firmware uses IPv4) and use that address.

**3. Read the UCI's inform key** (on the UDM). Which command depends on the UniFi Network version; `ps -eo args | grep -o 'unifi.active.db.mode=[a-z]*'` tells you.

**UniFi Network 11 and later** (`db.mode=postgresql`):

```bash
su postgres -c "psql -h /run/postgresql -p 5434 -d unifi-network -Atc \"SELECT dynamic_part->>'x_authkey', length(dynamic_part->>'x_authkey') FROM config.device WHERE model='UCI'\""
```

It prints `<key>|32`: the key is the part **before** the `|` (the 32 is its length). If the database isn't found on 5434, `ls /run/postgresql/` lists the sockets (`.s.PGSQL.<port>`).

**Older versions** (MongoDB; `mongosh` instead of `mongo` on some):

```bash
mongo --quiet --port 27117 ace --eval 'db.device.find({model: "UCI"}, {_id: 0, mac: 1, x_authkey: 1}).forEach(printjson)'
```

`x_authkey` is 32 hex characters. Treat it like a password: don't paste it anywhere except step 5. It changes if the UCI is re-adopted.

**4. Install the capture script on the UDM** (from the repository folder on the VM, or any computer with the repository that can SSH to the UDM, replacing `<UDM>`, `<IFACE>` and `<UCI_ADDR>`):

```bash
ssh root@<UDM> 'mkdir -p /data/pulse-uci && cat > /data/pulse-uci/capture.sh && chmod 755 /data/pulse-uci/capture.sh' < monitoring/uci/udm-capture.sh
ssh root@<UDM> 'printf "IFACE=%s\nUCI_ADDR=%s\n" <IFACE> <UCI_ADDR> > /data/pulse-uci/capture.conf'
ssh root@<UDM> '/data/pulse-uci/capture.sh | head -c 4 | od -An -tx1'   # d4 c3 b2 a1 = a capture
```

`/data` survives reboots and firmware updates.

**5. On the VM** (the UDM's address is the VM's gateway, `ip route | awk '/default/ {print $3}'`):

```bash
sudo ./monitoring/uci/setup.sh --udm <UDM>
```

It installs `python3-cryptography` (Debian package) if needed, creates the dedicated key, asks you to compare the UDM's host-key fingerprint (on the UDM: `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`), asks for the inform key (not shown), and prints one line like:

```
command="/data/pulse-uci/capture.sh",from="<VM IP>",restrict ssh-ed25519 AAAA… pulse-uci@<vm>
```

**6. Add that line on the UDM**, then press Enter in setup.sh:

```bash
mkdir -p /root/.ssh && chmod 700 /root/.ssh
echo '<the line>' >> /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
```

setup.sh switches the timer on and does one read: it should say how many channels it decoded. Then Grafana → **Cable modem (UCI)**.

The line isn't a secret (a public key that only works from the VM and only runs the capture script), so there's no need to save it: `sudo ./monitoring/uci/setup.sh --print-line` prints it again whenever you need it.

## Troubleshooting

`journalctl -u pulse-uci-metrics -n 20` says why a read failed. `sudo ./monitoring/uci/setup.sh --test` does one read now.

- **After a UniFi OS update** ("Cable modem monitor stopped"): updates can reset `/root/.ssh/authorized_keys` (`/data` survives). On the VM, `sudo ./monitoring/uci/setup.sh --print-line` prints the line and the commands to add it on the UDM; then `sudo ./monitoring/uci/setup.sh --test`. If SSH was switched off by the update, turn it on again (step 1). If the update changed the UDM's SSH host key (`Host key verification failed`), re-run `sudo ./monitoring/uci/setup.sh --udm <UDM>` to compare and re-pin it (keep the stored inform key).
- **Timeout connecting to the UDM:** SSH is off, or the firewall blocks the VM (step 1).
- **`decrypt failed`:** the UCI was re-adopted and has a new inform key. Repeat step 3 and re-run setup.sh (answer `n` to keeping the stored key).
- **`no complete inform`:** check `IFACE` / `UCI_ADDR` in `/data/pulse-uci/capture.conf` (step 2).
- **`Permission denied (publickey)`:** the authorized_keys line is missing, or `from=` doesn't match the VM's address.

To turn it off: `sudo ./monitoring/uci/setup.sh --remove`, delete the `pulse-uci` line from the UDM's `/root/.ssh/authorized_keys` and `rm -r /data/pulse-uci` on the UDM, and turn SSH off again if nothing else uses it.

## What the numbers mean

- **Upstream** (modem → ISP) is where noise in the coax shows first: low-frequency channels (5–25 MHz) stop locking, the modem raises its transmit power on the rest (normal ≈ 35–48 dBmV, 50+ is near its limit), and T3 timeouts appear (its ranging requests go unanswered). Loose or corroded connectors, open splitter ports and damaged cable are the usual causes; otherwise it's the ISP's plant.
- **Downstream** (ISP → modem): power roughly −7 to +7 dBmV is ideal (±15 acceptable), SNR 36 dB or more is good, and uncorrectable codewords mean lost data.
- Rows the modem shows for unassigned channels (0 MHz, or upstream slots of type "unknown" with no power) are left out.
- **Not every status message lists every channel**: a UCI was seen sending 22–28 of its 29 downstream channels, varying from minute to minute. A channel missing from a read keeps its last values for up to 15 minutes, so counts and graphs stay steady; one that's really gone drops out after that. `pulse_uci_channels_held` shows how many are being carried over, and `pulse_uci_inform_rows` how many rows each read actually had (`kind="reported"`) and how many of those were placeholders (`kind="placeholder"`).
- **Spare slots can show a working channel's frequency**: after a re-registration a UCI was seen reporting its spare downstream slot (normally 0 MHz) at the frequency and power of a locked channel, as Not Locked with an SNR of ~4 dB. An unlocked row at a frequency another row has locked is treated as a placeholder, so it doesn't raise the downstream-unlocked alert or the lowest-SNR tile.
