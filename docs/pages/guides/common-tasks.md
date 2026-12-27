# Common Tasks

This is the hub for day-to-day operations. The [Operations & Tooling](../reference/operations.md) reference covers the operator skills (`/deploy`, `/health-check`, `/rollback`) and the public ClickHouse query endpoint. For deeper, one-off runbooks, see the rest of the Reference section: [Architecture](../reference/architecture.md), [Alert Silences](../reference/alert-silences.md), [MAS Migration](../reference/mas-migration.md), and [Hookshot Transformation](../reference/hookshot-transformation.md).

## Container Management

### Update Container Configuration

1. Edit template: `templates/config/core/coreams01/{service}/config/{file}.j2`
2. Merge it and pull `main`
3. Run: `make deploy SERVICE={container}` (syncs the files and restarts every container that mounts one of them)

### Update Container Image

1. For core: edit `terraform/coreams01.tf`
2. For IXP: edit `terraform/modules/ixp/main.tf` (applies to all IXP servers)
3. For VLT: edit `terraform/modules/vlt-containers/main.tf` (applies to all VLT servers)
4. Merge it, pull `main`, then run `make deploy SERVICE={container}`. On IXP and VLT, try one host first (`HOST={hostname}`), then `HOST=all`

## Network Configuration

### Update BIRD

1. Edit the template: `templates/config/ixp/{hostname}/bird/bird.conf.j2` (IXP) or `templates/config/vlt/bird/bird.conf.j2` (VLT)
2. Run: `make render-config` (`sync-bird` does not render)
3. Run: `make sync-bird` (requires sudo password; targets `ixp`+`vlt`, not core)
4. Verify: `sudo birdc show status`, and `make verify-compare` (run `make verify-baseline` before step 3)

### Update WireGuard

1. Edit the template: `templates/config/{core,ixp}/{hostname}/wireguard/wg*.conf.j2`
2. Run: `make sync-wireguard` (requires sudo password)
3. Verify: `sudo wg show`, and `make verify-compare` (run `make verify-baseline` before step 2)

## Secrets Management

### Edit Secrets

```bash
make edit-secrets
```

Add secrets in YAML format. The vault's top-level keys are merged directly into the template context, so a key `foo: {bar: ...}` is used as `{{ foo.bar }}` (there is no `secrets.` prefix).

### Rotate a Secret

1. Run: `make edit-secrets`
2. Change the value
3. Run: `make sync-config` (re-renders config files and `terraform/terraform.tfvars`)
4. Restart affected containers, or, if the secret reaches a container through Terraform variables, apply that container with `-target`

## Template Management

### Add Configuration File

1. Create: `templates/config/{group}/{hostname}/{service}/config/file.j2` (VLT: `templates/config/vlt/{service}/...`)
2. Run: `make sync-config`
3. Mount it in the container (Terraform) and apply that container with `-target`, or restart the container if it is already mounted

### Test Rendering

```bash
make render
cat .rendered/{hostname}/{service}/config/{file}
```

### Available Variables

- `{{ inventory_hostname }}` - Host name
- `{{ ansible_host }}` - Server FQDN
- `{{ key }}` - Any top-level key from secrets.yml (no `secrets.` prefix)
- Group/host vars from inventory.yml

## VLT Server Management

### Add a VLT Server

1. Add host to `inventory/inventory.yml` under the `vlt` group:
   ```yaml
   vltsgp01:
     ansible_host: sgp01.vlt.infra.nxthdr.dev
     uniprobe0: 2a0e:97c0:8a5::/48
   ```
   - Hostname: `vlt{region}{index}` (3-char Vultr region code)
   - `uniprobe0`: next available `/48` from `2a0e:97c0:8a0::/44`
2. Run:
   ```bash
   make render-terraform && terraform -chdir=./terraform init && make vlt
   ```

### Remove VLT Server(s)

1. Remove the host entry (or entries) from `inventory/inventory.yml`
2. Run:
   ```bash
   make vlt-prune
   ```

This compares inventory with Terraform state, shows which servers will be destroyed, and asks for confirmation before proceeding. It handles Docker state cleanup, Terraform re-rendering, and Vultr VM destruction automatically.

## Deployment

### Deploy a Service (default)

```bash
make deploy SERVICE=grafana                # one service
make deploy SERVICE=alloy HOST=ixpcdg01    # on one host
make deploy SERVICE=alloy HOST=all         # host by host, stops at the first failure
make deploy SERVICE=grafana PLAN=1         # only show what would change
```

It deploys what is on `origin/main`, shows the plan, asks for confirmation, then checks the platform against its state before the change. See [Operations & Tooling](../reference/operations.md#deploying-a-service).

### Check the Platform

```bash
make verify
```

### Targeted Deployment by Hand

For what `make deploy` does not cover:

```bash
make sync-config
terraform -chdir=./terraform plan
terraform -chdir=./terraform apply -target=<resource>
```

### Untargeted Deployment

```bash
make apply
```

Avoid this: it ends in an untargeted `terraform apply -auto-approve`, which also applies every queued Renovate image bump at once and has caused outages.

### Config Only

```bash
make sync-config
# Then restart containers manually
```

### Preview Changes

```bash
terraform -chdir=./terraform plan
```

## Next Steps

- [Network Configuration](network-configuration.md) - BIRD and WireGuard setup
- [Adding Services](adding-services.md) - Add new services
- [Architecture](../reference/architecture.md) - Technical details
