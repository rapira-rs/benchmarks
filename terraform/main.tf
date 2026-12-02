provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone

  # Every labeled resource carries this label so `make nuke` can find the rig
  # without terraform state.
  default_labels = {
    project = var.rig_name
  }
}

data "google_compute_image" "fedora" {
  count   = var.image == null ? 1 : 0
  project = "fedora-cloud"
  family  = "fedora-cloud-44-x86-64"
}

locals {
  image           = var.image != null ? var.image : data.google_compute_image.fedora[0].self_link
  max_run_seconds = var.ttl_minutes * 60
  common_metadata = {
    "ssh-keys"               = "fedora:${trimspace(tls_private_key.rig.public_key_openssh)}"
    "block-project-ssh-keys" = "true"
  }
}

resource "tls_private_key" "rig" {
  algorithm = "ED25519"
}

# The key file has the OpenSSH format, which every ssh client reads. An ssh
# client linked with LibreSSL cannot read an ed25519 key in the PKCS#8 PEM
# format. The tfstate also holds the key, and .gitignore lists both files.
resource "local_sensitive_file" "key" {
  content         = tls_private_key.rig.private_key_openssh
  filename        = "${path.module}/rig-key.pem"
  file_permission = "0600"
}

resource "google_compute_resource_policy" "rig" {
  name   = var.rig_name
  region = var.region

  group_placement_policy {
    collocation = "COLLOCATED"
  }
}

resource "google_compute_firewall" "ssh" {
  name        = "${var.rig_name}-ssh"
  description = "rapira bench rig: ssh from the operator IP"
  network     = var.network
  direction   = "INGRESS"
  priority    = 1000

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }

  source_ranges = [var.ssh_cidr]
  target_tags   = [var.rig_name]
}

resource "google_compute_firewall" "internal" {
  name        = "${var.rig_name}-internal"
  description = "rapira bench rig: bench traffic between the rig VMs"
  network     = var.network
  direction   = "INGRESS"
  priority    = 1000

  allow {
    protocol = "tcp"
    ports    = ["0-65535"]
  }

  source_tags = [var.rig_name]
  target_tags = [var.rig_name]
}

# Block default VPC allow rules (priority 65534) for tagged rig VMs so only
# operator SSH and rig-internal traffic can reach them.
resource "google_compute_firewall" "deny_ingress" {
  name        = "${var.rig_name}-deny-ingress"
  description = "rapira bench rig: deny all other ingress to tagged rig VMs"
  network     = var.network
  direction   = "INGRESS"
  priority    = 2000

  deny {
    protocol = "all"
  }

  source_ranges = ["0.0.0.0/0"]
  target_tags   = [var.rig_name]
}

resource "google_compute_instance" "server" {
  name         = "${var.rig_name}-server"
  machine_type = var.server_machine_type
  zone         = var.zone
  tags         = [var.rig_name]

  labels = {
    project = var.rig_name
    role    = "server"
  }

  boot_disk {
    auto_delete = true
    initialize_params {
      # The Fedora cloud image root is 10 GiB; release builds and PGO need more.
      image = local.image
      size  = 40
      type  = "pd-balanced"
    }
  }

  network_interface {
    network  = var.network
    nic_type = "GVNIC"
    access_config {}
  }

  # Disable SMT so each vCPU maps to one physical core.
  advanced_machine_features {
    threads_per_core = 1
  }

  resource_policies = [google_compute_resource_policy.rig.self_link]

  # Compact placement and max_run_duration require non-restarting VMs that
  # terminate on host maintenance and delete automatically at expiry.
  scheduling {
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    instance_termination_action = "DELETE"
    max_run_duration {
      seconds = local.max_run_seconds
    }
  }

  metadata = local.common_metadata

  # Dependents are destroyed first, so these edges keep the key file and
  # firewall rules (including deny-ingress) active until the server is deleted.
  depends_on = [
    local_sensitive_file.key,
    google_compute_firewall.ssh,
    google_compute_firewall.internal,
    google_compute_firewall.deny_ingress,
  ]

  lifecycle {
    # Fedora publishes new images regularly; a re-apply must not replace a
    # provisioned rig when the family advances.
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }
}

resource "google_compute_instance" "loader" {
  count = var.loader_count

  name         = "${var.rig_name}-loader-${count.index + 1}"
  machine_type = var.loader_machine_type
  zone         = var.zone
  tags         = [var.rig_name]

  labels = {
    project = var.rig_name
    role    = "loader"
  }

  boot_disk {
    auto_delete = true
    initialize_params {
      image = local.image
      size  = 40
      type  = "pd-balanced"
    }
  }

  network_interface {
    network  = var.network
    nic_type = "GVNIC"
    access_config {}
  }

  advanced_machine_features {
    threads_per_core = 1
  }

  resource_policies = [google_compute_resource_policy.rig.self_link]

  scheduling {
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    instance_termination_action = "DELETE"
    max_run_duration {
      seconds = local.max_run_seconds
    }
  }

  metadata = local.common_metadata

  depends_on = [
    local_sensitive_file.key,
    google_compute_firewall.ssh,
    google_compute_firewall.internal,
    google_compute_firewall.deny_ingress,
  ]

  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }
}

resource "google_compute_instance" "db" {
  count = var.enable_db ? 1 : 0

  name         = "${var.rig_name}-db"
  machine_type = var.db_machine_type
  zone         = var.zone
  tags         = [var.rig_name]

  labels = {
    project = var.rig_name
    role    = "db"
  }

  boot_disk {
    auto_delete = true
    initialize_params {
      image = local.image
      size  = 40
      type  = "pd-balanced"
    }
  }

  network_interface {
    network  = var.network
    nic_type = "GVNIC"
    access_config {}
  }

  advanced_machine_features {
    threads_per_core = 1
  }

  resource_policies = [google_compute_resource_policy.rig.self_link]

  scheduling {
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    instance_termination_action = "DELETE"
    max_run_duration {
      seconds = local.max_run_seconds
    }
  }

  metadata = local.common_metadata

  depends_on = [
    local_sensitive_file.key,
    google_compute_firewall.ssh,
    google_compute_firewall.internal,
    google_compute_firewall.deny_ingress,
  ]

  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }
}
