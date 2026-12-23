#!/usr/bin/env bash
# tf-run.sh end to end against a fake ssh (runs the remote command here), sudo, terraform and zfs, with every absolute
# path the host side uses rewritten under a temporary root. No root, no network.
# shellcheck disable=SC2016  # literal $ belong to the fakes
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
script="$here/tf-run.sh"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fails=0
pass() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+: $2}"; fails=$((fails + 1)); }

root="$work/root"
PATHS=(/var/lib/homelab /etc/homelab/terraform.env /etc/pve/pve-root-ca.pem)
for p in "${PATHS[@]}"; do
  grep -qF "$p" "$script" || fail "tf-run.sh uses $p" "not found in the script"
done
sed_args=()
for p in "${PATHS[@]}"; do sed_args+=(-e "s#$p#$root$p#g"); done
mkdir -p "$work/home/scripts" "$work/bin" "$root/var/lib/homelab/tf-work" "$root/var/lib/homelab/terraform" "$root/etc/homelab" \
  "$work/inst/nodes" "$work/inst/inventory"
sed "${sed_args[@]}" "$script" > "$work/home/scripts/tf-run.sh"
ln -s "$here/../terraform" "$work/home/terraform"
token='terraform@pve!homelab=0b7e6a52-6c1d-4e9b-9d2a-example00001'
printf "PROXMOX_VE_API_TOKEN='%s'\n" "$token" > "$root/etc/homelab/terraform.env"
cp "$here/../examples/instance-home/nodes/example.yml" "$work/inst/nodes/example.yml"
cat >> "$work/inst/nodes/example.yml" <<'EOF'
  - name: new
    kind: lxc
    vmid: 120
  - name: old
    kind: vm
    vmid: 121
    retired: true
  - name: gone
    kind: lxc
    vmid: 122
    retired: true
  - name: prod
    kind: vm
    vmid: 123
    state: up
  - name: parked
    kind: lxc
    vmid: 124
    state: down
EOF
: > "$work/inst/inventory/known_hosts"
echo '{"pve": "100.64.0.20"}' > "$work/addresses.json"

cat > "$work/bin/ssh" <<'EOF'
#!/usr/bin/env bash
while [ "$#" -gt 0 ]; do case "$1" in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done
echo "ssh $1" >> "$TFLOG"
shift
exec bash -c "$*"
EOF
cat > "$work/bin/sudo" <<'EOF'
#!/usr/bin/env bash
exec "$@"
EOF
cat > "$work/bin/zfs" <<'EOF'
#!/usr/bin/env bash
echo "zfs $*" >> "$TFLOG"
case "$1" in
  list) printf 'rpool/homelab-terraform\t%s\n' "${!#}" ;;
  snapshot) [ -z "${FAIL_ZFS:-}" ] || exit 1 ;;
  *) exit 2 ;;
esac
EOF
cat > "$work/bin/terraform" <<'EOF'
#!/usr/bin/env bash
echo "terraform $* | ssl=${SSL_CERT_FILE:-} token=${PROXMOX_VE_API_TOKEN:+set} auto=${TF_IN_AUTOMATION:-}" >> "$TFLOG"
case "$1${2:+-$2}" in "${FAIL_TF:-none}"|"${FAIL_TF:-none}"-*) echo "Error: fake $FAIL_TF failure"; exit 1 ;; esac
case "$1" in
  init) for a in "$@"; do case "$a" in -backend-config=path=*) echo "${a#-backend-config=path=}" > "$BACKEND" ;; esac; done ;;
  state)
    case "$2" in
      # As Terraform does: with no state file at the backend's path, state list fails.
      list) [ -f "$(cat "$BACKEND")" ] || { echo "No state file was found!"; exit 1; }; cat "$STATE_LIST" ;;
      rm) ;;
      *) exit 2 ;;
    esac ;;
  plan)
    for a in "$@"; do
      case "$a" in
        -out=*) echo PLAN > "${a#-out=}" ;;
        -var-file=*) echo "vars-mode $(stat -c %a "${a#-var-file=}") $(cat "${a#-var-file=}")" >> "$TFLOG" ;;
      esac
    done
    echo "Plan: 0 to add, 0 to change, 0 to destroy."
    [ -z "${LEAK:-}" ] || echo "Authorization: PVEAPIToken=$PROXMOX_VE_API_TOKEN"
    ;;
  show) f="${!#}"; [ -f "$f" ] || exit 1; if [ "$2" = -json ]; then echo '{"format_version": "1.2"}'; else echo "show $(cat "$f")"; fi ;;
  apply) [ -f "${!#}" ] || exit 1; echo "Apply complete! Resources: 0 added, 0 changed, 0 destroyed." ;;
  *) exit 2 ;;
esac
EOF
chmod +x "$work/bin/"*
# A real ssh carries none of the runner's environment to the host.
unset SSL_CERT_FILE
export PATH="$work/bin:$PATH" TFLOG="$work/tf.log" STATE_LIST="$work/state-list" BACKEND="$work/backend" PLATFORM_INSTANCE_DIR="$work/inst" \
  TF_RUN_ADDRESSES="$work/addresses.json" TF_RUN_OUT="$work/out"
printf '%s\n' 'proxmox_virtual_environment_container.guest["db"]' 'proxmox_virtual_environment_vm.guest["old"]' > "$STATE_LIST"
tf() { rm -rf "$TF_RUN_OUT"; mkdir -p "$TF_RUN_OUT"; : > "$TFLOG"; bash "$work/home/scripts/tf-run.sh" "$@"; }
state="$root/var/lib/homelab/terraform/example"
wd="$root/var/lib/homelab/tf-work/example"
mkdir -p "$state" && : > "$state/terraform.tfstate"  # a site that has applied before; the first plan of a site is tested below

mkdir -p "$wd/.terraform" && touch "$wd/.terraform/kept" "$wd/stale.tf"
out="$(echo '{"secret_var": "vars-secret-value"}' | tf example plan)"
if grep -qx 'show PLAN' <<< "$out" && [ "$(cat "$state/plan.tfplan")" = PLAN ] && grep -qx 'show PLAN' "$TF_RUN_OUT/plan.txt" \
  && grep -q format_version "$TF_RUN_OUT/plan.json" && grep -q "ssh homelab@100.64.0.20" "$TFLOG"; then
  pass "plan saves plan.tfplan next to the state and returns its text and JSON"
else fail "plan saves plan.tfplan next to the state and returns its text and JSON" "$out"; fi
if grep -q "terraform init .*-backend-config=path=$state/terraform.tfstate.*-lockfile=readonly" "$TFLOG" \
  && grep -q 'terraform plan .*-var in_state=\["db","old"\]' "$TFLOG" \
  && grep -q "terraform plan .*| ssl=$root/etc/pve/pve-root-ca.pem token=set auto=1" "$TFLOG" \
  && grep -q '^vars-mode 600 {"secret_var": "vars-secret-value"}' "$TFLOG" && [ ! -e "$wd/vars.json" ]; then
  pass "the backend on the state dataset, the state's guests, the node's CA, the token, variables 0600 and removed"
else fail "the backend on the state dataset, the state's guests, the node's CA, the token, variables 0600 and removed" "$(cat "$TFLOG")"; fi
if [ -f "$wd/main.tf" ] && [ -f "$wd/.terraform.lock.hcl" ] && cmp -s "$wd/site.yml" "$work/inst/nodes/example.yml" \
  && [ ! -e "$wd/stale.tf" ] && [ -e "$wd/.terraform/kept" ] && [ ! -e "$wd/tests" ]; then
  pass "the module and the site file are copied fresh; .terraform is kept"
else fail "the module and the site file are copied fresh; .terraform is kept" "$(ls -A "$wd")"; fi
if [ "$(cat "$TF_RUN_OUT/plan.sha256")" = "$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)" ]; then
  pass "plan returns the saved plan's sha256"
else fail "plan returns the saved plan's sha256" "$(cat "$TF_RUN_OUT/plan.sha256" 2>&1)"; fi
if grep "terraform init" "$TFLOG" | grep -q "ssl=/"; then fail "init runs without the node's CA (it reaches the registry)"
else pass "init runs without the node's CA (it reaches the registry)"; fi

tf example plan --temp < /dev/null > /dev/null
if [ "$(cat "$state/plan.tfplan")" = PLAN ] && [ "$(find "$state" -name '*.tfplan' | wc -l)" = 1 ] && grep -q 'terraform plan .*-out=.*plan-' "$TFLOG" \
  && ! grep -q -- '-var-file' "$TFLOG"; then pass "plan --temp leaves the saved plan alone and deletes its own"
else fail "plan --temp leaves the saved plan alone and deletes its own" "$(ls "$state")"; fi

tf example plan --target new < /dev/null > /dev/null
if grep -q 'terraform plan .*-var target_guest=new -target=proxmox_virtual_environment_container.guest\["new"\]' "$TFLOG"; then
  pass "plan --target names the guest to the module and to -target"
else fail "plan --target names the guest to the module and to -target" "$(grep 'terraform plan' "$TFLOG")"; fi
if tf example plan --target nosuch < /dev/null > /dev/null 2>&1; then fail "plan --target of an unknown guest fails" "exit 0"
else pass "plan --target of an unknown guest fails"; fi
tf example plan --target prod < /dev/null > /dev/null
if grep -q 'terraform plan .*-var target_guest=prod -target=proxmox_virtual_environment_vm.disposable\["prod"\]' "$TFLOG"; then
  pass "plan --target of a guest with state names its disposable address"
else fail "plan --target of a guest with state names its disposable address" "$(grep 'terraform plan' "$TFLOG")"; fi
if tf example plan --target parked < /dev/null > /dev/null 2>&1; then fail "plan --target of a guest set down fails" "exit 0"
elif grep -q 'terraform plan' "$TFLOG"; then fail "plan --target of a guest set down fails" "terraform plan ran"
else pass "plan --target of a guest set down fails"; fi
printf '%s\n' 'proxmox_virtual_environment_container.guest["db"]' 'proxmox_virtual_environment_vm.disposable["prod"]' > "$STATE_LIST"
tf example plan < /dev/null > /dev/null
if grep -q 'terraform plan .*-var in_state=\["db","prod"\]' "$TFLOG" && [ "$(tf example state-list < /dev/null)" = "db
prod" ]; then pass "a guest in a disposable resource is in the state"
else fail "a guest in a disposable resource is in the state" "$(grep 'terraform plan' "$TFLOG")"; fi
printf '%s\n' 'proxmox_virtual_environment_container.guest["db"]' 'proxmox_virtual_environment_vm.guest["old"]' > "$STATE_LIST"

sha="$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)"
other="$(printf other | sha256sum | cut -d' ' -f1)"
commit=0123456789abcdef0123456789abcdef01234567
moved=89abcdef0123456789abcdef0123456789abcdef01
# refused <name> <apply's arguments>: the apply fails, nothing is snapshotted or applied, the saved plan stays.
refused() {
  local name="$1"; shift
  if tf example apply "$@" < /dev/null > /dev/null 2>&1; then fail "$name" "exit 0"
  elif grep -q 'terraform apply\|zfs snapshot' "$TFLOG" || [ ! -e "$state/plan.tfplan" ]; then fail "$name" "$(cat "$TFLOG")"
  else pass "$name"; fi
}
refused "apply of a saved plan no run admitted fails" "$sha" "$commit"
if tf example admit "$other" "$commit" < /dev/null > /dev/null 2>&1; then fail "admit of another plan than the saved one fails" "exit 0"
elif [ -e "$state/plan.gated" ]; then fail "admit of another plan than the saved one fails" "plan.gated written"
else pass "admit of another plan than the saved one fails"; fi
tf example admit "$sha" "$commit" < /dev/null > /dev/null
if [ "$(cat "$state/plan.gated")" = "$sha $commit" ] && [ "$(stat -c %a "$state/plan.gated")" = 600 ]; then
  pass "admit records the gated plan's sha256 and the caller's commit next to the state, 0600"
else fail "admit records the gated plan's sha256 and the caller's commit next to the state, 0600" "$(ls -l "$state")"; fi
refused "apply of a plan other than the gated one fails" "$other" "$commit"
refused "apply at another commit of the caller than the plan's fails" "$sha" "$moved"
if tf example apply "$sha" < /dev/null > /dev/null 2>&1 || tf example apply < /dev/null > /dev/null 2>&1; then
  fail "apply needs the plan's sha256 and the caller's commit" "exit 0"
else pass "apply needs the plan's sha256 and the caller's commit"; fi
tf example plan < /dev/null > /dev/null
if [ ! -e "$state/plan.gated" ]; then pass "a new plan withdraws the admission of the one before"
else fail "a new plan withdraws the admission of the one before" "$(cat "$state/plan.gated")"; fi
refused "apply of the new plan, not yet admitted, fails" "$sha" "$commit"
tf example admit "$sha" "$commit" < /dev/null > /dev/null
out="$(tf example apply "$sha" "$commit" < /dev/null)"
snap="$(grep -n 'zfs snapshot rpool/homelab-terraform@tf-apply-example-' "$TFLOG" | cut -d: -f1)"
apply="$(grep -n "terraform apply .*$state/plan.tfplan" "$TFLOG" | cut -d: -f1)"
if [ -n "$snap" ] && [ -n "$apply" ] && [ "$snap" -lt "$apply" ] && [ ! -e "$state/plan.tfplan" ] && [ ! -e "$state/plan.gated" ] \
  && grep -q 'Apply complete' <<< "$out" \
  && grep -q "terraform apply .*| ssl=$root/etc/pve/pve-root-ca.pem token=set" "$TFLOG"; then
  pass "apply snapshots the state dataset, then applies the saved plan, then drops it and its admission"
else fail "apply snapshots the state dataset, then applies the saved plan, then drops it and its admission" "$(cat "$TFLOG")"; fi
if tf example apply "$sha" "$commit" < /dev/null > /dev/null 2>&1; then fail "apply without a saved plan fails" "exit 0"
elif grep -q 'terraform apply' "$TFLOG"; then fail "apply without a saved plan fails" "terraform apply ran"
else pass "apply without a saved plan fails"; fi

out="$(tf example retire < /dev/null)"
if grep -qx 'removed old' <<< "$out" && grep -qx 'removed old' "$TF_RUN_OUT/removed" && ! grep -q gone "$TF_RUN_OUT/removed" \
  && grep -q 'terraform state rm proxmox_virtual_environment_vm.guest\["old"\]' "$TFLOG" && [ "$(grep -c 'terraform state rm' "$TFLOG")" = 1 ] \
  && grep -q 'zfs snapshot rpool/homelab-terraform@tf-retire-example-' "$TFLOG"; then
  pass "retire snapshots, then forgets each retired guest still in the state, and lists it"
else fail "retire snapshots, then forgets each retired guest still in the state, and lists it" "$out / $(cat "$TFLOG")"; fi
echo 'proxmox_virtual_environment_container.guest["db"]' > "$STATE_LIST"
out="$(tf example retire < /dev/null)"
if ! grep -q 'zfs snapshot' "$TFLOG" && ! grep -q 'state rm' "$TFLOG" && [ ! -s "$TF_RUN_OUT/removed" ]; then
  pass "retire with no retired guest in the state changes nothing"
else fail "retire with no retired guest in the state changes nothing" "$(cat "$TFLOG")"; fi

out="$(tf example state-list < /dev/null)"
if [ "$out" = db ] && [ "$(cat "$TF_RUN_OUT/state")" = db ]; then pass "state-list prints the guests in the state"
else fail "state-list prints the guests in the state" "$out"; fi

# retire returns the checksum of the state it leaves; plan --since refuses any other state before it touches the saved plan.
sum() { sha256sum < "$1" | cut -d' ' -f1; }
echo STATE-1 > "$state/terraform.tfstate"
tf example retire < /dev/null > /dev/null
left="$(cat "$TF_RUN_OUT/state.sha256")"
if [ "$left" = "$(sum "$state/terraform.tfstate")" ]; then pass "retire with nothing to forget returns the state's sha256"
else fail "retire with nothing to forget returns the state's sha256" "$left"; fi
printf '%s\n' 'proxmox_virtual_environment_container.guest["db"]' 'proxmox_virtual_environment_vm.guest["old"]' > "$STATE_LIST"
tf example retire < /dev/null > /dev/null
if [ "$(cat "$TF_RUN_OUT/state.sha256")" = "$left" ] && grep -q 'terraform state rm' "$TFLOG"; then
  pass "retire returns the state's sha256 after it forgot a guest"
else fail "retire returns the state's sha256 after it forgot a guest" "$(cat "$TF_RUN_OUT/state.sha256" 2>&1)"; fi
echo 'proxmox_virtual_environment_container.guest["db"]' > "$STATE_LIST"
if tf example plan --since "$left" < /dev/null > /dev/null && grep -q 'terraform plan' "$TFLOG" && [ -e "$state/plan.tfplan" ]; then
  pass "plan --since the state retire left plans"
else fail "plan --since the state retire left plans" "$(cat "$TFLOG")"; fi
sha="$(sum "$state/plan.tfplan")"
tf example admit "$sha" "$commit" < /dev/null > /dev/null
echo STATE-2 > "$state/terraform.tfstate"
if out="$(tf example plan --since "$left" < /dev/null 2>&1)"; then fail "plan --since refuses a state another run changed" "exit 0"
elif grep -q 'terraform plan' "$TFLOG" || [ "$(sum "$state/plan.tfplan")" != "$sha" ] || [ "$(cat "$state/plan.gated")" != "$sha $commit" ] \
  || [ -e "$TF_RUN_OUT/plan.sha256" ] || ! grep -q "the state changed since this run's retire: nothing planned" <<< "$out"; then
  fail "plan --since refuses a state another run changed" "$out"
else pass "plan --since refuses a state another run changed, plans nothing and leaves the saved plan and its admission"; fi
if out="$(tf example plan --since none < /dev/null 2>&1)"; then fail "plan --since none refuses a site that has a state" "exit 0"
elif grep -q 'terraform plan' "$TFLOG"; then fail "plan --since none refuses a site that has a state" "terraform plan ran"
else pass "plan --since none refuses a site that has a state"; fi
rm -f "$state/terraform.tfstate"
tf example retire < /dev/null > /dev/null
if [ "$(cat "$TF_RUN_OUT/state.sha256")" = none ] && tf example plan --since none < /dev/null > /dev/null && grep -q 'terraform plan' "$TFLOG"; then
  pass "with no state file yet retire returns none, and plan --since none plans"
else fail "with no state file yet retire returns none, and plan --since none plans" "$(cat "$TFLOG")"; fi
for bad in latest "${left:0:63}" "$left;x" ""; do
  if tf example plan --since "$bad" < /dev/null > /dev/null 2>&1 || grep -q '^ssh ' "$TFLOG"; then fail "plan --since '$bad' is refused on the runner" "ran"
  else pass "plan --since '$bad' is refused on the runner"; fi
done
: > "$state/terraform.tfstate"

if out="$(LEAK=1 tf example plan < /dev/null 2>&1)"; then fail "the API token in Terraform's output is withheld" "exit 0"
elif grep -rqF "${token#*=}" "$TF_RUN_OUT" <<< "" || grep -qF "${token#*=}" <<< "$out"; then
  fail "the API token in Terraform's output is withheld" "the token left the host"
else pass "the API token in Terraform's output is withheld"; fi

if tf 'ex ample' plan < /dev/null > /dev/null 2>&1 || tf example destroy < /dev/null > /dev/null 2>&1; then
  fail "a bad site or subcommand fails" "exit 0"
else pass "a bad site or subcommand fails"; fi

# Failures on the host: each stops the run, non-zero, before anything after it.
tf example plan < /dev/null > /dev/null
sha="$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)"
tf example admit "$sha" "$commit" < /dev/null > /dev/null
if FAIL_ZFS=1 tf example apply "$sha" "$commit" < /dev/null > /dev/null 2>&1; then fail "a failed snapshot stops the apply" "exit 0"
elif grep -q 'terraform apply' "$TFLOG" || [ ! -e "$state/plan.tfplan" ]; then fail "a failed snapshot stops the apply" "$(cat "$TFLOG")"
else pass "a failed snapshot stops the apply"; fi
# A failed apply fails and says why in the log the summary reads; the plan and its admission are gone, so what is left to
# know the site by is a read-only plan and the state's guests, which both still answer.
if out="$(FAIL_TF=apply tf example apply "$sha" "$commit" < /dev/null 2>&1)"; then fail "a failed apply fails" "exit 0"
elif ! grep -q 'tf-run: terraform apply failed (exit 1)' <<< "$out" || ! grep -qx 'Error: fake apply failure' "$TF_RUN_OUT/log" \
  || ! grep -q 'zfs snapshot' "$TFLOG" || [ -e "$state/plan.tfplan" ] || [ -e "$state/plan.gated" ]; then
  fail "a failed apply fails, says so in its log, and drops the plan and its admission" "$out"
else pass "a failed apply fails, says so in its log, and drops the plan and its admission"; fi
if out="$(tf example plan --temp < /dev/null 2>&1)" && grep -qx 'show PLAN' "$TF_RUN_OUT/plan.txt" && [ -z "$(find "$state" -name '*.tfplan')" ] \
  && ! grep -q 'terraform apply\|zfs snapshot\|state rm' "$TFLOG"; then
  pass "after a failed apply, plan --temp shows what is left to do, saves no plan and changes nothing"
else fail "after a failed apply, plan --temp shows what is left to do, saves no plan and changes nothing" "$out"; fi
if [ "$(tf example state-list < /dev/null)" = db ]; then pass "after a failed apply, state-list names the guests the root-only step goes through"
else fail "after a failed apply, state-list names the guests the root-only step goes through" "$(cat "$TFLOG")"; fi
printf '%s\n' 'proxmox_virtual_environment_container.guest["db"]' 'proxmox_virtual_environment_vm.guest["old"]' > "$STATE_LIST"
if out="$(FAIL_ZFS=1 tf example retire < /dev/null 2>&1)"; then fail "a failed snapshot stops the retire" "exit 0"
elif grep -q 'state rm' "$TFLOG" || grep -q 'removed old' <<< "$out" || [ -s "$TF_RUN_OUT/removed" ]; then
  fail "a failed snapshot stops the retire" "$(cat "$TFLOG")"
else pass "a failed snapshot stops the retire"; fi
if out="$(FAIL_TF=state-rm tf example retire < /dev/null 2>&1)"; then fail "a failed state rm reports no guest removed" "exit 0"
elif grep -q 'removed old' <<< "$out" || [ -s "$TF_RUN_OUT/removed" ]; then fail "a failed state rm reports no guest removed" "$out"
else pass "a failed state rm reports no guest removed"; fi
if out="$(FAIL_TF=plan tf example plan < /dev/null 2>&1)"; then fail "a failed plan fails, saves nothing and says so" "exit 0"
elif [ -e "$TF_RUN_OUT/plan.sha256" ] || [ -e "$state/plan.tfplan" ] || ! grep -q 'terraform plan failed' <<< "$out"; then
  fail "a failed plan fails, saves nothing and says so" "$out"
else pass "a failed plan fails, saves nothing and says so"; fi
for sub in state-list init; do
  if out="$(FAIL_TF="$sub" tf example state-list < /dev/null 2>&1)"; then fail "a failed $sub fails state-list" "exit 0"
  elif ! grep -q "tf-run: terraform ${sub/-/ } failed" <<< "$out"; then fail "a failed $sub fails state-list and says so" "$out"
  else pass "a failed $sub fails state-list and says so"; fi
  if FAIL_TF="$sub" tf example plan < /dev/null > /dev/null 2>&1; then fail "a failed $sub fails the plan" "exit 0"
  elif grep -q 'terraform plan' "$TFLOG"; then fail "a failed $sub fails the plan" "terraform plan ran"
  else pass "a failed $sub fails the plan"; fi
done

# The preview (plan --temp) plans as retire then plan would, on a copy of the state; the real state is never touched.
echo REAL > "$state/terraform.tfstate"
tf example plan --temp < /dev/null > /dev/null
pinit="$(grep -n "terraform init .*-backend-config=path=$wd/preview.tfstate" "$TFLOG" | cut -d: -f1 || true)"
rm_at="$(grep -n 'terraform state rm proxmox_virtual_environment_vm.guest\["old"\]' "$TFLOG" | cut -d: -f1 || true)"
if [ -n "$pinit" ] && [ -n "$rm_at" ] && [ "$pinit" -lt "$rm_at" ] && [ "$(grep -c "terraform init" "$TFLOG")" = 2 ] \
  && grep -q 'terraform plan .*-var in_state=\["db"\]' "$TFLOG" && [ "$(cat "$state/terraform.tfstate")" = REAL ] \
  && [ -z "$(find "$wd" -maxdepth 1 -name 'preview.tfstate*')" ]; then
  pass "plan --temp forgets retired guests on a copy of the state, then plans"
else fail "plan --temp forgets retired guests on a copy of the state, then plans" "$(cat "$TFLOG")"; fi
rm -f "$state/terraform.tfstate"

# The token is checked on the host; one it cannot read withholds the output.
cp "$root/etc/homelab/terraform.env" "$work/env.saved"
echo "PROXMOX_VE_API_TOKEN='not-a-token'" > "$root/etc/homelab/terraform.env"
if out="$(tf example state-list < /dev/null 2>&1)"; then fail "an unreadable token withholds the output" "exit 0"
elif ! grep -q 'withheld' <<< "$out"; then fail "an unreadable token withholds the output" "$out"
else pass "an unreadable token withholds the output"; fi
cp "$work/env.saved" "$root/etc/homelab/terraform.env"

# A guest's name reaches no remote command line unless it is a plain name.
cp "$work/inst/nodes/example.yml" "$work/site.saved"
printf '  - name: "x;y"\n    kind: lxc\n    vmid: 123\n    retired: true\n' >> "$work/inst/nodes/example.yml"
if tf example retire < /dev/null > /dev/null 2>&1; then fail "a retired guest's name that is not plain stops tf-run" "exit 0"
elif grep -q '^ssh ' "$TFLOG"; then fail "a retired guest's name that is not plain stops tf-run" "ssh ran"
else pass "a retired guest's name that is not plain stops tf-run"; fi
cp "$work/site.saved" "$work/inst/nodes/example.yml"

# Before a site's first apply there is no state file: nothing is in the state, and plan, retire and state-list say so.
rm -f "$state/terraform.tfstate"
if out="$(tf example plan --temp < /dev/null 2>&1)" && grep -q 'terraform plan .*-var in_state=\[\]' "$TFLOG"; then
  pass "the first plan of a site, with no state file yet, plans with nothing in the state"
else fail "the first plan of a site, with no state file yet, plans with nothing in the state" "$out"; fi
if out="$(tf example retire < /dev/null 2>&1)" && grep -q 'no retired guest is in the state' <<< "$out"; then
  pass "retire with no state file yet removes nothing"
else fail "retire with no state file yet removes nothing" "$out"; fi
if out="$(tf example state-list < /dev/null 2>&1)" && [ -z "$out" ]; then pass "state-list with no state file yet lists nothing"
else fail "state-list with no state file yet lists nothing" "$out"; fi
: > "$state/terraform.tfstate"

[ "$fails" -eq 0 ] || { echo "$fails failed"; exit 1; }
echo "all passed"
