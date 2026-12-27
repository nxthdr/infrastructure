# Operations & Tooling

Day-to-day operation of the infrastructure is supported by repository tooling (Claude Code skills) and a public, read-only query endpoint.

## Deploying a service

```bash
make deploy SERVICE=<container> [HOST=<host>|all] [PLAN=1]
```

1. **Source check.** What is deployed must match `origin/main`. `LOCAL=1` skips this, for an emergency.
2. **Plan.** Renders, plans only that container, and compares its config files with the ones on the host. Any change outside the service (network, server, DNS, another container) stops the deployment. Attribute values are never printed, since they can be secrets.
3. **Confirmation.** Type the service name. Without a terminal (Claude Code), pass the ID of the plan that was reviewed with `CONFIRM=<id>`; it is refused if the plan has changed since.
4. **Deployment.** Syncs the service's config directory, applies the plan, [backs up the Terraform state](terraform-state.md), and restarts every container that mounts a changed file.
5. **Verification.** Waits 90 seconds, then compares the platform with its state before the change, for up to 5 more minutes.

With `HOST=all`, hosts are done one at a time and the first failed verification stops the deployment. Nothing is rolled back automatically: a failure prints the previous image and the next steps.

`make deploy` refuses `bird`, and does not cover WireGuard, host playbooks, or adding and removing servers.

## Verifying the platform

```bash
make verify            # is it healthy now?
make verify-baseline   # before a manual change (sync-bird, sync-wireguard...)
make verify-compare    # after it: is anything worse than before?
```

Read-only, over SSH, with no vault password. It exits with 1 on failure.

| Check | `make verify` fails when | `make verify-compare` also fails when |
|---|---|---|
| Containers | one is stopped, restarting or unhealthy | one disappeared or crashed |
| BGP | BIRD is down, or a probing host announces nothing | a session went down, **exports fewer prefixes**, or lost half its routes |
| Alerts | a critical alert fires (silenced and known-noise ones are ignored) | any new alert fires |
| Pipelines | no `bmp` or `flows` rows in 5 minutes, or no replies from a probing host in 90 minutes | |
| Public sites | one does not answer with the expected status | |

Sites are tested over whichever IP version your machine uses. The code is in `ops/`, with tests run by `make test-ops`.

## Operator skills (Claude Code)

The repository ships Claude Code skills under `.claude/skills/` that encode the common operational workflows. When working in the repo with Claude Code, invoke them with `/<name>`:

| Skill | What it does | Safety |
|---|---|---|
| `/deploy` | Runs `make deploy` with `PLAN=1`, explains the plan, **pauses for explicit confirmation**, then deploys that exact plan and reports the verification. | Never auto-applies |
| `/health-check` | Runs `make verify` and investigates what it reports. | No sudo, no writes |
| `/check-alerts` | Reads what Alertmanager is firing (internal v2 API, no vault) and triages it into needs-attention, known-noise and silenced, with diagnostic hints. | Read-only; silencing needs confirmation |
| `/rollback` | Rolls a service back to a known-good image after a bad update — finds the last-good digest, pins it in Terraform, applies scoped to that service, then verifies. | Plan + confirm before apply |

Each skill's `SKILL.md` holds the full step-by-step procedure.

### Why rollback needs a dedicated procedure

Most first-party services track the floating `ghcr.io/nxthdr/*:main` tag via a `data.docker_registry_image` + `pull_triggers` block, so the running version is **not recorded in git**, and re-running `make apply` simply re-pulls the same (possibly broken) `:main`. Rolling back therefore means repointing at an **immutable** image — a `@sha256:` digest or an immutable tag — and applying **scoped** with `-target` (never `make apply`, which would drag every other `:main` service forward at the same time). The `/rollback` skill walks through finding the last-good digest (host `docker images --digests`, Loki, or GHCR), pinning it, and the un-pin follow-up.

Floating-tag services: `:main` first-party (`risotto`, `pesto`, `saimiris` [all VLT hosts], `saimiris-gateway`, `peerlab-gateway`, `nxthdr.dev`, `blog`, `docs`, `peers`) and `:latest` third-party (`tailscale` [all IXP hosts], `bgpalerter`). Everything else is pinned to an explicit version and rolls back with a plain `git revert` of the version bump.

## Querying the data (chproxy)

ClickHouse is reachable read-only from outside the infrastructure through **chproxy** at `https://clickhouse.nxthdr.dev`, using the hardcoded read-only credentials `read:read` (not a secret). Use this for ad-hoc queries, dashboards, and scripts instead of SSH-ing to the core server.

!!! warning "Send the query as a GET parameter, not a form-encoded POST body"
    chproxy forwards an un-decoded form body verbatim to ClickHouse, so `>` arrives as `%3E` and you get a syntax error. Use `curl -G --data-urlencode` (a raw `--data-binary @-` POST body also works):

    ```bash
    curl -s -G 'https://clickhouse.nxthdr.dev/?user=read&password=read' \
      --data-urlencode 'query=SELECT count() FROM bmp.updates
        WHERE time_received_ns > now() - INTERVAL 5 MINUTE FORMAT PrettyCompact'
    ```

### Pipeline freshness windows

The three data pipelines have different cadences — use the right window when checking freshness:

| Pipeline | Cadence | Stale if no rows in |
|---|---|---|
| `bmp.updates` | continuous (BGP updates from peers) | last 5 min |
| `flows.records` | continuous (sFlow samples) | last 5 min |
| `saimiris.replies` | **bursty** — `saimprowler` dispatches a batch every 30 min | last 1 hour |

A `saimiris.replies` gap inside a 5-minute window is almost always the normal inter-burst lull, not an outage — see the note in [Architecture → Active Measurement Pipeline](architecture.md#active-measurement-pipeline). For the database/table layout, see [Architecture → ClickHouse Database Architecture](architecture.md#clickhouse-database-architecture).
