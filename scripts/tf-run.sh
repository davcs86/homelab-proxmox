#!/usr/bin/env bash
# tf-run.sh <site> plan [--target <guest>] [--temp] | apply <plan sha256> | retire | state-list, on the runner: Terraform as root on the
# site's Terraform host (host, or a cluster's state_host) over SSH as homelab. Variables on stdin (plan) reach the host only
# in a 0600 file it removes on exit. Needs PLATFORM_INSTANCE_DIR, TF_RUN_ADDRESSES ({host: address}) and TF_RUN_OUT.
set -euo pipefail

WORK_ROOT=/var/lib/homelab/tf-work
STATE_ROOT=/var/lib/homelab/terraform
ENV_FILE=/etc/homelab/terraform.env
CA=/etc/pve/pve-root-ca.pem
LXC=proxmox_virtual_environment_container
VM=proxmox_virtual_environment_vm

usage() { echo "usage: tf-run.sh <site> plan [--target <guest>] [--temp] | apply <plan sha256> | retire | state-list" >&2; exit 2; }

# ---- On the host, as root: $1 is the unpacked bundle; stdout is a tar of the outputs (log, rc and the command's files).
snapshot() {
  local ds
  ds="$(zfs list -H -o name,mountpoint "$STATE_ROOT" | awk -F'\t' -v mp="$STATE_ROOT" '$2 == mp { print $1 }')"
  [ -n "$ds" ] || { echo "$STATE_ROOT is not its own ZFS dataset: no snapshot, nothing changed"; exit 1; }
  zfs snapshot "$ds@tf-$1-$site-$(date -u +%Y%m%dT%H%M%SZ)"
  echo "snapshot taken: $ds@tf-$1-$site"
}

guests_in_state() {
  terraform state list | sed -n "s/^\($LXC\|$VM\)\.guest\[\"\([^\"]*\)\"\]\$/\2/p"
}

body() {
  [ -d "$WORK_ROOT" ] && [ -d "$STATE_ROOT" ] || { echo "no $WORK_ROOT or $STATE_ROOT: converge proxmox-host first"; exit 1; }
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
  terraform init -input=false -no-color -reconfigure -backend-config="path=$state/terraform.tfstate" -lockfile=readonly
  case "$cmd" in
    plan)
      local target="" type="" temp="" names list planfile
      while [ "$#" -gt 0 ]; do
        case "$1" in
          --target) target="$2" type="$3"; shift 3 ;;
          --temp) temp=1; shift ;;
          *) exit 2 ;;
        esac
      done
      names="$(guests_in_state)"
      list="[$(printf '%s\n' "$names" | sed '/^$/d; s/.*/"&"/' | paste -sd, -)]"
      planfile="$state/plan.tfplan"
      if [ -n "$temp" ]; then planfile="$(mktemp "$state/plan-XXXXXX.tfplan")"; else rm -f "$planfile"; fi
      local args=(-input=false -no-color -out="$planfile" -var "site_file=site.yml" -var "in_state=$list")
      [ -z "$target" ] || args+=(-var "target_guest=$target" "-target=$type.guest[\"$target\"]")
      [ ! -f vars.json ] || args+=(-var-file=vars.json)
      SSL_CERT_FILE="$CA" terraform plan "${args[@]}"
      terraform show -no-color "$planfile" | tee "$out/plan.txt"
      terraform show -json "$planfile" > "$out/plan.json"
      sha256sum < "$planfile" | cut -d' ' -f1 > "$out/plan.sha256"
      [ -z "$temp" ] || rm -f "$planfile"
      ;;
    apply)
      [ -f "$state/plan.tfplan" ] || { echo "no saved plan: the plan job writes it"; exit 1; }
      [ "$(sha256sum < "$state/plan.tfplan" | cut -d' ' -f1)" = "$1" ] \
        || { echo "the saved plan is not the one this run's plan job gated: nothing applied"; exit 1; }
      snapshot apply
      local rc=0
      SSL_CERT_FILE="$CA" terraform apply -input=false -no-color "$state/plan.tfplan" || rc=$?
      rm -f "$state/plan.tfplan"
      exit "$rc"
      ;;
    retire)
      local addrs=() a g
      : > "$out/removed"
      while read -r a; do
        for g in "$@"; do
          if [ "$a" = "$LXC.guest[\"$g\"]" ] || [ "$a" = "$VM.guest[\"$g\"]" ]; then addrs+=("$a"); fi
        done
      done < <(terraform state list)
      if [ "${#addrs[@]}" -eq 0 ]; then echo "no retired guest is in the state"; exit 0; fi
      snapshot retire
      for a in "${addrs[@]}"; do
        terraform state rm "$a"
        g="${a#*\[\"}"
        echo "removed ${g%\"\]}" | tee -a "$out/removed"
      done
      ;;
    state-list)
      guests_in_state | tee "$out/state"
      ;;
    *) exit 2 ;;
  esac
}

on_host() {
  bundle="$1" site="$2" cmd="$3"
  shift 3
  work="$WORK_ROOT/$site" state="$STATE_ROOT/$site"
  out="$(mktemp -d)"
  trap 'rm -rf -- "$bundle" "$out"; rm -f -- "$work/vars.json" "$state"/plan-*.tfplan' EXIT
  local rc=0 tok
  (body "$@") > "$out/log" 2>&1 || rc=$?
  # shellcheck source=/dev/null
  tok="$( (. "$ENV_FILE" && printf '%s' "${PROXMOX_VE_API_TOKEN#*=}") 2>/dev/null || true)"
  if [ -n "$tok" ] && grep -rqF -e "$tok" "$out"; then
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

remote_args=()
case "$cmd" in
  plan)
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --target)
          [[ "${2:-}" =~ ^[a-z0-9][a-z0-9-]*$ ]] || usage
          type="$(query "x = g.get(sys.argv[2]) or sys.exit(sys.argv[2] + ' is not a guest of the site'); \
(x.get('retired') or 'unmanaged_reason' in x) and sys.exit(sys.argv[2] + ' is retired or unmanaged'); \
print('$LXC' if x['kind'] == 'lxc' else '$VM')" "$2")"
          remote_args+=(--target "$2" "$type")
          shift 2
          ;;
        --temp) remote_args+=(--temp); shift ;;
        *) usage ;;
      esac
    done
    ;;
  apply)
    [ "$#" -eq 1 ] && [[ "$1" =~ ^[0-9a-f]{64}$ ]] || usage
    remote_args=("$1")
    ;;
  state-list) [ "$#" -eq 0 ] || usage ;;
  retire)
    [ "$#" -eq 0 ] || usage
    read -ra remote_args <<< "$(query "print(' '.join(n for n, x in g.items() if x.get('retired')))")"
    ;;
  *) usage ;;
esac
host="$(query "print(s['host'] if s['kind'] == 'standalone' else s['state_host'])")"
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
