variable "hostname" {
  description = "Hostname for the IXP server"
  type        = string
}

variable "headscale_authkey" {
  description = "Headscale authentication key for Tailscale"
  type        = string
  sensitive   = true
}

variable "bird_image" {
  description = "BIRD image to run in Docker (e.g. ghcr.io/nxthdr/bird:3.3.3). null keeps BIRD on the host as a systemd service."
  type        = string
  default     = null
}
