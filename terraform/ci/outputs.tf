# Set as the repository secret GCP_WORKLOAD_IDENTITY_PROVIDER.
output "workload_identity_provider" {
  value = google_iam_workload_identity_pool_provider.github.name
}

# Set as the repository secret GCP_SERVICE_ACCOUNT.
output "service_account" {
  value = google_service_account.ci.email
}

# Set as the repository secret TF_STATE_BUCKET.
output "bucket" {
  value = google_storage_bucket.state.name
}

# Set as the repository secret GCP_PROJECT.
output "project_id" {
  value = var.project_id
}
