terraform {
  # Pins: playbooks/group_vars/all/pins.yml (terraform_version, terraform_bpg_proxmox_version).
  required_version = "1.17.2"

  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "0.123.1"
    }
  }

  # The state path is given at init (-backend-config=path=...); CI inits with -backend=false.
  backend "local" {}
}
