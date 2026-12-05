# Network Configuration

This guide covers BIRD (BGP routing) and WireGuard (VPN) configuration management.

## BIRD Configuration

BIRD is used for BGP routing on core, IXP, and VLT servers to announce AS215011 routes.

How it runs depends on the group:

| Group | BIRD runs as | Restart | Logs |
|---|---|---|---|
| IXP (all hosts, `bird_image:` in the inventory) | the Terraform-managed `bird` Docker container (`ghcr.io/nxthdr/bird`) | `docker restart bird` | `docker logs bird` |
| VLT | native binary under the systemd `bird.service` | `sudo systemctl restart bird` | `sudo journalctl -u bird` |
| Core | native binary under systemd, managed by hand | `sudo systemctl restart bird` | `sudo journalctl -u bird` |

On IXP hosts there is no native `bird` binary and no `bird.service`. `/usr/local/sbin/birdc` is a wrapper around `docker exec bird birdc`, so `sudo birdc ...` works the same everywhere. Check that BIRD is running with `pgrep -x bird`. The cutover and rollback procedure is in `playbooks/install-bird-docker.yml`.

### Configuration Files

BIRD configurations are Jinja2 templates under `templates/config/{group}/.../bird/`:

```
templates/config/
├── core/coreams01/bird/bird.conf.j2      # core (applied manually — see warning below)
├── ixp/{hostname}/bird/
│   ├── bird.conf.j2
│   └── peerlab.conf.j2                    # optional, present on some IXP hosts
├── vlt/bird/bird.conf.j2                  # shared across all VLT hosts
└── shared/bird/bird.service              # systemd unit (installed by sync-bird on VLT hosts only)
```

!!! note "Templated and rendered"
    BIRD configs **are** Jinja2 templates. `make render` renders them — injecting the host's IPv6 address from Terraform output, secrets, and inventory vars — into `.rendered/{hostname}/bird/bird.conf`. `make sync-bird` deploys the **rendered** file, never the template directly.

### Update BIRD Configuration

1. **Edit the template** (pick the right scope):
   - IXP host: `templates/config/ixp/{hostname}/bird/bird.conf.j2`
   - All VLT hosts: `templates/config/vlt/bird/bird.conf.j2`

   ```bash
   vim templates/config/ixp/ixpams01/bird/bird.conf.j2
   ```

2. **Render, then sync to the servers**:
   ```bash
   make render-config
   make sync-bird
   ```

   `make sync-bird` does not render: it copies whatever is in `.rendered/`, so run `make render-config` first. It runs `playbooks/sync-bird.yml` against every host in the **`ixp` and `vlt`** groups (prompts for your BECOME / sudo password). To deploy to one host or group only, run the playbook with a limit:
   ```bash
   ansible-playbook -i inventory/ -e "base_dir=$(pwd)" -e @secrets/secrets.yml \
     --vault-password-file .password playbooks/sync-bird.yml --limit <host>
   ```

   !!! warning "Core BIRD is manual"
       `sync-bird` does **not** target `coreams01`. `make sync-config` rsyncs the rendered core config to `/home/nxthdr/bird/`, but applying it to `/etc/bird/bird.conf` and reloading is a manual step on the core host (`sudo cp` + `sudo birdc configure`).

3. **Verify the change**:
   ```bash
   ssh nxthdr@ams01.ixp.infra.nxthdr.dev
   sudo birdc show status
   sudo birdc show protocols all
   ```

### BIRD Playbook Details

The `sync-bird` playbook (`playbooks/sync-bird.yml`):

1. Creates the `/etc/bird` directory
2. Copies the rendered `.rendered/{hostname}/bird/bird.conf` → `/etc/bird/bird.conf`
3. Copies the rendered `peerlab.conf` if it exists
4. On hosts **without** `bird_image` (VLT): copies `templates/config/shared/bird/bird.service` → systemd, reloads the systemd daemon, then enables and reloads the BIRD service
5. On hosts **with** `bird_image` (IXP): runs `birdc configure` through the wrapper (`/etc/bird` is bind-mounted into the container), and fails if BIRD does not report a reconfiguration

**Target hosts**: `ixp`, `vlt` (not `core` — see the warning above)

### Common BIRD Operations

**Check BIRD status**:
```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev
sudo birdc show status
```

**View BGP sessions**:
```bash
sudo birdc show protocols
```

**View routing table**:
```bash
sudo birdc show route
```

**Reload BIRD configuration**:
```bash
sudo birdc configure
```

**Restart BIRD**:
```bash
docker restart bird            # IXP hosts (BIRD in Docker)
sudo systemctl restart bird    # VLT and core
```

## WireGuard Configuration

WireGuard VPN tunnels connect two IXP servers to the core server: ixpfra01 (`wg0`) ↔ coreams01 `wg0`, and ixpams01 (`wg0`) ↔ coreams01 `wg1`. ixpams02, ixpcdg01 and ixpcdg02 have no tunnel.

### Configuration Files

WireGuard configurations are Jinja2 templates under `templates/config/{group}/{hostname}/wireguard/`:

```
templates/config/
├── core/coreams01/wireguard/
│   ├── wg0.conf.j2
│   └── wg1.conf.j2
└── ixp/{ixpams01,ixpfra01}/wireguard/
    └── wg0.conf.j2          # only these two IXP hosts have a tunnel
```

!!! note "Templated and rendered"
    WireGuard configs **are** Jinja2 templates (they reference keys from `secrets.yml` and inventory vars). `make render` writes them to `.rendered/{hostname}/wireguard/`, and `make sync-wireguard` deploys the **rendered** `.conf` files.

### Update WireGuard Configuration

1. **Edit the template**:
   ```bash
   vim templates/config/core/coreams01/wireguard/wg0.conf.j2
   ```

2. **Render, then sync to the servers**:
   ```bash
   make render-config
   make sync-wireguard
   ```

   `make sync-wireguard` does not render; it deploys what is in `.rendered/` to the **`core` and `ixp`** groups (prompts for your BECOME password). Both ends of a tunnel share a PresharedKey, so deploy both ends together.

3. **Verify the tunnel**:
   ```bash
   ssh nxthdr@ams01.core.infra.nxthdr.dev
   sudo wg show
   ```

### WireGuard Playbook Details

The `sync-wireguard` playbook (`playbooks/sync-wireguard.yml`):

1. Copies the rendered `.rendered/{hostname}/wireguard/*.conf` → `/etc/wireguard/` (mode `0600`)
2. Enables and restarts `wg-quick@<iface>.service` only for the interfaces that host has a rendered config for (coreams01: `wg0`, `wg1`; ixpams01 and ixpfra01: `wg0`; other IXP hosts: none)

**Target hosts**: `core`, `ixp`

### Common WireGuard Operations

**Check tunnel status**:
```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev
sudo wg show
```

**Restart WireGuard interface**:
```bash
sudo systemctl restart wg-quick@wg0
```

**View WireGuard logs**:
```bash
sudo journalctl -u wg-quick@wg0 -f
```

**Test connectivity through tunnel**:
```bash
ping6 <remote_tunnel_ip>
```

### Generate WireGuard Keys

To create new WireGuard keys:

```bash
# Generate private key
wg genkey

# Generate public key from private key
echo "<private_key>" | wg pubkey
```

Each tunnel also has a preshared key (post-quantum hardening of the Curve25519 handshake):

```bash
wg genpsk
```

Store the keys in `secrets/secrets.yml` (`make edit-secrets`). Private keys live under `wireguard.<hostname>.<iface>` and preshared keys under `wireguard.psk.<core>_<ixp>`:

```yaml
wireguard:
  ixpfra01:
    wg0: "<private_key>"
  psk:
    coreams01_ixpfra01: "<preshared_key>"
```

Vault keys are merged at the top level of the template context (no `secrets.` prefix), so the templates use:
```ini
[Interface]
PrivateKey = {{ wireguard.ixpfra01.wg0 }}

[Peer]
PresharedKey = {{ wireguard.psk.coreams01_ixpfra01 }}
```

## Network Topology

### Core to IXP Tunnels

```
┌─────────────┐                    ┌─────────────────────┐
│  coreams01  │◄──── WireGuard ────►│ ixpams01, ixpfra01  │
│  (Core)     │      Tunnels        │ (IXP)               │
└─────────────┘                    └─────────────────────┘
      │                                    │
      │ Announces                          │ Peers with
      │ 2a06:de00:50::/44                 │ other ASes
      │                                    │
      └────────────────────────────────────┘
           Traffic flows through AS215011
```

### Prefix Announcements

- **Core services**: `2a06:de00:50::/44`
  - Announced by core to IXP servers
  - IXP servers propagate to Internet via BGP

- **Probing infrastructure**: `2a0e:97c0:8a0::/44`
  - Announced by VLT servers
  - Enables unicast/anycast measurements

## Firewall Configuration

### Docker Firewall Rules

Docker adds raw PREROUTING DROP rules for container addresses. `playbooks/install-core-firewall.yml` installs the `docker-dmz-ip6tables` service and timer on coreams01, which re-apply after every Docker restart (and every minute):

- a `DOCKER-USER` ACCEPT for the DMZ `2a06:de00:50:cafe:100::/80`, so routed traffic reaches the DMZ containers
- `FORWARD` policy DROP for IPv4 and IPv6: anything coreams01 forwards must be accepted by a rule first. To forward something new (for example transit over `wg0`/`wg1`), add an ACCEPT in `DOCKER-USER` in that script
- raw PREROUTING ACCEPT rules for each published DMZ service port (proxy 80/443, Kafka 9093, BMP 4000, sFlow 6343, RTR 3323/8323)

To expose a new DMZ port, add an `apply_rule` line to that playbook and run it. There is no iptables-persistent snapshot to update.

### View Current Rules

```bash
ssh nxthdr@ams01.core.infra.nxthdr.dev
sudo ip6tables -L DOCKER-USER -n -v
```

## Troubleshooting

### BIRD Not Starting

**Check logs**:
```bash
docker logs --tail 50 bird        # IXP hosts
sudo journalctl -u bird -n 50     # VLT and core
```

**Common issues**:
- Syntax error in config: `sudo birdc configure check` on a running BIRD. On an IXP host with BIRD down, parse it with the image: `docker run --rm -v /etc/bird:/etc/bird:ro <bird_image> bird -p -c /etc/bird/bird.conf`. On VLT/core: `sudo bird -p -c /etc/bird/bird.conf`
- Port already in use: `sudo ss -tlnp | grep 179`
- Do **not** `apt install bird2`: the Debian package lacks the BMP protocol, and purging it later deletes `/etc/bird/bird.conf`. BIRD is built from source (`install-bird.yml`) or shipped in the `ghcr.io/nxthdr/bird` image

### IXP Host Not Forwarding After a Reboot

Debian 13 ignores `/etc/sysctl.conf`. If IP forwarding is off when Docker starts, Docker turns it on itself and sets the iptables/ip6tables `FORWARD` policy to `DROP`, which black-holes transit traffic (about 13 hours of AMS outage on 2026-12-05). Forwarding is set in `/etc/sysctl.d/90-nxthdr-forwarding.conf` by the `forwarding`-tagged play:

```bash
ansible-playbook -i inventory/ playbooks/install-bird.yml --tags forwarding --limit <host>
```

After rebooting an IXP host, check the policy:

```bash
sudo iptables -S FORWARD | head -1
sudo ip6tables -S FORWARD | head -1
```

`-P FORWARD DROP` on an IXP host is this bug. VLT hosts have a `DROP` policy from ufw on purpose.

### PeerLab NAT

PeerLab traffic leaving an IXP host on `tailscale0` is masqueraded by `peerlab-nat.service`, a oneshot unit installed by `playbooks/install-peerlab-nat.yml` (not part of `make ixp-setup`). Check it with:

```bash
systemctl status peerlab-nat
sudo ip6tables -t nat -S POSTROUTING | grep PeerLab
```

### WireGuard Tunnel Down

**Check interface status**:
```bash
sudo wg show
sudo ip link show wg0
```

**Common issues**:
- Firewall blocking the UDP `ListenPort` of the interface (51821 or 51822, see the template)
- Incorrect endpoint: Check `Endpoint` in config
- Key mismatch: Verify public/private key pairs

**Restart tunnel**:
```bash
sudo systemctl restart wg-quick@wg0
```

### BGP Session Not Establishing

**Check BIRD logs**:
```bash
sudo birdc show protocols all peer_name
```

**Common issues**:
- Incorrect neighbor IP
- AS number mismatch
- Firewall blocking TCP port 179
- Peer not configured on remote side

**Test connectivity**:
```bash
ping6 <peer_ipv6>
telnet <peer_ipv6> 179
```

### Routes Not Propagating

**Check export filters**:
```bash
sudo birdc show route export peer_name
```

**Verify static routes** (protocol names differ per group: `tailscale_ipv4` on IXP hosts, `AnnResAnycast`/`AnnResUnicast`/`VultrUplinkPeer` on VLT, `AnnNXTHDR` on core):
```bash
sudo birdc show route protocol AnnNXTHDR
```

**Check kernel routing table**:
```bash
ip -6 route show
```

## Best Practices

1. **Test BIRD config syntax** before deploying:
   ```bash
   sudo birdc configure check                   # any host with BIRD running
   sudo bird -p -c /etc/bird/bird.conf          # VLT and core only (IXP hosts have no native binary)
   ```

2. **Monitor BGP sessions** after changes:
   ```bash
   sudo birdc show protocols
   ```

3. **Keep WireGuard keys secure** in Ansible Vault

4. **Document peering arrangements** in comments

5. **Use BGP communities** for route tagging and filtering

6. **Set up monitoring** for tunnel and BGP session status

## Next Steps

- [Adding Services](adding-services.md) - Add new services
- [Common Tasks](common-tasks.md) - Day-to-day operations
- [Architecture](../reference/architecture.md) - Technical details
