resource "proxmox_virtual_environment_container" "guest" {
  for_each = { for n, g in local.managed : n => g if g.kind == "lxc" }

  node_name    = local.node[each.key]
  vm_id        = each.value.vmid
  tags         = sort(each.value.tags)
  unprivileged = try(each.value.options.unprivileged, null)

  dynamic "operating_system" {
    for_each = each.value.template == null ? [] : [each.value.template]
    content {
      template_file_id = "${local.image_storage}:vztmpl/${operating_system.value}"
    }
  }

  dynamic "cpu" {
    for_each = each.value.cores == null ? [] : [each.value.cores]
    content {
      cores = cpu.value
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
      name   = try(network_interface.value.name, "eth${network_interface.key}")
      bridge = network_interface.value.bridge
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
    # Root-only settings (root_only) are applied from the host, never by this token.
    ignore_changes = [clone, template, initialization, started, node_name, operating_system, features[0].keyctl, features[0].fuse, features[0].mount, device_passthrough]

    precondition {
      condition = alltrue(concat(
        [for d in each.value.disks : length(setsubtract(keys(d), ["storage", "size", "path", "backup"])) == 0],
        [for i, d in each.value.disks : (i == 0) != can(d.path)],
      ))
      error_message = "${each.key}: an LXC disk takes storage, size, backup; the first is the rootfs, each later one a mount point with a path."
    }

    precondition {
      condition     = can(tobool(each.value.options.unprivileged))
      error_message = "${each.key}: options.unprivileged is required; changing it replaces the container."
    }

    precondition {
      condition     = alltrue([for n in each.value.network : length(setsubtract(keys(n), ["name", "bridge", "ip", "gw"])) == 0])
      error_message = "${each.key}: an LXC network entry takes name, bridge, ip, gw."
    }
  }
}
