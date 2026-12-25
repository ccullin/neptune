"""Neptune deployment helper, streamed to the authorized LXC over pct exec."""

import base64
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

MAX_PAYLOAD = 4 * 1024 * 1024
BACKUP_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{12}\Z")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
FILE = re.compile(r"(?:README\.md|pyproject\.toml|cli\.py|neptune/[a-z_][a-z_0-9]*\.py)\Z")
REQUIRED = {"README.md", "pyproject.toml", "cli.py", "neptune/__init__.py", "neptune/api.py"}
MARKER = ".neptune-release.json"
BACKUP_MARKER = "neptune-bridge-application-backup-v1"
HOLD = re.compile(r"You can change your plan again from \d{1,2} [A-Z][a-z]{2} \d{4}\.\Z")
SAFE_REASONS = {
    "A plan change is already pending.", "The requested plan is already active.",
    "The service is not currently on Away Mode.", "Set NEPTUNE_HOME_PLAN_ID before restoring from Away Mode.",
    "A known plan change or attempt is within the rolling 24-hour safety window.",
    "Neptune did not explicitly report that the plan-change hold is clear.",
    "Could not verify plan-change eligibility: Neptune returned an invalid restriction value.",
    "Live plan changes are disabled in the bridge configuration.", "A plan change is already being monitored.",
}


class ReleaseError(Exception):
    """A message safe to return to the operator."""


def command(args, failure, *, timeout=30, cwd=None):
    try:
        result = subprocess.run(args, check=False, capture_output=True, text=True, cwd=cwd, timeout=timeout,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError(failure) from None
    if result.returncode:
        raise ReleaseError(failure)
    return result.stdout


def content_id(files):
    return hashlib.sha256(json.dumps({name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
                                     sort_keys=True).encode()).hexdigest()


def unpack(payload):
    try:
        files = payload["files"]
        if (not isinstance(files, dict) or not REQUIRED.issubset(files)
                or not all(FILE.fullmatch(name) for name in files)):
            raise ValueError
        decoded = {key: base64.b64decode(value, validate=True) for key, value in files.items()}
        if content_id(decoded) != payload["digest"]:
            raise ValueError
        release = payload["release"]
        if release is not None and not COMMIT.fullmatch(release):
            raise ValueError
        return decoded, release
    except (KeyError, TypeError, ValueError):
        raise ReleaseError("Release does not match the application allowlist or checksum.") from None


def app_files(path):
    files = {}
    package = path / "neptune"
    if path.is_symlink() or package.is_symlink() or not package.is_dir():
        raise ReleaseError("Expected a real application directory containing the Neptune package.")
    for file in (*path.glob("*"), *package.glob("*.py")):
        name = file.relative_to(path).as_posix()
        if FILE.fullmatch(name):
            if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_PAYLOAD:
                raise ReleaseError("An application source file is not a small regular file.")
            files[name] = file.read_bytes()
    if "neptune/api.py" not in files:
        raise ReleaseError("The installed application source is missing neptune/api.py.")
    return files


def version(path):
    files = app_files(path)
    digest = content_id(files)
    marker = path / MARKER
    if marker.is_file() and not marker.is_symlink():
        data = json.loads(marker.read_text())
        commit = data.get("commit")
        if data.get("digest") == digest and isinstance(commit, str) and COMMIT.fullmatch(commit):
            return {"commit": commit, "digest": digest}
    return {"commit": None, "digest": digest}


DEPENDENCY_CHECK = '''
import base64, importlib.metadata as metadata, json, platform, sys, tomllib
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet

requirements = ["fastapi", "uvicorn", "playwright"]
if sys.argv[1]:
    project = tomllib.loads(base64.b64decode(sys.argv[1], validate=True).decode())["project"]
    if platform.python_version() not in SpecifierSet(project["requires-python"]):
        raise SystemExit(1)
    extras = project["optional-dependencies"]
    requirements = [*project.get("dependencies", ()), *extras["api"], *extras["playwright"]]
installed = {}
for text in requirements:
    requirement = Requirement(text)
    if requirement.marker and not requirement.marker.evaluate():
        continue
    if requirement.url:
        raise SystemExit(1)
    current = metadata.version(requirement.name)
    if current not in requirement.specifier:
        raise SystemExit(1)
    installed[requirement.name] = current
print(json.dumps({"python": platform.python_version(), "packages": installed, "manifest_checked": bool(sys.argv[1])}))
'''


def check_dependencies(definition, python, user):
    # The control program uses system Python. The application's venv, which
    # may contain user-owned .pth files, is never launched as root.
    runner = ["runuser", "-u", user, "--", str(python), "-IB"]
    encoded = base64.b64encode(definition).decode("ascii") if definition is not None else ""
    versions = command([*runner, "-c", DEPENDENCY_CHECK, encoded],
                       "Production Python or dependencies do not satisfy the candidate; the venv was not changed.")
    command([*runner, "-m", "pip", "check"], "Production pip check failed; the venv was not changed.")
    return json.loads(versions)


def safe_reason(reason):
    if not isinstance(reason, str):
        return None
    return reason if reason in SAFE_REASONS or HOLD.fullmatch(reason) else "Provider or safety reason withheld; see the HA card."


def summarize_status(data):
    try:
        if (data["state"] not in {"normal", "away", "switching_to_away", "restoring_normal", "unknown", "failed"}
                or type(data["away_active"]) is not bool or type(data["change_pending"]) is not bool
                or type(data["changes_enabled"]) is not bool):
            raise ValueError
        plan = data["current_plan"]
        if not isinstance(plan["label"], str) or not isinstance(plan["neptune_id"], str):
            raise ValueError
        numbers = (plan["cost"], plan["down_mbps"], plan["up_mbps"])
        if not all(type(n) in (int, float) and 0 <= n < 2**53 for n in numbers):
            raise ValueError
        eligibility = data["eligibility"]
        next_change = eligibility["next_change_at"]
        if next_change is not None and (type(next_change) not in (float, int) or not 0 < next_change < 2**53):
            raise ValueError
        rules = {"next_change_at": next_change}
        for action in ("away_on", "away_off"):
            rule = eligibility[action]
            if type(rule["allowed"]) is not bool or (rule["reason"] is not None and not isinstance(rule["reason"], str)):
                raise ValueError
            rules[action] = {"allowed": rule["allowed"], "reason": safe_reason(rule["reason"])}
        # Do not log the service label, IDs, or the raw provider payload.
        return {"state": data["state"], "away_active": data["away_active"], "change_pending": data["change_pending"],
                "changes_enabled": data["changes_enabled"], "monthly_cost": numbers[0], "down_mbps": numbers[1],
                "up_mbps": numbers[2], "eligibility": rules}
    except (TypeError, ValueError, KeyError):
        raise ReleaseError("The /status response did not match the Home Assistant contract.") from None


class Container:
    def __init__(self, cfg):
        self.cfg = cfg
        self.app = Path(cfg["app"])
        self.venv = Path(cfg["venv"])
        self.python = self.venv / "bin/python"
        self.parent = self.app.parent
        self.unit = cfg["unit"]
        self.store = self.parent / ".neptune-deploy"
        self.backups = self.store / "backups"
        self.config = self.parent / "config/.env"
        self.session = self.parent / "data/storage-state.json"
        self.plan_state = self.parent / "data/plan-state.json"

    def inspect_target(self):
        if socket.gethostname().split(".")[0] != self.cfg["hostname"]:
            raise ReleaseError("The target container hostname does not match.")
        ips = command(["hostname", "-I"], "Could not inspect container addresses.").split()
        if self.cfg["ip"] not in ips:
            raise ReleaseError("The expected IP is not configured in the container.")
        if (self.app.resolve() != self.app or self.venv.resolve() != self.venv
                or not self.venv.is_dir() or not self.python.is_file()):
            raise ReleaseError("The application path or virtual environment could not be verified.")
        for required in (self.config, self.session):
            if not required.is_file():
                raise ReleaseError("Expected production configuration or saved authentication is missing.")
        for file in (self.config, self.session, self.plan_state):
            if file.resolve().is_relative_to(self.app) or file.resolve().is_relative_to(self.store):
                raise ReleaseError("Persistent production state must be outside application and backup paths.")
        if (self.app / ".env.local").exists() or (self.app / ".env").exists():
            raise ReleaseError("An environment file exists inside the application; review the deployment layout.")
        if self.app.stat().st_dev != self.parent.stat().st_dev:
            raise ReleaseError("Application is on a separate mount; an atomic rename cannot be used.")

    def unit_properties(self):
        fields = ("User", "WorkingDirectory", "EnvironmentFiles", "ExecStart", "MainPID", "ActiveState", "FragmentPath")
        args = ["systemctl", "show", self.unit] + [f"--property={field}" for field in fields]
        values = dict(line.split("=", 1) for line in command(args, "Could not inspect the expected systemd unit.").splitlines()
                      if "=" in line)
        expected_unit = f"/etc/systemd/system/{self.unit}"
        if (values.get("User") != self.cfg["user"] or values.get("WorkingDirectory") != str(self.app)
                or values.get("FragmentPath") != expected_unit
                or f"{self.venv}/bin/uvicorn" not in values.get("ExecStart", "")
                or "neptune.api:create_app" not in values.get("ExecStart", "")
                or str(self.config) not in values.get("EnvironmentFiles", "")):
            raise ReleaseError("Systemd application directory, user, executable, or environment differs from the approved layout.")
        return values

    def token(self, pid):
        try:
            entries = Path(f"/proc/{int(pid)}/environ").read_bytes().split(b"\0")
            selected = {}
            for entry in entries:
                key, _, value = entry.partition(b"=")
                if key in (b"NEPTUNE_API_TOKEN", b"NEPTUNE_API_TOKEN_FILE"):
                    selected[key] = value
            direct, file = selected.get(b"NEPTUNE_API_TOKEN"), selected.get(b"NEPTUNE_API_TOKEN_FILE")
            if direct is not None and file is not None:
                raise ValueError
            if file is not None:
                token_file = Path(os.fsdecode(file))
                if not token_file.is_absolute():
                    token_file = self.app / token_file
                with token_file.open("rb") as stream:
                    direct = stream.read(1024).rstrip(b"\r\n")
            if direct is None or not re.fullmatch(rb"[!-~]{32,256}", direct):
                raise ValueError
            return direct.decode("ascii")
        except (OSError, UnicodeError, ValueError, TypeError):
            raise ReleaseError("Could not read the existing bridge credential from the running service securely.") from None

    def get(self, path, token, timeout=35):
        # Fixed local host, exact GET paths, no redirects, no response bodies in errors.
        connection = http.client.HTTPConnection("127.0.0.1", self.cfg["port"], timeout=timeout)
        try:
            connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
            response = connection.getresponse()
            if response.status != 200:
                raise ReleaseError(f"Authenticated {path} returned HTTP {response.status}.")
            return json.loads(response.read(65_537))
        except (OSError, ValueError, http.client.HTTPException):
            raise ReleaseError(f"Authenticated {path} did not return valid JSON on the expected port.") from None
        finally:
            connection.close()

    def verify(self, *, starting=False):
        for _ in range(12 if starting else 1):
            try:
                props = self.unit_properties()
                if props.get("ActiveState") != "active":
                    raise ReleaseError("The expected systemd service is not active.")
                listening = command(["ss", "-H", "-ltn", "sport = :" + str(self.cfg["port"])],
                                    "Could not verify the API listener.").strip()
                if not listening:
                    raise ReleaseError("The expected API port is not listening.")
                token = self.token(props.get("MainPID"))
                if self.get("/health", token, timeout=2) != {"status": "ok"}:
                    raise ReleaseError("Authenticated /health did not report ok.")
                break
            except ReleaseError:
                if not starting:
                    raise
                time.sleep(0.5)
        else:
            raise ReleaseError("The restarted service failed its local authenticated health check.")
        status = summarize_status(self.get("/status", token))
        auth = self.get("/auth/status", token)
        if (not isinstance(auth, dict) or auth.get("state") != "authenticated"
                or auth.get("authenticated") is not True or auth.get("interactive_required") is not False):
            raise ReleaseError("The API did not confirm that its saved Neptune session is usable.")
        return {"systemd": "active", "port": self.cfg["port"], "health": "ok", "auth": "authenticated", "status": status}

    def inspect_import(self, path):
        code = ("import asyncio, pathlib, sys; sys.path.insert(0, sys.argv[1]); "
                "import neptune.api; from playwright.async_api import async_playwright; "
                "assert pathlib.Path(neptune.api.__file__).is_relative_to(pathlib.Path(sys.argv[1])); "
                "exec('async def check():\\n async with async_playwright():\\n  pass'); asyncio.run(check())")
        command(["runuser", "-u", self.cfg["user"], "--", str(self.python), "-IB", "-c", code, str(path)],
                "Application import or Playwright driver initialization failed as the service user.", cwd=str(path))

    def plan(self, files=None, *, recovery=False):
        self.inspect_target()
        current = version(self.app)
        if recovery:
            self.unit_properties()  # Keep the service identity checks even if it is unhealthy.
        try:
            verification = self.verify()
        except ReleaseError as exc:
            if not recovery:
                raise
            verification = {"current_service_check": str(exc)}
        if not recovery:
            self.inspect_import(self.app)
        checked = app_files(self.app) if files is None else files
        definition = checked.get("pyproject.toml")
        dependencies = check_dependencies(definition, self.python, self.cfg["user"])
        self.journal(time.time())  # Check that journal verification will work before a production switch.
        space = shutil.disk_usage(self.parent).free
        if files:
            if space < max(16 * 1024 * 1024, sum(map(len, files.values())) * 3):
                raise ReleaseError("Insufficient free disk space at the deployment location.")
        return {"current": current, "verification": verification, "dependencies": dependencies, "dependency_changes": [],
                "free_bytes": space, "backup_dir": str(self.backups)}

    def managed(self):
        if not self.backups.is_dir() or self.backups.is_symlink() or self.store.is_symlink():
            return []
        found = []
        for item in self.backups.iterdir():
            try:
                record = item / "record.json"
                if (not BACKUP_ID.fullmatch(item.name) or not item.is_dir() or item.is_symlink()
                        or record.is_symlink() or not record.is_file() or record.stat().st_size > 32_768):
                    continue
                info = json.loads(record.read_text())
                if info.get("marker") == BACKUP_MARKER and (item / "app").is_dir() and not (item / "app").is_symlink():
                    found.append((item, info))
            except (OSError, ValueError, AttributeError):
                continue
        return sorted(found, key=lambda x: x[0].name, reverse=True)

    def rollback_choice(self, backup):
        for path, record in self.managed():
            if backup is None or path.name == backup:
                return path, record
        raise ReleaseError("The requested tool-managed backup does not exist.")

    def private_dir(self, path):
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ReleaseError("The deployment backup directory is not a private directory owned by the deployer.")

    def journal(self, since):
        lines = command(["journalctl", "-u", self.unit, "-p", "err", "--since", f"@{since:.6f}",
                         "--output=json", "--no-pager", "--quiet"], "Could not verify the systemd journal.")
        return sum(1 for line in lines.splitlines() if line.startswith("{"))

    def record(self, path, data):
        fd, name = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, indent=2)
                stream.write("\n")
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def switch(self, stage, baseline, release, action):
        target = self.backups / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12])
        target.mkdir(mode=0o700)
        original = {"marker": BACKUP_MARKER, "version": baseline["current"], "dependencies": baseline["dependencies"],
                    "created_at": datetime.now(timezone.utc).isoformat()}
        self.record(target / "record.json", original)
        saved = target / "app"
        started = time.time()
        try:
            self.app.rename(saved)
            stage.rename(self.app)
            command(["systemctl", "restart", self.unit], "Systemd failed to restart the new application.", timeout=45)
            verification = self.verify(starting=True)
            errors = self.journal(started)
            if errors:
                raise ReleaseError(f"Journal recorded {errors} error-priority event(s) after restart (details withheld).")
            result = {"result": "verified", "operation": action, "version": release, "backup": target.name,
                      "verified_at": datetime.now(timezone.utc).isoformat(), "journal_errors": errors,
                      "verification": verification, "dependency_changes": []}
            self.record(self.store / "last-deployment.json", result)
        except (ReleaseError, OSError, KeyboardInterrupt) as exc:
            original_failure = str(exc) if isinstance(exc, ReleaseError) else "Application switch was interrupted or a file operation failed."
            try:
                journal_errors = self.journal(started)
            except ReleaseError:
                journal_errors = None
            restored = False
            try:
                if saved.exists():
                    if self.app.exists():
                        self.app.rename(stage)
                    saved.rename(self.app)
                command(["systemctl", "restart", self.unit], "Systemd failed to restart the previous application.", timeout=45)
                self.verify(starting=True)
                restored = True
            except (OSError, ReleaseError):
                pass
            diagnostics = {"result": "failed", "failure": original_failure, "journal_errors": journal_errors,
                           "rollback_verified": restored, "backup": target.name, "operation": action}
            try:
                self.record(self.store / "last-deployment.json", diagnostics)
            except OSError:
                pass
            return diagnostics
        for path, _ in self.managed()[self.cfg["keep_backups"]:]:
            try:
                shutil.rmtree(path)
            except OSError:
                result["retention_warning"] = "Could not prune an older tool-managed backup."
        return result

    def mutate(self, payload, mode):
        self.private_dir(self.store)
        self.private_dir(self.backups)
        fd = os.open(self.store / "lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReleaseError("Another deployment or rollback holds the deployment lock.") from None
            if mode == "deploy":
                files, commit = unpack(payload)
                if commit is None:
                    raise ReleaseError("Only an identifiable Git commit can be deployed.")
                release = {"commit": commit, "digest": payload["digest"]}
                source = None
            else:
                previous, _ = self.rollback_choice(payload["backup"])
                source = previous / "app"
                files = app_files(source)
                release = version(source)
            baseline = self.plan(files, recovery=mode == "rollback")
            if baseline["current"]["digest"] != payload["previous_digest"]:
                raise ReleaseError("Production changed after approval. Run a fresh dry run.")
            if mode == "rollback" and release["digest"] != payload["digest"]:
                raise ReleaseError("The rollback backup changed after approval. Run a fresh rollback plan.")
            app_stat = self.app.stat()
            stage = Path(tempfile.mkdtemp(prefix=".neptune-stage-", dir=self.parent))
            try:
                if source is None:
                    for name, data in files.items():
                        file = stage / name
                        file.parent.mkdir(mode=0o755, exist_ok=True)
                        file.write_bytes(data)
                        file.chmod(0o644)
                    self.record(stage / MARKER, {**release, "staged_at": datetime.now(timezone.utc).isoformat()})
                    for file in stage.rglob("*"):
                        os.chown(file, app_stat.st_uid, app_stat.st_gid)
                    os.chown(stage, app_stat.st_uid, app_stat.st_gid)
                    stage.chmod(stat.S_IMODE(app_stat.st_mode) & 0o777)
                else:
                    command(["cp", "-a", str(source) + "/.", str(stage)], "Could not stage the previous application.")
                if version(stage)["digest"] != release["digest"]:
                    raise ReleaseError("Staged application checksum does not match the approved release.")
                self.inspect_import(stage)
                return self.switch(stage, baseline, release, mode)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)


def main():
    try:
        mode, target = sys.argv[1:]
        payload = json.loads(sys.stdin.buffer.read(MAX_PAYLOAD))
        ct = Container(json.loads(target))
        if mode == "status":
            result = ct.plan()
            result["backups"] = [path.name for path, _ in ct.managed()]
        elif mode == "dry-run":
            files, commit = unpack(payload)
            result = ct.plan(files)
            result["proposed"] = {"commit": commit, "digest": payload["digest"]}
        elif mode == "rollback-plan":
            backup, _ = ct.rollback_choice(payload.get("backup"))
            result = ct.plan(app_files(backup / "app"), recovery=True)
            result["proposed"] = version(backup / "app")
            result["backup"] = backup.name
        elif mode in ("deploy", "rollback"):
            result = ct.mutate(payload, mode)
        else:
            raise ReleaseError("Unknown deployment operation.")
        print(json.dumps(result))
    except ReleaseError as exc:
        print(json.dumps({"error": str(exc)}))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ImportError):
        print(json.dumps({"error": "Container deployment checks failed; raw diagnostics withheld."}))


if __name__ == "__main__":
    main()
