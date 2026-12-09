#!/usr/bin/env bash
# host-upgrade.sh against a fake apt-get (its simulation is the fixture), findmnt and zfs. No root needed.
# shellcheck disable=SC2015  # pass and fail always succeed
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/host-upgrade.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

mkdir -p "$work/bin"
export PATH="$work/bin:$PATH" LOG="$work/log" PLAN="$work/plan" ROOT_FS=zfs
cat > "$work/bin/apt-get" <<'EOF'
#!/usr/bin/env bash
echo "apt-get $* DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-} UCF_FORCE_CONFFOLD=${UCF_FORCE_CONFFOLD:-}" >> "$LOG"
case " $* " in
  *" -s "*) echo "NOTE: This is only a simulation!"; cat "$PLAN" ;;
  *" update "*) echo "Reading package lists..." ;;
  *) echo "Setting up everything..." ;;
esac
EOF
cat > "$work/bin/findmnt" <<'EOF'
#!/usr/bin/env bash
[ "$*" = "-n -o SOURCE,FSTYPE /" ] || { echo "unexpected findmnt arguments: $*" >&2; exit 2; }
echo "rpool/ROOT/pve-1 $ROOT_FS"
EOF
cat > "$work/bin/zfs" <<'EOF'
#!/usr/bin/env bash
echo "zfs $*" >> "$LOG"
EOF
chmod +x "$work/bin/"*

MINOR='Inst libc6 [2.41-12] (2.41-12+deb13u1 Debian:13.2/stable [amd64])
Inst pve-manager [9.0.10] (9.1.2 Proxmox:9.1/trixie [amd64])
Inst proxmox-kernel-helper [9.0.3] (9.0.4 Proxmox:9.1/trixie [all])
Conf libc6 (2.41-12+deb13u1 Debian:13.2/stable [amd64])'
MAJOR='Inst pve-manager [8.4.14] (9.0.10 Proxmox:9.0/trixie [amd64])'
KERNEL='Inst proxmox-kernel-6.17.2-2-pve-signed (6.17.2-2 Proxmox:9.1/trixie [amd64])
Inst proxmox-default-kernel [2.0.0] (2.0.1 Proxmox:9.1/trixie [all])'
REMOVE='Remv pve-manager [9.0.10]'

run() {  # run <plan> [args...]: the script's stdout in $work/out, its exit code in $rc
  printf '%s\n' "$1" > "$PLAN"
  : > "$LOG"
  shift
  rc=0
  bash "$script" "$@" > "$work/out" 2> "$work/err" || rc=$?
}
upgraded() { grep -q '^apt-get -y .*full-upgrade' "$LOG"; }
snapshotted() { grep -q '^zfs snapshot ' "$LOG"; }

run "$MINOR"
if [ "$rc" = 0 ] && upgraded; then pass "a minor upgrade without a kernel runs"; else fail "minor upgrade" "rc=$rc $(cat "$work/out" "$work/err")"; fi
snap="$(sed -n 's/^zfs snapshot //p' "$LOG")"
[[ "$snap" =~ ^rpool/ROOT/pve-1@pre-upgrade-[0-9]{8}T[0-9]{6}Z$ ]] && pass "the root dataset is snapshotted as @pre-upgrade-<UTC>" \
  || fail "snapshot name" "$snap"
[ "$(grep -nE '^(zfs snapshot|apt-get -y)' "$LOG" | cut -d: -f2 | cut -c1-3 | tr -d '\n')" = "zfsapt" ] \
  && pass "the snapshot comes before the upgrade" || fail "snapshot before upgrade" "$(cat "$LOG")"
grep '^apt-get -y ' "$LOG" | grep -qF -- '-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade DEBIAN_FRONTEND=noninteractive UCF_FORCE_CONFFOLD=1' \
  && pass "non-interactive, every config file the host changed kept (dpkg and ucf)" || fail "keeps config files" "$(cat "$LOG")"
grep -q '^apt-get -q update' "$LOG" && grep -q '^apt-get -s .*full-upgrade' "$LOG" \
  && pass "the plan is apt's own simulation after an update" || fail "simulation" "$(cat "$LOG")"
grep -qx 'pve-manager 9.0.10 -> 9.1.2' "$work/out" && grep -qx 'libc6 2.41-12 -> 2.41-12+deb13u1' "$work/out" \
  && pass "the plan is printed, one package per line" || fail "plan printed" "$(cat "$work/out")"
! grep -q 'Reading package lists\|Setting up' "$work/out" && pass "apt's own output stays off stdout (the summary)" \
  || fail "apt output on stdout" "$(cat "$work/out")"

run "$MINOR
$MAJOR"
if [ "$rc" != 0 ] && ! snapshotted && ! upgraded && grep -q 'pve-manager 8.4.14 -> 9.0.10 is a major-version change' "$work/out"; then
  pass "a pve-manager major change is refused before the snapshot"
else
  fail "major change refused" "rc=$rc $(cat "$work/out" "$LOG")"
fi
run "$MAJOR" --kernel
[ "$rc" != 0 ] && ! upgraded && pass "the kernel input does not allow a major change" || fail "major change with --kernel" "rc=$rc"

run "$MINOR
$KERNEL"
if [ "$rc" != 0 ] && ! snapshotted && ! upgraded && grep -q "kernel: upgrade kernel" "$work/out" \
   && grep -q 'proxmox-kernel-6.17.2-2-pve-signed' "$work/out" && grep -q 'proxmox-default-kernel' "$work/out"; then
  pass "a kernel change without the input is refused, naming the kernel packages"
else
  fail "kernel without input refused" "rc=$rc $(cat "$work/out" "$LOG")"
fi
run "$MINOR
$KERNEL" --kernel
[ "$rc" = 0 ] && snapshotted && upgraded && pass "a kernel change with the input runs" || fail "kernel with input" "rc=$rc $(cat "$work/out")"

run "$REMOVE"
[ "$rc" != 0 ] && ! upgraded && grep -q 'would remove pve-manager' "$work/out" && pass "removing pve-manager is refused" \
  || fail "removal refused" "rc=$rc $(cat "$work/out")"

run ""
[ "$rc" = 0 ] && ! snapshotted && ! upgraded && grep -q 'nothing to upgrade' "$work/out" \
  && pass "nothing to upgrade: no snapshot, no upgrade" || fail "nothing to upgrade" "rc=$rc $(cat "$work/out" "$LOG")"

ROOT_FS=ext4 run "$MINOR"
[ "$rc" != 0 ] && ! snapshotted && ! upgraded && pass "a root that is not ZFS is refused" || fail "non-ZFS root" "rc=$rc"

for args in "--kernel --kernel" "upgrade kernel" "-k" "--kernel=yes"; do
  # shellcheck disable=SC2086  # each word an argument
  run "$MINOR" $args
  [ "$rc" = 2 ] && [ ! -s "$LOG" ] || fail "argument '$args' refused before anything runs" "rc=$rc"
done
pass "an argument other than --kernel is refused before anything runs"

[ "$fails" = 0 ] || { echo "$fails failure(s)"; exit 1; }
echo "all passed"
