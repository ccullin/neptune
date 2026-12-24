import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli import main
from neptune.config import load_service_settings
from neptune.models import AuthenticationState
from tests.helpers import FIXTURES, LABEL, SERVICE, MockTransport


class CliTests(unittest.TestCase):
    def run_cli(self, *args, dotenv=None, service_env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            state = Path(tmp) / "private" / "local.json"
            local_env = Path(tmp) / ".env.local"
            if dotenv is not None:
                local_env.write_text(dotenv)
            if service_env is None:
                service_env = {"NEPTUNE_SERVICE_ID": SERVICE, "NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE,
                               "NEPTUNE_HOLIDAY_SERVICE_LABEL": LABEL}
            env = {**service_env, "NEPTUNE_STATE_FILE": str(state), "NEPTUNE_FIXTURE": str(FIXTURES / "normal.data")}
            with patch.dict(os.environ, env, clear=True), patch("cli._LOCAL_ENV_FILE", local_env):
                code = main(list(args))
            self.assertFalse(state.parent.exists())
        return code, stdout.getvalue(), stderr.getvalue()

    def test_live_status_loads_dotenv_without_exports(self):
        transport = MockTransport("normal")
        dotenv = (f'export NEPTUNE_HOLIDAY_SERVICE_ID={SERVICE} # holiday only\n'
                  'NEPTUNE_SERVICE_ID="$NEPTUNE_HOLIDAY_SERVICE_ID"\n'
                  f"NEPTUNE_HOLIDAY_SERVICE_LABEL='{LABEL}'\n")
        with patch("cli.PlaywrightSession", return_value=transport) as provider:
            code, stdout, _ = self.run_cli("--live", "status", "--json", dotenv=dotenv, service_env={})
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout)["subscription"]["service_label"], LABEL)
            self.assertEqual(provider.call_args.args[0], SERVICE)
            self.assertEqual(transport.methods, ["GET"])

    def test_environment_overrides_dotenv_and_flag_overrides_environment(self):
        dotenv = f"NEPTUNE_HOLIDAY_SERVICE_ID={SERVICE}\nNEPTUNE_SERVICE_ID=wrong-file-id\n"
        env = {"NEPTUNE_SERVICE_ID": "wrong-environment-id"}
        transport = MockTransport("normal")
        with patch("cli.PlaywrightSession", return_value=transport) as provider:
            code, _, _ = self.run_cli("--live", "status", dotenv=dotenv, service_env=env)
            self.assertEqual(code, 1)
            provider.assert_not_called()
            code, _, _ = self.run_cli("--live", "--service-id", SERVICE, "status", dotenv=dotenv, service_env=env)
            self.assertEqual(code, 0)
            self.assertEqual(transport.methods, ["GET"])

    def test_dotenv_does_not_execute_shell_commands(self):
        code, stdout, _ = self.run_cli("status", "--json", service_env={}, dotenv="touch private-marker\n")
        self.assertEqual(code, 1)
        self.assertIn("line 1", json.loads(stdout)["error"])
        self.assertNotIn("private-marker", stdout)

    def test_alias_uses_effective_holiday_id_and_unrelated_settings_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env.local"
            path.write_text('NEPTUNE_HOLIDAY_SERVICE_ID=file-id\nNEPTUNE_SERVICE_ID="${NEPTUNE_HOLIDAY_SERVICE_ID}"\n'
                            "DEBUG=wildcard\nNEPTUNE_HOLIDAY_SERVICE_LABEL=\n")
            settings = load_service_settings(path, {"NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE})
            self.assertEqual(settings, {"NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE, "NEPTUNE_SERVICE_ID": SERVICE})

    def test_status_human_and_json(self):
        code, stdout, _ = self.run_cli("--fixture", str(FIXTURES / "pending-away.data"), "status")
        self.assertEqual(code, 0)
        self.assertIn("Service: Holiday House", stdout)
        self.assertIn("Monthly cost: AUD $90.00", stdout)
        self.assertIn("Plan change in progress: Yes", stdout)
        code, stdout, _ = self.run_cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["state"], "normal")

    def test_dry_run_and_execute_refusal(self):
        for args in (("away",), ("away", "--dry-run")):
            code, stdout, _ = self.run_cli("--json", *args)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout)["outcome"], "dry_run")
        for command in ("away", "restore"):
            code, stdout, _ = self.run_cli(command, "--execute", "--json")
            self.assertNotEqual(code, 0)
            self.assertIn("No POST was sent", json.loads(stdout)["error"])

    def test_restore_dry_run_uses_home_plan_from_dotenv_without_saved_state(self):
        code, stdout, _ = self.run_cli("--fixture", str(FIXTURES / "away.data"), "restore", "--dry-run", "--json",
                                       dotenv="NEPTUNE_HOME_PLAN_ID=NBN-500-50\n")
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["outcome"], "dry_run")
        self.assertEqual(result["preview"]["target_plan_id"], "NBN-500-50")

    def test_status_error_machine_readable_without_data(self):
        code, stdout, stderr = self.run_cli("--service-id", "a-different-subscription", "status", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["state"], "unknown")
        self.assertNotIn(SERVICE, stdout)
        self.assertEqual(stderr, "")

    def test_live_status_uses_only_the_configured_service(self):
        transport = MockTransport("pending-away")
        with patch("cli.PlaywrightSession", return_value=transport) as provider:
            code, stdout, _ = self.run_cli("--live", "status", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout)["state"], "switching_to_away")
            self.assertEqual(transport.methods, ["GET"])
            provider.assert_called_once()
            code, stdout, _ = self.run_cli("--live", "--service-id", "primary", "status", "--json")
            self.assertEqual(code, 1)
            self.assertNotIn("primary", stdout)
            self.assertEqual(transport.methods, ["GET"])

    def test_live_login_logout_and_no_execute(self):
        class Session:
            async def login(self):
                return AuthenticationState(True)

            async def logout(self):
                return AuthenticationState(False, True)

        with patch("cli.PlaywrightSession", return_value=Session()) as provider:
            for command, authenticated in (("login", True), ("logout", False)):
                with self.subTest(command=command):
                    code, stdout, _ = self.run_cli("--live", command, "--json")
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(stdout)["authenticated"], authenticated)
            self.assertIn("does not sign you out", stdout)
            self.assertEqual(provider.call_count, 2)
            code, _, stderr = self.run_cli("--live", "restore", "--execute")
            self.assertEqual(code, 1)
            self.assertIn("No POST was sent", stderr)
            self.assertEqual(provider.call_count, 2)
