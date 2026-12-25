import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import deploy, lxc_release

SHA = "a" * 40
HOLD = "You can change your plan again from 26 Dec 2026."


def target(path):
    app = path / "app"
    venv = path / "venv"
    return {"ssh_config": str(path / "ssh.conf"), "ssh_target": "proxmox-neptune",
            "ctid": 105, "hostname": "neptune-api", "ip": "192.168.1.105", "app": str(app), "venv": str(venv),
            "user": "neptune", "unit": "neptune-api.service", "port": 8000, "keep_backups": 2}


def release_files(value):
    return {path: f"# {value} {path}\n".encode() for path in lxc_release.REQUIRED}


class DeployOperatorTests(unittest.TestCase):
    def test_archive_allowlist_and_integrity(self):
        files = release_files("new")
        data = deploy.payload_for(files, SHA)
        self.assertEqual(lxc_release.unpack(data), (files, SHA))
        with self.assertRaises(lxc_release.ReleaseError):
            lxc_release.unpack(data | {"digest": "broken"})
        for name in (".env.local", "../secrets.yaml", "config/www/neptune-away-card.js", "data/storage-state.json"):
            with self.subTest(name=name), self.assertRaises(lxc_release.ReleaseError):
                lxc_release.unpack(deploy.payload_for(files | {name: b"synthetic"}, SHA))

    def test_ssh_checks_host_and_container_before_executing(self):
        cfg = target(Path("/tmp/synthetic"))
        ssh = deploy.SSH(cfg)
        self.assertIn("StrictHostKeyChecking=yes", ssh.base)
        self.assertIn("UpdateHostKeys=no", ssh.base)
        self.assertIn("BatchMode=yes", ssh.base)
        with patch.object(ssh, "call", side_effect=[b"status: running\n", b"hostname: other-service\n"]) as call:
            with self.assertRaisesRegex(deploy.DeployError, "name does not match"):
                ssh.run("status", {})
            self.assertEqual(call.call_count, 2)

    def test_refused_master_session_is_not_reported_as_a_bad_login(self):
        ssh = deploy.SSH(target(Path("/tmp/synthetic")))
        result = SimpleNamespace(returncode=255, stderr=b"Master refused session request: Permission denied")
        with patch.object(deploy.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(deploy.DeployError, "SSH master refused the command"):
                ssh.call(["pct", "status", "105"])

    def test_dry_run_and_missing_approval_do_not_invoke_mutation(self):
        files = release_files("new")
        cfg = target(Path("/tmp/synthetic"))
        proposed = {"commit": SHA, "digest": lxc_release.content_id(files)}
        plan = {"current": {"digest": "old", "commit": None}, "proposed": proposed}
        with patch.object(deploy, "settings", return_value=cfg), \
             patch.object(deploy, "change_plan", return_value=(files, SHA)), \
             patch.object(deploy, "test_candidate") as tests, \
             patch.object(deploy.SSH, "run", return_value=plan) as run, \
             patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(deploy.main(["--dry-run"]), 0)
            self.assertEqual(deploy.main([]), 1)
            self.assertEqual([call.args[0] for call in run.call_args_list], ["dry-run", "dry-run"])
            self.assertEqual(tests.call_count, 2)

    def test_approval_code_changes_when_production_baseline_drifts(self):
        cfg = target(Path("/tmp/synthetic"))
        plan = {"current": {"digest": "old", "commit": None}, "proposed": {"digest": "new", "commit": SHA}}
        self.assertNotEqual(deploy.approval_code(cfg, "deploy", plan),
                            deploy.approval_code(cfg, "deploy", plan | {"current": {"digest": "after"}}))


class ReleaseTargetTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        self.ct = lxc_release.Container(target(self.root))
        self.old = release_files("old")
        self.new = release_files("new")
        for name, content in self.old.items():
            path = self.ct.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.baseline = {"current": lxc_release.version(self.ct.app), "dependencies": {"packages": {}}}
        for f in self.ct.config, self.ct.session, self.ct.plan_state:
            f.parent.mkdir(exist_ok=True)
            f.write_bytes(b"synthetic state must survive")
        self.payload = deploy.payload_for(self.new, SHA) | {"previous_digest": self.baseline["current"]["digest"]}

    def assert_state_unchanged(self):
        for path in self.ct.config, self.ct.session, self.ct.plan_state:
            self.assertEqual(path.read_bytes(), b"synthetic state must survive")

    def test_switch_and_manual_rollback_preserve_persistent_state(self):
        prior = self.baseline
        real_command = lxc_release.command
        with patch.object(self.ct, "plan", return_value=prior) as preflight, \
             patch.object(self.ct, "journal", return_value=0), patch.object(self.ct, "verify", return_value={}), \
             patch.object(self.ct, "inspect_import"), patch.object(lxc_release, "command", wraps=lxc_release.command) as shell:
            # Only `cp -a` is performed locally; no systemd or production commands run.
            shell.side_effect = lambda args, *a, **kw: "" if args[0] == "systemctl" else real_command(args, *a, **kw)
            result = self.ct.mutate(self.payload, "deploy")
            self.assertEqual(result["result"], "verified")
            self.assertEqual(lxc_release.version(self.ct.app)["commit"], SHA)
            self.assertEqual(lxc_release.app_files(self.ct.backups / result["backup"] / "app"), self.old)
            preflight.return_value = prior | {"current": lxc_release.version(self.ct.app)}
            rollback = self.ct.mutate({"backup": result["backup"], "digest": prior["current"]["digest"],
                                       "previous_digest": preflight.return_value["current"]["digest"]}, "rollback")
        self.assertEqual(rollback["result"], "verified")
        self.assertEqual(lxc_release.app_files(self.ct.app), self.old)
        self.assert_state_unchanged()

    def test_failed_verification_restores_and_rechecks_previous_app(self):
        with patch.object(self.ct, "plan", return_value=self.baseline), patch.object(self.ct, "journal", return_value=1), \
             patch.object(self.ct, "inspect_import"), patch.object(lxc_release, "command") as shell, \
             patch.object(self.ct, "verify", side_effect=[lxc_release.ReleaseError("Fault detected"), {}]):
            result = self.ct.mutate(self.payload, "deploy")
        self.assertEqual(result["failure"], "Fault detected")
        self.assertTrue(result["rollback_verified"])
        self.assertEqual(shell.call_count, 2)
        self.assertEqual(lxc_release.app_files(self.ct.app), self.old)
        self.assert_state_unchanged()

    def test_read_only_probe_never_returns_raw_token_or_label(self):
        token = "synthetic-token-should-remain-local"
        raw = {"state": "away", "away_active": True, "change_pending": False, "changes_enabled": True,
               "service_label": "private-site-label", "current_plan": {"neptune_id": "SLC-NBN-10-10", "label": "Away",
                                                                       "up_mbps": 5, "down_mbps": 5, "cost": 45},
               "eligibility": {"away_on": {"allowed": False, "reason": token},
                               "away_off": {"allowed": False, "reason": HOLD}, "next_change_at": None}}
        summary = lxc_release.summarize_status(raw)
        self.assertNotIn(token, json.dumps(summary))
        self.assertNotIn("private-site-label", json.dumps(summary))
        self.assertEqual(summary["eligibility"]["away_off"]["reason"], HOLD)
        with patch.object(lxc_release.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = SimpleNamespace(status=200, read=lambda _: b'{"status":"ok"}')
            self.assertEqual(self.ct.get("/health", token), {"status": "ok"})
            conn.assert_called_once_with("127.0.0.1", 8000, timeout=35)
            conn.return_value.request.assert_called_once_with("GET", "/health", headers={"Authorization": f"Bearer {token}"})
