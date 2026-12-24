import asyncio
import json
import stat
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs

from neptune import AWAY_PLAN_ID, Config, NeptuneClient
from neptune.exceptions import AuthenticationRequired, SafetyError
from neptune.models import ChangeOutcome, PlanState
from neptune.transport import FixtureTransport, Response
from tests.helpers import LABEL, SERVICE, MockTransport, fixture, portal


async def approve(_):
    return True


async def decline(_):
    return False


class PlanChangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private" / "state.json"
        self.config = Config(SERVICE, LABEL, self.path, request_timeout=1, poll_interval=0.002, poll_timeout=0,
                             home_plan_id="TEST-NORMAL")

    def seed(self, *, attempted_at=None, service_id=SERVICE, legacy_plan=None):
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        state = {"service_id": service_id, "last_attempt_at": attempted_at,
                 "last_target": AWAY_PLAN_ID if attempted_at else None,
                 "outcome": "unconfirmed" if attempted_at else None}
        if legacy_plan is not None:
            state["previous_normal_plan"] = legacy_plan
        self.path.write_text(json.dumps(state))
        self.path.chmod(0o600)

    async def test_default_is_dry_run_without_state_write_or_confirmation(self):
        transport = MockTransport("normal")

        async def unexpected(_):
            self.fail("Dry run must never ask for confirmation")

        result = await NeptuneClient(transport, self.config).set_away_mode(SERVICE, confirm=unexpected)
        self.assertEqual(result.outcome, ChangeOutcome.DRY_RUN)
        self.assertEqual(result.preview.target_plan_id, AWAY_PLAN_ID)
        self.assertEqual(result.preview.subscription.service_label, LABEL)
        self.assertEqual(transport.methods, ["GET"])
        self.assertFalse(self.path.parent.exists())

    async def test_no_fixture_or_unconfirmed_write(self):
        transport = MockTransport("normal")
        client = NeptuneClient(transport, self.config)
        with self.assertRaises(SafetyError):
            await client.set_away_mode(SERVICE, execute=True)
        with self.assertRaises(SafetyError):
            await client.set_away_mode(SERVICE, execute=True, confirm=decline)
        fixture_client = NeptuneClient(FixtureTransport(fixture("normal")), self.config)
        with self.assertRaises(SafetyError):
            await fixture_client.set_away_mode(SERVICE, execute=True, confirm=approve)
        self.assertEqual(transport.methods, ["GET"])
        self.assertFalse(self.path.exists())

    async def test_wrong_service_pending_and_duplicate_block_post(self):
        cases = (("normal", replace(self.config, holiday_service_id="other")),
                 ("normal", replace(self.config, holiday_service_label="Primary Residence")),
                 ("normal", replace(self.config, holiday_service_label=None)),
                 (portal(fixture("normal").replace(b"SUBSCRIPTION#example-holiday", b"SUBSCRIPTION#other")), self.config),
                 ("pending-away", self.config), ("pending-partial", self.config), ("away", self.config))
        for first, config in cases:
            with self.subTest(first=first, config=config):
                transport = MockTransport(first)
                with self.assertRaises(SafetyError):
                    await NeptuneClient(transport, config).set_away_mode(SERVICE, execute=True, confirm=approve)
                self.assertEqual(transport.methods, ["GET"])
        self.assertFalse(self.path.exists())

    async def test_confirmation_snapshot_is_rechecked(self):
        for after in ("custom-normal", "pending-away", Response(401)):
            with self.subTest(after=after):
                transport = MockTransport("normal", after)
                with self.assertRaises((SafetyError, AuthenticationRequired)):
                    await NeptuneClient(transport, self.config).set_away_mode(SERVICE, execute=True, confirm=approve)
                self.assertEqual(transport.methods, ["GET", "GET"])
                self.assertFalse(self.path.exists())

    async def test_local_24_hours_and_future_clock_are_blocked(self):
        for age in (86300, -100):
            self.seed(attempted_at=time.time() - age, legacy_plan="OLD-NORMAL")
            transport = MockTransport("away")
            with self.assertRaisesRegex(SafetyError, "24-hour"):
                await NeptuneClient(transport, self.config).restore_normal_plan(SERVICE, execute=True, confirm=approve)
            self.assertEqual(transport.methods, ["GET"])
        self.seed(attempted_at=time.time() - 86500, legacy_plan="OLD-NORMAL")
        result = await NeptuneClient(MockTransport("away"), self.config).restore_normal_plan(SERVICE)
        self.assertEqual(result.preview.target_plan_id, "TEST-NORMAL")

    async def test_reported_recent_change_blocks_even_if_pending_has_cleared(self):
        table = json.loads(fixture("normal"))
        timestamp_key = f'_{table.index("plan_change_started_at")}'
        next(row for row in table if isinstance(row, dict) and timestamp_key in row)[timestamp_key] = len(table)
        table.append(int(time.time()))
        transport = MockTransport(portal(json.dumps(table).encode()))
        with self.assertRaisesRegex(SafetyError, "24-hour"):
            await NeptuneClient(transport, self.config).set_away_mode(SERVICE, execute=True, confirm=approve)
        self.assertEqual(transport.methods, ["GET"])

    async def test_keeps_reservation_but_not_active_plan_and_restores_configured_target(self):
        async def submitted():
            local = json.loads(self.path.read_text())
            self.assertNotIn("previous_normal_plan", local)
            self.assertEqual(local["last_target"], AWAY_PLAN_ID)
            self.assertEqual(local["outcome"], "unconfirmed")
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
            return Response(200, body=b"Not evidence of completion")

        transport = MockTransport("normal", "normal", submitted, "pending-away", "away")
        config = replace(self.config, poll_timeout=1)
        result = await NeptuneClient(transport, config).set_away_mode(SERVICE, execute=True, confirm=approve)
        self.assertEqual(result.outcome, ChangeOutcome.COMPLETED)
        self.assertEqual(transport.methods, ["GET", "GET", "POST", "GET", "GET"])
        _, url, headers, form = transport.requests[2]
        self.assertEqual(headers["Referer"] + ".data", url)
        self.assertEqual(headers["Origin"], "https://www.neptune.net.au")
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded;charset=UTF-8")
        self.assertIn(b"SUBSCRIPTION%23", form)
        self.assertEqual(parse_qs(form.decode()), {"subId": [f"SUBSCRIPTION#{SERVICE}"],
                                                   "planID": [AWAY_PLAN_ID], "action": ["update"]})
        persisted = json.loads(self.path.read_text())
        self.assertEqual(persisted["outcome"], "completed")
        self.assertNotIn("previous_normal_plan", persisted)
        persisted["last_attempt_at"] -= 86500  # Simulate the next eligible day.
        self.path.write_text(json.dumps(persisted))
        transport = MockTransport("away", "away", Response(200), "pending-restore", "custom-normal")
        result = await NeptuneClient(transport, config).restore_normal_plan(SERVICE, execute=True, confirm=approve)
        self.assertIs(result.state, PlanState.NORMAL)
        self.assertEqual(result.preview.target_plan_id, "TEST-NORMAL")
        self.assertIn(b"planID=TEST-NORMAL", transport.requests[2][3])
        self.assertEqual(transport.methods.count("POST"), 1)

    async def test_restore_requires_config_even_with_an_older_saved_plan(self):
        self.seed(legacy_plan="OLD-NORMAL")
        transport = MockTransport("away")
        config = replace(self.config, home_plan_id=None)
        with self.assertRaisesRegex(SafetyError, "Set NEPTUNE_HOME_PLAN_ID"):
            await NeptuneClient(transport, config).restore_normal_plan(SERVICE)
        self.assertEqual(transport.methods, ["GET"])

    async def test_generic_set_plan_cannot_restore_to_a_different_target(self):
        transport = MockTransport("away")
        with self.assertRaisesRegex(SafetyError, "configured NEPTUNE_HOME_PLAN_ID"):
            await NeptuneClient(transport, self.config).set_plan(SERVICE, "OTHER-NORMAL", execute=True, confirm=approve)
        self.assertEqual(transport.methods, ["GET"])

    async def test_timeout_and_http_failures_get_status_without_a_second_post(self):
        async def slow():
            await asyncio.sleep(10)

        examples = ((slow, "away", ChangeOutcome.COMPLETED), (TimeoutError(), "normal", ChangeOutcome.UNCONFIRMED),
                    (Response(500), Response(503), ChangeOutcome.UNCONFIRMED),
                    (Response(200), "pending-away", ChangeOutcome.UNCONFIRMED),
                    (Response(200), "normal", ChangeOutcome.UNCONFIRMED),
                    (Response(409), "normal", ChangeOutcome.REJECTED))
        for post, snapshot, expected in examples:
            with self.subTest(post=post, snapshot=snapshot):
                self.seed()
                transport = MockTransport("normal", "normal", post, snapshot, "normal")
                client = NeptuneClient(transport, replace(self.config, request_timeout=0.02))
                result = await client.set_away_mode(SERVICE, execute=True, confirm=approve)
                self.assertIs(result.outcome, expected)
                self.assertEqual(transport.methods, ["GET", "GET", "POST", "GET"])
                if expected is ChangeOutcome.REJECTED:
                    self.assertIs((await client.get_plan_change_status(SERVICE)).state, PlanState.FAILED)
                elif expected is ChangeOutcome.UNCONFIRMED:
                    self.assertIs((await client.get_plan_change_status(SERVICE)).state, PlanState.UNKNOWN)

    async def test_concurrent_reservation_prevents_second_submission(self):
        async def approve_after_other_change(_):
            other = MockTransport("normal", "normal", Response(200), "normal")
            await NeptuneClient(other, self.config).set_away_mode(SERVICE, execute=True, confirm=approve)
            self.assertEqual(other.methods.count("POST"), 1)
            return True

        transport = MockTransport("normal", "normal")
        with self.assertRaisesRegex(SafetyError, "24-hour"):
            await NeptuneClient(transport, self.config).set_away_mode(SERVICE, execute=True,
                                                                   confirm=approve_after_other_change)
        self.assertEqual(transport.methods, ["GET", "GET"])

    async def test_wrong_state_binding_corruption_or_insecure_permissions_fail_closed(self):
        self.seed(service_id="other")
        for update in (lambda: None, lambda: self.path.write_text("not JSON"), lambda: self.path.chmod(0o644)):
            update()
            transport = MockTransport("normal")
            with self.assertRaises(SafetyError):
                await NeptuneClient(transport, self.config).set_away_mode(SERVICE, execute=True, confirm=approve)
            self.assertEqual(transport.methods, ["GET"])
