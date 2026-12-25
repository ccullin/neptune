"""Operator-side Neptune release workflow. No production mutation before approval."""

import argparse
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from .lxc_release import BACKUP_ID, COMMIT, FILE, MAX_PAYLOAD, REQUIRED, content_id

ROOT = Path(__file__).resolve().parents[1]
REMOTE = Path(__file__).with_name("lxc_release.py")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
SAFE_PATH = re.compile(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z")
TARGET_KEYS = {"ctid", "hostname", "ip", "app", "venv", "user", "unit", "port", "keep_backups"}


class DeployError(Exception):
    pass


def settings(path):
    try:
        cfg = json.loads(path.read_text())
        if not isinstance(cfg, dict) or set(cfg) != (TARGET_KEYS | {"ssh_target", "ssh_config"}):
            raise ValueError
        if not SSH_TARGET.fullmatch(cfg["ssh_target"]):
            raise ValueError
        cfg["ssh_config"] = str(Path(cfg["ssh_config"]).expanduser().resolve(strict=True))
        if not Path(cfg["ssh_config"]).is_file():
            raise ValueError
        if (not all(SAFE_NAME.fullmatch(cfg[key]) for key in ("hostname", "user", "unit"))
                or cfg["user"] == "root"):
            raise ValueError
        ip = ipaddress.ip_address(cfg["ip"])
        if not ip.is_private or ip.version != 4 or not cfg["unit"].endswith(".service"):
            raise ValueError
        for key, low, high in (("ctid", 100, 999_999_999), ("port", 1, 65_535), ("keep_backups", 2, 30)):
            if type(cfg[key]) is not int or not low <= cfg[key] <= high:
                raise ValueError
        if not all(SAFE_PATH.fullmatch(cfg[key]) and not set(PurePosixPath(cfg[key]).parts) & {".", ".."}
                   for key in ("app", "venv")):
            raise ValueError
        app, venv = PurePosixPath(cfg["app"]), PurePosixPath(cfg["venv"])
        if (app.name != "app" or venv.name != "venv" or app.parent != venv.parent
                or len(app.parent.parts) < 3 or str(app.parent) == "/opt"):
            raise ValueError
        return cfg
    except (OSError, ValueError, TypeError, KeyError):
        raise DeployError("Invalid or missing local deployment config. See .neptune-deploy.example.json.") from None


def git(*args):
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True)
    if result.returncode:
        raise DeployError("A local Git check failed. Verify the repository and source ref.")
    return result.stdout


def source_files(ref=None):
    if ref is None:
        paths = git("ls-files", "--", "README.md", "pyproject.toml", "cli.py", "neptune").decode().splitlines()
        files = {}
        for name in paths:
            if FILE.fullmatch(name):
                path = ROOT / name
                if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
                    raise DeployError("The candidate contains a missing source file or symlink.")
                files[name] = path.read_bytes()
    else:
        files = {}
        entries = git("ls-tree", "-rz", ref, "--", "README.md", "pyproject.toml", "cli.py", "neptune").split(b"\0")
        for entry in filter(None, entries):
            header, name = entry.decode().split("\t", 1)
            if FILE.fullmatch(name):
                mode, kind, object_id = header.split()
                if mode not in ("100644", "100755") or kind != "blob":
                    raise DeployError("The commit contains a non-regular allowlisted source file.")
                files[name] = git("cat-file", "blob", object_id)
    if not REQUIRED.issubset(files) or sum(map(len, files.values())) > MAX_PAYLOAD // 2:
        raise DeployError("The application allowlist is incomplete or the source archive is too large.")
    return files


def change_plan(ref, *, require_commit=False):
    revision = git("rev-parse", "--verify", "--end-of-options", f"{ref or 'HEAD'}^{{commit}}").decode().strip()
    if not COMMIT.fullmatch(revision):
        raise DeployError("An identifiable Git commit is required.")
    files = source_files(revision if ref is not None else None)
    if ref is None and files != source_files(revision):
        if require_commit:
            raise DeployError("The application has uncommitted changes. Review and commit them before deploying.")
        revision = None  # Read-only preview of the currently reviewed working tree.
    return files, revision


def test_candidate(revision):
    if shutil.which("git") is None or shutil.which("ssh") is None:
        raise DeployError("Local Git and OpenSSH are required.")
    checked = subprocess.run([sys.executable, "-B", "-c", "import fastapi, uvicorn, playwright, httpx"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if checked.returncode:
        raise DeployError("Install local API, Playwright and test extras before deploying.")
    with tempfile.TemporaryDirectory(prefix="neptune-release-test-") as directory:
        if revision is not None:
            archive = git("archive", revision)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(directory, filter="data")
        tested = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover"],
                                cwd=directory if revision is not None else ROOT,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if tested.returncode:
            raise DeployError("The complete local test suite did not pass.")


def payload_for(files, revision):
    return {"files": {key: base64.b64encode(value).decode("ascii") for key, value in sorted(files.items())},
            "release": revision, "digest": content_id(files)}


class SSH:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = ["ssh", "-F", cfg["ssh_config"], "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                     "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no",
                     cfg["ssh_target"]]

    def call(self, command, payload=None, *, timeout=90):
        try:
            result = subprocess.run([*self.base, shlex.join(command)], capture_output=True,
                                    input=payload if payload is not None else b"", timeout=timeout)
        except subprocess.TimeoutExpired:
            raise DeployError("The SSH operation timed out. Check production status before any retry.") from None
        except OSError:
            raise DeployError("Could not run OpenSSH.") from None
        if result.returncode != 0:
            error = result.stderr.lower()
            if b"host key verification failed" in error:
                message = "SSH host-key verification failed."
            elif b"master refused session request" in error:
                message = "The SSH master refused the command. Reopen it with only one master-mode option; see docs/production.md."
            elif b"permission denied" in error or b"too many authentication" in error:
                message = "SSH authentication failed. Open the approved password session in Mac Terminal and retry."
            else:
                message = "The SSH/pct command failed; raw diagnostics withheld."
            raise DeployError(message)
        return result.stdout

    def check_ct(self):
        ctid = str(self.cfg["ctid"])
        if self.call(["pct", "status", ctid], timeout=15).strip() != b"status: running":
            raise DeployError("The intended LXC is not running.")
        output = self.call(["pct", "config", ctid], timeout=15).decode()
        if not re.search(rf"^hostname:\s*{re.escape(self.cfg['hostname'])}\s*$", output, re.M):
            raise DeployError("The intended LXC name does not match its Proxmox configuration.")

    def run(self, mode, payload):
        self.check_ct()
        target = {key: self.cfg[key] for key in TARGET_KEYS}
        command = ["pct", "exec", str(self.cfg["ctid"]), "--", "/usr/bin/python3", "-IB", "-c",
                   REMOTE.read_text(), mode, json.dumps(target)]
        data = json.dumps(payload).encode()
        if len(data) >= MAX_PAYLOAD:
            raise DeployError("The application archive exceeds the transport size limit.")
        raw = self.call(command, data, timeout=360 if mode in ("deploy", "rollback") else 100)
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
        except (UnicodeError, ValueError):
            raise DeployError("Container reply was invalid; raw output withheld. Check status before retrying.") from None
        if "error" in result:
            raise DeployError(result["error"])
        return result


def approval_code(cfg, operation, plan):
    subject = {"target": cfg["ssh_target"], "ctid": cfg["ctid"], "ip": cfg["ip"], "operation": operation,
               "current": plan["current"]["digest"], "proposed": plan["proposed"]["digest"],
               "commit": plan["proposed"]["commit"], "backup": plan.get("backup")}
    return operation + "-" + hashlib.sha256(json.dumps(subject, sort_keys=True).encode()).hexdigest()[:16]


def confirm(approval, supplied):
    if supplied is None and sys.stdin.isatty():
        supplied = input(f"To authorize this production change, type {approval}: ").strip()
    if supplied != approval:
        raise DeployError("Production was not modified. Obtain explicit approval for this plan and retry with --approve CODE.")


def display(data):
    print(json.dumps(data, indent=2), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="test candidate and inspect production without writes")
    modes.add_argument("--status", action="store_true", help="read-only production verification and backup listing")
    modes.add_argument("--rollback", nargs="?", const="latest", metavar="BACKUP", help="restore a tool-managed backup")
    modes.add_argument("--rollback-plan", nargs="?", const="latest", metavar="BACKUP", help="preview a rollback without writes")
    parser.add_argument("--ref", help="Git commit or ref to test and deploy (default HEAD for deploy)")
    parser.add_argument("--config", type=Path, default=ROOT / ".neptune-deploy.json")
    parser.add_argument("--approve", metavar="CODE", help="approval code from the reviewed plan")
    args = parser.parse_args(argv)
    try:
        cfg = settings(args.config)
        transport = SSH(cfg)
        display({"ssh_target": cfg["ssh_target"], "container": cfg["ctid"], "name": cfg["hostname"], "port": cfg["port"]})
        if args.status:
            display(transport.run("status", {}))
            return 0
        if args.rollback or args.rollback_plan:
            backup = args.rollback or args.rollback_plan
            if backup != "latest" and not BACKUP_ID.fullmatch(backup):
                raise DeployError("Specify a backup ID shown by --status.")
            plan = transport.run("rollback-plan", {"backup": None if backup == "latest" else backup})
            code = approval_code(cfg, "rollback", plan)
            display({**plan, "approval_code": code})
            if args.rollback_plan:
                return 0
            confirm(code, args.approve)
            result = transport.run("rollback", {"backup": plan["backup"], "digest": plan["proposed"]["digest"],
                                                "previous_digest": plan["current"]["digest"]})
        else:
            files, revision = change_plan(args.ref, require_commit=not args.dry_run)
            candidate = payload_for(files, revision)
            display({"source_commit": revision, "source_digest": candidate["digest"], "files": sorted(files),
                     "dependency_changes": [], "downtime": "one systemd restart (and another if rollback is needed)"})
            test_candidate(revision)
            plan = transport.run("dry-run", candidate)
            code = approval_code(cfg, "deploy", plan) if revision is not None else None
            display({**plan, "approval_code": code, "note": None if code else "Uncommitted preview cannot be deployed."})
            if args.dry_run:
                return 0
            confirm(code, args.approve)
            result = transport.run("deploy", {**candidate, "previous_digest": plan["current"]["digest"]})
        display(result)
        return 0 if result.get("result") == "verified" else 1
    except DeployError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. If production work had started, check --status before retrying.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
