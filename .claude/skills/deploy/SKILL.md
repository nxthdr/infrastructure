---
name: deploy
description: Safely deploy one service with `make deploy` (never an untargeted `make apply` by default). Shows the plan, pauses for explicit user confirmation, deploys that exact plan, then reports the automatic verification. Use when the user wants to push pending changes to the infrastructure. Always pauses before applying — never auto-applies.
---

# Deploy

`make deploy` (`ops/deploy.py`) renders, plans, applies, restarts and verifies one service. This skill adds the judgement: what the plan means, and the user's approval. Details: `CLAUDE.md` → "Main Workflow" and `docs/pages/reference/operations.md`.

## 1. Plan

```bash
make deploy SERVICE=<container> [HOST=<host>|all] PLAN=1
```

`HOST` is needed when the container runs on several hosts. For a fleet-wide change, start with one host, then `HOST=all`.

If it stops because files differ from `origin/main`, the change is not merged or `main` is not pulled. Say so. Use `LOCAL=1` only if the user asks to deploy unmerged files.

If the user did not name a service, `terraform -chdir=terraform plan` shows everything that is pending. Floating `:main` / `:latest` images and queued Renovate bumps appear there too: separate what the user meant to deploy from that drift, and deploy only what they choose.

## 2. Explain and confirm

Summarize the plan: image versions, config files, **every container that restarts** and what that interrupts. For an image bump, check the release notes for breaking changes against our config, and the "Pinned images" table in `CLAUDE.md`. For a stateful service, relay the caution that is printed; for `postgresql`, `synapse` and `mas`, propose `make backup-postgres` first.

**Stop here and ask the user to approve this plan.** Do not continue without an affirmative answer in this turn.

## 3. Deploy the approved plan

```bash
make deploy SERVICE=<container> [HOST=...] CONFIRM=<plan ID>
```

The plan ID is printed in step 1. It is refused if anything changed since: go back to step 1 and ask again. Never pass an ID the user has not approved.

This takes 2 to 7 minutes per host. Run it in the background: `HOST=all` exceeds the foreground limit.

## 4. Report

- **Passed:** say what was deployed and any warning worth attention. For Saimiris, its gateway, Redpanda or ClickHouse, remind the user to run `make verify` 90 minutes later.
- **Failed:** nothing was rolled back. Read the failures and `docker logs`, explain the likely cause, and propose the `rollback` skill. Do not retry or roll back without asking.

## Not handled here

- **BIRD, WireGuard:** `make verify-baseline`, then `sync-bird` / `sync-wireguard` with `--limit` (see `CLAUDE.md`), then `make verify-compare`.
- **New or removed servers:** see `CLAUDE.md`.

## Safety rules

- **Never** run `make apply` or an untargeted `terraform apply`, unless the user explicitly asks to apply everything after seeing the full plan.
- **Never** run `terraform destroy`, `make destroy`, or `make vlt-prune`.
- **Never** edit `secrets/secrets.yml` from this skill.
- If the user says "just deploy it", still show the plan and wait for their approval.
