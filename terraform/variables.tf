variable "project_id" {
  description = "The GCP project that hosts the rig."
  type        = string
  default     = "rustatian"
}

variable "region" {
  description = "The GCP region of the rig."
  type        = string
  default     = "europe-west4"
}

variable "zone" {
  description = "Every instance shares this zone. Same-zone internal IPv4 traffic is free."
  type        = string
  default     = "europe-west4-a"
}

variable "rig_name" {
  description = "Name prefix, network tag, and project label of the rig resources. Set a distinct value for a local rig so it does not collide with CI."
  type        = string
  default     = "rapira-bench"

  validation {
    condition     = can(regex("^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$", var.rig_name))
    error_message = "rig_name must start with a lowercase letter, end with a lowercase letter or digit, and use only lowercase letters, digits, and hyphens (max 40 characters)."
  }
}

variable "server_machine_type" {
  description = "The measured VM. With threads_per_core = 1, a c3d-highcpu-16 exposes 8 physical AMD EPYC Genoa cores."
  type        = string
  default     = "c3d-highcpu-16"
}

variable "loader_machine_type" {
  description = "One load generator VM. With threads_per_core = 1, a c3d-highcpu-8 exposes 4 physical cores and runs one wrk2 or h2load thread per core."
  type        = string
  default     = "c3d-highcpu-8"
}

variable "loader_count" {
  description = "The number of loaders. The rate and the connection count of a stage are split evenly over them."
  type        = number
  default     = 2

  validation {
    condition     = var.loader_count >= 1
    error_message = "loader_count must be 1 or more."
  }
}

variable "enable_db" {
  description = "Provision a dedicated PostgreSQL VM for database benchmark targets."
  type        = bool
  default     = false
}

variable "db_machine_type" {
  description = "The database VM when enable_db is true. With threads_per_core = 1, a c3d-highcpu-8 exposes 4 physical cores."
  type        = string
  default     = "c3d-highcpu-8"
}

variable "image" {
  description = "Pin a GCE image self-link or project/image name for a baseline set. Null selects the newest Fedora 44 cloud image from fedora-cloud."
  type        = string
  default     = null
}

variable "ttl_minutes" {
  description = "Maximum VM lifetime in minutes. GCE deletes each VM and its boot disk when max_run_duration expires."
  type        = number
  default     = 120

  validation {
    condition     = var.ttl_minutes >= 5
    error_message = "ttl_minutes must be at least 5."
  }
}

variable "ssh_cidr" {
  description = "CIDR allowed to ssh. The Makefile injects the operator IP; the default allows nothing real so destroy never prompts."
  type        = string
  default     = "127.0.0.1/32"
}

variable "network" {
  description = "VPC network name for the rig VMs and firewall rules."
  type        = string
  default     = "default"
}
