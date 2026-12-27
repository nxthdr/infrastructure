# Quick Start Guide

This guide walks you through making your first infrastructure change.

## Understanding the Workflow

A deployment has three steps:

1. **Render** - Generate configs from Jinja2 templates (`make render`)
2. **Sync** - Copy configs to servers via Ansible (`make sync-config`, which renders first)
3. **Apply** - Deploy containers via Terraform, scoped to what you changed

`make deploy` does all three for one service, after showing the plan and asking for confirmation, then verifies the platform:

```bash
make deploy SERVICE=<container>
```

It deploys what is on `origin/main`, so merge your change and pull first.

!!! warning "Avoid `make apply`"
    `make apply` runs all three steps but ends in an untargeted `terraform apply -auto-approve`. That also applies every queued Renovate image bump across the fleet at once, which has caused outages. Always apply with `-target`.

## Example: Update a Container Configuration

Let's update the Grafana configuration as an example.

### Step 1: Locate the Template

Configuration templates are in `templates/config/{group}/{hostname}/{service}/`:

```bash
# For Grafana on coreams01
ls templates/config/core/coreams01/grafana/
```

### Step 2: Edit the Template

Edit a configuration file:

```bash
# Example: Edit the Grafana datasources
vim templates/config/core/coreams01/grafana/config/datasources.yml.j2
```

Make your changes. Files ending in `.j2` are Jinja2 templates (other files, such as `grafana.ini`, are copied as-is). Jinja2 variables are available:

- `{{ inventory_hostname }}` - Current host (e.g., `coreams01`)
- Every top-level key of `secrets.yml`, with no `secrets.` prefix (e.g. `{{ loki.password }}` in this file)
- Any variables from `inventory/inventory.yml`

### Step 3: Render and Preview

Render the templates to see the output:

```bash
make render
```

Check the rendered file:

```bash
cat .rendered/coreams01/grafana/config/datasources.yml
```

!!! tip "Rendered Directory"
    The `.rendered/` directory contains plaintext secrets and is gitignored. Never commit it!

### Step 4: Deploy

Merge the change, pull `main`, then:

```bash
make deploy SERVICE=grafana
```

It lists the files that will change and the containers it will restart before asking for confirmation.

### Step 5: Verify

`make deploy` already checked the platform. To look at the service itself:

```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev docker logs --tail 50 grafana
```

## Example: Update a Container Image

Let's update a Docker image version.

### Step 1: Edit Terraform File

```bash
vim terraform/coreams01.tf
```

Find the image resource and update the version:

```hcl
resource "docker_image" "grafana" {
  name = "grafana/grafana:13.0.2"  # bump this tag to update
  provider = docker.coreams01
}
```

### Step 2: Apply Changes

Merge the change, pull `main`, then deploy only this service:

```bash
make deploy SERVICE=grafana
```

Terraform will detect the image change and recreate the container.

### Step 3: Verify

Check the container is running:

```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev
docker ps | grep grafana
```

## Example: Update BIRD Configuration

BIRD configs are Jinja2 templates under `templates/config/{group}/.../bird/`.

### Step 1: Edit the BIRD Template

```bash
# IXP host (per-host); or templates/config/vlt/bird/bird.conf.j2 for all VLT hosts
vim templates/config/ixp/ixpams01/bird/bird.conf.j2
```

### Step 2: Render and Sync

```bash
make render-config
make sync-bird
```

`sync-bird` does not render: it copies whatever is in `.rendered/`, so run `make render-config` first. It deploys to every host in the `ixp` and `vlt` groups; to touch one host only, run the playbook with `--limit <host>` (see [Network Configuration](../guides/network-configuration.md)). You'll be prompted for the BECOME password (sudo). `sync-bird` does **not** target the core server; core BIRD is applied manually.

### Step 3: Verify

BIRD reloads automatically. Check status:

```bash
ssh nxthdr@ams01.ixp.infra.nxthdr.dev
sudo birdc show status
```

## Common Commands Reference

See [Common Tasks](../guides/common-tasks.md) for the full command reference and day-to-day operations.

## Best Practices

- **Test on one host first** for multi-host changes
- **Review Terraform plan** if needed: `terraform -chdir=./terraform plan`
- **Never commit**: `.password`, `.rendered/`, `terraform/terraform.tfvars`

## Troubleshooting

### Rendering Fails

```
Error rendering template: Undefined variable
```

**Solution**: Check that all variables used in templates exist in:
- `inventory/inventory.yml`
- `secrets/secrets.yml`

### Ansible Sync Fails

```
UNREACHABLE! => {"changed": false, "msg": "Failed to connect"}
```

**Solution**: Verify SSH access to the server.

### Container Not Updated

After a sync or apply, the container still uses the old config.

**Solution**: Manually restart the container:

```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev
docker restart <container_name>
```

## Next Steps

- [Common Tasks](../guides/common-tasks.md) - Day-to-day operations
- [Network Configuration](../guides/network-configuration.md) - BIRD and WireGuard
- [Adding Services](../guides/adding-services.md) - Add new services
- [Architecture](../reference/architecture.md) - Technical details
