resource "docker_network" "backend" {
  name   = "backend"
  driver = "bridge"
  ipv6   = true
  ipam_config {
    subnet  = "172.18.0.0/16"
    gateway = "172.18.0.1"
  }
  ipam_config {
    subnet  = "fdf5:d891:ede::/64"
    gateway = "fdf5:d891:ede::1"
  }
}

# Alloy
# PINNED — v1.19.1 does not run on ixpcdg01. Test on that host before raising.
#
# The v1.19.1 binary dies at startup there before doing any work — even
# `alloy --version` aborts with "fatal error: runtime: split stack overflow"
# out of the Go 1.26.7 runtime, so the container restart-loops and the host
# stops shipping metrics and logs entirely.
#
# It is host-specific and unexplained: ixpcdg01 and ixpcdg02 are identical in
# image digest, rendered config, mounts, kernel (6.12.48+deb13), Docker
# (28.5.1), libseccomp (2.6.0), stack rlimit and CPU flags — yet the same
# image runs fine on cdg02 and the other seven hosts. Clearing the alloy data
# directory does not help; a fresh empty state dir crashes identically.
#
# v1.19.0 and v1.18.0 both run correctly on ixpcdg01 (verified 2026-08-26), so
# the ceiling is v1.19.1, not the whole 1.19 line. Pinned fleet-wide rather
# than per-group: since the cause is unknown we cannot rule out other hosts
# hitting it, and a uniform agent version is worth more than the churn saved.
#
# Before bumping, test ON ixpcdg01:
#   docker run --rm grafana/alloy:<ver> --version
resource "docker_image" "alloy" {
  name = "grafana/alloy:v1.19.0"
}

resource "docker_container" "alloy" {
  image = docker_image.alloy.image_id
  name  = "alloy"
  command = [
    "run", "--storage.path=/var/lib/alloy/data",
    "/etc/alloy/config.alloy"
  ]
  restart    = "unless-stopped"
  log_driver = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "10m"
    max-file = "3"
  }
  # Quad9 over IPv4: the IPv6 resolvers (2a00:1098:2b::1/2c::1) are unreachable
  # from some IXP hosts (e.g. ixpams02 has no IPv6 route to them), which left
  # Alloy unable to resolve prometheus/loki and silently dropped all metrics.
  # The nxthdr endpoints themselves are reachable over IPv6; only external DNS
  # was the problem, so an IPv4 resolver every host can reach fixes it.
  dns          = ["9.9.9.9", "149.112.112.112"]
  network_mode = "bridge"
  networks_advanced {
    name = docker_network.backend.name
  }
  ports {
    internal = 514
    external = 514
    protocol = "udp"
  }
  ports {
    internal = 601
    external = 601
    protocol = "tcp"
  }
  volumes {
    container_path = "/etc/alloy/config.alloy"
    host_path      = "/home/nxthdr/alloy/config/config.alloy"
  }
  volumes {
    container_path = "/var/lib/alloy/data"
    host_path      = "/home/nxthdr/alloy/data"
  }
  volumes {
    container_path = "/var/lib/docker/containers"
    host_path      = "/var/lib/docker/containers"
    read_only      = "true"
  }
}

# Node Exporter
resource "docker_image" "node_exporter" {
  name = "prom/node-exporter:v1.13.1"
}

resource "docker_container" "node_exporter" {
  image = docker_image.node_exporter.image_id
  name  = "node_exporter"
  command = [
    "--path.procfs=/host/proc",
    "--path.rootfs=/rootfs",
    "--path.sysfs=/host/sys",
    "--collector.filesystem.mount-points-exclude=^/(sys|proc|dev|host|etc)($$|/)",
    "--collector.systemd",
    "--collector.systemd.unit-include=peerlab-bird-config.service"
  ]
  restart    = "unless-stopped"
  log_driver = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "10m"
    max-file = "3"
  }
  # nobody/nogroup: exists on every host. The systemd collector talks to the
  # host's D-Bus, and dbus 1.16 (Debian 13) rejects a uid with no passwd entry;
  # uid 1000 is unassigned on ixpams01/ams02/fra01 (nxthdr is 1001 there).
  user         = "65534:65534"
  pid_mode     = "host"
  hostname     = var.hostname
  network_mode = "bridge"
  networks_advanced {
    name = docker_network.backend.name
  }
  volumes {
    container_path = "/host/proc"
    host_path      = "/proc"
    read_only      = true
  }
  volumes {
    container_path = "/host/sys"
    host_path      = "/sys"
    read_only      = true
  }
  volumes {
    container_path = "/rootfs"
    host_path      = "/"
    read_only      = true
  }
  volumes {
    container_path = "/run/dbus/system_bus_socket"
    host_path      = "/run/dbus/system_bus_socket"
    read_only      = true
  }
}

# Bird Exporter
resource "docker_image" "bird_exporter" {
  name = "ghcr.io/czerwonk/bird_exporter:1.7.2"
}

resource "docker_container" "bird_exporter" {
  image = docker_image.bird_exporter.image_id
  name  = "bird_exporter"
  command = [
    "--bird.socket=/bird-run/bird.ctl",
    "--bird.v2",
  ]
  # BIRD control socket is root:root 0660, so the exporter must run as root.
  user       = "0:0"
  restart    = "unless-stopped"
  log_driver = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "10m"
    max-file = "3"
  }
  network_mode = "bridge"
  networks_advanced {
    name = docker_network.backend.name
  }
  # Mount the DIRECTORY, not the socket file — a file bind-mount pins the
  # container to the socket's inode, so a BIRD restart leaves the exporter
  # attached to a deleted inode and it silently serves zero bird_* metrics
  # (HTTP 200, `up` == 1, so nothing alerts). See the VLT module for the
  # incident this caused.
  volumes {
    container_path = "/bird-run"
    host_path      = "/usr/local/var/run"
  }
}

# Cadvisor
resource "docker_image" "cadvisor" {
  name = "gcr.io/cadvisor/cadvisor:v0.55.1"
}

resource "docker_container" "cadvisor" {
  image      = docker_image.cadvisor.image_id
  name       = "cadvisor"
  restart    = "unless-stopped"
  log_driver = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "10m"
    max-file = "3"
  }
  privileged   = true
  network_mode = "bridge"
  command = [
    "--housekeeping_interval=30s",
    "--docker_only=true",
  ]
  networks_advanced {
    name = docker_network.backend.name
  }
  volumes {
    container_path = "/rootfs"
    host_path      = "/"
    read_only      = true
  }
  volumes {
    container_path = "/var/run"
    host_path      = "/var/run"
    read_only      = true
  }
  volumes {
    container_path = "/sys"
    host_path      = "/sys"
    read_only      = true
  }
  volumes {
    container_path = "/var/lib/docker"
    host_path      = "/var/lib/docker"
    read_only      = true
  }
  volumes {
    container_path = "/dev/disk"
    host_path      = "/dev/disk"
    read_only      = true
  }
}

# Tailscale
resource "docker_image" "tailscale" {
  name = "tailscale/tailscale:latest"
}

resource "docker_container" "tailscale" {
  image      = docker_image.tailscale.image_id
  name       = "tailscale"
  restart    = "unless-stopped"
  log_driver = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "2m"
    max-file = "1"
  }
  privileged   = true
  network_mode = "host"
  env = [
    "TS_AUTHKEY=${var.headscale_authkey}",
    "TS_STATE_DIR=/var/lib/tailscale",
    # Reuse the saved login and prefs on restart instead of re-running
    # `tailscale up`, which refuses to start when the saved prefs (e.g. a
    # manual `tailscale set`) differ from these flags: ixpfra01 crash-looped
    # on that after a reboot, and each loop churned tailscale0 under BIRD.
    "TS_AUTH_ONCE=true",
    "TS_HOSTNAME=${var.hostname}",
    "TS_EXTRA_ARGS=--login-server=https://headscale.nxthdr.dev --advertise-tags=tag:ixp",
    "TS_USERSPACE=false",
    # Same backend as Docker and peerlab-nat. Left on auto, tailscaled picked
    # iptables-legacy, so its ts-* chains sat in a second ruleset that
    # `iptables -S` does not show.
    "TS_DEBUG_FIREWALL_MODE=nftables",
    "TS_DEBUG=false"
  ]
  volumes {
    container_path = "/var/lib/tailscale"
    host_path      = "/home/nxthdr/tailscale/state"
  }
  volumes {
    container_path = "/dev/net/tun"
    host_path      = "/dev/net/tun"
  }
}

# BIRD
# Opt-in per host with `bird_image:` in inventory.yml; hosts without it still
# run the source-built binary under systemd (playbooks/install-bird.yml).
# The image is built by nxthdr/docker-images (bird/Dockerfile), with bmp.
#
# Cutover is playbooks/install-bird-docker.yml (stops the systemd unit and puts
# a `birdc` wrapper on the host) followed by a scoped apply of this container.
resource "docker_image" "bird" {
  count = var.bird_image == null ? 0 : 1
  name  = var.bird_image
}

resource "docker_container" "bird" {
  count = var.bird_image == null ? 0 : 1
  image = docker_image.bird[0].image_id
  name  = "bird"
  # Foreground, same config path as the systemd unit it replaces.
  command = ["bird", "-f", "-c", "/etc/bird/bird.conf"]
  restart = "unless-stopped"
  # Give BIRD time to send BGP notifications before Docker kills it.
  stop_timeout = 30
  log_driver   = "json-file"
  log_opts = {
    tag      = "{{.ImageName}}|{{.Name}}|{{.ImageFullID}}|{{.FullID}}"
    max-size = "10m"
    max-file = "3"
  }
  # BGP sessions, kernel routes and interface scanning all happen in the host
  # network namespace; NET_ADMIN is needed to write the kernel routing table.
  network_mode = "host"
  capabilities {
    # Docker stores capabilities with the CAP_ prefix; without it every plan
    # sees a diff and replaces (restarts) BIRD.
    add = ["CAP_NET_ADMIN"]
  }
  # Same ceiling as the systemd unit's MemoryMax.
  memory = 1500
  # Docker's default (RAM + as much swap), spelled out so plans stay empty.
  # The systemd unit capped RAM only and left swap unlimited; this is the
  # closest equivalent.
  memory_swap = 3000
  # Config is rendered and synced by playbooks/sync-bird.yml and
  # peerlab-bird-config; BIRD only reads it. Mount the directory, not files,
  # so replaced files are picked up by `birdc configure`.
  volumes {
    container_path = "/etc/bird"
    host_path      = "/etc/bird"
    read_only      = true
  }
  # The image's control socket is /run/bird.ctl. Mapping the host's
  # /usr/local/var/run there keeps the socket where the source-built BIRD put
  # it, so bird_exporter's mount and the host tooling need no change.
  volumes {
    container_path = "/run"
    host_path      = "/usr/local/var/run"
  }
  # The configs use `log syslog all`.
  volumes {
    container_path = "/dev/log"
    host_path      = "/dev/log"
  }
  # The image has no timezone, so birdc would print UTC times while the host
  # and its logs use local time.
  volumes {
    container_path = "/etc/localtime"
    host_path      = "/etc/localtime"
    read_only      = true
  }
}
