# nxthdr Infrastructure

Infrastructure as Code for the [nxthdr](https://nxthdr.dev) platform.

## Documentation

📚 **[Read the full documentation](https://nxthdr.github.io/infrastructure/)**

Quick links:
- [Getting Started](docs/pages/getting-started/overview.md)
- [Quick Start Guide](docs/pages/getting-started/quick-start.md)
- [Common Tasks](docs/pages/guides/common-tasks.md)
- [For AI Assistants](CLAUDE.md)

## Quick Start

```bash
# 1. Set up vault password
echo "YOUR_VAULT_PASSWORD" > .password

# 2. Check that the platform is healthy
make verify

# 3. See what deploying a service would change, then deploy it
make deploy SERVICE=<container> PLAN=1
make deploy SERVICE=<container>
```

Avoid untargeted applies (including `make apply`): they also
apply every queued Renovate image bump at once, which has caused outages.

## Main Commands

| Command | Description |
|---------|-------------|
| `make render` | Render templates only |
| `make deploy SERVICE=<container>` | Deploy one service from `main`, with confirmation and verification |
| `make verify` | Read-only health check of the platform |
| `make backup-state` | Back up the Terraform state (done by `make deploy`; run it after using Terraform by hand) |
| `make sync-config` | Sync configs to servers |
| `make sync-bird` | Sync BIRD (BGP) configs |
| `make sync-wireguard` | Sync WireGuard (VPN) configs |
| `make edit-secrets` | Edit encrypted secrets |
| `make apply` | Untargeted deployment (render + sync + `terraform apply` on everything). Avoid: it also applies every queued Renovate image bump |

## Technology Stack

- **Ansible** - Configuration management
- **Terraform** - Docker container orchestration
- **Jinja2** - Configuration template rendering
- **Ansible Vault** - Secrets management
- **Docker** - Container runtime
- **BIRD** - BGP routing
- **WireGuard** - VPN tunneling

## Repository Structure

```
infrastructure/
├── inventory/          # Server definitions
├── templates/          # Jinja2 templates
│   ├── config/        # Docker container configs
│   └── terraform/     # terraform.tfvars template (secrets)
├── playbooks/         # Ansible automation
├── render/            # Python rendering scripts
├── secrets/           # Encrypted secrets
├── terraform/         # Terraform configuration
│   └── modules/      # Reusable modules (ixp, vlt-containers, vlt-server)
└── docs/              # Documentation (MkDocs)
```

## Server Provisioning

### VLT (Vultr) Servers - Fully Automated

**Adding a new server:**

1. Add server to `inventory/inventory.yml`
2. Run `make vlt`

This automates everything: server creation, DNS, software installation, and configuration deployment.

**Removing a server:**

1. Remove the server from `inventory/inventory.yml`
2. Run `make vlt-prune` (lists the servers to remove and asks for confirmation)

`make vlt-prune` compares the inventory with the Terraform state, removes the
pruned hosts' Docker resources from the state, re-renders the Terraform files,
and runs an apply that destroys their Vultr servers and DNS records. That final
apply is untargeted, so it also applies any queued Renovate image bump: check
`terraform -chdir=terraform plan` first.

### IXP Servers - Semi-Automated

For new IXP servers (manual provisioning):

1. Manually provision server at hosting provider
2. Manually create DNS records
3. Add server to `inventory/inventory.yml`
4. Run `make ixp`
5. Run `ansible-playbook -i inventory/ playbooks/install-peerlab-nat.yml --limit <host>` (PeerLab IPv6 NAT, not part of `make ixp`)
6. If the host has `bird_image:` in the inventory (all IXP hosts do), run `ansible-playbook -i inventory/ playbooks/install-bird-docker.yml --limit <host>` to install the `birdc` wrapper

This automates: software installation, BIRD/WireGuard config generation and deployment, Docker containers.

Warning: `make ixp` ends with `make ixp-config`, which runs an untargeted `make apply`
across the whole fleet (every queued Renovate image bump included). Check
`terraform -chdir=terraform plan` before running it, or run the setup and sync steps
separately and apply with `-target=module.ixp_<host>`.

### Core Servers - Semi-Automated

For new core servers (manual provisioning):

1. Manually provision server
2. Manually create DNS records
3. Add server to `inventory/inventory.yml`
4. Run `make core`

This automates: software installation, BIRD/WireGuard config generation and deployment, Docker containers.

## Security

If you discover a security vulnerability, prefer email: [admin@nxthdr.dev](mailto:admin@nxthdr.dev)

## Contributing

Contributions are welcome! Please:

1. Read the [documentation](https://nxthdr.github.io/infrastructure/)
2. Open an issue to discuss your changes
3. Submit a pull request

## License

See [LICENSE](LICENSE) file for details.
