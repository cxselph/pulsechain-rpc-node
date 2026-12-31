# pulsechain-rpc-node

Run a **PulseChain mainnet full node** and use it as a **private JSON-RPC endpoint** for MetaMask, Internet Money, and other wallets.

This project packages the official PulseChain clients in Docker Compose with a single install script. No manual client builds, no complex config for the common case.

| Component | Role | Image |
|-----------|------|-------|
| [Go-Pulse](https://gitlab.com/pulsechaincom/go-pulse) | Execution layer (JSON-RPC / WebSocket) | `registry.gitlab.com/pulsechaincom/go-pulse:v3.3.0` |
| [Prysm-Pulse](https://gitlab.com/pulsechaincom/prysm-pulse) | Consensus layer (beacon chain) | `registry.gitlab.com/pulsechaincom/prysm-pulse/beacon-chain:v2.3.0` |

**Defaults:** mainnet · checkpoint sync · data under `/blockchain` · wallet RPC on the LAN (`0.0.0.0`) · Engine API and beacon HTTP/gRPC localhost-only · digest-pinned client tags (`./update.sh --latest` writes `:latest` into `.env`) · bind addresses and P2P ports via `.env` (so `git pull` does not wipe them)

---

## Quick start

**Requirements:** Linux (Ubuntu 22.04 / 24.04, Debian, or [Omarchy](https://omarchy.org); amd64 or arm64), `sudo`, outbound internet, and a large SSD mounted where `/blockchain` will live.

```bash
git clone https://github.com/DavidFeder/pulsechain-rpc-node.git
cd pulsechain-rpc-node
chmod +x install.sh
./install.sh
```

The installer will:

1. Install Docker Engine and the Compose plugin if they are missing (Ubuntu/Debian via Docker CE; Omarchy/Arch via `omarchy-pkg-add` or pacman)
2. Enable Docker to start on boot (needed so the node comes back after reboot; Omarchy otherwise only socket-activates Docker)
3. Create `/blockchain` (with `execution` / `consensus` subdirs) and generate a JWT secret if needed
4. Pull the official images and start both containers
5. Print your LAN IP and wallet connection settings

---

## Hardware recommendations

PulseChain includes Ethereum mainnet state through the fork block, so storage and memory needs are substantial.

| Resource | Recommended | Minimum |
|----------|-------------|---------|
| **RAM** | 32 GB or more | 16 GB (may swap under load) |
| **Storage** | 2 TB+ NVMe SSD | 1.5 TB+ fast SSD (full node; leave growth headroom) |
| **CPU** | 4+ modern cores | 4 cores |
| **Network** | Stable broadband, preferably unmetered | Required for sync and peers |

- Use an **SSD**. Mechanical drives are generally unsuitable for a reliable full node.
- Initial sync can take **hours to days**, depending on hardware and bandwidth. Checkpoint sync accelerates the beacon client significantly.
- This stack targets a **full node + private RPC**, not an archive node (archive deployments need many terabytes of disk).

If you need ready-to-run node hardware, you can find pre-built options at [validatorstore.com](https://validatorstore.com).

---

## Security notice

> **By default, wallet RPC ports are bound to all interfaces (`0.0.0.0`) and are reachable on your local network.**

| Port | Service |
|------|---------|
| **8545** | HTTP JSON-RPC (primary wallet endpoint) |
| **8546** | WebSocket RPC |
| **3500** | Beacon HTTP API (**localhost** by default) |
| **4000** | Beacon gRPC (**localhost** by default; not needed for MetaMask) |

**Intended use**

- Trusted home or lab network, behind a normal router firewall
- Private RPC for devices you control on that LAN

**Not intended for**

- Public internet exposure
- Untrusted or shared networks without additional controls

**Do not** port-forward **8545**, **8546**, **3500**, or **4000** to the public internet. This project is a **private RPC**, not a public endpoint. The Engine API on **8551** and the beacon HTTP/gRPC APIs are bound to localhost.

Checkpoint sync trusts [checkpoint.pulsechain.com](https://checkpoint.pulsechain.com) (same URL as the official PulseChain docs). That is a trusted third party for the initial beacon state. Prysm also recommends pairing it with a weak-subjectivity checkpoint if you want extra assurance against a long-range attack.

Web pages from other sites can't use the RPC: CORS allows no other origins, WebSocket origins are limited to localhost, and HTTP only accepts host names in `HTTP_VHOSTS` (default `localhost`; requests by IP always work). This stops a page you visit from quietly querying your node. Wallet apps, browser-extension wallets (MetaMask, Rabby) and scripts aren't affected. If a web dapp must call the node directly, list its origin in `HTTP_CORS_DOMAINS` / `WS_ORIGINS` in `.env`.

The installer warns if the host itself has a public IP and UFW is not active. That is the typical VPS misconfiguration (an unauthenticated public RPC). Home machines behind NAT are fine.

LAN binding is intentional so phones and other machines on the same network can use `http://YOUR_LAN_IP:8545`. To restrict access to the host only, set `HTTP_ADDR` / `WS_ADDR` in `.env` — see [Localhost-only mode](#localhost-only-mode). If you use the [HTTPS front end](#optional-https-front-end-httpsyour-host), do this once your wallets use `https://<host>`: the plain ports are then no longer needed.

---

## Omarchy Linux

[Omarchy](https://omarchy.org) is Arch-based and already ships Docker, Compose, and UFW on typical installs. `./install.sh` detects it even when `/etc/os-release` still says `ID=arch`.

What the installer does on Omarchy:

- Installs `docker`, `docker-compose`, `docker-buildx`, and `openssl` if missing, using `omarchy-pkg-add` when that command exists (otherwise `pacman -S --needed`). It does **not** run `pacman -Syu`, which Omarchy blocks in favor of `omarchy update`.
- Enables `docker.service` on boot. Omarchy’s default is `docker.socket` only; without a running daemon, `restart: unless-stopped` containers would not return after a reboot.
- Adds UFW rules for P2P (open) and wallet RPC (private ranges). Omarchy’s first-run firewall is deny-incoming, so those P2P rules are what allow inbound peers.

```bash
git clone https://github.com/DavidFeder/pulsechain-rpc-node.git
cd pulsechain-rpc-node
chmod +x *.sh
./install.sh
```

If Docker was just added to your user group, log out and back in (or reboot) before using `./status.sh` without sudo.

---

## Installation

### Prerequisites

- Linux host (Ubuntu 22.04 / 24.04, Debian, or [Omarchy](https://omarchy.org); **amd64 or arm64**). Vanilla Arch works with the same pacman path.
- `sudo` privileges
- Sufficient free space for `/blockchain`
- Outbound connectivity to pull images and sync with the network

### Install

```bash
git clone https://github.com/DavidFeder/pulsechain-rpc-node.git
cd pulsechain-rpc-node
chmod +x *.sh
./install.sh
```

### Sync status

```bash
./logs.sh
# or
./status.sh
```

- The **beacon** client typically advances quickly via [checkpoint sync](https://checkpoint.pulsechain.com).
- The **execution** client (Go-Pulse) generally takes longer to fully sync.
- The RPC may respond before the node is fully synced. Wait until both clients are healthy before relying on the endpoint for important transactions.

### Discover your LAN IP

Printed by the installer and by `./status.sh` (source address of the default route). Prefer that over `hostname -I`, which often prints Docker's `172.17.0.1` (`docker0`) first and will not work from a phone.

---

## Wallet configuration

### MetaMask

1. Open MetaMask → **Networks** → **Add network** → **Add a network manually**
2. Use the following parameters:

| Field | Value |
|-------|--------|
| Network Name | PulseChain |
| New RPC URL | `http://YOUR_LAN_IP:8545` |
| Chain ID | `369` |
| Currency Symbol | `PLS` |
| Block explorer URL | `https://ipfs.scan.pulsechain.com` |

**Example:** if the node host is `192.168.1.50`, set the RPC URL to `http://192.168.1.50:8545`.

### Internet Money and other wallets

Use the same network parameters:

| Setting | Value |
|---------|--------|
| RPC URL | `http://YOUR_LAN_IP:8545` |
| Chain ID | `369` |
| Symbol | `PLS` |
| Explorer | `https://ipfs.scan.pulsechain.com` |

Mobile wallets must reach the node over the **same LAN** (or a VPN you configure yourself; VPN setup is out of scope for this guide).

---

## Operations

Run the following from the project directory:

| Action | Command |
|--------|---------|
| Sync, peers, and disk | `./status.sh` |
| Follow logs (both services) | `./logs.sh` |
| Follow Go-Pulse logs | `./logs.sh geth` |
| Follow beacon logs | `./logs.sh beacon` |
| Stop | `./stop.sh` |
| Start | `./start.sh` |
| Recreate from compose (applies flag/.env changes and bounces containers) | `./restart.sh` |
| Update pinned images; recreate only the clients that changed | `./update.sh` |
| Float on upstream `:latest` images (persists to `.env`) | `./update.sh --latest` |

Equivalent Docker Compose commands:

```bash
docker compose logs -f
docker compose down
docker compose up -d
docker compose pull && docker compose up -d
```

Chain data is stored under **`/blockchain`** and is retained when containers are stopped.

---

## Optional: monitoring (Grafana + Prometheus)

Graphs, history and email alerts for the node, all running on the node host and bound to `127.0.0.1` (no new firewall rules, nothing exposed to the LAN).

| Piece | Role |
|---|---|
| Prometheus (`127.0.0.1:9090`) | Scrapes go-pulse, Prysm and node_exporter every 15 s; keeps 30 days (`$DATA_DIR/monitoring/prometheus`) |
| node_exporter (`127.0.0.1:9100`) | Host CPU, memory, disk, network |
| `pulse-node-metrics` timer | Every 30 s, a small read-only helper asks go-pulse and Prysm what `status.sh` asks (sync, blocks, peers, `el_offline`) and writes it for node_exporter. It runs as an unprivileged systemd `DynamicUser` that can only talk to localhost. |
| Grafana (`127.0.0.1:3000/grafana/`) | Dashboards ("PulseChain node overview", "Uptime", "Validator", "Cable modem (UCI)", "Node Exporter Full") and alerts by email |

**Install** (after the node is running):

```bash
./monitoring/install.sh          # first run creates monitoring/.env, then stops
nano monitoring/.env             # SMTP server/user/password, sender, ALERT_EMAIL_TO
./monitoring/install.sh          # installs the helper, starts the stack, asks for a Grafana password
```

**Open Grafana** from your computer through an SSH tunnel: `ssh -L 3000:127.0.0.1:3000 <user>@<node>`, then http://localhost:3000/grafana/ (user `admin`). Send a test email under Alerting → Contact points → email → Test.

**Uptime.** Prometheus records uptime signals every minute (`monitoring/prometheus/rules.yml`, unit-tested with `promtool`):
- **synced:** both clients up, go-pulse not syncing, beacon ≤ 2 slots behind, newest block under a minute old (`eth_syncing` alone can say "not syncing" while the node has stopped following the chain)
- **peers:** go-pulse ≥ 25, Prysm ≥ 30
- **clock:** synchronized and within 0.5 s
- **ready:** all three at once

The **uptime counter** is the days since the last outage over an hour (an hour with no ready minute or, with the host or Prometheus off, no data). A planned reboot or UPS test doesn't reset it. It keeps counting past Prometheus' 45-day retention: the start of the current stretch (`pulse:clean_since`) is carried forward minute to minute by its own rule. It starts counting when the rules are first installed. (It began as a 30-day readiness bar before running a validator: 30 such days with ready ≥ 99.5%.)

The **Uptime** dashboard shows ready-now, **days without an outage** (open-ended), ready % over 30 days, 30-day uptime / downtime / outages, peers and inbound peers, clock offset, memory / swap / I/O headroom and chain-disk days left, and the last reboot's resync time. Prometheus keeps 45 days, so the 30-day window is always complete.

**Alerts** (email, repeated every 12 h while active): go-pulse or Prysm not answering, a scrape target down, the status helper stopped, initial sync stalled for 1 h, the newest block over 2 minutes old for 3 minutes (once the node has been synced in the last 2 days; it doesn't rely on `eth_syncing`), beacon more than 50 slots behind, fewer than 5 peers, beacon reports go-pulse offline after sync, a disk over 85%, chain disk full within 30 days at the current rate, and a client restarting repeatedly, the clock out of sync for 15 min, and go-pulse or Prysm (each has its own alert) with no inbound peers for 6 h while synced (port forwards broken).

**Validator** (only once `validator/` is switched on). Prometheus also scrapes the validator client (`127.0.0.1:8081`), and the **Validator** dashboard shows switched on / status / balance, slots since the last attestation, slashing-protection refusals, the last 24 h (attestations made and failed, correct target votes, balance change, next proposal) and graphs of balance, attestation lag and votes, one line per validator named by its index (`pulse_validator_info`, from the status helper). Its alerts (group `pulsechain-validator`, unit-tested with `promtool`) stay quiet while the validator is switched off, because the status helper reports the `ENABLED` marker as `pulse_validator_enabled`:
- **critical:** client down 5 min; attestations missing for over 4 epochs (or none 30 min after a start); slashed, exiting or exited; slashing protection refused to sign (another copy of the keys is running, or an old DB)
- **warning:** no correct target vote for 30 min; balance under 32M and falling

**What these alerts can't see.** Grafana runs on the node host, so it can't email you when that host is off, or its network is down. Run an outside check on another machine for that (one that alerts when `https://<host>` stops answering, or its newest block gets old).

**Cable modem (optional).** If the internet comes through a UniFi Cable Internet (UCI) modem behind a UniFi gateway, `monitoring/uci/` reads the modem's DOCSIS status every minute (channel lock, power, SNR, errors, T3/T4 timeouts) into a **Cable modem (UCI)** dashboard, with alerts for unlocked channels, high upstream power, timeout bursts and the modem going offline (group `cable-modem`). It is read-only and off until set up; it needs SSH on the gateway. See [monitoring/uci/README.md](monitoring/uci/README.md).

**Resync after a reboot.** The status helper notes when the VM booted, when both clients answered again, and when the node was back in sync (go-pulse not syncing with its newest block under a minute old, Prysm within 2 slots). After each reboot of the VM or the host, you get **one report email** with those times, the boot-to-synced time against the 15-minute target, and the whole outage including shutdown. If it isn't back in sync 15 minutes after boot, a warning email goes out right away. The Uptime dashboard shows the last reboot's times. Times are accurate to the helper's 30-second interval. Only reboots are timed. Restarting the containers alone isn't.

**Password recovery.** Lost the Grafana password? Run `./monitoring/reset-grafana-password.sh` on the node. No old password is needed. Lost the SMTP password? Create a new one with your provider, update `monitoring/.env`, then run `./monitoring/restart.sh`.

| Action | Command |
|---|---|
| Status (containers, helper, targets) | `./monitoring/status.sh` |
| Logs | `./monitoring/logs.sh [grafana\|prometheus\|node-exporter]` |
| Apply `.env` changes | `./monitoring/restart.sh` |
| Stop / start | `./monitoring/stop.sh`, `./monitoring/start.sh` |

`monitoring/.env` holds the SMTP password: it is gitignored and kept at mode 600. Grafana makes no outbound calls apart from email (usage reporting, update checks, news and plugin downloads are all disabled).

---

## Optional: HTTPS front end (`https://<your-host>`)

One hostname for everything, served by Caddy on the node host:

| Request | Goes to |
|---|---|
| `POST https://<host>` (and CORS preflight) | go-pulse JSON-RPC — use **`https://<host>`** as the wallet RPC URL |
| WebSocket `wss://<host>` | go-pulse WebSocket |
| `https://<host>/grafana/` | Grafana (if the monitoring stack is installed) |
| anything else in a browser | a small landing page with the wallet settings |
| `http://<host>` | redirects to https |

You need a DNS record for the hostname pointing at the node (router / local DNS, or a public record for a private address), and a certificate for that name from a CA your devices trust: one issued for exactly the name, or a wildcard for its parent (`*.home.example.com` covers `rpc.home.example.com`, not deeper names). For a local-only name like `rpc.home`, that's your own private CA. For a name under a domain you own, a public CA (Let's Encrypt with a DNS challenge) can issue it, and then no device needs a private CA.

```bash
# copy cert + key to the node first (e.g. scp cert.pem key.pem user@node:~/)
./proxy/install.sh --host rpc.home.example.com --cert ~/cert.pem --key ~/key.pem
rm ~/key.pem                    # the installer keeps its own root-only copy
./proxy/status.sh               # certificate, firewall, and a live check of every route
```

What the installer does:
- **Checks the certificate:** it's for the hostname, the key matches, and it isn't expired.
- **Installs it** to `/etc/pulse-proxy/tls`, with the key readable by root only.
- **Opens UFW 443 and 80** to `LAN_ALLOW_FROM` only.
- **Starts Caddy**, which runs read-only with every capability dropped except binding low ports, and with its admin API off.
- **Moves Grafana** to `https://<host>/grafana/` with Secure cookies, if monitoring is installed.
- **Tests every route.**

To renew the certificate, run `./proxy/install.sh --cert new.pem --key new-key.pem`.

**Close the plain RPC ports once everything uses HTTPS.** Caddy talks to go-pulse on `127.0.0.1`, so after every wallet and app has moved to `https://<host>`, nothing needs `http://<LAN IP>:8545` / `:8546` any more. Set `HTTP_ADDR=127.0.0.1` and `WS_ADDR=127.0.0.1` in `.env` and run `./restart.sh` (see [Localhost-only mode](#localhost-only-mode)); the installer reminds you while they're still open. Then only Caddy's 443 (limited to `LAN_ALLOW_FROM` by UFW) is reachable from other machines.

### Renewals pushed from another machine (optional)

A Let's Encrypt certificate lasts 90 days or less, so copying it by hand doesn't scale. If another machine renews it (here: the NAS's certs container, which proves the domain through its DNS), it can push each renewal to the node over SSH:

```bash
sudo ./proxy/cert-push-setup.sh --from <pusher IP> --host rpc.home.example.com '<the pusher's ssh-ed25519 public key>'
```

- The pusher's key logs in as a dedicated `certpush` account and can do exactly one thing: run `cert-push-receive.sh` as root (forced command; one sudo rule for that file; no shell, no forwarding; only from `--from`). It reads the certificate chain and key on stdin, refuses anything over 64 KiB, that doesn't parse, whose key doesn't match, that doesn't cover `--host`, or that has expired, installs it to `/etc/pulse-proxy/tls`, restarts Caddy and checks Caddy serves it. If it doesn't, the previous pair goes back.
- What runs as root is a root-owned copy in `/usr/local/lib/pulse-proxy`, not the files in this checkout, so editing the repo can't change it; re-run the setup after an update that changes `proxy/cert-push-receive.sh` or `proxy/cert_check.sh`.
- Moving to a new hostname: the first certificate for `--host` is installed but Caddy isn't restarted while it still serves the old name. Then run `./proxy/install.sh --host <new host>` (it checks the installed certificate, switches Caddy, Grafana, the control page's allowed hostname and the route checks) and `./tailscale/install.sh` (so tailnet DNS answers the new name).
- `sudo ./proxy/cert-push-setup.sh --remove` takes the account, key and sudo rule away; the installed certificate stays.

There's no HSTS header on purpose. With a private CA it would lock out any device that doesn't trust the CA yet. Don't port-forward 443 or 80 on the router: this stays a private endpoint.

---

## Optional: control page (`https://<your-host>/`)

A phone-friendly page, served through the HTTPS front end, that shows node health and offers a fixed set of actions:

- **Status:** a green / yellow / red banner; sync progress (with an ETA if monitoring is installed); peers; beacon; disk; Debian updates; go-pulse / Prysm versions; the fork commit; and whether `main` has updates (with the commit list and any image-pin changes). It refreshes on its own.
- **Wallet settings:** network name, RPC URL (`https://<host>`), chain ID 369, symbol, explorer and WebSocket, each with a Copy button. In a browser with MetaMask (desktop extension or MetaMask's in-app browser), **Add to MetaMask** fills them in.
- **Uptime** (if monitoring is installed): days without an outage over an hour and since when, ready now and which part fails, ready %, 30-day uptime, downtime, outages and inbound peers.
- **Validator** (once `validator/` is set up): switched off, stopped, doppelganger wait (until every active key has signed since the start, 16 minutes at most) or attesting; status, balance, slots since the last attestation, target votes over 24 h, slashing-protection refusals and the fee recipient (numbers from the monitoring stack). A switched-on validator that isn't running, one that's missing attestations, slashed or exiting, or slashing protection refusing to sign turns the banner red. Switching it on stays an SSH step (`sudo ./validator/enable.sh`).
- **Validator key check** (`/validator/check`, the **Check deposits** and **Check status & withdrawal** buttons on the Validator card, also while it's switched off): read-only. It asks the local beacon state for the key (status such as Pending or Active, index, balance, activation epochs) and scans the deposit contract (`0x3693…3693`) for the last ~3.5 days, because a new deposit reaches the beacon state only after up to about 12 hours. It decodes the withdrawal credentials and compares them with your address. Before a deposit, the answer you want is "No deposit for this key yet". A deposit for your key that pays anywhere else turns the page red. Set `VALIDATOR_PUBKEYS` (from `deposit_data-*.json`) and optionally `VALIDATOR_WITHDRAWAL_ADDRESS` in `control/.env`. Without the address it compares with the fee recipient. Any key can also be pasted on the page.
- **Block proposals** (Validator card → Blocks proposed, `/validator/proposals`, `/validator/block/<n>`): read-only. While the validator is switched on, the every-minute watchdog asks Prysm which slots the keys in `VALIDATOR_PUBKEYS` are due to propose (`/eth/v1/validator/duties/proposer/<epoch>`), and once a slot has passed it reads the block there: block number, transaction count, gas used, fee recipient, graffiti (`VALIDATOR_GRAFFITI`; block explorers don't show it, since it's in the beacon block), and the tips (priority fees) earned from go-pulse's receipts. No block at that slot, or one by another validator, counts as missed. Results go to `/var/lib/node-control/state/proposals.json`. The block page lists every transaction in a proposed block (from, to, value, tip, failed or not), read live from go-pulse. A proposed block that paid any address other than `FEE_RECIPIENT` turns the page red. If the watchdog couldn't look (VM off or busy), it looks back up to about a day; anything older is listed as not watched. Block and transaction links go to `CONTROL_EXPLORER_URL` in `control/.env`: by default https://ipfs.scan.pulsechain.com (it redirects `/block/<n>` and `/tx/<hash>` to the latest IPFS build; scan.pulsechain.com itself is only a landing page now). A self-hosted copy of the explorer routes with `#/`, so give it with `/#` at the end (`https://scan.example.com/#`); without it the links open a blank page.
- **Block emails** (on once alert email is set up in `monitoring/.env`): a **heads-up** as soon as one of your blocks is scheduled, and a **report** after it with the block number, transactions and what it earned, or that it was **missed**. The heads-up comes about 4 to 10 minutes ahead (the chain doesn't publish duties earlier), but occasionally with less notice, or not at all if the node was busy or restarting. A duty for the next epoch can in rare cases still change after the email. The watchdog sends them itself, because Grafana's polling would use up much of the notice. `CONTROL_PROPOSAL_EMAILS` in `control/.env` is blank (both), `before`, `after` or `off`; it takes effect within a minute, no restart. Test: `python3 control/node-control.py proposal-email-test`. Code: `control/proposal_mail.py`.
- **Earnings** (Validator card → Earnings): read-only. The balance alone drops back to 32M every time the beacon chain sweeps the excess to the withdrawal address, so the card shows the lifetime total instead: finalized balance − principal + every withdrawal so far. While the validator is switched on, the every-minute watchdog asks Prysm for each key's index and activation epoch, then reads every execution block from the activation block onwards from go-pulse (batched `eth_getBlockByNumber`) and adds up the withdrawals for those indices. The first run reads the backlog in 30-second chunks over a few minutes. Only finalized blocks are counted, and the balance comes from the same finalized state, so a withdrawal is never counted twice and the numbers lag the head by ~2 epochs. Hourly samples give the recent rate. The card shows PLS earned (plus tips from proposed blocks, kept separate), withdrawals, PLS/day and APR (in PLS, without tips) since activation and over the last 7 days. With two or more validators, a table gives each one's rewards, rates and next sweep, and the withdrawal total and combined rate fold out below it (**Withdrawals and combined rate**). A full exit's principal comes back as a withdrawal and nets out. Results go to `/var/lib/node-control/state/earnings.json`.
- **Time zone**: times and dates on the control page are shown in UTC unless `CONTROL_TIMEZONE` in `control/.env` names another zone (an IANA name such as `America/New_York`; daylight saving is handled, and each time carries its abbreviation, e.g. EST/EDT). Apply it with Apply update or `./control/restart.sh`.
- **Console** (`/console`): the last 500 lines of go-pulse, Prysm and validator client logs, updating every 3 s, with the sync numbers on top, a "sync lines only" filter ("duty lines only" on the Validator tab: attestations, proposals, activation), pause, and warnings/errors coloured. The Validator tab says so while the validator container doesn't exist. It's read-only. A separate `node-control-logs` service follows `docker logs` as the repo owner and keeps those lines in `/var/lib/node-control/state/live/`, so the page still has no Docker access.
- **Host card** (optional, `/host` for the full report): a read-only health report from the hypervisor this VM runs on (drives, UPS, guests, storage, backups, host updates), so you can see it away from home. See **Hypervisor report** below.
- **Actions** (each behind a confirm screen, one at a time, all logged with output):
  - Check for updates
  - Apply update
  - Roll back
  - Restart node / go-pulse / Prysm
  - Stop node (asks for the control page password again) / Start node. A stopped node stays down, even across reboots, until Start, and the page shows a red "stopped on purpose" banner. Wrong passwords count toward the sign-in lockout.
  - Stop validator (asks for the password again) / Start validator, on the Validator card. A validator stopped here stays down across reboots and node restarts until Start validator; Stop node stops it too, and Start node brings it back only if it was running. Start validator only works for a switched-on validator.
  - Restart validator (asks for the password again), next to Stop: runs `validator/restart.sh`, which applies a new image or a changed `validator/.env`; every key then waits 2-3 epochs before it signs. Needs `./control/install.sh` once: the wallet files are root-only, so the root service `node-control-mev` runs it.
  - **Timing line:** the confirm screens of Restart validator, Stop validator and MEV-Boost on/off say, live, whether one of your blocks is due: *good time now* (a new epoch just started, nothing of yours in it or the next), *better to wait* (time to the next epoch) or *block due* (when, and for which validator). Block duties are only known 5-11 minutes ahead and a restart takes 10-16, so it lowers the chance of missing a block but can't rule it out. Advice only: the button always works. The Validator card and the Block proposals page show the short version beside the headline, with a countdown, for timing a VM or host reboot too.

**Interrupted actions.** If an action is killed partway (the VM shuts down during Apply update), the next refresh records it in the history as *interrupted*, so the page doesn't show it running for good with every button disabled. Check what it changed before running it again.

**Watchdog.** A `node-control-watchdog` timer runs the same helper every minute to fix things that don't recover on their own, two of them seen when the network came up late after a boot (the host's link was down for its first minutes):
- **A container that started without a DNS server.** Containers on the host network copy `/etc/resolv.conf` when they start. If DHCP hadn't written a nameserver yet (the Docker drop-in only waits 60 s), the copy stays empty. For Grafana that means every alert email fails with `lookup … on [::1]:53`. Once the host has a nameserver, the watchdog restarts any `pulse-*` container whose copy has none, at most once an hour each. It never restarts go-pulse or Prysm for this.
- **Prysm stuck at 0 peers.** If Prysm has been up for 10 minutes and had 0 peers for 10 minutes while go-pulse has peers (so the network itself works), it restarts Prysm (with its normal 5-minute clean shutdown), at most once an hour.
- **Prysm's public IP** (only with `BEACON_P2P_HOST_IP_AUTO=1` and no DNS name): keeps `BEACON_P2P_HOST_IP` in `.env` at the WAN IP, as described under "Opening P2P ports". Not while the node is stopped on purpose; if Cloudflare doesn't answer, nothing changes.
- **Prysm advertising the wrong address** (with `BEACON_P2P_HOST_DNS` set, or with `BEACON_P2P_HOST_IP_AUTO=1` against the pinned IP). Prysm looks the name up once, at start-up. If for 15 minutes none of the addresses it advertises (`/eth/v1/node/identity`) match what the name resolves to now, for example after the WAN IP changed, it restarts Prysm, at most once an hour. If the name doesn't resolve to a public address, it does nothing: that's a DNS problem, not Prysm's (a DNS filter's block answer such as `0.0.0.0` counts as no answer).

It skips a turn while an action is running, and leaves a node that was stopped on purpose alone. Whatever it does shows under **Recent actions** on the page (and in `./control/status.sh`) as "Watchdog", with a log.

**Hypervisor report (optional).** If the VM runs on a host you manage (for example Proxmox), the host can push a text health report here, and the page shows it on a **Host** card: a green / yellow / red summary, the issues, and a **Full report** page. It only goes one way. The host gets an SSH key that can do exactly one thing on this VM: store what it sends as `/var/lib/node-control/host-report/report.txt`. The key is limited with `restrict`, `from="<host IP>"` and a forced command ([`control/host-report-receive.sh`](control/host-report-receive.sh), which caps the size and strips control characters). It logs in to a separate `host-report` account that has no password. This VM gets no access to the host, so a compromised node can't reach the hypervisor. The page mounts the report read-only and shows it as escaped text. The card turns yellow once no report has arrived for 35 minutes (`CONTROL_HOST_REPORT_STALE_MIN`). It's a snapshot, so live views (such as watching the UPS) still need an SSH login on the host.

```bash
# on this VM, once (the key is the host's report public key):
sudo ./control/host-report-setup.sh --from <host IP> 'ssh-ed25519 AAAA… <comment>'
sudo ./control/host-report-setup.sh --remove     # undo
```

The host side sends any text in this format: a few header lines (optionally `generated <ISO time>`), then sections that start with `== Title ==`. Check lines are `  ✓ …`, `  ! …` or `  ✗ …`, and a `== Summary ==` section lists the issues. A typical setup is a systemd timer on the host that runs its checks every 15 minutes and pipes the output to `ssh -i <key> host-report@<this VM>`.

**How it stays safe.** The page runs in a container with no Docker socket, a read-only filesystem, no capabilities, and no access to the repo. Pressing a button only drops a small request file in `/var/lib/node-control/requests`. Only the page's user can write there, and only the repo owner can read it. A systemd path unit then runs [`control/node-control.py`](control/node-control.py) **as the repo owner (not root)**. It accepts only the eight actions above and rejects anything else.

**Apply update** fast-forwards to what's already merged on `origin/main`, never anything else. It refuses if the checkout has local changes or isn't on `main`. It then restarts only what changed:

| What changed | What runs |
|---|---|
| `docker-compose.yml` / `common.sh` | `./update.sh` (pinned images): recreates only the client whose image or settings changed, so a Prysm-only change leaves go-pulse running. Check for updates names which client(s) it would restart, and the history entry says which ones did. |
| `monitoring/` | the monitoring stack |
| `proxy/` | the HTTPS front end |
| `tailscale/` | the Tailscale DNS answer |
| `control/` | the page itself |

Changes that need `sudo` (the monitoring helper, the control systemd units) are reported as a manual SSH step. **Roll back** returns to the commit before the last update the same way.

**Sign-in.**
- One password (scrypt hash, base64-encoded in `control/.env`, mode 600).
- The session cookie is `__Host-`, Secure, HttpOnly and SameSite=Strict, with CSRF tokens on every form.
- After 5 failed logins per IP (20 in total) within 15 minutes, sign-in is refused until the window passes.
- The page sends a strict CSP (no inline scripts or styles).

```bash
./control/install.sh          # as the repo owner, after ./proxy/install.sh; asks for a password
./control/status.sh           # container, helper units, last actions
./control/set-password.sh     # forgot the password: sets a new one and signs every device out
```

If the control page isn't running, `https://<host>/` falls back to the static landing page. The wallet RPC on the same address is unaffected either way.

**On a phone's home screen.** The page has its own icon and opens full-screen like an app. The phone must trust your certificate first, or iOS uses a screenshot instead of the icon. Then open `https://<host>/` in Safari, tap Share → **Add to Home Screen**, and sign in once inside the app: it keeps its own cookies, separate from Safari's. If you added it before the icon existed, delete it and add it again, because iOS doesn't refresh home-screen icons. The icon's source is `control/app/static/touch-icon.svg`; the PNGs next to it are rendered from it.

---

## Optional: away from home over Tailscale (same `https://<host>`)

Reach the wallet RPC, the control page and Grafana from anywhere, at the **same address with the same certificate**. Nothing is port-forwarded and nothing goes through a third party's servers in clear text.

| Piece | What it does |
|---|---|
| Tailscale on the node | Joins your tailnet as `<host>`'s first label (e.g. `rpc`). Installed from Tailscale's signed apt repo, with the key fingerprint checked and the version pinned (`TAILSCALE_VERSION`). |
| One-name DNS (CoreDNS) | Answers **only** `<host>` → the node's Tailscale IP, and only on that IP. Everything else is REFUSED: it's not a resolver. |
| Tailscale split DNS | One admin-console setting: "ask the node about `<host>`". Away from home, devices resolve `<host>` to the Tailscale IP. At home without Tailscale, your router answers as before. |

```bash
./tailscale/install.sh     # after ./proxy/install.sh; the first run prints a link to log the node in
./tailscale/status.sh
```

Then, in the Tailscale admin console:
1. **Machines** → the node → **Disable key expiry**.
2. **DNS** → Nameservers → **Add nameserver → Custom**: the node's Tailscale IP, with **Restrict to domain** set to `<host>`.

**Firewall.**
- The node runs `tailscale up --netfilter-mode=off`. Tailscale's default iptables rules accept *all* tailnet traffic ahead of UFW, and this keeps UFW in charge.
- The installer opens only 443, 80 and 53 on `tailscale0`, plus Tailscale's own WireGuard port (41641/udp) for direct connections. SSH stays reachable through the existing OpenSSH rule.
- Plain `:8545` is **not** reachable over the tailnet, so remote wallets use `https://<host>`.
- `--accept-dns=false` keeps the node's own DNS unchanged.
- Never use Tailscale Funnel: it would publish the node to the internet.

**Updates.** Tailscale updates arrive through apt like other packages. The control page counts them under Debian updates, and `unattended-upgrades` doesn't install third-party packages on its own.

---

## Optional: validator client (off by default)

`validator/` adds a Prysm-Pulse validator client as its own Compose project (`pulse-validator`). **Nothing in it runs until you switch it on**, and the node's scripts never start it on their own. Staking takes 32,000,000 PLS per validator, and the keys are generated **offline** with PulseChain's [staking-deposit-cli](https://gitlab.com/pulsechaincom/staking-deposit-cli). This repo never generates keys or holds a mnemonic.

- **Data:** `${DATA_DIR}/validator/` (wallet, wallet password file, slashing-protection DB, exports). Keep that disk **out of VM backups and snapshots**: restoring an older slashing-protection DB, or starting a restored copy while the original runs, is how validators get slashed.
- **Safety built in:** doppelganger protection on every start (it waits 2–3 epochs before signing), no fee-recipient default (Prysm's default would burn the tips), the start checks below, only the local beacon (no ports, no web UI), metrics on `127.0.0.1:8081`, and the watchdog and Apply update never restart it.
- **Start checks** (`./validator/start.sh` refuses unless all hold): switched on (`${DATA_DIR}/validator/ENABLED`), `FEE_RECIPIENT` in `validator/.env` is a real address and not the zero address, keys are imported, and the wallet password file is root-only (600).

| Step | Command |
|---|---|
| Settings | `cp validator/.env.example validator/.env`, then set `FEE_RECIPIENT` |
| Import keystores (from the offline machine's USB stick) | `sudo ./validator/import-keys.sh /media/usb/validator_keys` |
| Switch on and start | `sudo ./validator/enable.sh` (asks you to confirm, then starts) |
| Status / logs | `./validator/status.sh`, `./validator/logs.sh` |
| Stop / start again | `./validator/stop.sh`, `./validator/resume.sh` (or Stop / Start validator on the control page) |
| Apply `.env` or image changes | `sudo ./validator/restart.sh` (or Restart validator on the control page) |
| Switch off (not an exit) | `sudo ./validator/disable.sh` |
| Before moving it to another machine | `sudo ./validator/stop.sh`, wait 2 epochs, `sudo ./validator/export-slashing.sh` |
| On the new machine, before its first start | `sudo ./validator/import-slashing.sh <file>` |
| Voluntary exit (permanent) | `sudo ./validator/exit.sh` |

**Procedures** (first switch-on, restarts and updates, moving it, restoring the VM or losing its data, adding a validator, exiting, suspected double-signing): [validator/RUNBOOK.md](validator/RUNBOOK.md). Read the moving and restoring sections before touching backups or a second machine.

Monitoring (dashboard and alerts) is described under "Optional: monitoring" above; after updating, run `./monitoring/install.sh` once so the status helper reports the switch.

`./stop.sh` stops the validator before the node, and `./start.sh` brings it back after the node if it was running. A validator stopped on its own (`./validator/stop.sh` or the control page) stays down until `./validator/resume.sh`. When an update changes `validator/`, Apply update lists `sudo ./validator/restart.sh` as a manual step instead of restarting it, because every restart costs a doppelganger wait. **Restart validator** on the control page does the same.

## Optional: MEV-Boost (off by default)

`mev/` adds an [MEV-Boost](https://github.com/Vouchrun/mev-boost) sidecar as its own Compose project (`pulse-mev`). With it on, when the validator proposes, the beacon asks a relay for a block from outside builders and proposes that one if it pays more than building locally (Prysm's default: more than 10% more). Otherwise, or if the relay doesn't answer in time, the block is built locally as before. **Nothing runs until `sudo ./mev/mev.sh on`.**

- **What it changes:** who builds the block on your proposals, not how often you propose. Builders' payments go to your `FEE_RECIPIENT` as the block's last transaction; the block's own fee recipient is the builder.
- **What you take on:** trust in the relay (it hides the block until you've signed its header; if it then withholds the block, the slot is missed), a small extra missed-slot risk, and builder blocks you can't inspect before signing, which may include sandwich trades against other users. Prysm's circuit breakers (3 missed slots in a row, or 5 in an epoch) fall back to local building.
- **Image:** Vouch's PulseChain build of mev-boost v1.12, pinned by commit tag and digest (`mev/docker-compose.yml`, `MEV_BOOST_IMAGE_PINNED` in `mev/lib.sh`). Upstream mev-boost can't count PulseChain's 10-second slots; the fork adds a `-pulsechain` switch, a Capella default and a relay keep-alive. The weekly upstream check reports new commits on the fork's `pulse` branch.
- **Relay:** Vouch's (`boost-relay.vouch.run`) by default, with its BLS key in the URL; MEV-Boost drops any bid not signed by that key. Another relay: `MEV_BOOST_RELAY` in `.env`. Minimum bid: `MEV_BOOST_MIN_BID` (PLS, default 2000).
- **Gas limit:** the validator always asks builders for 45M (`--suggested-gas-limit`, `VALIDATOR_GAS_LIMIT` in `validator/.env`). prysm-pulse's default is 30M, which would pull the network's limit down.
- **Listens on** `127.0.0.1:18550` (builder API) and `127.0.0.1:18551` (metrics) only. No ports to open.
- **On the control page:** the Validator card's MEV-Boost line (off / on · relay · min bid, or what's wrong: sidecar down, relay unreachable, Prysm not using it yet). A builder's block counts its payment to your fee recipient as what the proposal earned (in Earned and on the proposals page), and isn't flagged as paying someone else. **Check MEV-Boost** (always linked from the Validator card, and from the MEV-Boost line when it shows a problem) opens a read-only page: the setup from the helper's last snapshot, the sidecar's status call now, and the relay's public data for each `VALIDATOR_PUBKEYS` key (its registration, compared with your fee recipient and the 45M gas limit, plus the blocks it delivered to you). Each proposed block's page marks the builder's payment and any sandwich trades (a buy just before another user's swap on the same pool and a sell right after; two-transaction ones on one pool, so a lower bound).
- **Monitoring:** Prometheus scrapes the sidecar's metrics (`job="mev-boost"`), and the alert "MEV-Boost can't reach its relay" fires after 10 minutes while it's switched on (warning: proposals fall back to local building). `mev.sh on` writes `${DATA_DIR}/mev/ENABLED` for the monitoring helper; `off` removes it.

| Step | Command |
|---|---|
| Switch on | `sudo ./mev/mev.sh on` (checks the relay answers first; recreates the beacon and the validator) |
| Where it stands | `./mev/mev.sh status` |
| Switch off | `sudo ./mev/mev.sh off` (local building again; recreates the beacon and the validator) |
| Switch on/off from the control page | Check MEV-Boost → **Switch on** / **Switch off** (asks for the password; same as `mev.sh on`/`off`). Needs `./control/install.sh` once, which installs `node-control-mev.path`/`.service`: a root service that only runs `mev/mev.sh on\|off --yes` (or `validator/restart.sh`, for Restart validator) for a request the helper leaves in `/var/lib/node-control/mev-request` |
| Is the validator registered with the relay? | `curl -s "https://boost-relay.vouch.run/relay/v1/data/validator_registration?pubkey=<pubkey>"` |

Switching either way recreates the beacon (about a minute; go-pulse keeps running) and the validator, which then waits 2–3 epochs before signing (doppelganger protection). Do it in a quiet hour, not right before a known proposal. While it's on, `./update.sh` (Apply update) also updates the sidecar when its pin changes.

## Dependency updates

Nothing upstream reaches the node without review:

- **Client images** are pinned by tag *and* digest in `docker-compose.yml` and `common.sh` (`tests/test_image_pins.sh` keeps them in sync with the registry). A weekly workflow (`.github/workflows/upstream-releases.yml`) runs `tests/check_upstream_releases.sh` and opens an issue when PulseChain publishes a newer release. Bump the pin in a PR after reading the release notes, preferably once the release has been public for about 14 days (sooner for a security fix).
- **Avoid `./update.sh --latest`** on a node you rely on. It floats on unpinned `:latest` images, so whatever is published next is what you run.
- **Docker Engine** comes from Docker's signed apt repo. `install.sh` checks the signing key's fingerprint (`DOCKER_GPG_FINGERPRINT` in `common.sh`) before trusting it, and stops if it doesn't match.
- **GitHub Actions** are pinned by commit SHA. Dependabot proposes minor/patch updates weekly with a 14-day cooldown and never merges them itself.
- **Caddy** (HTTPS front end) is pinned by tag + digest in `proxy/docker-compose.yml`; `tests/test_proxy.sh` checks it against Docker Hub, and Dependabot covers it with the same policy.
- **Control page:** base image pinned by digest in `control/Dockerfile`. Python packages are locked with hashes in `control/requirements.txt` (`pip install --require-hashes`; regenerate it with `pip-compile --generate-hashes` from `requirements.in`). Dependabot covers both.
- **Monitoring images** (Prometheus, node_exporter, Grafana) are pinned by tag + digest in `monitoring/docker-compose.yml` and covered by the same Dependabot policy. `tests/test_monitoring.sh` checks each digest against Docker Hub.

Don't switch any of these to floating tags or skip a verification step to get past an error. Fix the pin instead.

---

## Localhost-only mode

By default, **wallet** RPC binds to `0.0.0.0` (all interfaces). The Engine API (`--authrpc.addr=127.0.0.1`, port 8551) and beacon HTTP/gRPC (`BEACON_HTTP_HOST` / `BEACON_GRPC_HOST`, default `127.0.0.1`) are already host-only.

To accept wallet RPC connections **only on the host**, set these in `.env` (do not edit `docker-compose.yml` — a `git pull` would overwrite compose edits):

```bash
HTTP_ADDR=127.0.0.1
WS_ADDR=127.0.0.1
```

Then apply:

```bash
./restart.sh
```

Use `http://127.0.0.1:8545` in wallets on **that machine only**, or the [HTTPS front end](#optional-https-front-end-httpsyour-host) (`https://<host>`) from other devices: Caddy connects to `127.0.0.1`, so it keeps working in this mode. The control page and the monitoring exporter also use `127.0.0.1`.

To open plain RPC to the LAN again, remove the two lines (or set them to `0.0.0.0`) and run `./restart.sh`. If UFW is active, `./install.sh` limits 8545/8546 to `LAN_ALLOW_FROM`.

### LAN beacon API (optional)

Beacon REST/gRPC are not required for MetaMask. Prysm-Pulse still uses `--grpc-gateway-host` / `--rpc-host` (not `--http-host`). To expose them on the LAN, set in `.env`:

```bash
BEACON_HTTP_HOST=0.0.0.0
BEACON_GRPC_HOST=0.0.0.0
```

Then run `./restart.sh`. Keep those ports firewalled to your LAN; never port-forward them.

---

## Network ports

| Port | Protocol | Purpose | Default bind |
|------|----------|---------|--------------|
| 8545 | TCP | HTTP JSON-RPC (wallets) | `0.0.0.0` (LAN; `HTTP_ADDR` / `HTTP_PORT`) |
| 8546 | TCP | WebSocket RPC | `0.0.0.0` (LAN; `WS_ADDR` / `WS_PORT`) |
| 3500 | TCP | Beacon REST API | `127.0.0.1` (localhost; override with `BEACON_HTTP_HOST`) |
| 4000 | TCP | Beacon gRPC | `127.0.0.1` (localhost; override with `BEACON_GRPC_HOST`) |
| 8551 | TCP | Engine API (JWT; geth ↔ beacon) | `127.0.0.1` (localhost only) |
| 6060 | TCP | go-pulse Prometheus metrics (`/debug/metrics/prometheus`) | `127.0.0.1` (localhost only; `GETH_METRICS_PORT`) |
| 8080 | TCP | Prysm Prometheus metrics (`/metrics`) | `127.0.0.1` (localhost only; `BEACON_METRICS_PORT`) |
| 30303 | TCP/UDP | Execution P2P | Host (`GETH_P2P_PORT`) |
| 13000 | TCP | Beacon P2P | Host (`BEACON_P2P_TCP_PORT`) |
| 12000 | UDP | Beacon P2P | Host (`BEACON_P2P_UDP_PORT`) |

**Do not** forward RPC/API ports 8545, 8546, 3500, or 4000 to the public internet.

---

## Opening P2P ports (strongly recommended)

Your node can already make **outbound** connections. That is not enough if you want a healthy, well-connected node.

To properly participate in the network you should also accept **inbound** peers. Nodes that only make outbound connections put more load on the network and usually have worse peer counts and slower sync.

**Open these ports for inbound traffic** (defaults; keep the router in sync if you change `.env`):

| Port | Protocol | Purpose | `.env` |
|------|----------|---------|--------|
| 30303 | TCP + UDP | Go-Pulse (execution) | `GETH_P2P_PORT` |
| 13000 | TCP | Beacon P2P | `BEACON_P2P_TCP_PORT` |
| 12000 | UDP | Beacon P2P | `BEACON_P2P_UDP_PORT` |

### 1. Firewall on the node (UFW)

The install script already adds the rules if UFW is present. You can also add them manually:

```bash
sudo ufw allow 30303/tcp
sudo ufw allow 30303/udp
sudo ufw allow 13000/tcp
sudo ufw allow 12000/udp
```

`./install.sh` uses the P2P ports from `.env` when it adds these rules.

### 2. Port forwarding on your router (required for inbound peers)

This is the part most people skip — and it’s the most important.

You must log into your router and forward the ports above to the local IP of the machine running the node.

- Log into your router (usually `192.168.0.1` or `192.168.1.1`)
- Find **Port Forwarding / Virtual Server / NAT**
- Forward external ports 30303, 13000, and 12000 to the same ports on your node’s local IP

**Every router is different.**  
Look up your exact make and model, or ask an AI with the model name for step-by-step instructions. We cannot give universal router instructions.

**Tell Prysm your public address.** Behind a home router, Prysm works out its public IP from what peers report, and it can settle on the LAN IP instead (seen after a host update: it advertised `192.168.x.x`/`172.x.x.x`, so inbound peers stayed at 0 although the forwards were fine). Check what it advertises:

```bash
curl -s http://127.0.0.1:3500/eth/v1/node/identity | python3 -m json.tool | grep /ip4/
```

If that shows a private address, set it in `.env`, then `./restart.sh`:
- **Dynamic WAN IP, no DNS name (needs the control page):** `BEACON_P2P_HOST_IP_AUTO=1`. The watchdog looks up the WAN IP every 5 minutes over HTTPS straight to Cloudflare's `1.1.1.1` (no DNS, so filtering resolvers and port-53 redirects can't interfere), writes it to `.env` as `BEACON_P2P_HOST_IP`, and recreates Prysm (only) when it changes: it acts once the same new address shows twice in a row, at most every 15 minutes. Nothing public names your IP, unlike a DDNS record.
- **Dynamic WAN IP with a DDNS name:** `BEACON_P2P_HOST_DNS=<your DDNS hostname>` (takes precedence over the IP settings). The node must resolve that name to the WAN IP (`dig +short <name>`); some filtering DNS services block free DDNS domains, so forward that one name to an unfiltered resolver (for Pi-hole: `server=/<name>/1.1.1.1` in `misc.dnsmasq_lines`). Prysm resolves the name only at start-up, so with the control page installed the watchdog restarts Prysm when the name's address and the advertised one differ (see the control page section).
- **Static WAN IP:** `BEACON_P2P_HOST_IP=<the IP>`.

If you do not open these ports on your router, your node will mostly only connect outward and will contribute less to the network.

Opening inbound P2P is one of the highest-impact things you can do for both your own node performance and the health of PulseChain.

---

## Recommended firewall (UFW)

If you use UFW, here are sensible rules for a home node:

```bash
# Allow SSH (adjust if you use a different port)
sudo ufw allow OpenSSH

# Allow P2P (helps with peer count)
sudo ufw allow 30303/tcp
sudo ufw allow 30303/udp
sudo ufw allow 13000/tcp
sudo ufw allow 12000/udp

# Allow RPC only from your local network (edit the subnet!)
# Common home subnets: 192.168.0.0/16 or 192.168.1.0/24
sudo ufw allow from 192.168.0.0/16 to any port 8545 proto tcp comment 'Geth HTTP RPC - LAN only'
sudo ufw allow from 192.168.0.0/16 to any port 8546 proto tcp comment 'Geth WS RPC - LAN only'
sudo ufw allow from 192.168.0.0/16 to any port 3500 proto tcp comment 'Beacon HTTP API - LAN only'
sudo ufw allow from 192.168.0.0/16 to any port 4000 proto tcp comment 'Beacon gRPC - LAN only'

sudo ufw enable
sudo ufw status numbered
```

Replace `192.168.0.0/16` with your actual LAN range. Never open the RPC ports to `0.0.0.0/0` or the public internet. These examples are IPv4; if the host has global IPv6, add matching `from <your-ula>` rules or disable IPv6 on the node.

On a VPS or cloud VM, `10.0.0.0/8` (and often `172.16.0.0/12`) is the **VPC**, not a home Wi-Fi. Tighten `from` to your office/VPN prefix instead of the whole RFC1918 range.

---

## Configuration summary

| Setting | Value |
|---------|--------|
| Network | PulseChain mainnet (`--pulsechain`), chain ID `369` |
| Host data root | `/blockchain` (override with `DATA_DIR` in `.env`) |
| Execution datadir | `$DATA_DIR/execution` |
| Consensus datadir | `$DATA_DIR/consensus` |
| JWT secret | `$DATA_DIR/jwt.hex` (mode `600`) |
| Execution image | `go-pulse:v3.3.0` digest-pinned (override with `GETH_IMAGE` or `./update.sh --latest`) |
| Beacon image | `beacon-chain:v2.3.0` digest-pinned (override with `BEACON_IMAGE` or `./update.sh --latest`) |
| Wallet RPC bind | `0.0.0.0` (`HTTP_ADDR` / `WS_ADDR`; set `127.0.0.1` for localhost-only) |
| Beacon HTTP / gRPC | `127.0.0.1` (`BEACON_HTTP_HOST` / `BEACON_GRPC_HOST`) |
| P2P ports | `30303` / `13000` / `12000` (`GETH_P2P_PORT`, `BEACON_P2P_TCP_PORT`, `BEACON_P2P_UDP_PORT`) |
| Prysm public address | auto-detect (`BEACON_P2P_HOST_IP_AUTO=1`, `BEACON_P2P_HOST_IP` or `BEACON_P2P_HOST_DNS`) |
| Geth IPC | disabled (`--ipcdisable`; admin APIs are not on the host filesystem) |
| Geth cache | `1024` MB (`GETH_CACHE`) |
| File descriptors | `nofile` 65535 (container ulimit) |
| Checkpoint sync | `https://checkpoint.pulsechain.com` (trusted third party; same as official docs) |
| Metrics | go-pulse `127.0.0.1:6060`, Prysm `127.0.0.1:8080` (Prometheus format, localhost only) |
| Docker safeguards | `install.sh` adds a systemd drop-in (`RequiresMountsFor=$DATA_DIR`, `TimeoutStopSec=390`) and `"shutdown-timeout": 300` in `/etc/docker/daemon.json` (only if that file doesn't exist yet), so a host shutdown gives go-pulse time to close its database. At boot, Docker also waits up to 60 s for DHCP to write a DNS server to `/etc/resolv.conf`, so containers (Grafana's alert email) don't start without DNS |
| Restart policy | `unless-stopped` |
| Stop grace period | `5m` |
| Geth healthcheck | `geth attach --exec eth.chainId` against local HTTP RPC (beacon does not wait on it) |
| Container logs | json-file, 50 MB × 5 files |
| Networking | `host` (aligned with official examples; simplifies P2P) |

Optional variables (`DATA_DIR`, bind addresses, ports, image pins) are documented in `.env.example` and are read by both Compose and the helper scripts. Changing `DATA_DIR` after the first sync starts a new empty node at the new path; the old chain data stays where it was.

---

## Troubleshooting

| Issue | Suggested action |
|-------|------------------|
| Docker permission denied | Log out and back in after install (docker group membership), or prefix commands with `sudo`. On Omarchy this is common until the session picks up the `docker` group. |
| Installer asks about Docker CE | On Ubuntu/Debian, replacing `docker.io` / distro Compose can stop existing containers. Confirm only if you want Docker CE, or install Docker yourself and re-run. Unattended: `PULSE_ALLOW_DOCKER_CE=1`. |
| `address already in use` / crash loop | Another node is using ports 8545, 8546, 3500, 4000, or 8551. Stop the other process or change ports in `.env` |
| Beacon cannot find execution client | Confirm both containers are running and that `/blockchain/jwt.hex` exists and is shared by both |
| JWT / `401 Unauthorized` to execution | Ensure only one execution client is on port 8551 and both services use the same `/blockchain/jwt.hex`. The file must be 64 hex characters with **no newline**. Keep the host clock in sync (NTP / `timedatectl`); JWT `iat` skew also returns 401. |
| Wallet cannot connect | Verify LAN IP from `./status.sh` (not `hostname -I` / docker0), same network, host firewall rules; test `curl` against `127.0.0.1:8545` on the node. If you set `HTTP_ADDR=127.0.0.1`, only wallets on this machine work. `./restart.sh` after `.env` or compose edits (it recreates containers). |
| `./restart.sh` did nothing (old versions) | Current `restart.sh` uses `docker compose up -d --force-recreate`. Upgrade the scripts if an older copy only ran `up -d`. |
| Disk space pressure | Full nodes grow over time — monitor free space and use a large SSD |
| Slow sync | Prefer NVMe storage, adequate RAM, and open P2P ports where practical. On 16 GB hosts, try `GETH_CACHE=512` in `.env` if the machine swaps. |

**Health checks** (run on the node host):

```bash
./status.sh
```

`status.sh` reports container state, `eth_syncing` / block / peers, beacon sync, disk free, and the wallet RPC URL.

If `eth_syncing` returns `false`, the execution client reports that it is synced. Wait for the beacon section to report synced as well before relying on the endpoint.

---

## Repository layout

```
pulsechain-rpc-node/
├── README.md
├── LICENSE
├── docker-compose.yml    # Go-Pulse + Prysm-Pulse
├── .env.example          # DATA_DIR, ports, image pins
├── common.sh             # Shared env + docker compose helpers
├── install.sh            # One-command setup
├── status.sh             # Sync, peers, disk
├── start.sh
├── stop.sh
├── restart.sh            # Recreate from compose (applies edits)
├── logs.sh
├── update.sh             # Pull pinned images, recreate what changed; --latest to float
├── tests/
│   ├── test_common.sh
│   ├── test_beacon_flags.sh
│   ├── test_image_pins.sh
│   ├── check_upstream_releases.sh  # weekly: newer PulseChain releases?
│   ├── test_monitoring.sh
│   ├── test_proxy.sh
│   ├── test_control.sh
│   ├── test_tailscale.sh
│   ├── test_validator.sh
│   └── test_mev.sh
├── monitoring/               # optional Grafana + Prometheus stack (see above)
├── proxy/                    # optional HTTPS front end (Caddy)
├── control/                  # optional control page + node-control helper
├── tailscale/                # optional access over Tailscale (one-name DNS)
├── validator/                # optional validator client, off by default
├── mev/                      # optional MEV-Boost sidecar, off by default
```

---

## Credits

| Resource | Link |
|----------|------|
| Go-Pulse (execution) | [gitlab.com/pulsechaincom/go-pulse](https://gitlab.com/pulsechaincom/go-pulse) |
| Prysm-Pulse (consensus) | [gitlab.com/pulsechaincom/prysm-pulse](https://gitlab.com/pulsechaincom/prysm-pulse) |
| Official mainnet documentation | [gitlab.com/pulsechaincom/pulsechain-mainnet](https://gitlab.com/pulsechaincom/pulsechain-mainnet) |
| Checkpoint sync | [checkpoint.pulsechain.com](https://checkpoint.pulsechain.com) |
| Block explorer | [ipfs.scan.pulsechain.com](https://ipfs.scan.pulsechain.com) (scan.pulsechain.com is only a landing page now) |
| Cable modem monitor approach (MIT) | [gitlab.com/robry84/uci-inform-exporter](https://gitlab.com/robry84/uci-inform-exporter) |

This project is a convenience wrapper around the **official PulseChain Docker images**. It is an independent community project and is not affiliated with PulseChain Core unless otherwise stated.

---

## License

[MIT](LICENSE)
