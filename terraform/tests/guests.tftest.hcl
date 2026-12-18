# A mock provider cannot import: each run that plans an import overrides the guest resources.
mock_provider "proxmox" {}

variables {
  site_file = "tests/fixtures/lifecycle.yml"
}

run "adopted_emits_import" {
  command = plan

  variables {
    site_file = "../examples/instance-home/nodes/example.yml"
    in_state  = ["app"]
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = local.imports == { db = "pve/101", backup = "pve/105", app-staging = "pve/110" }
    error_message = "imports: ${jsonencode(local.imports)}"
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_container.guest)) == sort(["db"])
    error_message = "LXCs: ${jsonencode(keys(proxmox_virtual_environment_container.guest))}"
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_vm.guest)) == sort(["app", "app-staging", "backup"])
    error_message = "VMs: ${jsonencode(keys(proxmox_virtual_environment_vm.guest))}"
  }

  assert {
    condition     = output.guests["db"] == { vmid = 101, kind = "lxc", member = "pve" }
    error_message = "guests: ${jsonencode(output.guests)}"
  }

  assert {
    condition     = output.waiting == sort(["scratch"])
    error_message = "waiting: ${jsonencode(output.waiting)}"
  }
}

run "deleted_entry_present" {
  command = plan

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = contains(keys(proxmox_virtual_environment_vm.guest), "app")
    error_message = "app is not a key before its entry is deleted"
  }
}

run "deleted_entry_drops_key" {
  command = plan

  variables {
    site_file = "tests/fixtures/deleted.yml"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  assert {
    condition     = !contains(keys(proxmox_virtual_environment_vm.guest), "app") && !contains(keys(local.imports), "app")
    error_message = "app is still a key: ${jsonencode(keys(proxmox_virtual_environment_vm.guest))}"
  }

  assert {
    condition     = !contains(output.waiting, "app") && !contains(keys(output.guests), "app")
    error_message = "app is still listed"
  }
}

run "retired_excluded" {
  command = plan

  variables {
    in_state = ["old"]
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = !contains(keys(proxmox_virtual_environment_vm.guest), "old") && !contains(keys(local.imports), "old")
    error_message = "the retired guest is managed"
  }

  assert {
    condition     = !contains(output.waiting, "old")
    error_message = "the retired guest is waiting"
  }
}

run "unmanaged_excluded" {
  command = plan

  variables {
    target_guest = "legacy"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = !contains(keys(proxmox_virtual_environment_vm.guest), "legacy") && !contains(keys(local.imports), "legacy")
    error_message = "the unmanaged guest is managed"
  }

  assert {
    condition     = !contains(output.waiting, "legacy")
    error_message = "the unmanaged guest is waiting"
  }
}

run "new_guests_skipped" {
  command = plan

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_container.guest)) == sort(["db"]) && sort(keys(proxmox_virtual_environment_vm.guest)) == sort(["app"])
    error_message = "managed: ${jsonencode(keys(output.guests))}"
  }

  assert {
    condition     = output.waiting == sort(["cache", "web"])
    error_message = "waiting: ${jsonencode(output.waiting)}"
  }
}

run "in_state_kept" {
  command = plan

  variables {
    in_state = ["cache", "db"]
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_container.guest)) == sort(["cache", "db"]) && sort(keys(local.imports)) == sort(["app"])
    error_message = "in state: ${jsonencode(keys(output.guests))}, imports ${jsonencode(local.imports)}"
  }

  assert {
    condition     = output.waiting == sort(["web"])
    error_message = "waiting: ${jsonencode(output.waiting)}"
  }
}

run "target_creates_one" {
  command = plan

  variables {
    target_guest = "web"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest["app"]
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_vm.guest)) == sort(["app", "web"]) && sort(keys(proxmox_virtual_environment_container.guest)) == sort(["db"])
    error_message = "managed: ${jsonencode(keys(output.guests))}"
  }

  assert {
    condition     = output.waiting == sort(["cache"])
    error_message = "waiting: ${jsonencode(output.waiting)}"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["web"].clone[0].vm_id == 9000
    error_message = "web is not cloned from tpl-debian13"
  }

  assert {
    condition = (
      proxmox_virtual_environment_vm.guest["web"].initialization[0].user_data_file_id == "local:snippets/homelab-nouser.yaml" &&
      proxmox_virtual_environment_vm.guest["web"].initialization[0].vendor_data_file_id == "local:snippets/homelab-vendor.yaml"
    )
    error_message = "web's cloud-init is not the no-user and vendor snippets"
  }
}

run "target_creates_lxc" {
  command = plan

  variables {
    target_guest = "cache"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest["db"]
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest
  }

  assert {
    condition     = sort(keys(proxmox_virtual_environment_container.guest)) == sort(["cache", "db"]) && output.waiting == sort(["web"])
    error_message = "managed: ${jsonencode(keys(output.guests))}, waiting ${jsonencode(output.waiting)}"
  }

  assert {
    condition     = proxmox_virtual_environment_container.guest["cache"].operating_system[0].template_file_id == "local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst"
    error_message = "cache is not created from its vztmpl image"
  }
  assert {
    condition     = proxmox_virtual_environment_container.guest["cache"].operating_system[0].type == "debian"
    error_message = "a container made from a template is typed debian, so Proxmox writes its network and hostname (the provider's default is unmanaged)"
  }
}

run "cluster_member_create" {
  state_key = "cluster"

  variables {
    site_file    = "tests/fixtures/cluster.yml"
    target_guest = "web"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["web"].node_name == "pve-a"
    error_message = "web is not created on its member"
  }
}

run "cluster_member_ignored" {
  command   = plan
  state_key = "cluster"

  variables {
    site_file = "tests/fixtures/cluster-moved.yml"
    in_state  = ["web"]
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["web"].node_name == "pve-a" && output.guests["web"].member == "pve-b"
    error_message = "the member change reaches node_name: ${proxmox_virtual_environment_vm.guest["web"].node_name}"
  }
}

run "reboot_flag_left_unset" {
  command = plan

  variables {
    target_guest = "web"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest["app"]
  }

  assert {
    condition     = alltrue([for g in proxmox_virtual_environment_vm.guest : g.reboot_after_update == null])
    error_message = "reboot_after_update is set in the module; it must stay unset so the provider's default applies"
  }
}

run "options_reach_the_resources" {
  command = plan

  variables {
    target_guest = "web"
    in_state     = ["cache"]
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest["db"]
  }

  override_resource {
    target = proxmox_virtual_environment_vm.guest["app"]
  }

  assert {
    condition = (
      proxmox_virtual_environment_vm.guest["web"].agent[0].enabled == true &&
      proxmox_virtual_environment_vm.guest["web"].cpu[0].type == "host" &&
      proxmox_virtual_environment_vm.guest["web"].cpu[0].sockets == 2 &&
      proxmox_virtual_environment_vm.guest["web"].cpu[0].numa == true &&
      proxmox_virtual_environment_vm.guest["web"].memory[0].floating == 512 &&
      proxmox_virtual_environment_vm.guest["web"].scsi_hardware == "virtio-scsi-single" &&
      proxmox_virtual_environment_vm.guest["web"].operating_system[0].type == "l26" &&
      proxmox_virtual_environment_vm.guest["web"].serial_device[0].device == "socket" &&
      proxmox_virtual_environment_vm.guest["web"].vga[0].type == "serial0"
    )
    error_message = "web's options do not reach the VM"
  }

  assert {
    condition = (
      proxmox_virtual_environment_container.guest["cache"].unprivileged == true &&
      proxmox_virtual_environment_container.guest["cache"].memory[0].swap == 256 &&
      proxmox_virtual_environment_container.guest["db"].unprivileged == true &&
      proxmox_virtual_environment_container.guest["db"].memory[0].swap == 512 &&
      proxmox_virtual_environment_container.guest["db"].cpu[0].limit == 2 &&
      proxmox_virtual_environment_container.guest["cache"].cpu[0].limit == null
    )
    error_message = "the LXCs' options do not reach the containers"
  }

  assert {
    condition = (
      proxmox_virtual_environment_vm.guest["app"].scsi_hardware == null &&
      length(proxmox_virtual_environment_vm.guest["app"].agent) == 0 &&
      length(proxmox_virtual_environment_vm.guest["app"].operating_system) == 0 &&
      length(proxmox_virtual_environment_vm.guest["app"].serial_device) == 0 &&
      proxmox_virtual_environment_vm.guest["app"].cpu[0].type == null &&
      proxmox_virtual_environment_vm.guest["app"].cpu[0].sockets == null &&
      proxmox_virtual_environment_vm.guest["app"].cpu[0].numa == null &&
      proxmox_virtual_environment_vm.guest["app"].memory[0].floating == null
    )
    error_message = "an option the site file leaves out is set on app"
  }
}

run "lxc_without_unprivileged_refused" {
  command = plan

  variables {
    site_file = "tests/fixtures/lxc-no-unprivileged.yml"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  expect_failures = [proxmox_virtual_environment_container.guest]
}

run "lxc_host_path_volume_refused" {
  command = plan

  variables {
    site_file = "tests/fixtures/lxc-host-path.yml"
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  expect_failures = [proxmox_virtual_environment_container.guest]
}

run "node_name_from_node" {
  command   = plan
  state_key = "node-name"

  variables {
    site_file = "tests/fixtures/node-name.yml"
    in_state  = ["app"]
  }

  override_resource {
    target = proxmox_virtual_environment_container.guest
  }

  assert {
    condition     = local.imports == { db = "pve01/101" }
    error_message = "imports: ${jsonencode(local.imports)}"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["app"].node_name == "pve01"
    error_message = "node_name: ${proxmox_virtual_environment_vm.guest["app"].node_name}"
  }
}

run "node_defaults_to_host" {
  command   = plan
  state_key = "node-default"

  variables {
    in_state = ["db", "app"]
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["app"].node_name == "pve" && proxmox_virtual_environment_container.guest["db"].node_name == "pve"
    error_message = "node_name: ${proxmox_virtual_environment_vm.guest["app"].node_name}"
  }
}

run "up_waits_for_add_guest" {
  command   = plan
  state_key = "updown-new"

  variables {
    site_file = "tests/fixtures/updown.yml"
  }

  assert {
    condition     = output.waiting == sort(["prod", "tmp", "web"]) && length(output.guests) == 0 && length(output.down) == 0
    error_message = "waiting: ${jsonencode(output.waiting)}, down: ${jsonencode(output.down)}"
  }
}

run "up_is_created_in_the_disposable_resources" {
  command   = apply
  state_key = "updown"

  variables {
    site_file = "tests/fixtures/updown.yml"
    in_state  = ["prod", "tmp"]
  }

  assert {
    condition = (
      sort(keys(proxmox_virtual_environment_vm.disposable)) == sort(["prod"]) &&
      sort(keys(proxmox_virtual_environment_container.disposable)) == sort(["tmp"]) &&
      length(proxmox_virtual_environment_vm.guest) == 0 && length(proxmox_virtual_environment_container.guest) == 0
    )
    error_message = "managed: ${jsonencode(keys(output.guests))}"
  }

  assert {
    condition     = output.waiting == sort(["web"]) && proxmox_virtual_environment_vm.disposable["prod"].clone[0].vm_id == 9000
    error_message = "waiting: ${jsonencode(output.waiting)}"
  }
}

run "down_destroys_only_disposable" {
  command   = plan
  state_key = "updown"

  variables {
    site_file = "tests/fixtures/updown-down.yml"
    in_state  = ["prod", "tmp"]
  }

  assert {
    condition     = length(proxmox_virtual_environment_vm.disposable) == 0 && length(proxmox_virtual_environment_container.disposable) == 0
    error_message = "a guest set down is still an instance"
  }

  assert {
    condition     = output.down == sort(["prod", "tmp"]) && output.waiting == sort(["web"]) && length(output.guests) == 0
    error_message = "down: ${jsonencode(output.down)}, waiting: ${jsonencode(output.waiting)}"
  }
}

run "contained_guests_get_their_mac_and_resolver" {
  command = plan

  variables {
    site_file = "tests/fixtures/contained.yml"
    in_state  = ["llm", "agent"]
  }

  assert {
    condition     = proxmox_virtual_environment_container.guest["llm"].network_interface[0].mac_address == "02:00:00:00:01:50"
    error_message = "the LXC's MAC: ${jsonencode(proxmox_virtual_environment_container.guest["llm"].network_interface)}"
  }

  assert {
    condition     = proxmox_virtual_environment_container.guest["llm"].initialization[0].dns[0].servers == tolist(["192.0.2.1"])
    error_message = "the LXC's resolver: ${jsonencode(proxmox_virtual_environment_container.guest["llm"].initialization)}"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["agent"].network_device[0].mac_address == "02:00:00:00:01:51"
    error_message = "the VM's MAC: ${jsonencode(proxmox_virtual_environment_vm.guest["agent"].network_device)}"
  }

  assert {
    condition     = proxmox_virtual_environment_vm.guest["agent"].initialization[0].dns[0].servers == tolist(["192.0.2.1"])
    error_message = "the VM's resolver: ${jsonencode(proxmox_virtual_environment_vm.guest["agent"].initialization)}"
  }
}
