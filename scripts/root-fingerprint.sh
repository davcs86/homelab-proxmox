#!/usr/bin/env bash
# Root-access fingerprint (spec 5.6), run as root over SSH stdin: no argument prints it; save keeps it; compare diffs against
# the saved one, latches the changed keys (never values) in the heartbeat's flag and fails; report diffs, never latches (5.4).
set -euo pipefail
export LC_ALL=C
state=/var/lib/homelab
before="$state/root-access.before"
flag="$state/root-access-changed"
sshd_keys='^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication|authorizedkeysfile|allowusers|denyusers|allowgroups|denygroups|port|listenaddress) '

fingerprint() {
  sshd -T -C user=root | awk -v re="$sshd_keys" '$0 ~ re { print "sshd." $0 }'
  for f in /root/.ssh/authorized_keys /etc/pve/firewall/cluster.fw /etc/pve/local/host.fw /etc/network/interfaces; do
    if [ -e "$f" ]; then echo "sha256 $f $(sha256sum < "$f" | cut -d' ' -f1)"; else echo "absent $f"; fi
  done
  echo "shadow.root $(grep '^root:' /etc/shadow | sha256sum | cut -d' ' -f1)"
}

changed_keys() {
  comm -3 "$before" <(printf '%s\n' "$1") | sed 's/^\t//' | awk '{ print ($1 == "sha256" || $1 == "absent") ? $2 : $1 }' | sort -u
}

shown() {
  sed -e 's/^shadow\.root .*/shadow.root (not shown)/' -e 's/^/  /'
}

case "${1:-}" in
  "")
    fingerprint | sort
    ;;
  save)
    install -d -m 0755 "$state"
    fingerprint | sort > "$before.tmp"
    chmod 0600 "$before.tmp"
    mv "$before.tmp" "$before"
    ;;
  compare)
    [ -s "$before" ] || { echo "no saved fingerprint ($before): run save first" >&2; exit 2; }
    now="$(fingerprint | sort)"
    changed="$(changed_keys "$now")"
    rm -f "$before"
    if [ -n "$changed" ]; then
      { [ ! -e "$flag" ] || cat "$flag"; printf '%s\n' "$changed"; } | sort -u > "$flag.tmp"
      chmod 0644 "$flag.tmp"
      mv "$flag.tmp" "$flag"
      echo "root access changed; latched in $flag until the owner deletes it:"
      while read -r key; do echo "  $key"; done <<< "$changed"
      exit 1
    fi
    echo "root access unchanged"
    ;;
  report)
    [ -s "$before" ] || { echo "no saved fingerprint ($before): run save first" >&2; exit 2; }
    now="$(fingerprint | sort)"
    changed="$(changed_keys "$now")"
    echo "before:"; shown < "$before"
    echo "after:"; printf '%s\n' "$now" | shown
    rm -f "$before"
    if [ -n "$changed" ]; then
      echo "root access changed (reported, not latched):"
      while read -r key; do echo "  $key"; done <<< "$changed"
    else
      echo "root access unchanged"
    fi
    ;;
  *)
    echo "usage: root-fingerprint.sh [save|compare|report]" >&2
    exit 2
    ;;
esac
