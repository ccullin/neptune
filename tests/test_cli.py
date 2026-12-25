import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cli import main
from neptune.config import load_service_settings
from neptune.models import (AWAY_PLAN_ID, LOCAL_WINDOW_REASON, PROVIDER_ELIGIBILITY_ERROR, AuthenticationState,
                            ChangeOutcome)
from neptune.state import LocalState, StateStore
from neptune.transport import Response
from tests.helpers import FIXTURES, LABEL, SERVICE, MockTransport, fixture, portal, with_provider_hold


class CliTests(unittest.TestCase):
    def run_cli(self, *args, dotenv=None, service_env=None, local_state=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            state = Path(tmp) / "private" / "local.json"
            before = None
            if local_state is not None:
                StateStore(state).update(SERVICE, lambda _: local_state)
                before = state.read_bytes()
            local_env = Path(tmp) / ".env.local"
            if dotenv is not None:
                local_env.write_text(dotenv)
            if service_env is None:
                service_env = {"NEPTUNE_SERVICE_ID": SERVICE, "NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE,
                               "NEPTUNE_HOLIDAY_SERVICE_LABEL": LABEL}
            env = {**service_env, "NEPTUNE_STATE_FILE": str(state), "NEPTUNE_FIXTURE": str(FIXTURES / "normal.data")}
            with patch.dict(os.environ, env, clear=True), patch("cli._LOCAL_ENV_FILE", local_env):
                code = main(list(args))
            if before is None:
                self.assertFalse(state.parent.exists())
            else:
                self.assertEqual(state.read_bytes(), before)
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
        self.assertTrue(stdout.endswith("Away Mode: Off\nPlan change available: No\n"
                                        "Reason: A plan change is already pending.\n"))
        code, stdout, _ = self.run_cli("status", "--json")
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["state"], "normal")
        self.assertEqual(result["eligibility"]["away_on"], {"allowed": True, "reason": None})
        self.assertFalse(result["eligibility"]["away_off"]["allowed"])
        self.assertEqual(result["eligibility"], {key: result[key] for key in ("away_on", "away_off", "next_change_at")})

    def test_status_reports_exact_provider_hold_without_inventing_a_timestamp(self):
        transport = MockTransport("held-away", "held-away")
        reason = "You can change your plan again from 26 Dec 2026."
        with patch("cli.PlaywrightSession", return_value=transport):
            code, stdout, _ = self.run_cli("--live", "status")
            self.assertEqual(code, 0)
            self.assertTrue(stdout.endswith(f"Away Mode: On\nPlan change available: No\nReason: {reason}\n"))
            self.assertNotIn("Local safety window ends:", stdout)
            code, stdout, _ = self.run_cli("--live", "status", "--json")
        self.assertEqual(code, 0)
        eligibility = json.loads(stdout)["eligibility"]
        self.assertEqual(eligibility["away_off"], {"allowed": False, "reason": reason})
        self.assertIsNone(eligibility["next_change_at"])
        self.assertEqual(transport.methods, ["GET", "GET"])

    def test_status_shows_only_the_relevant_action_when_unrestricted(self):
        for name, away in (("normal", "Off"), ("away", "On")):
            with self.subTest(plan=name):
                code, stdout, _ = self.run_cli("--fixture", str(FIXTURES / f"{name}.data"), "status",
                                               dotenv="NEPTUNE_HOME_PLAN_ID=NBN-500-50\n")
                self.assertEqual(code, 0)
                self.assertTrue(stdout.endswith(f"Away Mode: {away}\nPlan change available: Yes\n"))
                for old in ("State:", "Plan-change eligibility", "Away Mode on:", "Away Mode off:",
                            "Available action", "Reason:"):
                    self.assertNotIn(old, stdout)

    def test_status_reports_actual_local_safeguard_and_local_window_end(self):
        previous = LocalState(SERVICE, time.time() - 60, AWAY_PLAN_ID, ChangeOutcome.COMPLETED)
        code, stdout, _ = self.run_cli("--fixture", str(FIXTURES / "away.data"), "status",
                                       dotenv="NEPTUNE_HOME_PLAN_ID=NBN-500-50\n", local_state=previous)
        self.assertEqual(code, 0)
        self.assertIn(f"Away Mode: On\nPlan change available: No\nReason: {LOCAL_WINDOW_REASON}\n", stdout)
        self.assertRegex(stdout, r"Local safety window ends: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")

    def test_status_reports_unknown_provider_eligibility_as_a_technical_error(self):
        data = portal(with_provider_hold(fixture("normal"), service="", plan=None))
        transport = MockTransport(data, data)
        with patch("cli.PlaywrightSession", return_value=transport):
            code, stdout, _ = self.run_cli("--live", "status")
            self.assertEqual(code, 0)
            self.assertTrue(stdout.endswith(f"Plan change available: Unknown\nError: {PROVIDER_ELIGIBILITY_ERROR}\n"))
            self.assertNotIn("Reason:", stdout)
            code, stdout, _ = self.run_cli("--live", "status", "--json")
        self.assertEqual(code, 0)
        eligibility = json.loads(stdout)["eligibility"]
        self.assertEqual(eligibility["away_on"], {"allowed": False, "reason": PROVIDER_ELIGIBILITY_ERROR})
        self.assertIsNone(eligibility["next_change_at"])
        self.assertEqual(transport.methods, ["GET", "GET"])

    def test_status_does_not_print_eligibility_when_authentication_or_decoding_fails(self):
        for response in (Response(401), portal(b"invalid Turbo Stream")):
            with self.subTest(response=response):
                transport = MockTransport(response)
                with patch("cli.PlaywrightSession", return_value=transport):
                    code, stdout, stderr = self.run_cli("--live", "status")
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("Error:", stderr)
                self.assertEqual(transport.methods, ["GET"])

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
