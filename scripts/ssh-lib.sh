# shellcheck shell=bash
# ssh-lib.sh: sourced by the workflow steps that reach a Proxmox host. The address of a host comes from $SSH_ADDRESSES,
# a JSON object of name: address (default the job's addresses.json); its key from the instance's known_hosts.
plain() {
  [[ "$1" =~ ^(lxc|vm)$ && "$2" =~ ^[0-9]+$ && "$3" =~ ^[a-z0-9][a-z0-9-]*$ ]] \
    || { echo "where.txt holds a kind, vmid or node that is not plain"; exit 1; }
}
ssh_to() {
  local h="$1"; shift
  ssh -o HostKeyAlias="$h" -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$PLATFORM_INSTANCE_DIR/inventory/known_hosts" \
    "homelab@$(jq -r --arg h "$h" '.[$h]' "${SSH_ADDRESSES:-$RUNNER_TEMP/addresses.json}")" "$@"
}
