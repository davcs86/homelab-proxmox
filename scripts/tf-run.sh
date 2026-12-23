#!/usr/bin/env bash
# tf-run.sh <site> plan [--target <guest>] [--temp] [--since <state>] | admit|apply <plan sha256> <commit> | retire | state-list,
# on the runner: Terraform as root on the site's Terraform host (host, or a cluster's state_host) over SSH as homelab.
# Variables on stdin (plan) reach the host only in a 0600 file it removes on exit; --temp plans as retire then plan would, on
# a copy of the state. apply applies only the saved plan a run admitted, at that run's caller commit. retire returns the
# state's SHA-256 (none before a first apply) in state.sha256; plan --since refuses any other state.
# Needs PLATFORM_INSTANCE_DIR, TF_RUN_ADDRESSES ({host: address}) and TF_RUN_OUT.
set -euo pipefail

WORK_ROOT=/var/lib/homelab/tf-work
STATE_ROOT=/var/lib/homelab/terraform
ENV_FILE=/etc/homelab/terraform.env
CA=/etc/pve/pve-root-ca.pem
LXC=proxmox_virtual_environment_container
VM=proxmox_virtual_environment_vm

usage() {
  echo "usage: tf-run.sh <site> plan [--target <guest>] [--temp] [--since <state>] | admit|apply <plan sha256> <commit> | retire | state-list" >&2
  exit 2
}

# ---- On the host, as root: $1 is the unpacked bundle; stdout is a tar of the outputs (log, rc and the command's files).
NAME='^[a-z0-9][a-z0-9-]*$'
fail() { echo "tf-run: $*" >&2; exit 1; }  # stderr: a failure inside $(...) still reaches the log

snapshot() {
  local ds
  ds="$(zfs list -H -o name,mountpoint "$STATE_ROOT" | awk -F'\t' -v mp="$STATE_ROOT" '$2 == mp { print $1 }')" || ds=""
  [ -n "$ds" ] || fail "$STATE_ROOT is not its own ZFS dataset: no snapshot, nothing changed"
  zfs snapshot "$ds@tf-$1-$site-$(date -u +%Y%m%dT%H%M%SZ)" || fail "the snapshot of $ds failed: nothing changed"
  echo "snapshot taken: $ds@tf-$1-$site"
}

init() {
  terraform init -input=false -no-color -reconfigure -backend-config="path=$1" -lockfile=readonly || fail "terraform init failed"
}

# Before a site's first apply there is no state file, and terraform state list fails without one: nothing is in the state.
listing() {
  [ -f "$state/terraform.tfstate" ] || return 0
  terraform state list || fail "terraform state list failed"
}

state_sum() {
  if [ -f "$state/terraform.tfstate" ]; then sha256sum < "$state/terraform.tfstate" | cut -d' ' -f1; else echo none; fi
}

names() {
  sed -n "s/^\($LXC\|$VM\)\.\(guest\|disposable\)\[\"\([^\"]*\)\"\]\$/\3/p"
}

body() {
  { [ -d "$WORK_ROOT" ] && [ -d "$STATE_ROOT" ]; } || fail "no $WORK_ROOT or $STATE_ROOT: converge proxmox-host first"
  install -d -m 0700 "$work" "$state"
  find "$work" -mindepth 1 -maxdepth 1 ! -name .terraform -exec rm -rf -- {} +
  cp -- "$bundle"/module/*.tf "$bundle/module/.terraform.lock.hcl" "$work/"
  cp -- "$bundle/site.yml" "$work/site.yml"
  if [ -s "$bundle/vars.json" ]; then install -m 0600 "$bundle/vars.json" "$work/vars.json"; fi
  cd "$work"
  set -a
  # shellcheck source=/dev/null
  . "$ENV_FILE"
  set +a
  export TF_IN_AUTOMATION=1 TF_INPUT=0 CHECKPOINT_DISABLE=1
  init "$state/terraform.tfstate"
  local all a g
  case "$cmd" in
    plan)
      local target="" type="" block="" temp="" since="" forget=() list planfile
      while [ "$#" -gt 0 ]; do
        case "$1" in
          --target) target="$2" type="$3" block="$4"; shift 4 ;;
          --temp) temp=1; shift ;;
          --since) since="$2"; shift 2 ;;
          --forget) forget+=("$2"); shift 2 ;;
          *) fail "unknown plan option $1" ;;
        esac
      done
      [ -z "$since" ] || [ "$(state_sum)" = "$since" ] || fail "the state changed since this run's retire: nothing planned; run it again"
      all="$(listing)"
      if [ -n "$temp" ] && [ "${#forget[@]}" -gt 0 ] && [ -f "$state/terraform.tfstate" ]; then
        # The preview plans as retire then plan would: on a copy of the state, never the state itself.
        cp -- "$state/terraform.tfstate" "$work/preview.tfstate"
        init "$work/preview.tfstate"
        for g in "${forget[@]}"; do
          for a in "$LXC.guest[\"$g\"]" "$VM.guest[\"$g\"]"; do
            if grep -qxF -- "$a" <<< "$all"; then
              terraform state rm "$a" || fail "terraform state rm $a on the preview's copy failed"
              all="$(grep -vxF -- "$a" <<< "$all" || true)"
            fi
          done
        done
      fi
      list="[$(names <<< "$all" | sed 's/.*/"&"/' | paste -sd, -)]"
      planfile="$state/plan.tfplan"
      if [ -n "$temp" ]; then planfile="$(mktemp "$state/plan-XXXXXX.tfplan")"; else rm -f "$planfile" "$state/plan.gated"; fi
      local args=(-input=false -no-color -out="$planfile" -var "site_file=site.yml" -var "in_state=$list")
      [ -z "$target" ] || args+=(-var "target_guest=$target" "-target=$type.${block}[\"$target\"]")
      [ ! -f vars.json ] || args+=(-var-file=vars.json)
      SSL_CERT_FILE="$CA" terraform plan "${args[@]}" || { rm -f "$planfile"; fail "terraform plan failed: no plan saved"; }
      terraform show -no-color "$planfile" > "$out/plan.txt" || { rm -f "$planfile"; fail "terraform show failed: no plan saved"; }
      cat "$out/plan.txt"
      terraform show -json "$planfile" > "$out/plan.json" || { rm -f "$planfile"; fail "terraform show -json failed: no plan saved"; }
      sha256sum < "$planfile" | cut -d' ' -f1 > "$out/plan.sha256"
      [ -z "$temp" ] || rm -f "$planfile"
      ;;
    admit)
      [ -f "$state/plan.tfplan" ] || fail "no saved plan: the plan job writes it"
      [ "$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)" = "$1" ] || fail "the saved plan is not the one this run gated: nothing admitted"
      (umask 077 && printf '%s %s\n' "$1" "$2" > "$state/plan.gated") || fail "the admission was not written"
      echo "admitted for an apply run: the plan $1, at the caller's commit $2"
      ;;
    apply)
      [ -f "$state/plan.tfplan" ] || fail "no saved plan: a run without plan_sha256 plans, gates and saves one"
      [ "$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)" = "$1" ] || fail "the saved plan is not the one named: nothing applied"
      [ -f "$state/plan.gated" ] || fail "the saved plan passed no gate: nothing applied"
      [ "$(cat "$state/plan.gated")" = "$1 $2" ] \
        || fail "the saved plan was admitted at another commit of the caller than this run's: nothing applied; plan again"
      snapshot apply
      local rc=0
      SSL_CERT_FILE="$CA" terraform apply -input=false -no-color "$state/plan.tfplan" || rc=$?
      rm -f "$state/plan.tfplan" "$state/plan.gated"
      [ "$rc" -eq 0 ] || fail "terraform apply failed (exit $rc)"
      ;;
    retire)
      local addrs=()
      : > "$out/removed"
      all="$(listing)"
      for g in "$@"; do
        for a in "$LXC.guest[\"$g\"]" "$VM.guest[\"$g\"]"; do
          if grep -qxF -- "$a" <<< "$all"; then addrs+=("$a"); fi
        done
      done
      if [ "${#addrs[@]}" -eq 0 ]; then echo "no retired guest is in the state"; state_sum > "$out/state.sha256"; return 0; fi
      snapshot retire
      for a in "${addrs[@]}"; do
        terraform state rm "$a" || fail "terraform state rm $a failed: it stays in the state"
        g="${a#*\[\"}"
        echo "removed ${g%\"\]}" | tee -a "$out/removed"
      done
      state_sum > "$out/state.sha256"
      ;;
    state-list)
      all="$(listing)"
      names <<< "$all" | tee "$out/state"
      ;;
    *) fail "unknown subcommand $cmd" ;;
  esac
}

on_host() {
  bundle="$1" site="$2" cmd="$3"
  shift 3
  [[ "$site" =~ $NAME ]] || exit 2
  local g
  for g in "$@"; do [[ "$g" =~ ^(--[a-z]+|[a-z0-9][a-z0-9-]*|$LXC|$VM|[0-9a-f]{64})$ ]] || exit 2; done
  work="$WORK_ROOT/$site" state="$STATE_ROOT/$site"
  out="$(mktemp -d)"
  trap 'rm -rf -- "$bundle" "$out"; rm -f -- "$work/vars.json" "$work"/preview.tfstate* "$state"/plan-*.tfplan' EXIT
  local rc tok
  set +e
  (set -e; body "$@") > "$out/log" 2>&1
  rc=$?
  set -e
  # shellcheck source=/dev/null
  tok="$( (. "$ENV_FILE" && printf '%s' "$PROXMOX_VE_API_TOKEN") 2>/dev/null)" || tok=""
  if [[ ! "$tok" =~ ^[^@=!]+@[^@=!]+![^@=!]+=(.{8,})$ ]]; then
    find "$out" -mindepth 1 -delete
    echo "the API token in $ENV_FILE could not be read: the output is withheld" > "$out/log"
    rc=1
  elif grep -rqF -e "${BASH_REMATCH[1]}" "$out"; then
    find "$out" -mindepth 1 -delete
    echo "the API token appeared in Terraform's output: the output is withheld" > "$out/log"
    rc=1
  fi
  echo "$rc" > "$out/rc"
  tar -c -C "$out" .
}

if [ "${1:-}" = --on-host ]; then
  shift
  on_host "$@"
  exit 0
fi

# ---- On the runner
[ "$#" -ge 2 ] || usage
site="$1" cmd="$2"
shift 2
[[ "$site" =~ ^[a-z0-9][a-z0-9-]*$ ]] || { echo "site is not a plain name" >&2; exit 2; }
inst="${PLATFORM_INSTANCE_DIR:?}" out_dir="${TF_RUN_OUT:?}" addresses="${TF_RUN_ADDRESSES:?}"
site_file="$inst/nodes/$site.yml"
[ -f "$site_file" ] || { echo "no nodes/$site.yml in the instance" >&2; exit 2; }
query() { python3 -c "import sys, yaml; s = yaml.safe_load(open(sys.argv[1])); g = {x['name']: x for x in s.get('guests') or []}; $1" "$site_file" "${@:2}"; }
query "import re; [sys.exit('tf-run: a guest name in the site file is not plain: nothing ran') for n in g
  if not isinstance(n, str) or not re.fullmatch('[a-z0-9][a-z0-9-]*', n)]"

remote_args=()
case "$cmd" in
  plan)
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --target)
          [[ "${2:-}" =~ ^[a-z0-9][a-z0-9-]*$ ]] || usage
          type="$(query "x = g.get(sys.argv[2]) or sys.exit(sys.argv[2] + ' is not a guest of the site'); \
(x.get('retired') or 'unmanaged_reason' in x) and sys.exit(sys.argv[2] + ' is retired or unmanaged'); \
x.get('state') == 'down' and sys.exit(sys.argv[2] + ' is set down (state: down)'); \
print('$LXC' if x['kind'] == 'lxc' else '$VM', 'disposable' if 'state' in x else 'guest')" "$2")"
          read -r -a address <<< "$type"  # two words: the resource type and its block
          remote_args+=(--target "$2" "${address[@]}")
          shift 2
          ;;
        --since)
          [[ "${2:-}" =~ ^([0-9a-f]{64}|none)$ ]] || usage
          remote_args+=(--since "$2")
          shift 2
          ;;
        --temp)
          remote_args+=(--temp)
          for g in $(query "print(' '.join(n for n, x in g.items() if x.get('retired')))"); do remote_args+=(--forget "$g"); done
          shift
          ;;
        *) usage ;;
      esac
    done
    ;;
  admit | apply)
    { [ "$#" -eq 2 ] && [[ "$1" =~ ^[0-9a-f]{64}$ ]] && [[ "$2" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; } || usage
    remote_args=("$1" "$2")
    ;;
  state-list) [ "$#" -eq 0 ] || usage ;;
  retire)
    [ "$#" -eq 0 ] || usage
    read -ra remote_args <<< "$(query "print(' '.join(n for n, x in g.items() if x.get('retired')))")"
    ;;
  *) usage ;;
esac
host="$(query "print(s['host'] if s['kind'] == 'standalone' else s['state_host'])")"
for g in "$host" "${remote_args[@]}"; do
  [[ "$g" =~ ^(--[a-z]+|[a-z0-9][a-z0-9-]*|$LXC|$VM|[0-9a-f]{64})$ ]] || { echo "tf-run: a name in the site file is not plain: nothing ran" >&2; exit 2; }
done
ip="$(python3 -c "import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ''))" "$addresses" "$host")"
[ -n "$ip" ] || { echo "no address for $host" >&2; exit 2; }

stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/module"
module="$(dirname "${BASH_SOURCE[0]}")/../terraform"
cp -- "$module"/*.tf "$module/.terraform.lock.hcl" "$stage/module/"
cp -- "$site_file" "$stage/site.yml"
cp -- "${BASH_SOURCE[0]}" "$stage/tf-run.sh"
if [ "$cmd" = plan ] && [ ! -t 0 ]; then (umask 077 && cat > "$stage/vars.json"); fi
rm -rf -- "$out_dir"
mkdir -p -- "$out_dir"

# shellcheck disable=SC2016  # expands on the host
remote='umask 077 && t="$(mktemp -d)" && tar -x --no-same-owner -C "$t" && exec bash "$t/tf-run.sh" --on-host "$t" "$@"'
set +e
tar -c -C "$stage" . | ssh -o BatchMode=yes -o HostKeyAlias="$host" -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$inst/inventory/known_hosts" "homelab@$ip" "sudo bash -c '$remote' tf-run $site $cmd ${remote_args[*]}" \
  | tar -x -C "$out_dir"
set -e
[ -f "$out_dir/rc" ] || { echo "tf-run: no result from $host" >&2; exit 1; }
cat "$out_dir/log"
exit "$(cat "$out_dir/rc")"
