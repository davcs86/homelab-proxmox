import {
  for_each = { for n, id in local.imports : n => id if local.managed[n].kind == "lxc" }
  to       = proxmox_virtual_environment_container.guest[each.key]
  id       = each.value
}

import {
  for_each = { for n, id in local.imports : n => id if local.managed[n].kind == "vm" }
  to       = proxmox_virtual_environment_vm.guest[each.key]
  id       = each.value
}
