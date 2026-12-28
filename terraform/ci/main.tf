provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  bucket = "rapira-bench-tfstate-${var.project_id}"
  # The subject claim of a job on the main branch without an environment.
  # https://docs.github.com/en/actions/reference/security/oidc#filtering-for-a-specific-branch
  subject   = "${var.github_sub_prefix}:ref:refs/heads/main"
  principal = "principal://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/subject/${local.subject}"
}

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "rapira-bench-github"
  display_name              = "rapira-bench GitHub"
  description               = "Workload Identity Pool for rapira-rs/benchmarks CI."
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-actions"
  display_name                       = "GitHub Actions OIDC"
  description                        = "OIDC provider restricted to the main branch of rapira-rs/benchmarks."

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  attribute_mapping = {
    "google.subject"             = "assertion.sub"
    "attribute.job_workflow_ref" = "assertion.job_workflow_ref"
  }

  attribute_condition = "assertion.sub == '${local.subject}' && assertion.job_workflow_ref == '${var.github_workflow_ref}'"
}

resource "google_service_account" "ci" {
  account_id   = "rapira-bench-ci"
  display_name = "rapira-bench CI"
  description  = "Service account for GitHub Actions runs of rapira-rs/benchmarks."
}

resource "google_service_account_iam_member" "wif" {
  service_account_id = google_service_account.ci.name
  role               = "roles/iam.workloadIdentityUser"
  member             = local.principal
}

resource "google_project_iam_custom_role" "ci" {
  role_id     = "rapiraBenchCi"
  title       = "rapira-bench CI"
  description = "Compute Engine permissions to create, inspect, and delete the benchmark rig."
  stage       = "GA"

  permissions = [
    "compute.disks.create",
    "compute.disks.delete",
    "compute.disks.get",
    "compute.disks.list",
    "compute.disks.setLabels",
    "compute.disks.use",
    "compute.firewalls.create",
    "compute.firewalls.delete",
    "compute.firewalls.get",
    "compute.firewalls.list",
    "compute.firewalls.update",
    "compute.globalOperations.get",
    "compute.images.get",
    "compute.images.getFromFamily",
    "compute.instances.addResourcePolicies",
    "compute.instances.create",
    "compute.instances.delete",
    "compute.instances.get",
    "compute.instances.list",
    "compute.instances.removeResourcePolicies",
    "compute.instances.setLabels",
    "compute.instances.setMetadata",
    "compute.instances.setTags",
    "compute.instances.start",
    "compute.instances.stop",
    "compute.machineTypes.get",
    "compute.networks.get",
    "compute.networks.updatePolicy",
    "compute.regionOperations.get",
    "compute.regions.get",
    "compute.resourcePolicies.create",
    "compute.resourcePolicies.delete",
    "compute.resourcePolicies.get",
    "compute.resourcePolicies.list",
    "compute.resourcePolicies.use",
    "compute.subnetworks.get",
    "compute.subnetworks.use",
    "compute.subnetworks.useExternalIp",
    "compute.zoneOperations.get",
    "compute.zones.get",
  ]
}

resource "google_project_iam_member" "ci" {
  project = var.project_id
  role    = google_project_iam_custom_role.ci.id
  member  = "serviceAccount:${google_service_account.ci.email}"
}

resource "google_storage_bucket" "state" {
  name                        = local.bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  # Versions keep earlier states when a write goes wrong.
  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age                = 30
      num_newer_versions = 10
      with_state         = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }

  labels = {
    project = var.rig_name
  }
}

resource "google_storage_bucket_iam_member" "state" {
  bucket = google_storage_bucket.state.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.ci.email}"
}
