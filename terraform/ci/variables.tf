variable "project_id" {
  description = "The GCP project that hosts the rig and the state bucket."
  type        = string
  default     = "rustatian"
}

variable "region" {
  description = "The region of the rig stack and the state bucket."
  type        = string
  default     = "europe-west4"
}

# The repository was created after 2026-07-15 and uses the immutable subject
# format with the owner and repository ids.
# https://docs.github.com/en/actions/reference/security/oidc#immutable-subject-claims
# Read it with: gh api repos/rapira-rs/benchmarks/actions/oidc/customization/sub --jq .sub_claim_prefix
variable "github_sub_prefix" {
  description = "The OIDC subject prefix of the benchmarks repository."
  type        = string
  default     = "repo:rapira-rs@293146261/benchmarks@1314214977"
}

variable "github_workflow_ref" {
  description = "The GitHub workflow reference allowed to mint CI credentials."
  type        = string
  default     = "rapira-rs/benchmarks/.github/workflows/bench.yml@refs/heads/main"
}

variable "rig_name" {
  description = "The project label applied to the Terraform state bucket."
  type        = string
  default     = "rapira-bench"
}
