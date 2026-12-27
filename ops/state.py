"""Encrypted backups of the local Terraform state on two of our servers.

  state.py backup              encrypt, copy to every backup host, read back
  state.py list                list the backups
  state.py restore [--file F]  bring back the newest backup, or F

The backups are encrypted with the vault password (`.password`): without it
they are useless.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import verify

BASE_DIR = verify.BASE_DIR
STATE = BASE_DIR / "terraform" / "terraform.tfstate"
# Different cities and providers, so that one outage cannot take both.
BACKUP_HOSTS = ["coreams01", "ixpfra01"]
REMOTE_DIR = "/home/nxthdr/terraform-state"
KEEP = 30
NAME = re.compile(r"^\d{8}T\d{6}Z-serial\d+-[0-9a-f]{12}\.tfstate\.gz\.vault$")


class StateError(Exception):
    pass


def run(command, data=None):
    result = subprocess.run(command, input=data, capture_output=True, cwd=BASE_DIR)
    if result.returncode:
        raise StateError(result.stderr.decode(errors="replace").strip()[-500:]
                         or f"{command[0]} failed")
    return result.stdout


def ssh(host, script, data=None):
    target = verify.load_hosts()[host]["target"]
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", target, script], data)


def vault(action, data):
    return run(["ansible-vault", action, "--vault-password-file", ".password", "--output", "-", "-"],
               data)


def encrypt(content):
    return vault("encrypt", gzip.compress(content, mtime=0))


def decrypt(content):
    return gzip.decompress(vault("decrypt", content))


def backup_name(content, now=None):
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    digest = hashlib.sha256(content).hexdigest()[:12]
    return f"{stamp}-serial{json.loads(content)['serial']}-{digest}.tfstate.gz.vault"


def list_backups(host):
    """Names of the backups on a host, oldest first."""
    names = ssh(host, f"ls -1 {REMOTE_DIR} 2>/dev/null || true").decode().split()
    return sorted(n for n in names if NAME.match(n))


def outdated(names):
    return sorted(names)[:-KEEP]


def read_backup(host, name):
    if not NAME.match(name):
        raise StateError(f"not a backup name: {name}")
    return decrypt(ssh(host, f"cat {REMOTE_DIR}/{name}"))


def backup():
    """Back up to every host. Returns the hosts that failed."""
    if not STATE.exists() or not STATE.stat().st_size:
        raise StateError(f"no state at {STATE}")
    content = STATE.read_bytes()
    name = backup_name(content)
    encrypted, failed = None, []
    for host in BACKUP_HOSTS:
        try:
            existing = list_backups(host)
            if existing and existing[-1].split("-")[2] == name.split("-")[2]:
                print(f"  {host}: already up to date ({existing[-1]})")
                continue
            encrypted = encrypted or encrypt(content)
            path = f"{REMOTE_DIR}/{name}"
            ssh(host, f"umask 077 && mkdir -p {REMOTE_DIR} && chmod 700 {REMOTE_DIR} && "
                      f"cat > {path}.part && mv {path}.part {path}", encrypted)
            if read_backup(host, name) != content:
                raise StateError("the copy read back differs from the state")
            old = outdated([*existing, name])
            if old:
                ssh(host, "rm -f -- " + " ".join(f"{REMOTE_DIR}/{n}" for n in old))
            print(f"  {host}: saved and read back ({name})")
        except StateError as error:
            print(f"  {host}: BACKUP FAILED: {error}", file=sys.stderr)
            failed.append(host)
    return failed


def restore(name="", force=False):
    found = {}
    for host in BACKUP_HOSTS:
        try:
            for backup_file in list_backups(host):
                found.setdefault(backup_file, []).append(host)
        except StateError as error:
            print(f"  {host}: {error}", file=sys.stderr)
    if not found:
        raise StateError("no backup found")
    name = name or max(found)
    if name not in found:
        raise StateError(f"no backup named {name}, see `make list-state-backups`")
    content = read_backup(found[name][0], name)
    state = json.loads(content)

    if STATE.exists() and STATE.stat().st_size:
        current = json.loads(STATE.read_bytes())
        if current["serial"] > state["serial"] and not force:
            raise StateError(f"the local state is newer (serial {current['serial']}, backup "
                             f"{state['serial']}). Pass FORCE=1 to replace it anyway.")
        aside = STATE.with_name(f"terraform.tfstate.{int(time.time())}.backup")
        STATE.rename(aside)
        print(f"  previous local state kept as {aside.name}")
    descriptor = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(content)
    print(f"  restored {name} from {found[name][0]}: serial {state['serial']}, "
          f"{len(state['resources'])} resources")
    print("Now run `terraform -chdir=terraform plan` and read it before applying anything.")


def main():
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("backup")
    commands.add_parser("list")
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("--file", default="")
    restore_parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "backup":
            return 1 if backup() else 0
        if args.command == "list":
            for host in BACKUP_HOSTS:
                print(host, *list_backups(host), sep="\n  ")
            return 0
        restore(args.file, args.force)
        return 0
    except StateError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
