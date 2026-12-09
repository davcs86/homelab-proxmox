#!/usr/bin/env bash
# root-only.sh against a fake pct and qm and guest configs under a temporary root (every absolute path the script
# writes or locks is rewritten there). No root needed.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/root-only.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

PATHS=(/etc/pve/lxc /run/lock/lxc)
for p in "${PATHS[@]}"; do
  grep -qF "$p" "$script" || fail "root-only.sh uses $p" "not found in the script"
done
sed_args=()
for p in "${PATHS[@]}"; do sed_args+=(-e "s#$p#$work/root$p#g"); done
sed "${sed_args[@]}" "$script" > "$work/root-only.sh"
mkdir -p "$work/bin" "$work/root/etc/pve/lxc" "$work/root/etc/pve/qemu-server" "$work/root/run/lock/lxc"
export CONF_DIR="$work/root/etc/pve" CALLS="$work/calls"

# pct/qm config print the main section (before the first [section]) without raw lxc.* keys; set edits it in place.
cat > "$work/bin/pct" <<'EOF'
#!/usr/bin/env bash
conf="$CONF_DIR/lxc/$2.conf"
case "$1" in
  config) [ "$#" -eq 2 ] || exit 2; awk '/^\[/{exit} !/^lxc\./' "$conf" ;;
  set) echo "pct $*" >> "$CALLS"; [ "$3" = --features ] || exit 2
       if grep -q '^features:' "$conf"; then sed -i "0,/^features:.*/s//features: $4/" "$conf"; else sed -i "1i features: $4" "$conf"; fi ;;
  *) echo "pct $*: not faked" >&2; exit 2 ;;
esac
EOF
cat > "$work/bin/qm" <<'EOF'
#!/usr/bin/env bash
conf="$CONF_DIR/qemu-server/$2.conf"
case "$1" in
  config) [ "$#" -eq 2 ] || exit 2; awk '/^\[/{exit} {print}' "$conf" ;;
  set) echo "qm $*" >> "$CALLS"; [[ "$3" =~ ^--hostpci[0-9]+$ ]] || exit 2; sed -i "1i ${3#--}: $4" "$conf" ;;
  *) echo "qm $*: not faked" >&2; exit 2 ;;
esac
EOF
chmod +x "$work/bin/pct" "$work/bin/qm"
export PATH="$work/bin:$PATH"

cat > "$work/site.json" <<'EOF'
{"site": "example", "kind": "standalone", "host": "pve", "guests": [
  {"name": "ct", "kind": "lxc", "vmid": 201, "root_only": ["tun", "keyctl", "mount:nfs", "bind:/tank/media:/srv/media"]},
  {"name": "tunonly", "kind": "lxc", "vmid": 202, "root_only": ["tun"]},
  {"name": "plain", "kind": "lxc", "vmid": 203},
  {"name": "gpu", "kind": "vm", "vmid": 204, "root_only": ["hostpci:01:00.0"]}]}
EOF
ct="$work/root/etc/pve/lxc/201.conf"
tun="$work/root/etc/pve/lxc/202.conf"
vm="$work/root/etc/pve/qemu-server/204.conf"
run() { bash "$work/root-only.sh" "$work/site.json" "$@"; }

printf 'arch: amd64\nfeatures: nesting=1\nhostname: ct\nunprivileged: 1\n\n[before-upgrade]\narch: amd64\nhostname: ct\n' > "$ct"
: > "$CALLS"
out="$(run ct)"
main="$(awk '/^\[/{exit} {print}' "$ct")"
snap="$(sed -n '/^\[before-upgrade\]/,$p' "$ct")"
if [ "$(grep -c '^lxc.cgroup2.devices.allow: c 10:200 rwm$' <<< "$main")" = 1 ] \
  && [ "$(grep -c '^lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file$' <<< "$main")" = 1 ] \
  && grep -qx 'lxc.mount.entry: /tank/media srv/media none bind,create=dir 0 0' <<< "$main" \
  && grep -qx 'features: nesting=1,keyctl=1,mount=nfs' <<< "$main" \
  && [ "$snap" = "$(printf '[before-upgrade]\narch: amd64\nhostname: ct')" ] \
  && grep -qx 'pending-restart ct' <<< "$out"; then pass "adds tun, keyctl, mount and a bind once, in the main section"
else fail "adds tun, keyctl, mount and a bind once, in the main section" "$out / $(cat "$ct")"; fi

before="$(sha256sum < "$ct")"
: > "$CALLS"
out="$(run ct)"
if [ -z "$out" ] && [ "$(sha256sum < "$ct")" = "$before" ] && [ ! -s "$CALLS" ]; then pass "no-op on rerun"
else fail "no-op on rerun" "$out / $(cat "$CALLS")"; fi

printf 'arch: amd64\nhostname: tunonly\nlxc.apparmor.profile: unconfined\nlxc.cgroup2.devices.allow: c 10:200 rwm\n' > "$tun"
out="$(run tunonly)"
if grep -qx 'lxc.apparmor.profile: unconfined' "$tun" && [ "$(grep -c '^lxc.cgroup2.devices.allow: c 10:200 rwm$' "$tun")" = 1 ] \
  && grep -qx 'lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file' "$tun" && grep -qx 'pending-restart tunonly' <<< "$out"
then pass "never removes an extra line, adds only the missing one"
else fail "never removes an extra line, adds only the missing one" "$(cat "$tun")"; fi

printf 'arch: amd64\nfeatures: nesting=1\nhostname: ct\n' > "$ct"
before="$(sha256sum < "$ct")"
: > "$CALLS"
if out="$(run ct --check)"; then fail "--check fails on a difference" "exit 0"
elif [ "$(sha256sum < "$ct")" = "$before" ] && [ ! -s "$CALLS" ] && grep -qx 'missing ct tun' <<< "$out" \
  && grep -qx 'missing ct keyctl' <<< "$out" && grep -qx 'missing ct bind:/tank/media:/srv/media' <<< "$out"
then pass "--check fails on a difference and changes nothing"
else fail "--check fails on a difference and changes nothing" "$out"; fi
run ct >/dev/null
if out="$(run ct --check)" && [ -z "$out" ]; then pass "--check passes once the guest holds it"; else fail "--check passes once the guest holds it" "$out"; fi

printf 'arch: amd64\nhostname: tunonly\ndev0: /dev/net/tun,mode=0666\n' > "$tun"
if out="$(run tunonly --check)" && [ -z "$out" ]; then pass "a dev passthrough of /dev/net/tun counts as tun"
else fail "a dev passthrough of /dev/net/tun counts as tun" "$out"; fi

printf 'arch: amd64\nhostname: ct\nlock: backup\n' > "$ct"
before="$(sha256sum < "$ct")"
if run ct >/dev/null 2>&1; then fail "a locked guest is refused" "exit 0"
elif [ "$(sha256sum < "$ct")" = "$before" ]; then pass "a locked guest is refused"; else fail "a locked guest is refused" "changed"; fi

printf 'arch: amd64\n' > "$work/root/etc/pve/lxc/203.conf"
if out="$(run plain)" && [ -z "$out" ]; then pass "nothing listed, nothing done"; else fail "nothing listed, nothing done" "$out"; fi

printf 'boot: order=scsi0\nhostpci0: 0000:02:00.0,pcie=1\nname: gpu\n' > "$vm"
: > "$CALLS"
out="$(run gpu)"
if grep -qx 'qm set 204 --hostpci1 01:00.0' "$CALLS" && grep -qx 'hostpci0: 0000:02:00.0,pcie=1' "$vm" && grep -qx 'pending-restart gpu' <<< "$out"
then pass "a VM's PCI device goes to the first free hostpci slot"; else fail "a VM's PCI device goes to the first free hostpci slot" "$(cat "$CALLS")"; fi
printf 'hostpci3: host=0000:01:00.0,pcie=1\nname: gpu\n' > "$vm"
: > "$CALLS"
if out="$(run gpu)" && [ -z "$out" ] && [ ! -s "$CALLS" ]; then pass "a device already passed through, in any spelling, is left alone"
else fail "a device already passed through, in any spelling, is left alone" "$out"; fi

if run nosuch >/dev/null 2>&1; then fail "an unknown guest fails" "exit 0"; else pass "an unknown guest fails"; fi

[ "$fails" -eq 0 ] || { echo "$fails failed"; exit 1; }
echo "all passed"
