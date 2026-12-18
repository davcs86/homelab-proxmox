#!/usr/bin/env bash
# root-fingerprint.sh and the heartbeat's flag check against a fake sshd, smartctl, zpool and curl, with every absolute
# path the scripts read rewritten under a temporary root. No root needed.
# shellcheck disable=SC2015,SC2016  # pass and fail always succeed; a literal $ belongs to the fixture
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/root-fingerprint.sh"
heartbeat="$here/../roles/pve_host/files/pve-heartbeat"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

# The paths the fingerprint reads and writes; each must appear in the script, so the rewrite below is not vacuous.
PATHS=(/root/.ssh/authorized_keys /etc/pve/firewall/cluster.fw /etc/pve/local/host.fw /etc/network/interfaces /etc/shadow /var/lib/homelab)
for p in "${PATHS[@]}"; do
  grep -qF "$p" "$script" || fail "root-fingerprint.sh reads $p" "not found in the script"
done
sed_args=()
for p in "${PATHS[@]}"; do sed_args+=(-e "s#$p#$work/root$p#g"); done
sed "${sed_args[@]}" "$script" > "$work/fp.sh"

mkdir -p "$work/bin" "$work/root/root/.ssh" "$work/root/etc/network" "$work/root/var/lib"
cat > "$work/bin/sshd" <<'EOF'
#!/usr/bin/env bash
[ "$*" = "-T -C user=root" ] || { echo "unexpected sshd arguments: $*" >&2; exit 2; }
cat "$SSHD_OUT"
EOF
chmod +x "$work/bin/sshd"
export PATH="$work/bin:$PATH" SSHD_OUT="$work/sshd.out"
cat > "$SSHD_OUT" <<'EOF'
port 22
addressfamily any
listenaddress [::]:22
listenaddress 0.0.0.0:22
permitrootlogin without-password
pubkeyauthentication yes
passwordauthentication no
kbdinteractiveauthentication no
authorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2
x11forwarding yes
EOF
echo "key-one" > "$work/root/root/.ssh/authorized_keys"
echo "auto lo" > "$work/root/etc/network/interfaces"
printf 'root:$y$example:20000:0:99999:7:::\nother:!:20000::::::\n' > "$work/root/etc/shadow"
flag="$work/root/var/lib/homelab/root-access-changed"

out="$(bash "$work/fp.sh")"
expected="absent $work/root/etc/pve/firewall/cluster.fw
absent $work/root/etc/pve/local/host.fw
sha256 $work/root/etc/network/interfaces $(sha256sum < "$work/root/etc/network/interfaces" | cut -d' ' -f1)
sha256 $work/root/root/.ssh/authorized_keys $(sha256sum < "$work/root/root/.ssh/authorized_keys" | cut -d' ' -f1)
shadow.root $(printf 'root:$y$example:20000:0:99999:7:::\n' | sha256sum | cut -d' ' -f1)
sshd.authorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2
sshd.kbdinteractiveauthentication no
sshd.listenaddress 0.0.0.0:22
sshd.listenaddress [::]:22
sshd.passwordauthentication no
sshd.permitrootlogin without-password
sshd.port 22
sshd.pubkeyauthentication yes"
[ "$out" = "$expected" ] && pass "fingerprint: the spec's sshd keys, the files' sha256, root's shadow line, sorted" \
  || fail "fingerprint" "$(diff <(echo "$expected") <(echo "$out") || true)"

bash "$work/fp.sh" save > /dev/null
if bash "$work/fp.sh" compare > "$work/out" 2>&1 && [ ! -e "$flag" ]; then
  pass "identical: compare passes and writes no flag"
else
  fail "identical" "$(cat "$work/out")"
fi
[ ! -e "$work/root/var/lib/homelab/root-access.before" ] && pass "compare consumes the saved fingerprint" \
  || fail "compare consumes the saved fingerprint"

bash "$work/fp.sh" save > /dev/null
sed -i 's/^passwordauthentication no$/passwordauthentication yes/' "$SSHD_OUT"
if bash "$work/fp.sh" compare > "$work/out" 2>&1; then
  fail "sshd key changed: compare fails" "it passed"
else
  pass "sshd key changed: compare fails"
fi
grep -qx "sshd.passwordauthentication" "$flag" 2>/dev/null && grep -q "sshd.passwordauthentication" "$work/out" \
  && pass "sshd key changed: the diff names sshd.passwordauthentication" || fail "the diff names the key" "$(cat "$work/out")"
! grep -q yes "$flag" && pass "the flag holds keys only, never a value" || fail "keys only" "$(cat "$flag")"

bash "$work/fp.sh" save > /dev/null
echo "key-two" >> "$work/root/root/.ssh/authorized_keys"
rm "$work/root/etc/network/interfaces"
mkdir -p "$work/root/etc/pve/firewall" && echo "[OPTIONS]" > "$work/root/etc/pve/firewall/cluster.fw"
bash "$work/fp.sh" compare > "$work/out" 2>&1 && fail "diff fails" "it passed" || pass "diff fails"
for key in sshd.passwordauthentication "$work/root/root/.ssh/authorized_keys" "$work/root/etc/network/interfaces" \
           "$work/root/etc/pve/firewall/cluster.fw"; do
  grep -qxF "$key" "$flag" || fail "diff latches $key" "$(cat "$flag")"
done
pass "diff latches: earlier keys stay, new ones are added (files changed, removed and created)"
bash "$work/fp.sh" save > /dev/null
bash "$work/fp.sh" compare > /dev/null 2>&1 && [ -s "$flag" ] && pass "an identical run later leaves the flag in place" \
  || fail "the flag stays until the owner deletes it"
rm "$flag"
if bash "$work/fp.sh" compare > "$work/out" 2>&1; then
  fail "compare without a saved fingerprint fails" "it passed"
else
  [ ! -e "$flag" ] && pass "compare without a saved fingerprint fails and latches nothing" || fail "no before, no flag"
fi

# report: the upgrade's after-run (spec 5.4): both fingerprints and the changed keys; never latches, never fails on a diff.
bash "$work/fp.sh" save > /dev/null
bash "$work/fp.sh" report > "$work/out" 2>&1 && grep -qx "root access unchanged" "$work/out" && [ ! -e "$flag" ] \
  && pass "report, identical: unchanged, exit 0, no flag" || fail "report identical" "$(cat "$work/out")"
[ ! -e "$work/root/var/lib/homelab/root-access.before" ] && pass "report consumes the saved fingerprint" || fail "report consumes"
bash "$work/fp.sh" save > /dev/null
sed -i 's/^permitrootlogin without-password$/permitrootlogin yes/' "$SSHD_OUT"
printf 'root:$y$changed:20001:0:99999:7:::\n' > "$work/root/etc/shadow"
if bash "$work/fp.sh" report > "$work/out" 2>&1; then pass "report, changed: exit 0"; else fail "report changed: exit 0" "$(cat "$work/out")"; fi
[ ! -e "$flag" ] && pass "report, changed: no flag is written" || fail "report latched" "$(cat "$flag")"
grep -q "^root access changed (reported, not latched)" "$work/out" && grep -qx "  sshd.permitrootlogin" "$work/out" \
  && grep -qx "  shadow.root" "$work/out" && pass "report names the changed keys" || fail "report keys" "$(cat "$work/out")"
grep -qx "  sshd.permitrootlogin without-password" "$work/out" && grep -qx "  sshd.permitrootlogin yes" "$work/out" \
  && pass "report prints the fingerprint before and after" || fail "report before/after" "$(cat "$work/out")"
for line in 'root:$y$example:20000:0:99999:7:::' 'root:$y$changed:20001:0:99999:7:::'; do
  ! grep -qF "$(printf '%s\n' "$line" | sha256sum | cut -d' ' -f1)" "$work/out" || fail "report shows no hash of root's shadow line"
done
grep -qx "  shadow.root (not shown)" "$work/out" && pass "report shows no hash of root's shadow line" || fail "shadow masked" "$(cat "$work/out")"
echo sshd.port > "$flag"
bash "$work/fp.sh" save > /dev/null
sed -i 's/^port 22$/port 2222/' "$SSHD_OUT"
bash "$work/fp.sh" report > /dev/null 2>&1 && [ "$(cat "$flag")" = sshd.port ] \
  && pass "report leaves an existing flag as it is" || fail "report touched the flag" "$(cat "$flag")"
rm "$flag"
bash "$work/fp.sh" report > "$work/out" 2>&1 && rc=0 || rc=$?
[ "$rc" = 2 ] && [ ! -e "$flag" ] && pass "report without a saved fingerprint: exit 2, no flag" || fail "report without before" "rc=$rc"

# The heartbeat: every other check passing, it reports failure exactly while the flag exists.
sed -e "s#/etc/pve-heartbeat#$work/root/etc/pve-heartbeat#g" -e "s#/var/lib/homelab#$work/root/var/lib/homelab#g" \
  "$heartbeat" > "$work/hb.sh"
grep -qF "$work/root/var/lib/homelab/root-access-changed" "$work/hb.sh" || fail "the heartbeat reads the flag file"
printf 'STATUS_HOST=status.example\nENDPOINT=home_proxmox-heartbeat\nPOOLS=(rpool)\nSMART_DEVICES=(/dev/nvme0)\n' \
  > "$work/root/etc/pve-heartbeat.env"
printf '#!/bin/sh\necho "all pools are healthy"\n[ "$1" = list ] && echo 40%%\nexit 0\n' > "$work/bin/zpool"
printf '#!/bin/sh\necho "SMART overall-health self-assessment test result: PASSED"\n' > "$work/bin/smartctl"
printf '#!/bin/sh\nprintf "%%s\\n" "$@" > "%s"\n' "$work/curl.args" > "$work/bin/curl"
chmod +x "$work/bin/zpool" "$work/bin/smartctl" "$work/bin/curl"
bash "$work/hb.sh" && grep -qx "success=true" "$work/curl.args" && pass "heartbeat without the flag: success" \
  || fail "heartbeat without the flag" "$(cat "$work/curl.args")"
mkdir -p "$work/root/var/lib/homelab" && echo sshd.port > "$flag"
bash "$work/hb.sh" && grep -qx "success=false" "$work/curl.args" && grep -qx "error=root-access-changed" "$work/curl.args" \
  && pass "heartbeat reads the flag: failure, error root-access-changed" || fail "heartbeat reads the flag" "$(cat "$work/curl.args")"

[ "$fails" = 0 ] || { echo "$fails failure(s)"; exit 1; }
echo "all passed"
