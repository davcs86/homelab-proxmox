#!/usr/bin/env bash
# first-contact.sh <site> <guest>, as root on the guest's node, contact.json beside it; the join key, if any, on stdin only.
# Each step guarded; restarts the guest unless /var/lib/homelab/first-contact/<guest>.<vmid>.done exists. Last line: host-key <key>.
set -euo pipefail
DONE_DIR=/var/lib/homelab/first-contact
[ "$#" -eq 2 ] || { echo "usage: first-contact.sh <site> <guest>" >&2; exit 2; }
here="$(cd "$(dirname "$0")" && pwd)"
key="$(cat)"

values="$(python3 -I - "$here/contact.json" "$1" "$2" <<'PY'
import json
import re
import sys

NAME, USER = r"[a-z0-9][a-z0-9-]*", r"[a-z_][a-z0-9_-]{0,31}"
KEY = r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) AAAA[A-Za-z0-9+/]+={0,3}( [ -~]*)?"
try:
    c = json.load(open(sys.argv[1]))
    fields = [c["site"], c["guest"], c["kind"], c["vmid"], c["tailnet_name"], c["deploy_user"], c["deploy_key"],
              c["tailscale_version"], c["login_server"]]
    admin = c["admin_keys"]
except (OSError, ValueError, KeyError, TypeError) as e:
    sys.exit(f"first-contact: contact.json is unreadable ({type(e).__name__}); nothing ran")
site, guest, kind, vmid, name, duser, dkey, version, login = fields
ok = [site == sys.argv[2], guest == sys.argv[3], re.fullmatch(NAME, site), re.fullmatch(NAME, guest), kind in ("lxc", "vm"),
      type(vmid) is int and vmid > 0, isinstance(name, str) and re.fullmatch(NAME, name),
      isinstance(duser, str) and re.fullmatch(USER, duser) and duser != "root",
      isinstance(admin, list) and len(admin) > 0 and all(isinstance(k, str) and re.fullmatch(KEY, k) for k in [dkey, *admin]),
      isinstance(version, str) and re.fullmatch(r"[0-9]+(\.[0-9]+)*", version),
      isinstance(login, str) and re.fullmatch(r"https://[a-z0-9][a-z0-9.-]*", login)]
if not all(ok):
    sys.exit("first-contact: contact.json does not name this site and guest, or holds a value that is not plain; nothing ran")
print("\n".join(str(v) for v in [*fields, *admin]))
PY
)"
mapfile -t v <<< "$values"
guest="${v[1]}" kind="${v[2]}" vmid="${v[3]}"
guest_args=("${v[4]}" "${v[5]}" "${v[6]}" "${v[7]}" "${v[8]}" "${v[@]:9}")
log() { echo "first contact $guest: $*"; }

# Runs inside the guest as root: bash -c "<this function>; in_guest \"\$@\"" with the join key, if any, on stdin.
in_guest() {
  set -euo pipefail
  umask 022
  local name="$1" duser="$2" dkey="$3" version="$4" login="$5"
  shift 5
  local key p updated="" missing=() state="" f rc home want line="$duser ALL=(ALL:ALL) NOPASSWD: ALL"
  [ "$duser" != root ] || { echo "the deploy user may not be root"; return 1; }
  key="$(cat)"
  export DEBIAN_FRONTEND=noninteractive
  # shellcheck source=/dev/null
  . /etc/os-release
  { [ "${ID:-}" = debian ] && [ -n "${VERSION_CODENAME:-}" ]; } || { echo "first contact supports Debian guests only"; return 1; }
  apt_get() { apt-get -q -o DPkg::Lock::Timeout=600 "$@"; }
  update() {
    [ -z "$updated" ] || return 0
    for _ in 1 2 3 4 5; do apt_get update && { updated=1; return 0; }; sleep 10; done
    return 1
  }
  installed() { [ "$(dpkg-query -W -f='${Status}' "$1" 2>/dev/null)" = "install ok installed" ]; }

  for p in sudo ca-certificates curl openssh-server; do installed "$p" || missing+=("$p"); done
  if [ "${#missing[@]}" -gt 0 ]; then
    update
    apt_get install -y --no-install-recommends "${missing[@]}"
    echo "installed ${missing[*]}"
  fi

  # Tailscale as tailnet_host installs it: its apt source, the pinned version, held.
  if [ "$(dpkg-query -W -f='${Version}' tailscale 2>/dev/null || true)" != "$version" ]; then
    curl -fsSL -o /usr/share/keyrings/tailscale-archive-keyring.gpg "https://pkgs.tailscale.com/stable/debian/$VERSION_CODENAME.noarmor.gpg"
    printf 'Types: deb\nURIs: https://pkgs.tailscale.com/stable/debian\nSuites: %s\nComponents: main\nSigned-By: %s\n' \
      "$VERSION_CODENAME" /usr/share/keyrings/tailscale-archive-keyring.gpg > /etc/apt/sources.list.d/tailscale.sources
    updated=""
    update
    apt_get install -y --allow-downgrades --allow-change-held-packages "tailscale=$version"
    echo "installed tailscale $version"
  fi
  apt-mark hold tailscale > /dev/null
  systemctl enable --now tailscaled

  # Only the deploy user, with its key and the admin keys; tailnet_host's converge makes the admin user later.
  if ! getent passwd "$duser" > /dev/null; then
    useradd -m -s /bin/bash "$duser"
    echo "created $duser"
  fi
  home="$(getent passwd "$duser" | cut -d: -f6)"
  install -d -m 0700 "$home/.ssh"
  chown "$duser:" "$home/.ssh"
  want="$(printf '%s\n' "$dkey" "$@")"
  if [ "$(cat "$home/.ssh/authorized_keys" 2>/dev/null || true)" != "$want" ]; then
    printf '%s\n' "$want" > "$home/.ssh/authorized_keys.tmp"
    chmod 0600 "$home/.ssh/authorized_keys.tmp"
    chown "$duser:" "$home/.ssh/authorized_keys.tmp"
    mv "$home/.ssh/authorized_keys.tmp" "$home/.ssh/authorized_keys"
    echo "authorised $(($# + 1)) key(s) for $duser"
  fi
  if [ "$(cat /etc/sudoers.d/20-deploy 2>/dev/null || true)" != "$line" ]; then
    printf '%s\n' "$line" > /etc/sudoers.d/.20-deploy.tmp
    chmod 0440 /etc/sudoers.d/.20-deploy.tmp
    visudo -cf /etc/sudoers.d/.20-deploy.tmp > /dev/null
    mv /etc/sudoers.d/.20-deploy.tmp /etc/sudoers.d/20-deploy
    echo "sudo for $duser"
  fi
  [ -s /etc/ssh/ssh_host_ed25519_key.pub ] || ssh-keygen -A > /dev/null

  for _ in $(seq 1 30); do
    state="$(tailscale status --json 2>/dev/null || true)"
    state="$(sed -n '/"BackendState"/{s/.*"BackendState": *"\([A-Za-z]*\)".*/\1/p;q}' <<< "$state")"
    case "$state" in Running|NeedsLogin|NeedsMachineAuth|Stopped) break ;; esac
    sleep 2
  done
  if [ "$state" = Running ]; then
    echo "on the tailnet already"
  else
    [ -n "$key" ] || { echo "not on the tailnet (${state:-no state}) and its join file is gone: run add-guest again, which mints a new key"; return 1; }
    f="$(umask 077 && mktemp /run/first-contact.XXXXXX)"
    printf '%s' "$key" > "$f"
    rc=0
    tailscale up --login-server="$login" --auth-key="file:$f" --hostname="$name" --accept-dns=true --accept-routes=false \
      --timeout=120s || rc=$?
    rm -f "$f"
    [ "$rc" -eq 0 ] || { echo "tailscale up failed (exit $rc)"; return 1; }
    echo "joined the tailnet as $name"
  fi
  echo "host-key $(cat /etc/ssh/ssh_host_ed25519_key.pub)"
}

# A command inside the guest; stdin passes through. qm prints the agent's JSON, unpacked here.
guest_cmd() {
  if [ "$kind" = lxc ]; then
    pct exec "$vmid" -- "$@"
    return
  fi
  local res
  res="$(qm guest exec "$vmid" --timeout 1800 --pass-stdin 1 -- "$@")" || return 1
  python3 -I -c '
import json, sys
r = json.loads(sys.stdin.read())
sys.stdout.write(r.get("out-data", "")); sys.stderr.write(r.get("err-data", ""))
sys.exit(r["exitcode"] if r.get("exited") else 124)' <<< "$res"
}

ready() {
  for _ in $(seq 1 300); do
    if [ "$kind" = lxc ]; then pct exec "$vmid" -- true < /dev/null 2> /dev/null && return 0
    else qm guest cmd "$vmid" ping > /dev/null 2>&1 && return 0; fi
    sleep 2
  done
  log "the guest did not answer within 10 minutes"
  return 1
}

if [ -e "$DONE_DIR/$guest.$vmid.done" ]; then
  log "made before: no restart"
else
  # The guest serves nothing yet: a restart applies what root-only.sh added, on a resumed run too.
  tool=pct
  [ "$kind" = lxc ] || tool=qm
  if [ "$("$tool" status "$vmid")" = "status: running" ]; then
    if [ "$kind" = vm ]; then
      ready
      guest_cmd sh -c 'command -v cloud-init > /dev/null || exit 0; cloud-init status --wait > /dev/null || true' < /dev/null
    fi
    "$tool" reboot "$vmid"
  else
    "$tool" start "$vmid"
  fi
  log "restarted"
fi
ready
script="$(declare -f in_guest); in_guest \"\$@\""
out="$(printf '%s' "$key" | guest_cmd bash -c "$script" first-contact "${guest_args[@]}")" || { printf '%s\n' "$out"; exit 1; }
host_key="$(sed -n 's/^host-key //p' <<< "$out")"
grep -v '^host-key ' <<< "$out" || true
[[ "$host_key" =~ ^ssh-ed25519\ [A-Za-z0-9+/]+={0,3}(\ .*)?$ ]] || { log "no ed25519 host key read"; exit 1; }
install -d -m 0700 "$DONE_DIR"
: > "$DONE_DIR/$guest.$vmid.done"
read -r type blob _ <<< "$host_key"
echo "host-key $type $blob"
