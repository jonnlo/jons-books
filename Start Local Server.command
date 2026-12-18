#!/bin/zsh
set -eu
cd -- "${0:A:h}"

# List active Ethernet and Wi-Fi IPv4 addresses, skipping VPN tunnels.
preview_ips=$(/sbin/ifconfig -a | awk '
  /^[^[:space:]]/ { lan = ($1 ~ /^en[0-9]+:$/ && /<UP,/) }
  lan && $1 == "inet" { print $2 }
')

exec python3 -B scripts/local_server.py "$preview_ips"
