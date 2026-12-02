#!/bin/sh
# udm-capture.sh — runs ON THE UNIFI GATEWAY (UDM), not on the VM.
#
# The forced command for the pulse-uci SSH key (see monitoring/uci/README.md):
#   command="/data/pulse-uci/capture.sh",from="<VM IP>",restrict ssh-ed25519 AAAA… pulse-uci
# It ignores whatever the client asks for and only ever writes a bounded,
# read-only packet capture of the UCI's inform traffic (TCP 8080) to stdout.
#
# Settings: /data/pulse-uci/capture.conf, two lines:
#   IFACE=eth8                        the WAN interface the UCI is on
#   UCI_ADDR=fe80::xxxx:xxff:fexx:xxxx  the UCI's address on it (usually IPv6 link-local)
# /data survives reboots and firmware updates on UniFi OS; /root/.ssh may not.
set -eu

CONF=/data/pulse-uci/capture.conf
# Parsed, not sourced, so the file can't run code.
IFACE="$(sed -n 's/^IFACE=\([A-Za-z0-9._-]\{1,15\}\)$/\1/p' "$CONF" | tail -n 1)"
UCI_ADDR="$(sed -n 's/^UCI_ADDR=\([0-9A-Fa-f:.]\{2,45\}\)$/\1/p' "$CONF" | tail -n 1)"
if [ -z "$IFACE" ] || [ -z "$UCI_ADDR" ]; then
  echo "capture.conf needs IFACE= and UCI_ADDR=" >&2
  exit 2
fi
case "$UCI_ADDR" in
  *:*) PROTO=ip6 ;;
  *) PROTO=ip ;;
esac

# -U: write each packet at once, so the VM can stop after the first complete inform.
exec timeout 60 tcpdump -i "$IFACE" -nn -U -s 0 -w - "$PROTO and host $UCI_ADDR and tcp port 8080" 2>/dev/null
