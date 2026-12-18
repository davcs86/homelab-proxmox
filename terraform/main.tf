# The API token comes only from PROXMOX_VE_API_TOKEN; no ssh block, ticket or password.
provider "proxmox" {
  endpoint = "https://127.0.0.1:8006/"
}

locals {
  site = yamldecode(file(var.site_file))

  guests = {
    for g in local.site.guests : g.name => merge(g, {
      adopted          = try(g.adopted, false)
      retired          = try(g.retired, false)
      unmanaged_reason = try(g.unmanaged_reason, null)
      state            = try(g.state, null)
      template         = try(g.template, null)
      cores            = try(g.cores, null)
      memory           = try(g.memory, null)
      disks            = try(g.disks, [])
      network          = try(g.network, [])
      features         = try(g.features, [])
      root_only        = try(g.root_only, [])
      tags             = try(g.tags, [])
      options          = try(g.options, {})
      nameserver       = try(g.nameserver, null)
    })
  }

  managed = {
    for n, g in local.guests : n => g
    if !g.retired && g.unmanaged_reason == null && g.state != "down" && (g.adopted || contains(var.in_state, n) || n == var.target_guest)
  }

  # A guest with state lives in the disposable resources, the only ones Terraform may destroy; state: down takes it out.
  protected  = { for n, g in local.managed : n => g if g.state == null }
  disposable = { for n, g in local.managed : n => g if g.state != null }
  down       = sort([for n, g in local.guests : n if g.state == "down"])

  waiting = sort([
    for n, g in local.guests : n
    if !g.retired && g.unmanaged_reason == null && g.state != "down" && !g.adopted && !contains(var.in_state, n) && n != var.target_guest
  ])

  # A standalone node may be named apart from its tailnet machine (site.node); a cluster member's name is its node name.
  node = { for n, g in local.managed : n => local.site.kind == "cluster" ? g.member : try(local.site.node, local.site.host) }

  imports = { for n, g in local.managed : n => "${local.node[n]}/${g.vmid}" if g.adopted && !contains(var.in_state, n) }

  template_vmid = { for t in local.site.templates : t.name => t.vmid }

  # Ansible (pve_host) keeps LXC templates and the cloud-init snippets on the node's `local` storage.
  image_storage = "local"
}
