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
grep -q '^exec python3 -I - ' "$script" || fail "root-only.sh runs its Python isolated (python3 -I)" "not found in the script"
sed_args=()
for p in "${PATHS[@]}"; do sed_args+=(-e "s#$p#$work/root$p#g"); done
# The layout the workflows ship: scripts/root-only.sh beside compat-check.py, schemas/site.schema.json above.
mkdir -p "$work/scripts" "$work/schemas"
sed "${sed_args[@]}" "$script" > "$work/scripts/root-only.sh"
cp "$here/compat-check.py" "$work/scripts/"
cp "$here/../schemas/site.schema.json" "$work/schemas/"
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
# The cluster's PCI mapping gpu0 is 0000:01:00.0 on this node.
cat > "$work/bin/pvesh" <<'EOF'
#!/usr/bin/env bash
[ "$*" = "get /cluster/mapping/pci/gpu0 --output-format json" ] || exit 2
printf '{"id": "gpu0", "map": ["id=10de:2204,iommu-group=1,node=%s,path=0000:01:00.0"]}\n' "$(uname -n | cut -d. -f1)"
EOF
chmod +x "$work/bin/pct" "$work/bin/qm" "$work/bin/pvesh"
export PATH="$work/bin:$PATH"

cat > "$work/site.json" <<'EOF'
{"site": "example", "kind": "standalone", "host": "pve", "data_roots": ["/tank"], "storage": [], "guests": [
  {"name": "ct", "kind": "lxc", "vmid": 201, "root_only": ["tun", "keyctl", "mount:nfs", "bind:/tank/media:/srv/media"]},
  {"name": "tunonly", "kind": "lxc", "vmid": 202, "root_only": ["tun"]},
  {"name": "plain", "kind": "lxc", "vmid": 203},
  {"name": "gpu", "kind": "vm", "vmid": 204, "root_only": ["hostpci:01:00.0"]}]}
EOF
ct="$work/root/etc/pve/lxc/201.conf"
tun="$work/root/etc/pve/lxc/202.conf"
vm="$work/root/etc/pve/qemu-server/204.conf"
run() { bash "$work/scripts/root-only.sh" "$work/site.json" "$@"; }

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

# --check also names what the guest holds and the site file does not list; a run without it never removes any of it.
printf 'arch: amd64\nfeatures: nesting=1,keyctl=1,fuse=1,mount=nfs\nhostname: ct\nlxc.apparmor.profile: unconfined\n' > "$ct"
run ct > /dev/null
before="$(sha256sum < "$ct")"
if out="$(run ct --check)"; then fail "--check names root-only settings the site file does not list" "exit 0"
elif grep -qx 'extra ct fuse' <<< "$out" && grep -qx 'extra ct lxc.apparmor.profile' <<< "$out" && ! grep -q 'extra ct keyctl' <<< "$out" \
  && ! grep -q nesting <<< "$out"; then pass "--check names root-only settings the site file does not list"
else fail "--check names root-only settings the site file does not list" "$out"; fi
: > "$CALLS"
if out="$(run ct)" && [ -z "$out" ] && [ "$(sha256sum < "$ct")" = "$before" ] && [ ! -s "$CALLS" ]; then
  pass "a run without --check leaves those settings alone"
else fail "a run without --check leaves those settings alone" "$out"; fi
printf 'hostpci0: 0000:01:00.0\nhostpci1: 0000:02:00.0,pcie=1\nname: gpu\n' > "$vm"
if out="$(run gpu --check)"; then fail "--check names a PCI device the site file does not list" "exit 0"
elif grep -qx 'extra gpu hostpci1' <<< "$out" && ! grep -q missing <<< "$out"; then pass "--check names a PCI device the site file does not list"
else fail "--check names a PCI device the site file does not list" "$out"; fi

# A device already passed through by a mapping, or as the whole device, is no duplicate; an overlap is refused.
for spelling in 'mapping=gpu0,pcie=1' '0000:01:00,pcie=1' '01:00'; do
  printf 'hostpci0: %s\nname: gpu\n' "$spelling" > "$vm"
  : > "$CALLS"
  if out="$(run gpu)" && [ -z "$out" ] && [ ! -s "$CALLS" ]; then pass "hostpci0: $spelling already passes 01:00.0 through"
  else fail "hostpci0: $spelling already passes 01:00.0 through" "$out / $(cat "$CALLS")"; fi
done
cat > "$work/whole.json" <<'EOF'
{"site": "example", "kind": "standalone", "host": "pve", "data_roots": ["/tank"], "storage": [],
 "guests": [{"name": "gpu", "kind": "vm", "vmid": 204, "root_only": ["hostpci:01:00"]}]}
EOF
printf 'hostpci0: 0000:01:00.1\nname: gpu\n' > "$vm"
before="$(sha256sum < "$vm")"
: > "$CALLS"
if bash "$work/scripts/root-only.sh" "$work/whole.json" gpu > /dev/null 2>&1; then fail "a whole device over one of its functions is refused" "exit 0"
elif [ "$(sha256sum < "$vm")" = "$before" ] && [ ! -s "$CALLS" ]; then pass "a whole device over one of its functions is refused"
else fail "a whole device over one of its functions is refused" "$(cat "$CALLS")"; fi

# Inputs fail closed: each item must match the schema, a bind's host path sit under data_roots, and nothing is written.
printf 'arch: amd64\nfeatures: nesting=1\nhostname: ct\n' > "$ct"
before="$(sha256sum < "$ct")"
bad_items=('bind:/root:/x' 'bind:/tank/a\nlxc.apparmor.profile: unconfined:/x' 'bind:/srv/x:/x' 'bind:/tank/a=b:/x' 'bind:/tank/a,b:/x'
  'mount:nfs;x' 'keyctl=1' 'tun\nlxc.apparmor.profile: unconfined' 'hostpci:01:00.0')
for item in "${bad_items[@]}"; do
  printf '{"site": "example", "kind": "standalone", "host": "pve", "data_roots": ["/tank"], "storage": [],
    "guests": [{"name": "ct", "kind": "lxc", "vmid": 201, "root_only": ["tun", "%s"]}]}\n' "$item" > "$work/bad.json"
  : > "$CALLS"
  if bash "$work/scripts/root-only.sh" "$work/bad.json" ct > /dev/null 2>&1; then fail "refused: $item" "exit 0"
  elif [ "$(sha256sum < "$ct")" != "$before" ] || [ -s "$CALLS" ]; then fail "refused: $item" "something was written"
  else pass "refused, nothing written: $item"; fi
done
for guest in '"name": "ct", "kind": "lxc", "vmid": "201; true"' '"name": "ct", "kind": "lxc", "vmid": true' '"name": "ct", "kind": "ctr", "vmid": 201'; do
  printf '{"site": "example", "kind": "standalone", "host": "pve", "data_roots": ["/tank"], "storage": [],
    "guests": [{%s, "root_only": ["tun"]}]}\n' "$guest" > "$work/bad.json"
  : > "$CALLS"
  if bash "$work/scripts/root-only.sh" "$work/bad.json" ct > /dev/null 2>&1; then fail "refused: $guest" "exit 0"
  elif [ "$(sha256sum < "$ct")" != "$before" ] || [ -s "$CALLS" ]; then fail "refused: $guest" "something was written"
  else pass "refused, nothing written: $guest"; fi
done
printf '{"site": "example", "kind": "standalone", "host": "pve", "data_roots": ["/etc"], "storage": [],
  "guests": [{"name": "ct", "kind": "lxc", "vmid": 201, "root_only": ["bind:/etc/x:/x"]}]}\n' > "$work/bad.json"
if bash "$work/scripts/root-only.sh" "$work/bad.json" ct > /dev/null 2>&1; then fail "refused: a data root on the floor" "exit 0"
else pass "refused: a data root on the floor"; fi

[ "$fails" -eq 0 ] || { echo "$fails failed"; exit 1; }
echo "all passed"
