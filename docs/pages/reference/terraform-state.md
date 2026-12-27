# Terraform State

The state records which containers, servers and DNS records Terraform manages. Without it, the next apply would try to create the Vultr servers again.

It is a single file, `terraform/terraform.tfstate`, on the machine that deploys. It contains plaintext secrets, so it is never committed.

!!! warning "Deploy from one machine at a time"
    The state is not shared or locked between machines. Two machines deploying with their own copy would undo each other's work. If a second machine needs to deploy regularly, move the state to a remote backend with locking first.

## Backups

`make deploy` backs up the state each time it applies a Terraform change. After using Terraform any other way (`make apply`, `make vlt`, `make vlt-prune`, a manual `terraform apply`), run:

```bash
make backup-state
```

The state is compressed, encrypted with the vault password, and copied to `/home/nxthdr/terraform-state/` on `coreams01` and `ixpfra01`. Each copy is read back and compared. The last 30 versions are kept, and an unchanged state is not copied again.

!!! danger "Keep the vault password somewhere else too"
    The backups cannot be decrypted without the content of `.password`. If it only exists on the deployment machine, losing that machine loses the backups as well. Store it in a password manager.

## Restoring

On a new machine, clone the repository, create `.password`, check that SSH to the servers works, then:

```bash
make restore-state
make render-terraform
terraform -chdir=terraform init
terraform -chdir=terraform plan
```

Read the plan before applying anything: it should not create servers that already exist.

To go back to an older version:

```bash
make list-state-backups
make restore-state FILE=<name> FORCE=1
```

`FORCE=1` is needed to replace a local state that is newer than the backup. The replaced file is kept next to it as `terraform.tfstate.<timestamp>.backup`.
