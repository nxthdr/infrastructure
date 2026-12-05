# Adding New Services

## Add to Core Server

1. **Create config directory**:
   ```bash
   mkdir -p templates/config/core/coreams01/{service}/config
   ```

2. **Add config files** (use `.j2` for templates):
   ```bash
   vim templates/config/core/coreams01/{service}/config/config.yml.j2
   ```

3. **Add Terraform resources** in `terraform/coreams01.tf`:
   ```hcl
   resource "docker_image" "service_name" {
     name = "image:tag"
     provider = docker.coreams01
   }

   resource "docker_container" "service_name" {
     image = docker_image.service_name.image_id
     name  = "service-name"
     provider = docker.coreams01
     restart = "unless-stopped"

     log_driver = "json-file"
     log_opts = { tag = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}" }
     dns = [ "2a01:4f9:c010:3f02::1", "2a00:1098:2b::1", "2a01:4f8:c2c:123f::1" ]  # same as the other containers in coreams01.tf

     network_mode = "bridge"
     networks_advanced {
       name = docker_network.backend.name
       ipv6_address = "2a06:de00:50:cafe:10::XX"  # Choose unused IP
     }

     volumes {
       container_path = "/etc/service/config"
       host_path = "/home/nxthdr/service/config"
     }
   }
   ```

4. **Deploy**: render and sync, then apply only the new resources:
   ```bash
   make sync-config
   terraform -chdir=terraform plan
   terraform -chdir=terraform apply -target=docker_image.service_name -target=docker_container.service_name
   ```

## Add to IXP/VLT Servers

1. **Create the config**. IXP templates are per host, so add it under each IXP host; VLT templates are shared by every VLT host:
   ```bash
   # IXP: once per host
   mkdir -p templates/config/ixp/{hostname}/{service}/config
   vim templates/config/ixp/{hostname}/{service}/config/config.yml.j2
   # VLT: shared
   mkdir -p templates/config/vlt/{service}/config
   vim templates/config/vlt/{service}/config/config.yml.j2
   ```

2. **Update Terraform module** in `terraform/modules/ixp/main.tf` (or `terraform/modules/vlt-containers/main.tf` for VLT):
   ```hcl
   resource "docker_image" "service_name" {
     name = "image:tag"
   }

   resource "docker_container" "service_name" {
     image = docker_image.service_name.image_id
     name  = "service-name"
     restart = "unless-stopped"
     # ... rest of config
   }
   ```

3. **Deploy**: `make sync-config`, then apply the module one host at a time, starting with one host:
   ```bash
   terraform -chdir=terraform apply -target=module.ixp_{hostname}   # or -target=module.vlt_{hostname}
   ```

## Expose via HTTPS

The `proxy` container is on both the `dmz` and `backend` networks, so a service behind it only needs a `backend` address (the DMZ is for services exposed directly, such as Redpanda's TLS listener).

1. Update `templates/config/core/coreams01/proxy/config/Caddyfile.j2`:
   ```
   service.nxthdr.dev {
       reverse_proxy [2a06:de00:50:cafe:10::XX]:port
   }
   ```
   Caddy gets the Let's Encrypt certificate itself (ACME HTTP/TLS-ALPN challenge) when it loads the site; there is no DNS-01 or Cloudflare token.

2. For IPv4 clients, add the same site to `templates/config/core/coreams01/proxy-ipv4/config/Caddyfile`, forwarding to `proxy` (copy an existing block). `proxy-ipv4` bind-mounts `proxy`'s certificate directory.

3. Deploy: `make sync-config`, then `docker restart proxy proxy-ipv4` on coreams01

## Add Secrets

1. Run: `make edit-secrets`
2. Add secrets:
   ```yaml
   service:
     api_key: "key"
   ```
3. Use in templates: `{{ service.api_key }}` (vault keys are merged at the top level of the template context, with no `secrets.` prefix)

## Service Dependencies

Services on same network communicate by container name:
```yaml
host: clickhouse  # Container name
```

Optional Terraform dependency:
```hcl
depends_on = [docker_container.clickhouse]
```

## Persistent Data

Mount volume in Terraform:
```hcl
volumes {
  container_path = "/var/lib/service"
  host_path = "/home/nxthdr/service/data"
}
```

## Health Checks

```hcl
healthcheck {
  test = ["CMD", "curl", "-f", "http://localhost:port/health"]
  interval = "30s"
  timeout = "3s"
  retries = 3
}
```
## Resource Limits

```hcl
memory = 512  # MB
cpu_shares = 1024
```

## Add to Prometheus

Edit `templates/config/core/coreams01/prometheus/config/prometheus.yml.j2`:
```yaml
scrape_configs:
  - job_name: 'service'
    static_configs:
      - targets: ['service:port']
```

## Next Steps

- [Common Tasks](common-tasks.md) - Day-to-day operations
- [Network Configuration](network-configuration.md) - BIRD and WireGuard
- [Architecture](../reference/architecture.md) - Technical details
