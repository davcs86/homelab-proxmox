#!/usr/bin/env bash
# guest-host-key.sh <lxc|vm> <vmid>, as root on the guest's node (piped over SSH): prints the guest's public ed25519 host
# key, read inside it (qm prints the guest agent's JSON). Reads only.
set -euo pipefail
key=/etc/ssh/ssh_host_ed25519_key.pub
[[ "${2:-}" =~ ^[0-9]+$ ]] || { echo "usage: guest-host-key.sh <lxc|vm> <vmid>" >&2; exit 2; }
case "${1:-}" in
  lxc) exec pct exec "$2" -- cat "$key" ;;
  vm) exec qm guest exec "$2" -- cat "$key" ;;
  *) echo "usage: guest-host-key.sh <lxc|vm> <vmid>" >&2; exit 2 ;;
esac
