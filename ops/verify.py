"""Read-only health verification of the nxthdr platform.

  verify.py check                      absolute check: is the platform healthy?
  verify.py snapshot -o FILE           record the current state
  verify.py check --baseline FILE      also fail on anything worse than FILE

Needs SSH access to the hosts, no vault password. Never changes anything.
Exit code: 0 = no failure, 1 = at least one failure (warnings do not count).
"""

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

sys.dont_write_bytecode = True  # triage.py lives in the skills directory

BASE_DIR = Path(__file__).resolve().parent.parent
INVENTORY_FILE = BASE_DIR / "inventory" / "inventory.yml"
TRIAGE_FILE = BASE_DIR / ".claude" / "skills" / "check-alerts" / "triage.py"
CLICKHOUSE_URL = "https://clickhouse.nxthdr.dev/?user=read&password=read"

# Public endpoints and the status each must answer with.
SITES = {
    "https://nxthdr.dev/": 200,
    "https://blog.nxthdr.dev/": 200,
    "https://docs.nxthdr.dev/": 200,
    "https://peers.nxthdr.dev/": 200,
    "https://geofeed.nxthdr.dev/": 200,
    "https://chat.nxthdr.dev/": 200,
    "https://grafana.nxthdr.dev/api/health": 200,
    "https://clickhouse.nxthdr.dev/?user=read&password=read&query=SELECT%201": 200,
    "https://matrix.nxthdr.dev/_matrix/client/versions": 200,
    "https://auth.nxthdr.dev/.well-known/openid-configuration": 200,
    "https://headscale.nxthdr.dev/health": 200,
    "https://alertmanager.nxthdr.dev/": 401,  # behind basic auth
}

# Runs on every host. Go templates live here, so nothing interprets the braces.
REMOTE_SCRIPT = r"""
echo '@@containers'
# A short-lived container can vanish between `ps` and `inspect`: try again then.
for attempt in 1 2 3 4 5; do
  ids=$(docker ps -aq)
  details=$([ -n "$ids" ] && docker inspect -f '{{.Name}}|{{.Id}}|{{.Image}}|{{.RestartCount}}|{{.HostConfig.AutoRemove}}|{{json .State}}' $ids) && break
  sleep 1
done
echo "$ids" | grep -c .
printf '%s\n' "$details"  # not echo: it would expand the \n in the JSON
echo '@@bird'
pgrep -x bird >/dev/null && echo up || echo down
echo '@@metrics'
ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.GlobalIPv6Address}}{{end}}' bird_exporter 2>/dev/null)
[ -n "$ip" ] && curl -s -m 20 -g "http://[$ip]:9324/metrics" | grep -E '^bird_(protocol_up|protocol_prefix_(export|import)_count|socket_query_success)'
echo '@@alerts'
ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.GlobalIPv6Address}}{{end}}' alertmanager 2>/dev/null)
[ -n "$ip" ] && curl -s -m 20 -g "http://[$ip]:9093/api/v2/alerts"
echo
echo '@@end'
"""


def load_triage():
    spec = importlib.util.spec_from_file_location("triage", TRIAGE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_hosts():
    """{hostname: {"group", "target", "probing"}} from the inventory."""
    inventory = yaml.safe_load(INVENTORY_FILE.read_text())
    hosts = {}
    for group, data in inventory.items():
        user = (data.get("vars") or {}).get("ansible_user", "nxthdr")
        for name, host in (data.get("hosts") or {}).items():
            host = host or {}
            hosts[name] = {
                "group": group,
                "target": f"{host.get('ansible_user', user)}@{host.get('ansible_host', name)}",
                "probing": group == "vlt" and host.get("probing", True) is not False,
            }
    return hosts


# --- Collection ----------------------------------------------------------


def parse_metrics(lines):
    """Per BGP session: up, exported and imported prefixes."""
    sessions, socket_ok = {}, None
    for line in lines:
        if line.startswith("bird_socket_query_success"):
            socket_ok = float(line.split()[-1]) == 1
            continue
        match = re.match(r"^bird_protocol_(\w+)\{(.*)\} (\S+)$", line)
        if not match:
            continue
        metric, raw_labels, value = match.groups()
        labels = dict(re.findall(r'(\w+)="([^"]*)"', raw_labels))
        # peerlab sessions are user sessions that come and go by design.
        if labels.get("proto") != "BGP" or labels["name"].startswith("peerlab"):
            continue
        key = {"up": "up", "prefix_export_count": "exported",
               "prefix_import_count": "imported"}.get(metric)
        if key:
            name = f"{labels['name']}/v{labels.get('ip_version', '?')}"
            sessions.setdefault(name, {})[key] = int(float(value))
    return sessions, socket_ok


def parse_containers(lines):
    containers = {}
    for line in lines:
        cname, cid, image, restarts, auto_remove, raw_state = line.split("|", 5)
        # `docker run --rm` jobs, such as peerlab-bird-config every minute.
        if auto_remove == "true":
            continue
        state = json.loads(raw_state)
        containers[cname.lstrip("/")] = {
            "id": cid, "image": image, "status": state["Status"],
            "restarts": int(restarts), "started": state["StartedAt"],
            "health": (state.get("Health") or {}).get("Status", ""),
        }
    return containers


def collect_host(item):
    name, host = item
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host["target"], "sh -s"],
            input=REMOTE_SCRIPT, capture_output=True, text=True, timeout=90,
        )
    except subprocess.TimeoutExpired:
        return name, {"error": "timed out"}
    if "@@end" not in result.stdout:
        return name, {"error": (result.stderr.strip().splitlines() or ["no output"])[-1]}

    sections, current = {}, None
    for line in result.stdout.splitlines():
        if line.startswith("@@"):
            current = sections.setdefault(line[2:], [])
        elif current is not None and line:
            current.append(line)

    expected, *lines = sections["containers"] or ["0"]
    if len(lines) != int(expected):
        return name, {"error": f"read {len(lines)} of {expected} containers"}
    containers = parse_containers(lines)
    sessions, socket_ok = parse_metrics(sections["metrics"])
    data = {
        "containers": containers,
        "bird": sections["bird"] == ["up"],
        "bird_exporter": socket_ok,
        "sessions": sessions,
    }
    if host["group"] == "core":
        try:
            data["alerts"] = json.loads("\n".join(sections["alerts"]))
        except json.JSONDecodeError:
            data["alerts"] = None
    return name, data


def clickhouse(query):
    url = f"{CLICKHOUSE_URL}&{urllib.parse.urlencode({'query': query + ' FORMAT JSONCompact'})}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)["data"]


def collect_pipelines(since):
    """Rows received recently, or since `since` (epoch) when it is given."""
    recent = f"toDateTime({int(since)})" if since else "now() - INTERVAL 5 MINUTE"
    queries = {
        "bmp": f"SELECT count() FROM bmp.updates WHERE time_received_ns > {recent}",
        "flows": f"SELECT count() FROM flows.records WHERE time_received_ns > {recent}",
        # Bursty: one batch every 30 min, hence the long window.
        "saimiris": "SELECT agent_id, count() FROM saimiris.replies "
                    "WHERE time_received_ns > now() - INTERVAL 90 MINUTE GROUP BY agent_id",
    }
    result = {}
    for name, query in queries.items():
        try:
            rows = clickhouse(query)
            if name == "saimiris":
                result[name] = {agent: int(count) for agent, count in rows}
            else:
                result[name] = int(rows[0][0])
        except (OSError, ValueError, KeyError, IndexError) as error:
            result[name] = {"error": str(error)} if name == "saimiris" else str(error)
    return result


def collect_site(url):
    request = urllib.request.Request(url, headers={"User-Agent": "nxthdr-verify"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return url, response.status
    except urllib.error.HTTPError as error:
        return url, error.code
    except OSError as error:
        return url, f"unreachable ({error})"


def collect(hosts, since=None):
    with ThreadPoolExecutor(max_workers=24) as pool:
        host_data = pool.map(collect_host, hosts.items())
        sites = pool.map(collect_site, SITES)
        pipelines = pool.submit(collect_pipelines, since)
        return {
            "taken_at": time.time(),
            "hosts": dict(host_data),
            "sites": dict(sites),
            "pipelines": pipelines.result(),
        }


# --- Evaluation ----------------------------------------------------------


def alert_key(alert):
    return json.dumps(alert["labels"], sort_keys=True)


def lost_prefixes(before, after):
    """True when a session exports meaningfully less than before.

    Our own announcements are a handful of prefixes, so losing a single one
    matters. Full-table exports to our own routers move all the time.
    """
    if before <= 20:
        return after < before
    return after < before * 0.8


def evaluate(state, hosts, baseline=None, since=None):
    """Return (failures, warnings), two lists of strings."""
    triage = load_triage()
    fail, warn = [], []
    old_hosts = (baseline or {}).get("hosts", {})

    for name, data in state["hosts"].items():
        if "error" in data:
            fail.append(f"{name}: cannot be checked ({data['error']})")
            continue
        old = old_hosts.get(name, {})
        old_containers = old.get("containers", {})

        for cname, c in data["containers"].items():
            if c["status"] != "running":
                fail.append(f"{name}: container {cname} is {c['status']}")
            elif c["health"] == "unhealthy":
                fail.append(f"{name}: container {cname} is unhealthy")
            elif c["health"] == "starting":
                (fail if baseline else warn).append(f"{name}: container {cname} is still starting")
            if baseline:
                before = old_containers.get(cname)
                expected = before["restarts"] if before and before["id"] == c["id"] else 0
                if c["restarts"] > expected:
                    fail.append(f"{name}: container {cname} crashed and restarted "
                                f"{c['restarts'] - expected} time(s) since the baseline")
        for cname in old_containers.keys() - data["containers"].keys():
            fail.append(f"{name}: container {cname} is gone")
        if not data["containers"]:
            fail.append(f"{name}: no containers")

        if not data["bird"]:
            fail.append(f"{name}: BIRD is not running")
        elif not data["bird_exporter"]:
            fail.append(f"{name}: bird_exporter cannot query BIRD, routing is unchecked")

        old_sessions = old.get("sessions", {})
        for sname, s in data["sessions"].items():
            before = old_sessions.get(sname)
            up, exported = s.get("up", 0), s.get("exported", 0)
            if not up:
                if before and before.get("up"):
                    fail.append(f"{name}: BGP session {sname} went down")
                else:
                    warn.append(f"{name}: BGP session {sname} is down")
            elif before and before.get("up"):
                if lost_prefixes(before.get("exported", 0), exported):
                    fail.append(f"{name}: BGP session {sname} exports {exported} prefixes, "
                                f"was {before['exported']}")
                if s.get("imported", 0) < before.get("imported", 0) * 0.5:
                    fail.append(f"{name}: BGP session {sname} imports {s.get('imported', 0)} "
                                f"prefixes, was {before['imported']}")
        for sname in old_sessions.keys() - data["sessions"].keys():
            fail.append(f"{name}: BGP session {sname} is no longer configured")

        # A probing host that announces nothing gets no replies (2026-09-02).
        if hosts[name]["probing"] and not any(
            s.get("up") and s.get("exported") for s in data["sessions"].values()
        ):
            fail.append(f"{name}: announces no probing prefix")

        if "alerts" in data:
            if data["alerts"] is None:
                fail.append("Alertmanager: cannot be read")
                continue
            known = {alert_key(a) for a in old.get("alerts") or []}
            for alert in data["alerts"]:
                status = alert.get("status", {})
                labels = alert["labels"]
                if (status.get("silencedBy") or status.get("inhibitedBy")
                        or triage.match_noise(labels)):
                    continue
                text = f"alert {labels.get('alertname')} @ {labels.get('instance', '?')}"
                if labels.get("name"):
                    text += f" ({labels['name']})"
                if baseline and alert_key(alert) not in known:
                    fail.append(f"new {text}")
                elif not baseline and labels.get("severity") == "critical":
                    fail.append(text)
                else:
                    warn.append(text)

    window = "since the change" if since else "in the last 5 minutes"
    for name in ("bmp", "flows"):
        rows = state["pipelines"][name]
        if not isinstance(rows, int):
            fail.append(f"pipeline {name}: ClickHouse query failed ({rows})")
        elif rows == 0:
            fail.append(f"pipeline {name}: no rows {window}")
    replies = state["pipelines"]["saimiris"]
    if "error" in replies:
        fail.append(f"pipeline saimiris: ClickHouse query failed ({replies['error']})")
    else:
        for name, host in hosts.items():
            if host["probing"] and not replies.get(name):
                fail.append(f"pipeline saimiris: no replies from {name} in the last 90 minutes")

    for url, status in state["sites"].items():
        if status != SITES[url]:
            fail.append(f"{url.split('?')[0]} answers {status}, expected {SITES[url]}")

    # A problem that was there before is reported but does not fail a comparison.
    if baseline:
        before, _ = evaluate(baseline, hosts)
        warn += [f"{f} (already the case before)" for f in fail if f in before]
        fail = [f for f in fail if f not in before]
    return fail, warn


def report(state, fail, warn):
    reachable = [h for h in state["hosts"].values() if "error" not in h]
    containers = sum(len(h["containers"]) for h in reachable)
    sessions = [s for h in reachable for s in h["sessions"].values()]
    replies = state["pipelines"]["saimiris"]
    print(f"Hosts      {len(reachable)}/{len(state['hosts'])} reachable, {containers} containers")
    print(f"BGP        {sum(1 for s in sessions if s.get('up'))}/{len(sessions)} sessions established")
    print(f"Pipelines  bmp {state['pipelines']['bmp']}, flows {state['pipelines']['flows']}, "
          f"saimiris {sum(v for v in replies.values() if isinstance(v, int))} (90 min)")
    print(f"Sites      {sum(1 for u, s in state['sites'].items() if s == SITES[u])}/{len(SITES)} OK")
    for item in warn:
        print(f"  WARN  {item}")
    for item in fail:
        print(f"  FAIL  {item}")
    print("RESULT: " + (f"{len(fail)} failure(s)" if fail else "OK"))


def check(hosts, baseline=None, since=None, wait=0):
    """Check, retrying for up to `wait` seconds while something fails."""
    deadline = time.time() + wait
    while True:
        state = collect(hosts, since)
        fail, warn = evaluate(state, hosts, baseline, since)
        if not fail or time.time() >= deadline:
            report(state, fail, warn)
            return not fail
        print(f"  {len(fail)} check(s) not passing yet, retrying "
              f"({int(deadline - time.time())}s left): {fail[0]}")
        time.sleep(20)


def save(state, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("-o", "--output", required=True)
    check_parser = commands.add_parser("check")
    check_parser.add_argument("--baseline")
    check_parser.add_argument("--wait", type=int, default=0)
    args = parser.parse_args()

    hosts = load_hosts()
    if args.command == "snapshot":
        state = collect(hosts)
        save(state, args.output)
        report(state, *evaluate(state, hosts))
        print(f"Saved to {args.output}")
        return 0
    baseline = None
    if args.baseline:
        if not Path(args.baseline).exists():
            print(f"No baseline at {args.baseline}: run `make verify-baseline` first.", file=sys.stderr)
            return 1
        baseline = json.loads(Path(args.baseline).read_text())
        age = int((time.time() - baseline["taken_at"]) / 60)
        print(f"Comparing with the baseline taken {age} min ago")
    return 0 if check(hosts, baseline, wait=args.wait) else 1


if __name__ == "__main__":
    sys.exit(main())
