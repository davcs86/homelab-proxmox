resource "proxmox_virtual_environment_container" "guest" {
  for_each = { for n, g in local.protected : n => g if g.kind == "lxc" }

  node_name    = local.node[each.key]
  vm_id        = each.value.vmid
  tags         = sort(each.value.tags)
  unprivileged = try(each.value.options.unprivileged, null)

  dynamic "operating_system" {
    for_each = each.value.template == null ? [] : [each.value.template]
    content {
      template_file_id = "${local.image_storage}:vztmpl/${operating_system.value}"
      # Guests are Debian. The provider's default, unmanaged, has Proxmox write no network or hostname into the guest.
      type = "debian"
    }
  }

  dynamic "cpu" {
    for_each = each.value.cores == null ? [] : [each.value.cores]
    content {
      cores = cpu.value
      limit = try(each.value.options.cpulimit, null)
    }
  }

  dynamic "memory" {
    for_each = each.value.memory == null && !can(each.value.options.swap) ? [] : [1]
    content {
      dedicated = each.value.memory
      swap      = try(each.value.options.swap, null)
    }
  }

  dynamic "disk" {
    for_each = slice(each.value.disks, 0, min(1, length(each.value.disks)))
    content {
      datastore_id = disk.value.storage
      size         = disk.value.size
    }
  }

  dynamic "mount_point" {
    for_each = slice(each.value.disks, min(1, length(each.value.disks)), length(each.value.disks))
    content {
      volume = mount_point.value.storage
      size   = "${mount_point.value.size}G"
      path   = try(mount_point.value.path, null)
      backup = try(contains(["true", "1"], tostring(mount_point.value.backup)), null)
    }
  }

  dynamic "network_interface" {
    for_each = each.value.network
    content {
      name        = try(network_interface.value.name, "eth${network_interface.key}")
      bridge      = network_interface.value.bridge
      mac_address = try(network_interface.value.mac, null)
    }
  }

  dynamic "features" {
    for_each = length(each.value.features) > 0 || anytrue([for r in each.value.root_only : contains(["keyctl", "fuse"], r) || startswith(r, "mount:")]) ? [1] : []
    content {
      nesting = contains(each.value.features, "nesting")
    }
  }

  dynamic "initialization" {
    for_each = each.value.adopted ? [] : [1]
    content {
      hostname = each.key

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
    # Root-only settings (root_only) are applied from the host, never by this token; a NIC's firewall flag is the
    # owner's, at every index the provider allows (32).
    # console is the owner's. vm_id and timeout_start: the provider leaves them empty on import, and setting them then
    # is an update the gate refuses; a vmid edited later would need a replacement, which prevent_destroy refuses anyway.
    ignore_changes = [clone, template, initialization, started, node_name, operating_system, console, vm_id, timeout_start, features[0].keyctl, features[0].fuse, features[0].mount, device_passthrough,
      network_interface[0].firewall, network_interface[1].firewall, network_interface[2].firewall, network_interface[3].firewall,
      network_interface[4].firewall, network_interface[5].firewall, network_interface[6].firewall, network_interface[7].firewall,
      network_interface[8].firewall, network_interface[9].firewall, network_interface[10].firewall, network_interface[11].firewall,
      network_interface[12].firewall, network_interface[13].firewall, network_interface[14].firewall, network_interface[15].firewall,
      network_interface[16].firewall, network_interface[17].firewall, network_interface[18].firewall, network_interface[19].firewall,
      network_interface[20].firewall, network_interface[21].firewall, network_interface[22].firewall, network_interface[23].firewall,
      network_interface[24].firewall, network_interface[25].firewall, network_interface[26].firewall, network_interface[27].firewall,
      network_interface[28].firewall, network_interface[29].firewall, network_interface[30].firewall, network_interface[31].firewall,
    ]

    precondition {
      condition = alltrue(concat(
        [for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "path", "backup"])) == 0],
        [for i, d in each.value.disks : (i == 0) != can(d.path)],
      ))
      error_message = "${each.key}: an LXC disk takes storage, size, backup; the first is the rootfs, each later one a mount point with a path."
    }

    precondition {
      condition     = alltrue([for d in each.value.disks : !startswith(d.storage, "/")])
      error_message = "${each.key}: a disk's storage is a storage ID; a host path would be a bind mount."
    }

    precondition {
      condition     = can(tobool(each.value.options.unprivileged))
      error_message = "${each.key}: options.unprivileged is required; changing it replaces the container."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["name", "bridge", "ip", "gw", "mac"])) == 0])
      error_message = "${each.key}: an LXC network entry takes name, bridge, ip, gw, mac."
    }
  }
}

# proxmox_virtual_environment_container.guest but for prevent_destroy (the static test compares them): the guests with state.
resource "proxmox_virtual_environment_container" "disposable" {
  for_each = { for n, g in local.disposable : n => g if g.kind == "lxc" }

  node_name    = local.node[each.key]
  vm_id        = each.value.vmid
  tags         = sort(each.value.tags)
  unprivileged = try(each.value.options.unprivileged, null)

  dynamic "operating_system" {
    for_each = each.value.template == null ? [] : [each.value.template]
    content {
      template_file_id = "${local.image_storage}:vztmpl/${operating_system.value}"
      # Guests are Debian. The provider's default, unmanaged, has Proxmox write no network or hostname into the guest.
      type = "debian"
    }
  }

  dynamic "cpu" {
    for_each = each.value.cores == null ? [] : [each.value.cores]
    content {
      cores = cpu.value
      limit = try(each.value.options.cpulimit, null)
    }
  }

  dynamic "memory" {
    for_each = each.value.memory == null && !can(each.value.options.swap) ? [] : [1]
    content {
      dedicated = each.value.memory
      swap      = try(each.value.options.swap, null)
    }
  }

  dynamic "disk" {
    for_each = slice(each.value.disks, 0, min(1, length(each.value.disks)))
    content {
      datastore_id = disk.value.storage
      size         = disk.value.size
    }
  }

  dynamic "mount_point" {
    for_each = slice(each.value.disks, min(1, length(each.value.disks)), length(each.value.disks))
    content {
      volume = mount_point.value.storage
      size   = "${mount_point.value.size}G"
      path   = try(mount_point.value.path, null)
      backup = try(contains(["true", "1"], tostring(mount_point.value.backup)), null)
    }
  }

  dynamic "network_interface" {
    for_each = each.value.network
    content {
      name        = try(network_interface.value.name, "eth${network_interface.key}")
      bridge      = network_interface.value.bridge
      mac_address = try(network_interface.value.mac, null)
    }
  }

  dynamic "features" {
    for_each = length(each.value.features) > 0 || anytrue([for r in each.value.root_only : contains(["keyctl", "fuse"], r) || startswith(r, "mount:")]) ? [1] : []
    content {
      nesting = contains(each.value.features, "nesting")
    }
  }

  dynamic "initialization" {
    for_each = each.value.adopted ? [] : [1]
    content {
      hostname = each.key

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
    # Root-only settings (root_only) are applied from the host, never by this token; a NIC's firewall flag is the
    # owner's, at every index the provider allows (32).
    # console is the owner's. vm_id and timeout_start: the provider leaves them empty on import, and setting them then
    # is an update the gate refuses; a vmid edited later would need a replacement, which prevent_destroy refuses anyway.
    ignore_changes = [clone, template, initialization, started, node_name, operating_system, console, vm_id, timeout_start, features[0].keyctl, features[0].fuse, features[0].mount, device_passthrough,
      network_interface[0].firewall, network_interface[1].firewall, network_interface[2].firewall, network_interface[3].firewall,
      network_interface[4].firewall, network_interface[5].firewall, network_interface[6].firewall, network_interface[7].firewall,
      network_interface[8].firewall, network_interface[9].firewall, network_interface[10].firewall, network_interface[11].firewall,
      network_interface[12].firewall, network_interface[13].firewall, network_interface[14].firewall, network_interface[15].firewall,
      network_interface[16].firewall, network_interface[17].firewall, network_interface[18].firewall, network_interface[19].firewall,
      network_interface[20].firewall, network_interface[21].firewall, network_interface[22].firewall, network_interface[23].firewall,
      network_interface[24].firewall, network_interface[25].firewall, network_interface[26].firewall, network_interface[27].firewall,
      network_interface[28].firewall, network_interface[29].firewall, network_interface[30].firewall, network_interface[31].firewall,
    ]

    precondition {
      condition = alltrue(concat(
        [for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "path", "backup"])) == 0],
        [for i, d in each.value.disks : (i == 0) != can(d.path)],
      ))
      error_message = "${each.key}: an LXC disk takes storage, size, backup; the first is the rootfs, each later one a mount point with a path."
    }

    precondition {
      condition     = alltrue([for d in each.value.disks : !startswith(d.storage, "/")])
      error_message = "${each.key}: a disk's storage is a storage ID; a host path would be a bind mount."
    }

    precondition {
      condition     = can(tobool(each.value.options.unprivileged))
      error_message = "${each.key}: options.unprivileged is required; changing it replaces the container."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["name", "bridge", "ip", "gw", "mac"])) == 0])
      error_message = "${each.key}: an LXC network entry takes name, bridge, ip, gw, mac."
    }
  }
}
