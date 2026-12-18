resource "proxmox_virtual_environment_vm" "guest" {
  for_each = { for n, g in local.protected : n => g if g.kind == "vm" }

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
      cores   = each.value.cores
      sockets = try(each.value.options.sockets, null)
      numa    = try(each.value.options.numa, null)
      type    = try(each.value.options.cpu, null)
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
      floating  = try(each.value.options.balloon, null)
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
      bridge      = network_device.value.bridge
      mac_address = try(network_device.value.mac, null)
    }
  }

  # A new VM gets no cloud-init user (first contact creates deploy) and the QEMU guest agent.
  dynamic "initialization" {
    for_each = each.value.adopted ? [] : [1]
    content {
      datastore_id        = try(each.value.disks[0].storage, null)
      user_data_file_id   = "${local.image_storage}:snippets/homelab-nouser.yaml"
      vendor_data_file_id = "${local.image_storage}:snippets/homelab-vendor.yaml"

      dynamic "dns" {
        for_each = each.value.nameserver == null ? [] : [each.value.nameserver]
        content {
          servers = [dns.value]
        }
      }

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
    # A NIC's firewall flag is the owner's, at every index the provider allows (32).
    ignore_changes = [clone, initialization, started, node_name, hostpci,
      network_device[0].firewall, network_device[1].firewall, network_device[2].firewall, network_device[3].firewall,
      network_device[4].firewall, network_device[5].firewall, network_device[6].firewall, network_device[7].firewall,
      network_device[8].firewall, network_device[9].firewall, network_device[10].firewall, network_device[11].firewall,
      network_device[12].firewall, network_device[13].firewall, network_device[14].firewall, network_device[15].firewall,
      network_device[16].firewall, network_device[17].firewall, network_device[18].firewall, network_device[19].firewall,
      network_device[20].firewall, network_device[21].firewall, network_device[22].firewall, network_device[23].firewall,
      network_device[24].firewall, network_device[25].firewall, network_device[26].firewall, network_device[27].firewall,
      network_device[28].firewall, network_device[29].firewall, network_device[30].firewall, network_device[31].firewall,
    ]

    precondition {
      condition     = alltrue([for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "interface", "discard", "ssd"])) == 0])
      error_message = "${each.key}: a VM disk takes storage, size, interface, discard, ssd."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["bridge", "ip", "gw", "mac"])) == 0])
      error_message = "${each.key}: a VM network entry takes bridge, ip, gw, mac."
    }
  }
}

# proxmox_virtual_environment_vm.guest but for prevent_destroy (the static test compares them): the guests with state.
resource "proxmox_virtual_environment_vm" "disposable" {
  for_each = { for n, g in local.disposable : n => g if g.kind == "vm" }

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
      cores   = each.value.cores
      sockets = try(each.value.options.sockets, null)
      numa    = try(each.value.options.numa, null)
      type    = try(each.value.options.cpu, null)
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
      floating  = try(each.value.options.balloon, null)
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
      bridge      = network_device.value.bridge
      mac_address = try(network_device.value.mac, null)
    }
  }

  # A new VM gets no cloud-init user (first contact creates deploy) and the QEMU guest agent.
  dynamic "initialization" {
    for_each = each.value.adopted ? [] : [1]
    content {
      datastore_id        = try(each.value.disks[0].storage, null)
      user_data_file_id   = "${local.image_storage}:snippets/homelab-nouser.yaml"
      vendor_data_file_id = "${local.image_storage}:snippets/homelab-vendor.yaml"

      dynamic "dns" {
        for_each = each.value.nameserver == null ? [] : [each.value.nameserver]
        content {
          servers = [dns.value]
        }
      }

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
    # reboot_after_update stays at the provider's default (true): a change that needs a reboot gets one.
    # A NIC's firewall flag is the owner's, at every index the provider allows (32).
    ignore_changes = [clone, initialization, started, node_name, hostpci,
      network_device[0].firewall, network_device[1].firewall, network_device[2].firewall, network_device[3].firewall,
      network_device[4].firewall, network_device[5].firewall, network_device[6].firewall, network_device[7].firewall,
      network_device[8].firewall, network_device[9].firewall, network_device[10].firewall, network_device[11].firewall,
      network_device[12].firewall, network_device[13].firewall, network_device[14].firewall, network_device[15].firewall,
      network_device[16].firewall, network_device[17].firewall, network_device[18].firewall, network_device[19].firewall,
      network_device[20].firewall, network_device[21].firewall, network_device[22].firewall, network_device[23].firewall,
      network_device[24].firewall, network_device[25].firewall, network_device[26].firewall, network_device[27].firewall,
      network_device[28].firewall, network_device[29].firewall, network_device[30].firewall, network_device[31].firewall,
    ]

    precondition {
      condition     = alltrue([for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "interface", "discard", "ssd"])) == 0])
      error_message = "${each.key}: a VM disk takes storage, size, interface, discard, ssd."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["bridge", "ip", "gw", "mac"])) == 0])
      error_message = "${each.key}: a VM network entry takes bridge, ip, gw, mac."
    }
  }
}
