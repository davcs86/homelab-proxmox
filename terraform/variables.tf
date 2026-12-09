variable "site_file" {
  description = "The site file, nodes/<site>.yml, as schemas/site.schema.json describes it."
  type        = string
}

variable "in_state" {
  description = "Names of the guests already in the state."
  type        = set(string)
  default     = []
}

variable "target_guest" {
  description = "The one new guest add-guest creates; null on every other run."
  type        = string
  default     = null
}
