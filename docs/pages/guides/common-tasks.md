# Common Tasks

This is the hub for day-to-day operations. The [Operations & Tooling](../reference/operations.md) reference covers the operator skills (`/deploy`, `/health-check`, `/rollback`) and the public ClickHouse query endpoint. For deeper, one-off runbooks, see the rest of the Reference section: [Architecture](../reference/architecture.md), [Alert Silences](../reference/alert-silences.md), [MAS Migration](../reference/mas-migration.md), and [Hookshot Transformation](../reference/hookshot-transformation.md).

## Container Management

### Update Container Configuration

1. Edit template: `templates/config/core/coreams01/{service}/config/{file}.j2`
2. Run: `make sync-config` (renders and rsyncs)
3. Restart the container: `docker restart {container}`

### Update Container Image

1. For core: edit `terraform/coreams01.tf`
2. For IXP: edit `terraform/modules/ixp/main.tf` (applies to all IXP servers)
3. For VLT: edit `terraform/modules/vlt-containers/main.tf` (applies to all VLT servers)
4. Run `terraform -chdir=terraform plan`, then apply only what you changed:
   `terraform -chdir=terraform apply -target=docker_image.{name} -target=docker_container.{name}`
   (for module resources: `-target=module.ixp_{hostname}` or `-target=module.vlt_{hostname}`)

## Network Configuration

### Update BIRD

1. Edit the template: `templates/config/ixp/{hostname}/bird/bird.conf.j2` (IXP) or `templates/config/vlt/bird/bird.conf.j2` (VLT)
2. Run: `make render-config` (`sync-bird` does not render)
3. Run: `make sync-bird` (requires sudo password; targets `ixp`+`vlt`, not core)
4. Verify: `sudo birdc show status`

### Update WireGuard

1. Edit the template: `templates/config/{core,ixp}/{hostname}/wireguard/wg*.conf.j2`
2. Run: `make sync-wireguard` (requires sudo password)
3. Verify: `sudo wg show`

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

### Targeted Deployment (default)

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
