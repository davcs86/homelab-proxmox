#!/usr/bin/env bash
# log-guard.sh against written logs: a decrypted value anywhere fails it, never echoing the value; a clean log passes.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
guard="$here/log-guard.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

secret='tskey-auth-kExampleCNTRL-Fake0123456789abcdef'
cat > "$work/secrets.json" <<EOF
{"tailscale_authkey": "$secret", "nested": {"list": ["second-value-0123456789", 5432]}, "empty": ""}
EOF
printf 'terraform plan\nPlan: 0 to add, 0 to change, 0 to destroy.\n' > "$work/clean.log"
printf 'init\nerror: login with %s failed\n' "$secret" > "$work/leak.log"
printf 'a\nb\nvalue second-value-0123456789 here\n' > "$work/nested.log"

if out="$(bash "$guard" "$work/clean.log" "$work/secrets.json" 2>&1)"; then pass "clean log passes"; else fail "clean log passes" "$out"; fi

if out="$(bash "$guard" "$work/leak.log" "$work/secrets.json" 2>&1)"; then
  fail "secret in log" "passed"
else
  case "$out" in *"$secret"*) fail "secret in log" "the value is echoed" ;; *"line 2"*) pass "secret in log" ;; *) fail "secret in log" "$out" ;; esac
fi

if out="$(bash "$guard" "$work/nested.log" "$work/secrets.json" 2>&1)"; then
  fail "a nested value in log" "passed"
else
  case "$out" in *second-value*) fail "a nested value in log" "the value is echoed" ;; *"line 3"*) pass "a nested value in log" ;; *) fail "a nested value in log" "$out" ;; esac
fi

printf '{"k": "short"}\n' > "$work/short.json"
if bash "$guard" "$work/clean.log" "$work/short.json" >/dev/null 2>&1; then fail "a value too short to guard fails closed" "passed"
else pass "a value too short to guard fails closed"; fi

if bash "$guard" "$work/missing.log" "$work/secrets.json" >/dev/null 2>&1; then fail "a missing log fails closed" "passed"
else pass "a missing log fails closed"; fi

printf 'not json' > "$work/bad.json"
if bash "$guard" "$work/clean.log" "$work/bad.json" >/dev/null 2>&1; then fail "unreadable secrets fail closed" "passed"
else pass "unreadable secrets fail closed"; fi

[ "$fails" -eq 0 ] || { echo "$fails failed"; exit 1; }
echo "all passed"
