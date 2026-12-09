resource "proxmox_virtual_environment_vm" "guest" {
  for_each = { for n, g in local.managed : n => g if g.kind == "vm" }

  node_name     = local.node[each.key]
  vm_id         = each.value.vmid
  name          = each.key
  tags          = sort(each.value.tags)
  scsi_hardware = try(each.value.options.scsihw, null)

  dynamic "clone" {
    for_each = each.value.template == null ? [] : [local.template_vmid[each.value.template]]
    content {
      vm_id        = clone.value
      datastore_id = try(each.value.disks[0].storage, null)
    }
  }

  dynamic "cpu" {
    for_each = each.value.cores == null && !can(each.value.options.cpu) ? [] : [1]
    content {
      cores = each.value.cores
      type  = try(each.value.options.cpu, null)
    }
  }

  dynamic "agent" {
    for_each = can(each.value.options.agent) ? [each.value.options.agent] : []
    content {
      enabled = agent.value
    }
  }

  dynamic "operating_system" {
    for_each = can(each.value.options.ostype) ? [each.value.options.ostype] : []
    content {
      type = operating_system.value
    }
  }

  dynamic "serial_device" {
    for_each = can(each.value.options.serial0) ? [each.value.options.serial0] : []
    content {
      device = serial_device.value
    }
  }

  dynamic "vga" {
    for_each = can(each.value.options.vga) ? [each.value.options.vga] : []
    content {
      type = vga.value
    }
  }

  dynamic "memory" {
    for_each = each.value.memory == null ? [] : [each.value.memory]
    content {
      dedicated = memory.value
    }
  }

  dynamic "disk" {
    for_each = each.value.disks
    content {
      interface    = try(disk.value.interface, "scsi${disk.key}")
      datastore_id = disk.value.storage
      size         = disk.value.size
      discard      = try(contains(["true", "1", "on"], tostring(disk.value.discard)) ? "on" : "ignore", null)
      ssd          = try(contains(["true", "1", "on"], tostring(disk.value.ssd)), null)
    }
  }

  dynamic "network_device" {
    for_each = each.value.network
    content {
      bridge = network_device.value.bridge
    }
  }

  # A new VM gets no cloud-init user (first contact creates deploy) and the QEMU guest agent.
  dynamic "initialization" {
    for_each = each.value.adopted ? [] : [1]
    content {
      datastore_id        = try(each.value.disks[0].storage, null)
      user_data_file_id   = "${local.image_storage}:snippets/homelab-nouser.yaml"
      vendor_data_file_id = "${local.image_storage}:snippets/homelab-vendor.yaml"

      dynamic "ip_config" {
        for_each = anytrue([for n in each.value.network : can(n.ip)]) ? each.value.network : []
        content {
          ipv4 {
            address = try(ip_config.value.ip, null)
            gateway = try(ip_config.value.gw, null)
          }
        }
      }
    }
  }

  lifecycle {
    prevent_destroy = true
    # reboot_after_update stays at the provider's default (true): a change that needs a reboot gets one.
    ignore_changes = [clone, initialization, started, node_name, hostpci]

    precondition {
      condition     = alltrue([for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "interface", "discard", "ssd"])) == 0])
      error_message = "${each.key}: a VM disk takes storage, size, interface, discard, ssd."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["bridge", "ip", "gw"])) == 0])
      error_message = "${each.key}: a VM network entry takes bridge, ip, gw."
    }
  }
}
