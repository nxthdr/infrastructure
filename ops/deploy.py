"""Deploy one service: render, plan, confirm, apply, restart, verify.

Used through `make deploy SERVICE=<container> [HOST=<host>|all]`. Only the
resources of that service are ever touched. With several hosts, they are done
one at a time and the first failed verification stops the deployment.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import state
import verify

BASE_DIR = verify.BASE_DIR
TERRAFORM = ["terraform", "-chdir=terraform"]
REMOTE_HOME = "/home/nxthdr"
# Everything that decides what gets deployed.
SOURCES = ["terraform", "inventory", "templates", "secrets", "render"]
# Containers whose loss cannot be undone by going back to the previous image.
STATEFUL = {"postgresql", "clickhouse", "redpanda", "synapse", "mas", "headscale"}
# Replacing these cuts routing or needs a dedicated procedure.
REFUSED = {"bird": "it drops every BGP session of the host. See playbooks/install-bird-docker.yml, "
                   "or `make sync-bird` for a configuration change."}
SETTLE_SECONDS = 90
WAIT_SECONDS = 300


class DeployError(Exception):
    pass


def run(command, **kwargs):
    result = subprocess.run(command, cwd=BASE_DIR, text=True, capture_output=True, **kwargs)
    if result.returncode:
        output = (result.stderr.strip() or result.stdout.strip())[-3000:]
        raise DeployError(f"`{' '.join(command[:4])} ...` failed:\n{output}")
    return result.stdout


# --- What to deploy ------------------------------------------------------


def find_containers(path):
    """{container name: Terraform resource name} of the containers in a file."""
    text = path.read_text()
    found = {}
    for match in re.finditer(r'^resource "docker_container" "(\w+)" \{(.*?)^\}', text, re.M | re.S):
        name = re.search(r'^  name\s*=\s*"([^"]+)"', match.group(2), re.M)
        found[name.group(1) if name else match.group(1)] = match.group(1)
    return found


def find_targets(service, host, hosts):
    """[(host, module prefix, Terraform resource name)] for the request."""
    files = {
        "core": "terraform/coreams01.tf",
        "ixp": "terraform/modules/ixp/main.tf",
        "vlt": "terraform/modules/vlt-containers/main.tf",
    }
    targets = []
    for name, data in hosts.items():
        containers = find_containers(BASE_DIR / files[data["group"]])
        resource = containers.get(service) or containers.get(service.replace("_", "-"))
        if not resource or (service == "saimiris" and not data["probing"]):
            continue
        prefix = "" if data["group"] == "core" else f"module.{data['group']}_{name}."
        targets.append((name, prefix, resource))
    if not targets:
        raise DeployError(f"no container named {service} in Terraform")
    names = [t[0] for t in targets]
    if host == "all" or (not host and len(targets) == 1):
        return targets
    if not host:
        raise DeployError(f"{service} runs on several hosts, choose HOST=<host> or HOST=all: "
                          + ", ".join(names))
    if host not in names:
        raise DeployError(f"{service} does not run on {host}, only on: {', '.join(names)}")
    return [t for t in targets if t[0] == host]


def check_sources():
    """What is deployed must be exactly what is on origin/main."""
    run(["git", "fetch", "--quiet", "origin", "main"])
    changed = run(["git", "diff", "--name-only", "origin/main", "--", *SOURCES]).split()
    changed += run(["git", "ls-files", "--others", "--exclude-standard", "--", *SOURCES]).split()
    if changed:
        raise DeployError(
            "these files differ from origin/main:\n  " + "\n  ".join(changed[:15])
            + "\nMerge and pull first, or pass LOCAL=1 to deploy the local version.")


# --- Planning ------------------------------------------------------------


def rsync_command(host, target, directory, dry_run):
    # --checksum: rendering rewrites every file, so modification times are useless.
    return ["rsync", "-aic" + ("n" if dry_run else ""), "--omit-dir-times",
            "-e", "ssh -o BatchMode=yes -o ConnectTimeout=15",
            f"{BASE_DIR}/.rendered/{host}/{directory}/", f"{target}:{REMOTE_HOME}/{directory}/"]


def parse_rsync(output, directory):
    """Paths on the host of the files whose content is new or different."""
    paths = []
    for line in output.splitlines():
        match = re.match(r"^[<>c][fL]\S*\s+(.+)$", line)
        if match:
            paths.append(f"{REMOTE_HOME}/{directory}/{match.group(1).split(' -> ')[0]}")
    return paths


def containers_using(target, paths):
    """Containers that mount one of `paths`, from what really runs on the host."""
    if not paths:
        return []
    output = run(["ssh", "-o", "BatchMode=yes", target,
                  "docker inspect -f '{{.Name}}|{{json .Mounts}}' $(docker ps -q)"])
    users = []
    for line in output.splitlines():
        name, mounts = line.split("|", 1)
        # Mounts above /home/nxthdr (node_exporter, cadvisor) are not configuration.
        sources = [m.get("Source", "") for m in json.loads(mounts)]
        sources = [s.rstrip("/") for s in sources if s.startswith(f"{REMOTE_HOME}/")]
        if any(p == s or p.startswith(f"{s}/") for p in paths for s in sources):
            users.append(name.lstrip("/"))
    return sorted(users)


def summarize_changes(plan, prefix, resource):
    """Changes of a Terraform plan as text, refusing anything out of scope.

    Prints attribute names but never their values, which may be secrets.
    """
    lines, replaced = [], False
    for rc in plan.get("resource_changes", []):
        actions = rc["change"]["actions"]
        if rc["mode"] == "data" or actions in (["no-op"], ["read"]):
            continue
        address = rc["address"]
        is_container = re.fullmatch(
            re.escape(f"{prefix}docker_container.{resource}") + r"(\[0\])?", address)
        is_image = rc["type"] == "docker_image" and address.startswith(prefix)
        if not (is_container or is_image) or actions == ["delete"]:
            raise DeployError(f"the plan would {'/'.join(actions)} {address}, which is not part "
                              "of this service. Handle that change by hand.")
        before, after = rc["change"]["before"] or {}, rc["change"]["after"] or {}
        if is_image:
            detail = f"{before.get('name', '(none)')} -> {after.get('name')}"
            triggers = after.get("pull_triggers")
            if triggers:
                detail += f" ({', '.join(str(t)[:19] for t in triggers)})"
        else:
            replaced = replaced or "create" in actions
            unknown = rc["change"].get("after_unknown") or {}
            changed = sorted(k for k in after if after[k] != before.get(k) and not unknown.get(k)
                             and (after[k] or before.get(k)))  # null and empty are the same
            if "image" in unknown:
                changed.append("image")
            detail = "new container" if not before else "changes " + ", ".join(changed)
        lines.append(f"{'/'.join(actions)} {address}: {detail}")
    return lines, replaced


def plan_host(service, host, prefix, resource, hosts, workdir):
    target = hosts[host]["target"]
    plan_file = Path(workdir) / f"{host}.tfplan"
    run([*TERRAFORM, "plan", "-input=false", "-lock=false", f"-out={plan_file}",
         f"-target={prefix}docker_container.{resource}"])
    plan = json.loads(run([*TERRAFORM, "show", "-json", str(plan_file)]))
    changes, replaced = summarize_changes(plan, prefix, resource)

    directory = next((d for d in (service, service.replace("_", "-"))
                      if (BASE_DIR / ".rendered" / host / d).is_dir()), None)
    files, contents = [], ""
    if directory:
        files = parse_rsync(run(rsync_command(host, target, directory, True)), directory)
        for path in files:
            local = BASE_DIR / ".rendered" / host / Path(path).relative_to(REMOTE_HOME)
            contents += hashlib.sha256(local.read_bytes()).hexdigest()
    restarts = [c for c in containers_using(target, files) if not (replaced and c == service)]
    fingerprint = hashlib.sha256(
        json.dumps([host, changes, files, contents, restarts]).encode()).hexdigest()
    return {"host": host, "target": target, "plan_file": plan_file, "changes": changes,
            "directory": directory, "files": files, "restarts": restarts,
            "fingerprint": fingerprint}


def show_plan(plan):
    print(f"\n{plan['host']}")
    for change in plan["changes"]:
        print(f"  terraform  {change}")
    for path in plan["files"]:
        print(f"  config     {path}")
    for container in plan["restarts"]:
        print(f"  restart    {container}")
    if not (plan["changes"] or plan["files"]):
        print("  nothing to deploy")


# --- Deployment ----------------------------------------------------------


def apply_host(plan):
    if plan["files"]:
        run(rsync_command(plan["host"], plan["target"], plan["directory"], False))
    if plan["changes"]:
        try:
            subprocess.run([*TERRAFORM, "apply", "-input=false", "-lock-timeout=60s",
                            str(plan["plan_file"])], cwd=BASE_DIR, check=True)
        finally:
            # Even a failed apply may have changed the state.
            backup_state()
    for container in plan["restarts"]:
        print(f"  restarting {container}")
        run(["ssh", "-o", "BatchMode=yes", plan["target"], f"docker restart {container}"])


def backup_state():
    """A failed backup must not hide the result of the deployment."""
    print("  backing up the Terraform state")
    try:
        failed = state.backup()
    except (state.StateError, OSError) as error:
        print(f"  {error}", file=sys.stderr)
        failed = state.BACKUP_HOSTS
    if failed:
        print("  WARNING: the state is not backed up everywhere, run `make backup-state`")


def rollback_hint(service, host, baseline):
    before = baseline["hosts"].get(host, {}).get("containers", {}).get(service, {})
    print(f"\n{service} on {host} was deployed but the verification FAILED. Nothing was rolled back.")
    if before:
        print(f"  Image before the deployment: {before['image']}")
    print(f"  Logs: docker logs --tail 50 {service}")
    print("  Roll back with the /rollback skill (docs: Operations & Tooling), or revert the "
          "commit and deploy again.")
    if service in STATEFUL:
        print("  This service is stateful: check its data format before going back to an older image.")


def deploy(args):
    if args.service in REFUSED:
        raise DeployError(f"{args.service} is not deployed this way: {REFUSED[args.service]}")
    hosts = verify.load_hosts()
    targets = find_targets(args.service, args.host, hosts)
    if args.local:
        print("LOCAL=1: deploying the local files, whatever is on main")
    else:
        check_sources()

    print("Rendering...")
    run(["make", "render-terraform"])
    # Installs the providers of the lock file, e.g. after a Renovate bump.
    run([*TERRAFORM, "init", "-input=false"])
    run(["make", "render-config"])
    with tempfile.TemporaryDirectory(prefix="nxthdr-deploy-") as workdir:
        print(f"Planning {args.service} on {', '.join(t[0] for t in targets)}...")
        with ThreadPoolExecutor(max_workers=4) as pool:
            plans = list(pool.map(
                lambda t: plan_host(args.service, *t, hosts, workdir), targets))
        for plan in plans:
            show_plan(plan)
        todo = [(t, p) for t, p in zip(targets, plans) if p["changes"] or p["files"]]
        if not todo:
            return 0
        plan_id = hashlib.sha256("".join(p["fingerprint"] for p in plans).encode()).hexdigest()[:8]
        print(f"\nPlan ID: {plan_id}")
        if args.service in STATEFUL:
            print(f"CAUTION: {args.service} is stateful, a bad upgrade may not be reversible."
                  + (" Run `make backup-postgres` first."
                     if args.service in {"postgresql", "synapse", "mas"} else ""))
        if args.plan:
            return 0
        if args.confirm:
            if args.confirm != plan_id:
                raise DeployError(f"the plan changed: reviewed {args.confirm}, now {plan_id}")
        elif not sys.stdin.isatty():
            raise DeployError(f"no terminal to confirm on. Once reviewed, pass CONFIRM={plan_id}")
        elif input(f"Type {args.service} to deploy: ").strip() != args.service:
            print("Aborted, nothing was changed.")
            return 1

        for index, (target, plan) in enumerate(todo):
            host = plan["host"]
            if index:
                # The previous apply changed the state, so the saved plan is stale.
                fresh = plan_host(args.service, *target, hosts, workdir)
                if fresh["fingerprint"] != plan["fingerprint"]:
                    raise DeployError(f"the plan for {host} changed since it was reviewed")
                plan = fresh
            print(f"\n[{index + 1}/{len(todo)}] {host}: recording the state before the change")
            baseline = verify.collect(hosts)
            try:
                apply_host(plan)
            except (DeployError, subprocess.CalledProcessError) as error:
                print(f"Deployment failed halfway on {host}: {error}", file=sys.stderr)
                rollback_hint(args.service, host, baseline)
                return 1
            since = time.time()
            print(f"  verifying (letting it settle for {SETTLE_SECONDS}s)")
            time.sleep(SETTLE_SECONDS)
            if not verify.check(hosts, baseline, since, WAIT_SECONDS):
                rollback_hint(args.service, host, baseline)
                return 1
        print(f"\n{args.service} deployed and verified.")
        if args.service in {"saimiris", "saimiris_gateway", "redpanda", "clickhouse"}:
            print("Probe replies come in bursts: run `make verify` again in 90 minutes to "
                  "check that pipeline.")
        return 0


def main():
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("service")
    parser.add_argument("--host", default="")
    parser.add_argument("--plan", action="store_true", help="show the plan and stop")
    parser.add_argument("--confirm", default="", help="ID of the reviewed plan")
    parser.add_argument("--local", action="store_true", help="deploy files that differ from origin/main")
    try:
        return deploy(parser.parse_args())
    except DeployError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
