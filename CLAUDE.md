# Infrastructure Repository Guide for Claude

This document provides context for AI assistants working with the nxthdr infrastructure repository.

## Repository Overview

This repository manages infrastructure for [nxthdr](https://nxthdr.dev) using:
- **Ansible** for configuration management and file synchronization
- **Terraform** for Docker container orchestration
- **Jinja2** templates for dynamic configuration rendering
- **Ansible Vault** for secrets management

## Data Pipeline Architecture

The infrastructure supports three main data pipelines:

### 1. BGP Monitoring (BMP)
- **Service**: Risotto (BMP collector)
- **Database**: `bmp` in ClickHouse
- **Data Flow**: BIRD routers → Risotto → Redpanda (Kafka) → ClickHouse
- **Schema**: Cap'n Proto format (`message.capnp:Message`, one schema for every BMP message type)
- **Purpose**: Collect and store BMP messages (route updates, peer up/down, sessions) from peering sessions. Risotto is stateless: routing state is reconstructed downstream

### 2. Flow Monitoring (sFlow)
- **Service**: Pesto (sFlow collector)
- **Database**: `flows` in ClickHouse
- **Data Flow**: Network devices → Pesto → Redpanda (Kafka) → ClickHouse
- **Schema**: Cap'n Proto format (`sflow:SFlowFlowRecord`)
- **Purpose**: Collect and analyze network flow data (IPv6 only)
- **Note**: Only flow samples are processed (counter samples filtered out)

### 3. Active Measurements
- **Service**: Saimiris (probing agent), driven by Saimprowler (probe dispatcher)
- **Database**: `saimiris` in ClickHouse
- **Data Flow**: Saimprowler (cron on `coreams01`, every 30 min) → dispatches probe batch → Saimiris agents (VLT hosts) → Redpanda (Kafka) → ClickHouse
- **Schema**: Cap'n Proto format (`reply.capnp:Reply`)
- **Purpose**: Active network measurements (traceroute, ping, etc.)
- **Cadence**: `saimiris.replies` is **bursty, not continuous** — a batch arrives every ~30 min when `saimprowler.timer` fires on `coreams01` (see `templates/config/shared/saimprowler/saimprowler.timer`). Between bursts, the table receives no inserts; this is expected. Health checks must use at least a 1-hour window to detect real outages, not 5 minutes.

## Pull Requests and Branch Protection

Every nxthdr repo protects its default branch with a repo-level ruleset: changes go through a pull request, deletion and force-push are blocked, and **0 approvals** are required (only the two org admins can merge anyway). Repos with PR CI also require their CI jobs to pass (e.g. `rust / rust`, `image / check`, pinned to GitHub Actions). So once CI is green, `gh pr merge --squash` works without `--admin`. Organization admins and Renovate stay on the bypass list for emergencies; an `--admin` merge is a bypass and should stay exceptional. This repo has no PR CI, so nothing gates merges here but the PR itself.

## Server Inventory

The infrastructure consists of four server groups defined in `inventory/inventory.yml`:

### Core Servers
- `coreams01` - Main server (Scaleway, Amsterdam)
- Runs all core services: Grafana, Prometheus, ClickHouse, PostgreSQL, Redpanda, Headscale, etc.

### IXP Servers
- `ixpams01` - iFog, Amsterdam (NL-IX)
- `ixpams02` - iFog, Amsterdam
- `ixpfra01` - iFog, Frankfurt (LocIX, FogIXP)
- `ixpcdg01` - FranceIX, Paris
- `ixpcdg02` - FranceIX, Paris

Run monitoring and BGP routing

### VLT (Probing) Servers

Vultr instances running Saimiris probing infrastructure. The set of active VLT servers changes frequently — `inventory/inventory.yml` is the source of truth.

### Special Groups
- `vlt` is the only shared-template group (`SPECIAL_GROUPS = ["vlt"]` in `render/render_config.py`): every VLT host renders from `templates/config/vlt/`
- `core` and `ixp` use host-specific templates under `templates/config/{group}/{hostname}/`

### SSH Access

All servers are accessible via SSH as the `nxthdr` user. The FQDNs follow the pattern `{location}.{group}.infra.nxthdr.dev`.

| Host | SSH Command |
|------|-------------|
| coreams01 | `ssh nxthdr@ams01.core.infra.nxthdr.dev` |
| ixpams01 | `ssh nxthdr@ams01.ixp.infra.nxthdr.dev` |
| ixpams02 | `ssh nxthdr@ams02.ixp.infra.nxthdr.dev` |
| ixpfra01 | `ssh nxthdr@fra01.ixp.infra.nxthdr.dev` |
| ixpcdg01 | `ssh nxthdr@cdg01.ixp.infra.nxthdr.dev` |
| ixpcdg02 | `ssh nxthdr@cdg02.ixp.infra.nxthdr.dev` |

VLT servers change frequently. See `inventory/inventory.yml` for current hosts and their `ansible_host` values. The pattern is `{region}{index}.vlt.infra.nxthdr.dev`.

## Main Workflow: `make deploy`

Merge the change, pull `main`, then deploy one service:

```bash
make deploy SERVICE=grafana                  # one container on its only host
make deploy SERVICE=alloy HOST=ixpcdg01      # a container that runs on several hosts
make deploy SERVICE=alloy HOST=all           # every host, one at a time, stops at the first failure
make deploy SERVICE=grafana PLAN=1           # show the plan and stop
```

`SERVICE` is the container name. `ops/deploy.py` does, in order:
1. Refuses to run if `terraform/`, `inventory/`, `templates/`, `secrets/` or `render/` differ from `origin/main` (`LOCAL=1` overrides)
2. Renders, and runs `terraform init` (installs providers bumped by Renovate)
3. Plans with `-target` on that container, and refuses any change outside it (network, VM, DNS, another container). Attribute values are never printed
4. Lists the config files that differ on the host, and the containers that mount them
5. Asks to type the service name. Without a terminal, pass the reviewed plan ID: `CONFIRM=<id>`; it is refused if the plan changed since
6. Records a baseline, syncs that service's config directory only, applies, backs up the Terraform state, and restarts the containers that mount a changed file (not only `SERVICE`: Synapse also mounts Hookshot's `registration.yml`)
7. Verifies against the baseline (see below), for up to 6.5 minutes. It never rolls back by itself: on failure it prints the previous image and points to the `rollback` skill

Not covered: BIRD, WireGuard, host playbooks (`install-*.yml`), new or removed servers.

### Verification (`make verify`)

`ops/verify.py` is read-only, needs SSH but no vault password, and takes a few seconds.
- `make verify` - is the platform healthy now? Containers, BIRD, BGP sessions, announced prefixes, alerts, pipelines, public sites
- `make verify-baseline`, make a change, `make verify-compare` - also fails on anything worse than before: a session that went down, **fewer exported prefixes**, a new alert, a crash loop. Use it around `sync-bird` and `sync-wireguard`

Exit code 1 on failure. Problems already in the baseline are warnings in a comparison. Known-noise alerts come from `check-alerts/triage.py`. Saimiris is bursty, so its pipeline is checked over 90 minutes: after touching it, run `make verify` again 90 minutes later. When a public site is added, add it to `SITES` in `ops/verify.py`. Tests: `make test-ops`.

### By hand

The same steps, for what `make deploy` does not cover:

```bash
make sync-config                             # renders (make render) and rsyncs to the hosts
terraform -chdir=terraform plan              # check what would change
terraform -chdir=terraform apply -target=docker_container.<name>
```

`make apply` chains the same steps but ends in an **untargeted**
`terraform apply -auto-approve`. That applies every queued Renovate image bump
across the whole fleet at once and has caused outages (see "Pinned images"
below). Only use it when you really mean to apply everything, after reading the
full `terraform plan`.

### 1. Render Configuration (`make render`)
Runs two Python scripts using `uv`:
- `render/render_config.py` - Renders Docker container configurations from Jinja2 templates
- `render/render_terraform.py` - Renders Terraform wiring from inventory and secrets

**Process:**
- Reads `inventory/inventory.yml` for server definitions
- Decrypts `secrets/secrets.yml` using vault password from `.password` file
- Renders Jinja2 templates from `templates/config/` → `.rendered/` directory
- Generates Terraform wiring files from inventory:
  - `terraform/docker-providers.tf` (docker provider blocks per host)
  - `terraform/ixp.tf` (IXP module calls)
  - `terraform/vlt.tf` (VLT module calls + vlt_servers locals)
- Renders `templates/terraform/terraform.tfvars.j2` → `terraform/terraform.tfvars`
- `.rendered/` and `terraform/terraform.tfvars` contain plaintext secrets (gitignored)

**Inventory as source of truth:** adding or removing an IXP/VLT server only requires editing `inventory/inventory.yml`. The wiring files are regenerated automatically by `make render-terraform`.

**Template Structure:**
- `templates/config/core/coreams01/` - Host-specific configs for core server
- `templates/config/ixp/{hostname}/` - Host-specific configs for each IXP server
- `templates/config/vlt/` - Shared configs for all VLT servers
- `templates/config/shared/` - Common configs across all servers

### 2. Sync Configuration (`make sync-config`)
Runs Ansible playbook: `playbooks/sync-config.yml`
- Uses `ansible.posix.synchronize` (rsync) to copy `.rendered/{hostname}/` → `/home/nxthdr/` on remote servers
- Targets: core, ixp, vlt groups
- No sudo required (runs as `nxthdr` user)

### 3. Apply Terraform (`terraform apply -target=...`)
- Run `terraform -chdir=terraform apply -target=<resource>` for the resources you changed (`make apply` runs it untargeted, see above)
- Creates/updates Docker networks and containers
- Uses Docker provider to connect to remote servers

## Network Configuration Management

### BIRD (BGP Routing)
**Command:** `make sync-bird`

**Process:**
- Runs `playbooks/sync-bird.yml` with sudo (requires BECOME password)
- For **both IXP and VLT servers**: copies the **rendered** config `.rendered/{hostname}/bird/bird.conf` → `/etc/bird/bird.conf` (and `peerlab.conf` if present), then reloads BIRD. Both groups' configs are Jinja2 templates under `templates/config/{ixp,vlt}/...`.
- **BIRD in Docker (every IXP host):** all IXP hosts have `bird_image: ghcr.io/nxthdr/bird:3.3.3` in `inventory.yml` and run BIRD as the Terraform-managed `bird` container (`modules/ixp`, host network, `/etc/bird` mounted read-only, socket kept at `/usr/local/var/run/bird.ctl`). The image is built in `nxthdr/docker-images`. They have no native `bird` binary and no `bird.service`. `/usr/local/sbin/birdc` is a wrapper around `docker exec bird birdc`, so `sudo birdc ...`, `sync-bird` (which skips the unit and runs `birdc configure`) and peerlab-bird-config work unchanged; the compile play of `install-bird.yml` skips these hosts. On an IXP host: restart with `docker restart bird`, read logs with `docker logs bird`, check a config with `sudo birdc configure check`, check BIRD is up with `pgrep -x bird` (not `systemctl is-active bird`). Cutover and rollback (a rebuild) are in `playbooks/install-bird-docker.yml`. Never `apt install bird2`: the Debian package lacks BMP, and purging it deletes `/etc/bird/bird.conf`.
- **Receive limits (max-prefix):** every external IXP session has a `receive limit … action restart`, sized at ~2x its route count on 2026-12-06 (checked against `birdc show protocols all`); PeerLab user sessions are capped at 20 in `peerlab_template`. When a peer legitimately grows (e.g. the IPv6 full table nearing 500k), raise its limit; a session that keeps restarting with "route limit exceeded" in `docker logs bird` is hitting one.
- **peerlab-bird-config** (systemd timer, every minute on each IXP host) runs an image **pinned by digest** in `templates/config/shared/peerlab-bird-config/peerlab-bird-config.service.j2`, and only runs `birdc configure` when the generated `/etc/bird/peerlab-map.conf` changed. Pushing to the repo does not deploy it: bump the digest and run `playbooks/install-peerlab-bird-config.yml --limit <host>`.
- **VLT hosts** still run a source-built native BIRD under the systemd `bird.service` (`install-bird.yml`, versions pinned per host with `bird_version` in the inventory).
- Core BIRD is **not** managed by `sync-bird` (the playbook only targets `ixp, vlt`). `sync-config` rsyncs the rendered core config to `/home/nxthdr/bird/`, but applying it to `/etc/bird/bird.conf` on coreams01 is manual (`sudo cp` + `sudo birdc configure`).

> ⚠️ **`sync-bird` blast radius is `ixp` + `vlt`, and it deploys from `.rendered/`,
> not from the templates.** The playbook is `hosts: ixp, vlt` with no limit, so it
> pushes to *every* IXP and VLT host in one run, whatever each host actually needs.
> That makes a stale or hand-edited `.rendered/` on any operator's laptop a
> fleet-wide hazard: it can overwrite the VLT fleet with an IXP config.
>
> **Incident 2026-09-02:** a sync from a working copy carrying an IXP-flavoured
> config replaced `/etc/bird/bird.conf` on all three VLT hosts. The live
> `ExportFilter` became an unconditional `reject;`, so the probing `/48`s stopped
> being announced to Vultr, probe replies had no route back, and
> `saimiris.replies` fell from ~4M/hour to **zero for 28 hours**. The `protocol
> bmp` block was lost too, and `VultrUplinkPeer` regressed to the self-pointing
> next-hop that commit `3f65351` had fixed. Probes kept being sent the whole
> time, which is why it presented as "sending but not receiving" rather than as a
> dead agent.
>
> **To deploy to one group only**, always pass a limit:
> ```bash
> ansible-playbook -i inventory/ -e "base_dir=$(pwd)" -e @secrets/secrets.yml \
>   --vault-password-file .password playbooks/sync-bird.yml --limit vlt
> ```
> Run `make render-config` first so `.rendered/` matches the templates, and
> verify the rendered file before pushing — for VLT, `ExportFilter` must match
> `2a0e:97c0:8a0::/44+` and the BGP protocol is named `VultrUplink` (the IXP
> configs use `Vultrv4`/`Vultrv6`, a quick way to spot the wrong config on a
> host). `sudo -n true` works on these hosts, so `--ask-become-pass` is optional.

**Files:**
- `templates/config/{ixp,vlt}/{...}/bird/bird.conf.j2` - Main BIRD configuration (rendered)
- `templates/config/shared/bird/bird.service` - Systemd unit, installed by `sync-bird` on VLT hosts only (IXP hosts run BIRD in Docker and have no unit; core BIRD is managed by hand)

### WireGuard (VPN)
**Command:** `make sync-wireguard`

**Process:**
- Runs `playbooks/sync-wireguard.yml` with sudo (requires BECOME password)
- Deploys the rendered `.rendered/{hostname}/wireguard/*.conf` (rendered from `templates/config/{core,ixp}/{hostname}/wireguard/`) → `/etc/wireguard/`
- Restarts `wg-quick@<iface>` only for interfaces whose config **changed** (restarting a tunnel drops the BGP session over it). Tunnels: coreams01 `wg0` ↔ ixpfra01 `wg0` (`ffff:cafe::/126`), coreams01 `wg1` ↔ ixpams01 `wg0` (`ffff:beef::/126`), coreams01 `wg2` ↔ ixpcdg01 `wg0` (`ffff:babe::/126`, UDP 51823 on the core). Each carries a Core BGP session that gives the IXP router `2a06:de00:50::/48` to announce; an IXP host without a tunnel (ixpams02, ixpcdg02) cannot announce it
- Each tunnel has a `PresharedKey` (`wireguard.psk.*` in the vault): post-quantum hardening of the Curve25519-only handshake. Both ends must get the same key, so deploy both ends together
- `sudo -n true` works on these hosts, so `--ask-become-pass` is optional. Use `--limit` to deploy one tunnel at a time
- Targets: core, ixp groups

### IP forwarding (and Docker's FORWARD policy)
The first play of `playbooks/install-bird.yml` is tagged `forwarding` and runs on
core, ixp and vlt (including hosts with BIRD in Docker). It writes
`net.ipv4.ip_forward=1` and `net.ipv6.conf.all.forwarding=1` to
`/etc/sysctl.d/90-nxthdr-forwarding.conf`. Run it alone with:

```bash
ansible-playbook -i inventory/ playbooks/install-bird.yml --tags forwarding --limit <host>
```

**Gotcha (Debian 13):** trixie no longer reads `/etc/sysctl.conf`. If forwarding
is off when dockerd starts, Docker switches it on itself and sets the iptables
and ip6tables `FORWARD` policy to `DROP`, so the host stops routing transit
traffic. This black-holed AMS transit for about 13 hours on 2026-12-05. After
rebooting an IXP host, check `sudo iptables -S FORWARD` and
`sudo ip6tables -S FORWARD`: a `-P FORWARD DROP` there is this bug. VLT hosts
have a `DROP` FORWARD policy from ufw on purpose; that is fine.

### PeerLab IPv6 NAT
`playbooks/install-peerlab-nat.yml` (hosts: `ixp`) installs `peerlab-nat.service`,
a oneshot systemd unit that adds ip6tables `MASQUERADE` rules toward
`tailscale0` for the PeerLab prefixes (`2a06:de00:5b::/48`, `2a06:de00:5c::/48`).
Tailscale peers drop packets whose source is not the sending node's tailnet
address, so traffic to PeerLab users must be masqueraded. There is no
iptables-persistent snapshot; the unit checks each rule before adding it. It is
not part of `make ixp-setup`: run it on a new IXP host with `--limit <host>`.
Check with `sudo ip6tables -t nat -S POSTROUTING | grep PeerLab`.

### Journal size
`playbooks/install-journald-limits.yml` caps the systemd journal at 500 MB on every host (`/etc/systemd/journald.conf.d/50-nxthdr-size.conf`). Run it on new hosts.

### GRUB boot record (Ubuntu)
`playbooks/install-grub-boot-fix.yml` adds a drop-in so Ubuntu 26.04's `grub2-common.service` waits for the `/boot` mount (otherwise it can fail after every reboot with `cannot read /boot/grub/grubenv`). Only coreams01 has the unit; Debian hosts are skipped.

### SSH host keys (post-quantum)
`playbooks/install-openssh-backports.yml` installs OpenSSH from trixie-backports
on the **Debian 13** hosts (VLT and every IXP host) and serves the hybrid
`ssh-mldsa44-ed25519` host key next to the existing ones. coreams01 is
skipped: it runs Ubuntu 26.04 LTS with OpenSSH 10.2, which negotiates
`mlkem768x25519` key exchange but has no ML-DSA host key (that needs 10.6).
unattended-upgrades is allowed to update the backported packages
(`53nxthdr-backports`). New Debian 13 hosts: run it with `--limit <host>`.

## Certificate Management

**Process:**
- `proxy` (IPv6) container generates Let's Encrypt certificates via Caddy
- Certificates are automatically available to both proxy containers

**Exception: Redpanda's public TLS listener (`dmz_tls`, port 9093)** uses a
**private CA**, not Let's Encrypt. `redpanda.nxthdr.dev` resolves to Redpanda's
own dmz address (`cafe:100::b`), so Caddy cannot answer an HTTP challenge for it,
and every client is ours anyway: the VLT agents pin the CA (`auth_ssl_ca_pem` in
the saimiris config).
- CA cert/key, server cert/key: `redpanda.tls.*` in the vault, rendered to
  `/home/nxthdr/redpanda/config/tls/` (`*.key` files are rendered 0600)
- Server cert: SAN `redpanda.nxthdr.dev`, P-384, **expires 2031-12-03**. To
  reissue, sign a new one with `redpanda.tls.ca_key`, update the vault, sync,
  `docker restart redpanda`
- The listener is advertised as `redpanda.nxthdr.dev` (not the IP) because
  clients check the certificate against the advertised name
- Port 9093 is opened in `playbooks/install-core-firewall.yml`. That playbook's `docker-dmz-ip6tables` unit (service plus a 1-minute timer) also owns the `DOCKER-USER` ACCEPT for the dmz /80; there is no iptables-persistent on any host
- It is the **only** public Kafka listener: the plaintext `dmz` listener (9092)
  was removed in 2026-12. saimiris-gateway, risotto and pesto use the internal
  `backend` listener (`[2a06:de00:50:cafe:10::103]:9092`, no auth, host-local);
  the VLT agents and saimprowler use `redpanda.nxthdr.dev:9093` with `SASL_SSL`

**Workflow for new proxied services:**
1. Update proxy configuration in templates (`proxy/config/Caddyfile.j2` and `proxy-ipv4/config/Caddyfile`)
2. Add the site to `SITES` in `ops/verify.py`, merge, pull `main`, then run `make deploy SERVICE=proxy` and `make deploy SERVICE=proxy-ipv4`. Caddy in `proxy` gets a Let's Encrypt certificate for the new site when it loads the config (ACME HTTP/TLS-ALPN challenge, no DNS-01); `proxy-ipv4` bind-mounts `proxy`'s certificate directory

## Secrets Management

**Vault File:** `secrets/secrets.yml` (encrypted with Ansible Vault)

**Commands:**
- `make edit-secrets` - Edit encrypted secrets file (interactive, for humans)
- Requires `.password` file in repo root (gitignored)

**Setup:**
```bash
echo "<VAULT_PASSWORD>" > .password
```

**Editing secrets programmatically (for Claude / CI):**

Since `make edit-secrets` opens an interactive editor, use this 3-step process instead:

1. **Decrypt** to a temporary file:
   ```bash
   ansible-vault decrypt --vault-password-file .password secrets/secrets.yml --output /tmp/secrets_plain.yml
   ```

2. **Edit** the plaintext file at `/tmp/secrets_plain.yml` using the Edit tool.

3. **Re-encrypt** and clean up:
   ```bash
   ansible-vault encrypt --vault-password-file .password /tmp/secrets_plain.yml --output secrets/secrets.yml
   rm -f /tmp/secrets_plain.yml
   ```

Always delete the plaintext file immediately after re-encrypting.

## Common Tasks

### Update Container Configuration
1. Edit template in `templates/config/{group}/{hostname}/{service}/` (VLT: `templates/config/vlt/{service}/`)
2. Merge it, pull `main`, then run `make deploy SERVICE=<container>` (add `HOST=` on IXP/VLT). It syncs the files, applies Terraform changes if there are any, and restarts the containers that mount a changed file

### Update Container Image Version
1. For core: edit `terraform/coreams01.tf` directly
2. For IXP: edit `terraform/modules/ixp/main.tf` (applies to all IXP servers)
3. For VLT: edit `terraform/modules/vlt-containers/main.tf` (applies to all VLT servers)
4. Merge it, pull `main`, then run `make deploy SERVICE=<container>` (IXP/VLT: `HOST=<host>` for one host first, then `HOST=all`)

Renovate can update image versions directly in the module files.

#### Pinned images — do not bump without testing on the host

Three images are held below their latest release because newer builds are known to
break *this* hardware or *this* config. Each has a `PINNED` comment block at the
resource explaining the failure and how to test a candidate, plus an
`allowedVersions` ceiling and `automerge: false` in `renovate.json` — the ceiling
blocks the known-bad range, and `automerge: false` stops anything inside the allowed
range landing unreviewed. A pin without both walks forward again within days.

| image | pinned at | breaks because | test before raising |
|---|---|---|---|
| `clickhouse/clickhouse-server` | `26.5.1` | coreams01 is an Intel Atom C2750 — SSE4.2 but no AVX. Builds ≥26.5.3 abort with `Illegal instruction` in the entrypoint; the whole data platform goes down. | `docker run --rm clickhouse/clickhouse-server:<ver> clickhouse local -q 'SELECT 1'` on coreams01 |
| `matrixdotorg/synapse` | `v1.155.0` | Auth is delegated to MAS via MSC3861 under `experimental_features.msc3861`, removed after v1.155.0. Newer versions exit at startup, taking Matrix **and alert delivery** with them. | Requires porting `homeserver.yaml` to the top-level `matrix_authentication_service` block in the same change — see `docs/pages/reference/mas-migration.md` |
| `grafana/alloy` | `v1.19.0` | v1.19.1 aborts at startup on **ixpcdg01** only (`fatal error: runtime: split stack overflow`), even on `alloy --version`; that host then ships no metrics or logs. Cause unknown — cdg01 and cdg02 match on image digest, config, kernel, Docker, libseccomp, rlimits and CPU flags. | `docker run --rm grafana/alloy:<ver> --version` **on ixpcdg01 specifically** |

Two lessons these encode, both learned the hard way (incidents 2026-08-03 and
2026-08-26): `make apply` is fleet-wide and untargeted, so queued bumps land
together and a single deploy can take out several services at once — and a bump
that is fine on eight hosts can still be fatal on the ninth, so "it works here"
is not evidence.

### Roll Back a Failing Service

Most first-party services track the floating `ghcr.io/nxthdr/*:main` tag via a `data.docker_registry_image` + `pull_triggers` block, so the running version is **not recorded in git** and re-running `make apply` does **not** roll back (it re-pulls the same `:main`). To roll back you must repoint the reference at an immutable image (a `@sha256:` digest or immutable tag), then apply **scoped** with `-target` (never `make apply`, which would drag every other `:main` service forward at once). The full runbook — finding the last-good digest (host `docker images --digests`, Loki, GHCR), pinning it, scoped apply, verify, and the un-pin follow-up — is the `rollback` skill (`.claude/skills/rollback/SKILL.md`). Floating-tag services: `:main` first-party (risotto, pesto, saimiris [all VLT], saimiris-gateway, peerlab-gateway, nxthdr.dev, blog, docs, peers) and `:latest` third-party (tailscale [all IXP], bgpalerter).

### Update BIRD Configuration
1. Edit the template: `templates/config/ixp/{hostname}/bird/bird.conf.j2` (IXP, per-host) or `templates/config/vlt/bird/bird.conf.j2` (VLT, shared)
2. Run `make render-config` (`sync-bird` copies from `.rendered/`, it does not render)
3. Run `make verify-baseline`, and `make verify-compare` after the next step
4. Run `make sync-bird` (requires sudo password; targets `ixp`+`vlt`, not core; prefer `ansible-playbook ... playbooks/sync-bird.yml --limit <host>`, see above)

### Update WireGuard Configuration
1. Edit the template: `templates/config/{core,ixp}/{hostname}/wireguard/wg*.conf.j2`
2. Run `make sync-wireguard` (requires sudo password)

### Add New Service to Core Server
1. Create config directory: `templates/config/core/coreams01/{service}/`
2. Add Jinja2 templates (`.j2` extension) or static files
3. Add Terraform resources in `terraform/coreams01.tf`:
   - `docker_image` resource
   - `docker_container` resource
   - Network attachments, volumes, environment variables
4. Merge, pull `main`, then run `make deploy SERVICE=<container>` (the config directory must be named like the container, `-` and `_` being interchangeable)

### Add New IXP Server
1. Add host to `inventory/inventory.yml` under the `ixp` group
2. Add per-host configs under `templates/config/ixp/{hostname}/` (`bird/`, `wireguard/`)
3. Run `make render-terraform` and `terraform -chdir=./terraform init`
4. Run `make ixp-setup` (user, Docker, hsflowd, rsyslog, `install-bird.yml` including the forwarding play, WireGuard packages)
5. Run `playbooks/install-peerlab-nat.yml --limit <host>` (not part of `ixp-setup`) and, for a host with `bird_image:`, `playbooks/install-bird-docker.yml --limit <host>` (installs the `birdc` wrapper)
6. Run `make sync-bird` / `make sync-wireguard` (with `--limit <host>` via `ansible-playbook` to keep the blast radius small), `make sync-config`, then `terraform -chdir=terraform apply -target=module.ixp_<host>` and `make backup-state`

The provider block, module call, and config rendering are all generated automatically from inventory. `make ixp` does steps 4 and 6 in one go, but its final step is an untargeted `make apply`.

### Add New VLT Server

**Recommended: single command**
```
make render-terraform && terraform -chdir=./terraform init && make vlt
```
`make vlt` runs the full sequence: `render-terraform` → `vlt-infrastructure` → `vlt-setup` → `vlt-config`.

**Step-by-step (if resuming a failed run):**
1. Add host to `inventory/inventory.yml` under the `vlt` group (include `uniprobe0` and `ansible_host`)
   - Hostname format: `vlt{region}{index}` where `region` is a 3-char Vultr region code (e.g., `sgp`, `atl`, `cdg`)
   - `uniprobe0`: assign the next available `/48` from `2a0e:97c0:8a0::/44` space
   - `ansible_host`: `{region}{index}.vlt.infra.nxthdr.dev`
2. Run `make render-terraform` to regenerate `vlt.tf`, `docker-providers.tf`, and `terraform.tfvars`
3. Run `terraform -chdir=./terraform init` (to pick up new provider aliases)
4. Run `make vlt-infrastructure` — provisions the Vultr server and DNS. **Must complete before the next step** so Terraform state has the server's IPs (required to render the BIRD config).
5. Run `make vlt-setup` — installs OS packages, Docker, BIRD binary, network config. Note: `vlt-setup` requires the initial root SSH password from the Vultr console for servers where SSH key injection did not succeed. **`vlt-setup` does NOT start BIRD** — the binary is installed but the service file and config are not deployed yet.
6. Run `make vlt-config` — deploys rendered BIRD config + systemd service, **starts BIRD**, then runs `make apply` (untargeted: check `terraform -chdir=terraform plan` for unrelated image bumps first) to deploy Saimiris/Alloy containers.

**Important:** VLT server configs (BIRD, Saimiris, Alloy) are all **template-based** from the shared `templates/config/vlt/` (IXP, by contrast, uses per-host `templates/config/ixp/{hostname}/` templates; neither group uses a static `networks/` directory). The BIRD config is rendered with the server's actual IPv6 address from Terraform output. `render_config.py` will exit with an error if a VLT host in inventory is missing from Terraform state — this means `vlt-infrastructure` must run before `vlt-setup`/`vlt-config`.

The provider block, module call, VLT server entry, and config rendering are all generated automatically from inventory.

### Remove VLT Server(s)

1. Remove the host entry (or entries) from `inventory/inventory.yml`.
2. Run `make vlt-prune`. It will automatically:
   - Compare inventory with Terraform state to find removed servers
   - Show the list and ask for confirmation
   - Remove Docker container resources from Terraform state (containers are destroyed with the VM)
   - Re-render Terraform files and re-initialize providers
   - Destroy the Vultr VMs and DNS records via `terraform apply`

## ClickHouse Databases

The infrastructure uses ClickHouse for storing time-series data. Database schemas are defined in `clickhouse-tables/`:

### BMP Database (`bmp`)
**Purpose**: Store BMP (BGP Monitoring Protocol) messages from Risotto

**Tables**:
- `from_kafka` - Kafka engine table consuming from the `risotto` topic
- `updates` - Route Monitoring, one row per prefix update (`updates_mv`). `initial_dump` flags the table dump sent after a Peer Up (not routing changes)
- `peer_events` - Peer Up and Peer Down (`peer_events_mv`)
- `sessions` - BMP session Initiation and Termination, including synthetic terminations when a session ends without one, and `collector_start` events (`sessions_mv`)
- `end_of_ribs` - End-of-RIB markers: a peer's table dump is complete for a RIB view and address family (`end_of_ribs_mv`)
- `stats` - Statistics Reports, one row per counter (`stats_mv`)

**Key Fields**: router address, peer address, prefix, AS path, BGP attributes, timestamps, BMP session (`router_addr`, `router_port`, `session_start_ns`) and `sequence` (a gap within a session means lost messages)

**TTL**: 7 days for every table (the logs above)

**Routing state** (`bmp-state.sql`, generated by `risotto/integration/state_views.py`: edit the generator and copy its output here; apply by re-running the file, which is idempotent):
- `rib` - **raw storage, not the current state**: the latest version of every route received, including routes of peers that went down and of BMP sessions that ended. Never read it directly to answer "what does this router have now"
- Current routes, with Peer Down applied and `stale` (session ended) / `refreshing` (being re-sent) flags, pre- **and** post-policy rows (filter `is_post_policy`):
  - `rib_router(router = '<addr>', peer = '::')` - one router (`peer` = one neighbor, or `'::'` for all)
  - `rib_prefix(prefix = '<addr>', len = <n>)` - one prefix on every router
  - `rib_source_asn(asn = <n>)` - routes originated by one AS
  - `rib_current` - every router (computes the whole state; slow)
- `rib_peer_state`, `rib_router_sessions`, `rib_collector_runs`, `rib_peer_eors` - internal lifecycle state of the views
- A router appears under the address its BMP session comes from. IXP routers moved theirs to their tunnel addresses (`2a06:de00:50:ffff:{cafe,beef,babe}::1`); routes under an old address show `stale = true` until they expire

```sql
SELECT peer_addr, peer_asn, count() FROM bmp.rib_router(router = '2a06:de00:50:ffff:beef::1', peer = '::')
WHERE is_post_policy AND NOT stale GROUP BY ALL
```

### Public Read-Only Access (chproxy)

ClickHouse is reachable from outside the infrastructure via `chproxy` at `https://clickhouse.nxthdr.dev`, with hardcoded read-only credentials `read:read` (see `templates/config/core/coreams01/chproxy/config/config.yml` — not a secret). Use this for ad-hoc queries, dashboards, and scripts instead of SSH-ing to the core and running `clickhouse-client`.

**chproxy only accepts the query as a GET URL parameter.** Sending it as a POST body causes chproxy to forward un-decoded form data to ClickHouse and you get a `Syntax error` on `%3E` (the encoded `>`). Use `curl -G --data-urlencode`:

```bash
curl -s -G 'https://clickhouse.nxthdr.dev/?user=read&password=read' \
  --data-urlencode 'query=SELECT count() FROM bmp.updates WHERE time_received_ns > now() - INTERVAL 5 MINUTE FORMAT PrettyCompact'
```

### Flows Database (`flows`)
**Purpose**: Store network flow data from sFlow collectors

**Tables**:
- `from_kafka` - Kafka engine table consuming from `pesto-sflow` topic
- `records` - MergeTree table storing flow records
- `from_kafka_mv` - Materialized view transforming Kafka data

**Key Fields**: source/destination IPs, ports, protocol, packet length, sampling rate

**TTL**: 7 days

**Note**: Only IPv6 flow samples are processed (counter samples filtered at producer)

### ClickHouse Geoip / ASN Lookups

IPInfo dictionaries are available for mapping IP addresses to country and ASN. The lookup requires two steps because IPInfo uses a pointer table:

```sql
-- Step 1: look up the pointer for an address
-- Step 2: use the pointer to look up country/ASN string fields

SELECT
    reply_src_addr,
    dictGetString('ipinfo.country_asn_val', 'asn',
        dictGetUInt64('ipinfo.country_asn_net', 'pointer',
            tuple(toIPv6(reply_src_addr)))) AS asn,
    dictGetString('ipinfo.country_asn_val', 'as_name',
        dictGetUInt64('ipinfo.country_asn_net', 'pointer',
            tuple(toIPv6(reply_src_addr)))) AS as_name,
    dictGetString('ipinfo.country_asn_val', 'country',
        dictGetUInt64('ipinfo.country_asn_net', 'pointer',
            tuple(toIPv6(reply_src_addr)))) AS country,
    count() AS replies
FROM saimiris.replies
WHERE probe_src_addr IN ('2a0e:97c0:8a4:42:0:0:1:0')
GROUP BY reply_src_addr, asn, as_name, country
ORDER BY replies DESC
```

Available string fields in `ipinfo.country_asn_val`: `asn`, `as_name`, `country`, `country_name`.

### Saimiris Database (`saimiris`)
**Purpose**: Store active measurement results from probing agents

**Tables**:
- `from_kafka` - Kafka engine table consuming from `saimiris-replies` topic
- `replies` - MergeTree table storing probe replies
- `from_kafka_mv` - Materialized view transforming Kafka data

**Key Fields**: agent ID, probe/reply addresses, TTL, ICMP type/code, MPLS labels, RTT (`UInt16`, in **tenths of milliseconds** — divide by 10 to get ms, e.g. `rtt / 10.0 AS rtt_ms`)

**TTL**: 7 days

## Directory Structure

```
infrastructure/
├── .password              # Vault password (gitignored)
├── .rendered/             # Rendered configs with secrets (gitignored)
├── Makefile               # Main automation commands
├── inventory/
│   └── inventory.yml      # Server inventory and variables
├── secrets/
│   └── secrets.yml        # Encrypted secrets (Ansible Vault)
├── ops/                   # make deploy, make verify, state backups, and their tests
├── render/                # Python rendering scripts
│   ├── render_config.py   # Renders Docker configs
│   └── render_terraform.py # Renders Terraform files
├── clickhouse-tables/     # ClickHouse database schemas
│   ├── bmp/               # BGP monitoring database
│   ├── flows/             # Flow monitoring database
│   └── saimiris/          # Active measurements database
├── templates/
│   ├── config/            # Jinja2 templates for configs
│   │   ├── core/          # Core server configs
│   │   ├── ixp/           # Per-host IXP configs ({hostname}/)
│   │   ├── vlt/           # Shared VLT configs
│   │   └── shared/        # Common configs
│   └── terraform/         # Jinja2 template for tfvars
│       └── terraform.tfvars.j2
├── terraform/             # Terraform configuration
│   ├── coreams01.tf       # Core server resources (static)
│   ├── providers.tf       # Provider requirements and non-docker providers (static)
│   ├── docker-providers.tf # Docker provider blocks (generated from inventory)
│   ├── ixp.tf             # IXP module calls (generated from inventory)
│   ├── vlt.tf             # VLT module calls + locals (generated from inventory)
│   ├── vlt-infrastructure.tf # Vultr servers and DNS for VLT (static)
│   ├── terraform.tfvars   # Rendered from secrets (gitignored)
│   └── modules/
│       ├── ixp/           # Shared IXP container definitions
│       ├── vlt-containers/ # Shared VLT container definitions
│       └── vlt-server/    # Vultr server provisioning
├── playbooks/             # Ansible playbooks
│   ├── sync-config.yml    # Sync Docker configs
│   ├── sync-bird.yml      # Sync BIRD configs
│   ├── sync-wireguard.yml # Sync WireGuard configs
│   └── install-*.yml      # Provisioning playbooks
└── docs/
    └── README.md          # Detailed documentation
```

## Important Notes

### File Rendering Rules
- Files with `.j2` extension are rendered as Jinja2 templates
- Shell scripts (`.sh`) automatically get executable permissions
- Non-template files are copied as-is

### Template Context Variables
Available in Jinja2 templates:
- `inventory_hostname` - Current host name (e.g., `coreams01`)
- Group vars from `inventory.yml`
- Host-specific vars from `inventory.yml`
- All secrets from `secrets/secrets.yml`

### Terraform State

The state is a single local file (`terraform/terraform.tfstate`, gitignored) on
the deployment machine. It holds plaintext secrets, so it cannot be committed.

- **Backups:** `make deploy` copies it to `coreams01` and `ixpfra01` (`/home/nxthdr/terraform-state/`, last 30 versions), encrypted with the vault password, and reads each copy back. After any Terraform command run by hand (`make apply`, `make vlt`, `make vlt-prune`...), run `make backup-state`
- **Restore:** `make restore-state` (newest), or `make list-state-backups` then `FILE=<name>`
- **No shared locking: deploy from one machine at a time.** A second deployment machine needs a remote backend with locking first
- Without the vault password the backups are useless: keep it outside the deployment machine too
- Details: `docs/pages/reference/terraform-state.md`

## Backups

### PostgreSQL — `make backup-postgres`

Dumps **all** databases from `coreams01` to `backups/postgres/` on the machine
you run it from (gitignored). This is the only copy of the platform's
unreconstructable state:

| database | holds |
|---|---|
| `mas` | every user identity — the auth source of truth post-syn2mas |
| `peerlab_gateway` | ASN and prefix leases |
| `saimiris` | per-user limits, prefix allocations, probe accounting |
| `synapse` | Matrix rooms, messages, state |

`pg_dumpall` runs over the container's local socket, which `pg_hba.conf` grants
`trust`, so **no password or vault access is needed**. The dump is gzipped
remotely before transfer. The target verifies gzip integrity and that ≥4
databases are present, deleting the output and failing loudly otherwise — a
silently truncated dump that looks like a backup is worse than none. Keeps the
most recent 14.

**To restore** (verify in a throwaway container first, never straight into prod):

```bash
gzip -dc backups/postgres/postgresql-<stamp>.sql.gz | \
  docker exec -i postgresql psql -U <POSTGRES_USER>
```

Two errors are expected and harmless when restoring as the same superuser:
`current user cannot be dropped` and `role "postgres" already exists`.

**Known limitations:** it is manual, and the copy lands on the operator's
machine only. Pushing dumps off-host is the next step.

⚠️ Dumps contain **personal data**. This matters for GDPR erasure
(`roadmap#44`): an erased user still exists in retained dumps, so the erasure
runbook must account for them.

### Docker disk growth — `make docker-maintenance`

Installs a logrotate drop-in (`copytruncate`, so it caps the logs of containers
that already exist without recreating them) and a weekly `docker-prune.timer`
that removes unused images older than 14 days. The 14-day window is deliberate:
the `rollback` skill resolves last-good digests from `docker images --digests`,
and floating `:main` tags are not pinned in git, so the host image list is the
only record of what was running.

Note that the per-container `log_opts` in the Terraform modules only take effect
when a container is **replaced**, and `/etc/docker/daemon.json` log defaults
require a **docker daemon restart** (which restarts every container). Hence
logrotate.

### Manual Configuration
Some tasks require manual intervention:
- **Grafana admin password:** `docker exec -ti grafana grafana cli admin reset-admin-password <PASSWORD>`
- **Alertmanager state dir ownership:** `sudo chown 65534:65534 /home/nxthdr/alertmanager/data`

  Alertmanager runs as `nobody` (uid 65534) but the bind-mounted
  `--storage.path=/data` host directory is created owned by `nxthdr` (1001), so
  the container cannot write to it. It fails **silently as far as alerting is
  concerned** — the service starts and alerts fine, and the only symptom is two
  log lines every maintenance interval:

  ```
  component=silences err="open /data/silences.<id>: permission denied"
  component=nflog    err="open /data/nflog.<id>: permission denied"
  ```

  Consequences, both of which persisted unnoticed from Nov 2024 to 2026-08-26:
  - **Silences are lost on every container restart or replacement.** Any
    `make apply` that bumps the alertmanager image silently un-silences
    everything, so known-noise alerts (the Frankfurt LocIX outage) start paging
    again with no indication why.
  - **The notification log is lost too**, so alertmanager re-notifies alerts it
    had already sent, spamming the Matrix room after a restart.

  Verify with `ls -la /home/nxthdr/alertmanager/data` — it should contain
  `silences` and `nflog` owned by `nobody`. An **empty** directory means the
  chown is missing and no silence you create will outlive the next restart.

### Alerting Pipeline

Alerts flow through: **Prometheus → Alertmanager → Hookshot webhook → Matrix room**

**To read/triage what is firing right now, use the `check-alerts` skill** (`.claude/skills/check-alerts/`). It fetches the internal Alertmanager v2 API from the core host (no vault, no basic-auth — the public endpoint's password is in `secrets.yml`, and decrypting it is blocked by the auto-classifier) and separates real alerts from known-noise (the Frankfurt LocIX BGP outage). `Host_Out_Of_Memory` on a VLT host is **not** noise: triage attaches a diagnostic hint to it and keeps it in NEEDS ATTENTION. Don't hand-roll the curl.

- **Prometheus** scrapes all services and evaluates alert rules from `templates/config/core/coreams01/prometheus/config/alerts.yml`
- **Alertmanager** receives firing/resolved alerts and forwards them to the Hookshot generic webhook
- **Hookshot** bridges the webhook payload into the Matrix alert room (`!YVTFkTAELHJcMYskMC:nxthdr.dev`)
- **Hookshot webhook URL** is stored in `secrets.yml` under `alertmanager.hookshot_webhook_url`

#### Silencing alerts

Alertmanager has a UI behind HTTP basic auth at **https://alertmanager.nxthdr.dev** (`admin` / shared admin password; Caddy `basic_auth` using `alertmanager.hashed_password` from `secrets.yml`). Use it to create/expire silences when an issue is known and tracked. The full procedure (UI and v2-API methods, useful label matchers, the LocIX example) is in `docs/pages/reference/alert-silences.md`. Scope silences to the specific instance/session and always set an expiry + comment.

#### Hookshot Webhook Transformation

Hookshot uses a JavaScript transformation function to format alerts with icons and markdown. The function lives in the Matrix room state event `uk.half-shot.matrix-hookshot.generic.hook` (state_key: `alertmanager`) under `transformationFunction` — **not** in any config file. It survives Hookshot restarts but not webhook re-creation; there is no bot command to update it.

To modify it: see `docs/pages/reference/hookshot-transformation.md` for the full procedure (create temp MAS admin user → PUT the room state event via Matrix client-server API → deactivate temp user).

## Matrix Authentication Service (MAS)

Authentication for Synapse is delegated to MAS (MSC3861 native OIDC). MAS runs at `auth.nxthdr.dev` and federates to Auth0 for actual credentials.

**Topology:**
```
Client ──OIDC──► MAS (auth.nxthdr.dev) ──OIDC upstream──► Auth0
                   │
                   └──MSC3861──► Synapse (matrix.nxthdr.dev)
```

**What MAS owns:**
- All user auth (there are no Synapse-local passwords anymore)
- Access token issuance and introspection
- Compatibility `/login`/`/logout` endpoints for legacy clients
- User registration (gated on Auth0 identity)

**What it does *not* touch:**
- Appservices (Hookshot) — they use appservice tokens and bypass MAS entirely
- Room state, messages, federation — all still Synapse

### One-time migration runbook (syn2mas)

Performed 2026-04-20. The full step-by-step procedure, the two gotchas (distroless MAS image + IPv6 DB URI; `oidc_providers` reconstruction), and the rollback steps live in `docs/pages/reference/mas-migration.md` to keep this file lean. Read that file if you ever need to redo the migration or recover from one.

### Admin operations

Available `mas-cli manage` subcommands: `register-user`,
`issue-compatibility-token`, `lock-user`, `unlock-user`, `set-password`,
`kill-sessions`, `provision-all-users`. There's no `list-users`; query the
`users` table in the `mas` Postgres DB directly if you need a listing.

The old `registration_shared_secret` flow in Synapse admin API is inert post-migration.

## Troubleshooting

### Configuration not applied
- Check if Terraform detected changes: `terraform -chdir=./terraform plan`
- If no changes, manually restart container: `docker restart <container>`

### Secrets decryption fails
- Verify `.password` file exists and contains correct password
- Test with: `make edit-secrets`

### Ansible connection fails
- Verify SSH access: `ssh nxthdr@{location}.{group}.infra.nxthdr.dev` (e.g. `ams01.ixp.infra.nxthdr.dev`)
- Check inventory file for correct `ansible_host`

### Rendering fails
- Check for undefined variables in templates
- Verify secrets file contains required keys
- Review error output from `render_config.py` or `render_terraform.py`

## Best Practices

1. **Review changes:** Check what will change before applying
2. **Review Terraform plan:** Use `terraform -chdir=./terraform plan` if needed
3. **Backup before major changes:** Terraform state is **not** in git. Losing it
   means Terraform no longer knows the Vultr instances exist and the next
   `make apply` would try to **create new ones**. Run `make backup-state` before
   anything invasive. See "Terraform State" above.
4. **Use descriptive commit messages:** Infrastructure changes should be well-documented
5. **Test on single host first:** For multi-host changes, test on one server before rolling out
6. **Keep secrets secure:** Never commit `.password` or `.rendered/` directory
7. **Document manual steps:** Update this file when adding new manual configuration requirements

## Quick Reference

| Task | Command | Requires Sudo |
|------|---------|---------------|
| VLT agent status | `make vlt-status` | Yes |
| Deploy a service | `make deploy SERVICE=<container> [HOST=<host>\|all] [PLAN=1]` | No |
| Check the platform | `make verify` | No |
| Check around a manual change | `make verify-baseline`, then `make verify-compare` | No |
| Back up / restore the Terraform state | `make backup-state` / `make restore-state` | No |
| Untargeted deployment (avoid: applies every queued image bump) | `make apply` | No |
| Render configs | `make render` | No |
| Sync configs | `make sync-config` | No |
| Update BIRD | `make sync-bird` | Yes |
| Update WireGuard | `make sync-wireguard` | Yes |
| Edit secrets | `make edit-secrets` | No |
| Backup PostgreSQL | `make backup-postgres` | No |
| Install log rotation + image prune | `make docker-maintenance` | Yes |
| Add VLT server (full) | `make render-terraform && terraform -chdir=./terraform init && make vlt` | Yes (vlt-setup) |
| Remove VLT server(s) | `make vlt-prune` | No |
| Destroy infrastructure | `make destroy` | No |
| Restart container | `docker restart <name>` | On remote host |
