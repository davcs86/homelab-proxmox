output "guests" {
  description = "Every guest this run manages: name => {vmid, kind, member}."
  value       = { for n, g in local.managed : n => { vmid = g.vmid, kind = g.kind, member = local.node[n] } }
}

output "down" {
  description = "Guests set down (state: down): destroyed by the apply if they were in the state."
  value       = local.down
}

output "waiting" {
  description = "New guests no run has created yet; each waits for its add-guest."
  value       = local.waiting
}
