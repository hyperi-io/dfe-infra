# The default for one operator on one machine. backend_override.tf, which git ignores, puts the state
# where your team keeps it: docs/deployment/on-prem.md.
terraform {
  backend "local" {
    path = "terraform.tfstate"
  }
}
