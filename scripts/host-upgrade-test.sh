#!/usr/bin/env bash
# host-upgrade.sh against a fake apt-get (its simulation is the fixture), findmnt and zfs, with its log directory rewritten
# under a temporary root. No root needed.
# shellcheck disable=SC2015  # pass and fail always succeed
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/host-upgrade.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

grep -q '^logs=/var/log/homelab$' "$script" || fail "the script's log directory is /var/log/homelab"
sed "s#/var/log/homelab#$work/logs#g" "$script" > "$work/hu.sh"
mkdir -p "$work/bin"
export PATH="$work/bin:$PATH" LOG="$work/log" PLAN="$work/plan" MARK="$work/mark" ROOT_FS=zfs APT_SLEEP=0 APT_RC=0
cat > "$work/bin/apt-get" <<'EOF'
#!/usr/bin/env bash
echo "apt-get $* DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-} UCF_FORCE_CONFFOLD=${UCF_FORCE_CONFFOLD:-} stdin=$(readlink /proc/self/fd/0)" >> "$LOG"
case " $* " in
  *" -s "*) echo "NOTE: This is only a simulation!"; cat "$PLAN" ;;
  *" update "*) echo "Reading package lists..." ;;
  *) echo started > "$MARK.started"; sleep "$APT_SLEEP"; echo "Setting up everything..."; echo done > "$MARK.done"; exit "$APT_RC" ;;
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
echo "not /dev/null" > "$work/stdin"

MINOR='Inst libc6 [2.41-12] (2.41-12+deb13u1 Debian:13.2/stable [amd64])
Inst pve-manager [9.0.10] (9.1.2 Proxmox:9.1/trixie [amd64])
Inst proxmox-kernel-helper [9.0.3] (9.0.4 Proxmox:9.1/trixie [all])
Conf libc6 (2.41-12+deb13u1 Debian:13.2/stable [amd64])'
MAJOR='Inst pve-manager [8.4.14] (9.0.10 Proxmox:9.0/trixie [amd64])'
KERNEL='Inst proxmox-kernel-6.17.2-2-pve-signed (6.17.2-2 Proxmox:9.1/trixie [amd64])
Inst proxmox-default-kernel [2.0.0] (2.0.1 Proxmox:9.1/trixie [all])'

run() {  # run <plan> [args...]: the script's stdout in $work/out, stderr in $work/err, its exit code in $rc
  printf '%s\n' "$1" > "$PLAN"
  : > "$LOG"
  rm -f "$MARK".*
  shift
  rc=0
  bash "$work/hu.sh" "$@" < "$work/stdin" > "$work/out" 2> "$work/err" || rc=$?
}
upgraded() { grep -q '^apt-get -y .*full-upgrade' "$LOG"; }
snapshotted() { grep -q '^zfs snapshot ' "$LOG"; }
refused() {  # refused <label> <words>...: non-zero, no snapshot, no upgrade, and the output names each word
  local label="$1" w
  shift
  if [ "$rc" = 0 ] || snapshotted || upgraded; then fail "$label" "rc=$rc $(cat "$work/out" "$LOG")"; return; fi
  for w in "$@"; do grep -qF -- "$w" "$work/out" || { fail "$label: names $w" "$(cat "$work/out")"; return; }; done
  pass "$label"
}

# The whole body is a function called on the last line, so bash -s has read every line before anything runs.
top="$(grep -vE '^(#|$)' "$script" | grep -vE '^[[:space:]]' | grep -vxE 'set -euo pipefail|logs=/var/log/homelab|(refuse|major|main)\(\) \{|\}')"
[ "$top" = 'main "$@"' ] && [ "$(tail -n 1 "$script")" = 'main "$@"' ] \
  && pass "the body is wrapped in main, called on the last line" || fail "body wrapped" "$top"

run "$MINOR"
if [ "$rc" = 0 ] && upgraded; then pass "a clean plan upgrades"; else fail "clean plan" "rc=$rc $(cat "$work/out" "$work/err")"; fi
snap="$(sed -n 's/^zfs snapshot //p' "$LOG")"
[[ "$snap" =~ ^rpool/ROOT/pve-1@pre-upgrade-[0-9]{8}T[0-9]{6}Z$ ]] && pass "the root dataset is snapshotted as @pre-upgrade-<UTC>" \
  || fail "snapshot name" "$snap"
[ "$(grep -nE '^(zfs snapshot|apt-get -y)' "$LOG" | cut -d: -f2 | cut -c1-3 | tr -d '\n')" = "zfsapt" ] \
  && pass "the snapshot comes before the upgrade" || fail "snapshot before upgrade" "$(cat "$LOG")"
grep '^apt-get -y ' "$LOG" | grep -qF -- '-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade DEBIAN_FRONTEND=noninteractive UCF_FORCE_CONFFOLD=1' \
  && pass "non-interactive, every config file the host changed kept (dpkg and ucf)" || fail "keeps config files" "$(cat "$LOG")"
grep -q '^apt-get -q update' "$LOG" && grep -q '^apt-get -s .*full-upgrade' "$LOG" \
  && pass "the plan is apt's own simulation after an update" || fail "simulation" "$(cat "$LOG")"
[ "$(grep -c '^apt-get ' "$LOG")" = 3 ] && ! grep '^apt-get ' "$LOG" | grep -v 'stdin=/dev/null$' \
  && pass "every apt-get (update, simulation, upgrade) reads /dev/null" || fail "apt stdin" "$(cat "$LOG")"
grep -qx 'pve-manager 9.0.10 -> 9.1.2' "$work/out" && grep -qx 'libc6 2.41-12 -> 2.41-12+deb13u1' "$work/out" \
  && pass "the plan is printed, one package per line" || fail "plan printed" "$(cat "$work/out")"
grep -qx 'upgraded: 3 package(s); log: .*' <(sed "s#$work/logs#LOGS#" "$work/out") \
  && pass "upgraded counts Inst lines only" || fail "upgraded count" "$(cat "$work/out")"
logfile="$(ls "$work"/logs/upgrade-*.log 2>/dev/null || true)"
[[ "$(basename "$logfile")" =~ ^upgrade-[0-9]{8}T[0-9]{6}Z\.log$ ]] && grep -q "Setting up everything" "$logfile" \
  && pass "the upgrade's output goes to a UTC-stamped log under the log directory" || fail "upgrade log" "$logfile"
[ "$(stat -c %a "$work/logs")" = 750 ] && pass "the log directory is 0750 (root's, on the host)" || fail "log dir mode"
! grep -q 'Reading package lists\|Setting up' "$work/out" && grep -q 'Setting up everything' "$work/err" \
  && pass "apt's output stays off stdout (the summary); the log's tail goes to stderr" || fail "apt output" "$(cat "$work/out")"

APT_RC=100 run "$MINOR"
[ "$rc" = 100 ] && grep -q 'the upgrade failed (exit 100)' "$work/out" && pass "the upgrade's exit code is passed on" \
  || fail "exit code passed on" "rc=$rc"

run "$MINOR
$MAJOR"
refused "a pve-manager major change is refused before the snapshot" "pve-manager 8.4.14 -> 9.0.10 is a major-version change"
run "$MAJOR" --kernel
refused "the kernel input does not allow a major change" "major-version change"
run 'Inst pve-manager [9.9.3] (9.10.0 Proxmox:9.10/trixie [amd64])'
[ "$rc" = 0 ] && upgraded && pass "pve-manager 9.9 -> 9.10 is not a major change" || fail "9.9 -> 9.10" "rc=$rc $(cat "$work/out")"
run 'Inst pve-manager [9.10.2] (10.0.1 Proxmox:10.0/forky [amd64])'
refused "pve-manager 9.10 -> 10.0 is a major change" "9.10.2 -> 10.0.1 is a major-version change"

run "$MINOR
$KERNEL"
refused "a kernel change without the input is refused, naming the kernel packages" "kernel: upgrade kernel" \
  proxmox-kernel-6.17.2-2-pve-signed proxmox-default-kernel
run "$MINOR
$KERNEL" --kernel
[ "$rc" = 0 ] && snapshotted && upgraded && pass "a kernel change with the input runs" || fail "kernel with input" "rc=$rc $(cat "$work/out")"

for pkg in proxmox-ve openssh-server sudo pve-manager; do
  run "$MINOR
Remv $pkg [1.0]"
  refused "Remv $pkg is refused" "refused: packages this job never removes or changes: $pkg;" "removals are the owner's"
done
run "$MINOR
Remv sudo [1.9]
Remv openssh-server [1:10.0p1]"
refused "every removed package is named" "never removes or changes: openssh-server sudo;"
run "$MINOR
Inst tailscale [1.90.6] (1.92.1 Tailscale:stable [amd64])"
refused "tailscale in the plan (Inst) is refused: its hold is missing" "its hold is missing" "never removes or changes: tailscale;"
run "$MINOR
Conf tailscale (1.92.1 Tailscale:stable [amd64])"
refused "tailscale in the plan (Conf) is refused" "its hold is missing" "never removes or changes: tailscale;"
run "$MINOR
Inst tailscale-archive-keyring [1.35.181] (1.35.182 Tailscale:stable [all])"
[ "$rc" = 0 ] && upgraded && pass "another package whose name starts with tailscale is not tailscale" || fail "tailscale-archive-keyring" "rc=$rc"
! grep -qE 'Inst|Conf|Remv|\[' <(sed -n 's/^refused: //p' "$work/out") && pass "a refusal names packages only, no plan text" \
  || fail "refusal text" "$(cat "$work/out")"

run ""
[ "$rc" = 0 ] && ! snapshotted && ! upgraded && grep -q 'nothing to upgrade' "$work/out" \
  && pass "nothing to upgrade: no snapshot, no upgrade" || fail "nothing to upgrade" "rc=$rc $(cat "$work/out" "$LOG")"

ROOT_FS=ext4 run "$MINOR"
refused "a root that is not ZFS is refused" "not ZFS"

for args in "--kernel --kernel" "upgrade kernel" "-k" "--kernel=yes"; do
  # shellcheck disable=SC2086  # each word an argument
  run "$MINOR" $args
  [ "$rc" = 2 ] && [ ! -s "$LOG" ] || fail "argument '$args' refused before anything runs" "rc=$rc"
done
pass "an argument other than --kernel is refused before anything runs"

flock "$work/logs/upgrade.lock" sleep 2 &  # its sleep inherits the lock: let it end, never kill flock alone
holder=$!
for _ in $(seq 50); do flock -n "$work/logs/upgrade.lock" true 2>/dev/null || break; sleep 0.1; done
run "$MINOR"
refused "a second run while one holds the lock is refused" "an upgrade is already running"
wait "$holder"

# The SSH channel closing: the wrapper's whole process group gets HUP, then TERM, while apt is mid-upgrade.
printf '%s\n' "$MINOR" > "$PLAN"
: > "$LOG"
rm -f "$MARK".*
APT_SLEEP=3 setsid bash "$work/hu.sh" < /dev/null > "$work/out" 2>&1 &
wrapper=$!
for _ in $(seq 100); do [ -e "$MARK.started" ] && break; sleep 0.1; done
[ -e "$MARK.started" ] || fail "the fake upgrade started" "$(cat "$work/out")"
kill -HUP -- "-$wrapper" 2>/dev/null || true
kill -TERM -- "-$wrapper" 2>/dev/null || true
wait "$wrapper" 2>/dev/null || true
! kill -0 "$wrapper" 2>/dev/null && [ ! -e "$MARK.done" ] && pass "the wrapper is gone while the upgrade still runs" \
  || fail "wrapper killed mid-upgrade"
MARK="$work/second" run "$MINOR"  # its own marker: were it to run, it must not stand in for the killed one
refused "the detached upgrade still holds the lock: a new run is refused" "an upgrade is already running"
for _ in $(seq 100); do [ -e "$MARK.done" ] && break; sleep 0.1; done
[ -e "$MARK.done" ] && pass "the upgrade finished after its parent was killed (completion marker written)" \
  || fail "the upgrade survives its parent"
for _ in $(seq 50); do flock -n "$work/logs/upgrade.lock" true && break; sleep 0.1; done
flock -n "$work/logs/upgrade.lock" true && pass "the lock is released once the detached upgrade exits" || fail "lock released"

[ "$fails" = 0 ] || { echo "$fails failure(s)"; exit 1; }
echo "all passed"
