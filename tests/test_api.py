import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, chdir, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

if not find_spec("fastapi") or not find_spec("httpx"):
    raise unittest.SkipTest("Install the optional API and test dependencies to run bridge tests.")

from httpx import ASGITransport, AsyncClient

from cli import main as cli_main
from neptune import Config, NeptuneClient
from neptune.api import ApiSettings, create_app
from neptune.decoder import Special
from neptune.exceptions import ConfigurationError
from neptune.models import AWAY_PLAN_ID, LOCAL_WINDOW_REASON, PROVIDER_ELIGIBILITY_ERROR, ChangeOutcome
from neptune.session_store import BrowserSessionStore
from neptune.state import LocalState, StateStore
from neptune.transport import Response
from tests.helpers import LABEL, SERVICE, MockTransport, fixture, portal, with_provider_hold

HOLD_REASON = "You can change your plan again from 26 Dec 2026."
TOKEN = "mock-bridge-secret-" + "0123456789abcdef" * 2
AUTH = {"Authorization": f"Bearer {TOKEN}"}
STATE_COOKIE = {"name": "auth-session", "value": "synthetic-auth-cookie-never-return", "domain": "www.neptune.net.au",
                "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax"}


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.store = BrowserSessionStore(self.root)
        self.expires = int(time.time()) + 86400
        self.store.save(SERVICE, [{**STATE_COOKIE, "expires": self.expires}])

    @asynccontextmanager
    async def bridge(self, *responses, enabled=False, ttl=1800, poll_timeout=0, home_plan_id=None):
        config = Config(SERVICE, LABEL, self.root / "plan-state.json", poll_interval=0.01, poll_timeout=poll_timeout,
                        home_plan_id=home_plan_id)
        settings = ApiSettings(config, TOKEN, self.root, ttl, enabled)
        transport = MockTransport(*responses)
        app = create_app(settings, client=NeptuneClient(transport, config))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bridge.test") as http:
                yield http, transport

    async def test_all_endpoints_require_bearer_and_health_does_not_contact_neptune(self):
        async with self.bridge() as (http, transport):
            for method, path in [("GET", "/health"), ("GET", "/status"), ("GET", "/auth/status"),
                                 ("POST", "/away/on"), ("POST", "/away/off")]:
                for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}):
                    response = await http.request(method, path, headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["www-authenticate"], "Bearer")
                    self.assertEqual(response.headers["cache-control"], "no-store")
            response = await http.get("/health", headers=AUTH)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "ok"})
            self.assertEqual(transport.methods, [])

    async def test_status_and_auth_share_cache_and_do_not_expose_credentials(self):
        async with self.bridge("normal") as (http, transport):
            status = await http.get("/status", headers=AUTH)
            auth = await http.get("/auth/status", headers=AUTH)
            self.assertEqual(status.status_code, 200)
            self.assertEqual(auth.status_code, 200)
            body = status.json()
            self.assertEqual(body["service_label"], LABEL)
            self.assertEqual(body["current_plan"], {"neptune_id": "NBN-500-50", "label": "NBN 500/50", "cost": 90,
                                                    "down_mbps": 500, "up_mbps": 50})
            self.assertIsNone(body["pending_plan"])
            self.assertEqual(body["eligibility"]["away_on"], {
                "allowed": False, "reason": "Live plan changes are disabled in the bridge configuration.",
            })
            self.assertEqual(auth.json()["cookie_expires_at"], self.expires)
            self.assertEqual(auth.json()["state"], "authenticated")
            self.assertIsNotNone(auth.json()["last_verified_at"])
            for response in (status, auth):
                self.assertNotIn(TOKEN, response.text)
                self.assertNotIn(STATE_COOKIE["value"], response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual((await http.get("/status", headers=AUTH)).json()["observed_at"], body["observed_at"])
            self.assertEqual(transport.methods, ["GET"])

    async def test_cache_window_and_replaced_session(self):
        clock = SimpleNamespace(time=time.time, monotonic=lambda: self.tick)
        self.tick = 10
        async with self.bridge("normal", "away", "custom-normal", ttl=25) as (http, transport):
            with patch("neptune.service.time", clock):
                self.assertEqual((await http.get("/status", headers=AUTH)).json()["state"], "normal")
                self.tick = 34
                self.assertEqual((await http.get("/status", headers=AUTH)).json()["state"], "normal")
                self.tick = 35
                self.assertEqual((await http.get("/status", headers=AUTH)).json()["state"], "away")
                self.store.save(SERVICE, [{**STATE_COOKIE, "expires": self.expires + 500}])
                self.assertEqual((await http.get("/status", headers=AUTH)).json()["current_plan"]["neptune_id"],
                                 "TEST-NORMAL")
            self.assertEqual(transport.methods, ["GET"] * 3)

    async def test_missing_and_expired_session_are_reported_without_network(self):
        self.store.save(SERVICE, [{**STATE_COOKIE, "expires": self.expires - 90_000}])
        async with self.bridge() as (http, transport):
            for expired in (True, False):
                if not expired:
                    self.store.clear()
                response = await http.get("/auth/status", headers=AUTH)
                self.assertEqual(response.status_code, 200)
                auth = response.json()
                self.assertEqual(auth["state"], "reauthentication_required")
                self.assertTrue(auth["interactive_required"])
                self.assertEqual(auth["cookie_expires_at"] is not None, expired)
                response = await http.get("/status", headers=AUTH)
                self.assertEqual(response.status_code, 503)
                self.assertTrue(response.json()["interactive_required"])
                self.assertNotIn(STATE_COOKIE["value"], response.text)
            self.assertEqual(transport.methods, [])

    async def test_upstream_can_end_session_before_cookie_expiry(self):
        async with self.bridge(Response(302, {"Location": "https://example.invalid/?token=synthetic"})) as (http, transport):
            auth = (await http.get("/auth/status", headers=AUTH)).json()
            self.assertEqual(auth["state"], "reauthentication_required")
            self.assertTrue(auth["interactive_required"])
            self.assertEqual(auth["cookie_expires_at"], self.expires)
            self.assertEqual((await http.get("/status", headers=AUTH)).status_code, 503)
            self.assertEqual(transport.methods, ["GET"])

    async def test_outage_is_not_mislabeled_as_session_expiry(self):
        async with self.bridge(Response(503)) as (http, transport):
            self.assertEqual((await http.get("/status", headers=AUTH)).status_code, 502)
            auth = (await http.get("/auth/status", headers=AUTH)).json()
            self.assertEqual(auth["state"], "unknown")
            self.assertFalse(auth["interactive_required"])
            self.assertEqual(transport.methods, ["GET"])

    async def test_both_writes_are_disabled_by_default(self):
        async with self.bridge() as (http, transport):
            for path in ("/away/on", "/away/off"):
                self.assertEqual((await http.post(path, headers=AUTH)).status_code, 403)
            self.assertEqual(transport.methods, [])
            self.assertFalse((self.root / "plan-state.json").exists())

    async def test_external_change_blocks_restore_and_preserves_provider_reason_without_a_timestamp(self):
        async with self.bridge("held-away", "held-away", enabled=True, home_plan_id="NBN-500-50") as (http, transport):
            status = (await http.get("/status", headers=AUTH)).json()
            rules = status["eligibility"]
            self.assertTrue(status["away_active"])
            self.assertFalse(status["change_pending"])
            self.assertIsNone(status["last_local_attempt_at"])
            self.assertEqual(rules["away_off"], {"allowed": False, "reason": HOLD_REASON})
            self.assertNotEqual(rules["away_on"]["reason"], HOLD_REASON)
            self.assertIsNone(rules["next_change_at"])
            response = await http.post("/away/off", headers=AUTH)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], HOLD_REASON)
            self.assertEqual(transport.methods, ["GET", "GET"])
            self.assertFalse((self.root / "plan-state.json").exists())

    async def test_provider_hold_remains_visible_with_writes_disabled_and_a_local_window(self):
        previous = LocalState(SERVICE, time.time() - 60, AWAY_PLAN_ID, ChangeOutcome.COMPLETED)
        StateStore(self.root / "plan-state.json").update(SERVICE, lambda _: previous)
        async with self.bridge("held-away") as (http, transport):
            status = (await http.get("/status", headers=AUTH)).json()
            self.assertFalse(status["changes_enabled"])
            self.assertEqual(status["last_local_attempt_at"], previous.last_attempt_at)
            self.assertIsNone(status["eligibility"]["next_change_at"])
            self.assertEqual(status["eligibility"]["away_off"], {"allowed": False, "reason": HOLD_REASON})
            self.assertEqual((await http.post("/away/off", headers=AUTH)).status_code, 403)
            self.assertEqual(transport.methods, ["GET"])

    async def test_fresh_final_get_blocks_a_hold_even_when_cache_and_preflight_were_clear(self):
        async with self.bridge("normal", "normal", "held-normal", "held-normal", enabled=True) as (http, transport):
            before = (await http.get("/status", headers=AUTH)).json()["eligibility"]
            self.assertTrue(before["away_on"]["allowed"])
            response = await http.post("/away/on", headers=AUTH)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], HOLD_REASON)
            self.assertEqual(transport.methods, ["GET", "GET", "GET"])
            self.assertEqual(transport.requests[-1][2]["Cache-Control"], "no-cache")
            self.assertFalse((self.root / "plan-state.json").exists())
            after = (await http.get("/status", headers=AUTH)).json()["eligibility"]
            self.assertEqual(after["away_on"], {"allowed": False, "reason": HOLD_REASON})
            self.assertIsNone(after["next_change_at"])

    async def test_unrestricted_away_eligibility_preserves_the_api_contract(self):
        for parent, plan in ((..., ...), ("", ""), ("", ...), (..., "")):
            with self.subTest(parent=parent, plan=plan):
                data = portal(with_provider_hold(fixture("away"), service=parent, plan=plan))
                async with self.bridge(data, enabled=True, home_plan_id="NBN-500-50") as (http, transport):
                    response = await http.get("/status", headers=AUTH)
                    self.assertEqual(response.status_code, 200)
                    status = response.json()
                    self.assertEqual(status["state"], "away")
                    self.assertTrue(status["away_active"])
                    self.assertFalse(status["change_pending"])
                    self.assertFalse(status["monitoring"])
                    self.assertTrue(status["changes_enabled"])
                    self.assertEqual(status["eligibility"], {
                        "away_on": {"allowed": False, "reason": "The requested plan is already active."},
                        "away_off": {"allowed": True, "reason": None},
                        "next_change_at": None,
                    })
                    self.assertEqual(transport.methods, ["GET"])

    async def test_invalid_hold_formats_allow_status_but_not_a_write(self):
        for parent, plan in ((None, None), (Special.UNDEFINED, ""), (None, ...), (False, "")):
            data = portal(with_provider_hold(fixture("normal"), service=parent, plan=plan))
            with self.subTest(parent=parent, plan=plan):
                async with self.bridge(data, data, enabled=True) as (http, transport):
                    status = await http.get("/status", headers=AUTH)
                    self.assertEqual(status.status_code, 200)
                    eligibility = status.json()["eligibility"]
                    self.assertEqual(eligibility["away_on"], {"allowed": False, "reason": PROVIDER_ELIGIBILITY_ERROR})
                    self.assertIsNone(eligibility["next_change_at"])
                    response = await http.post("/away/on", headers=AUTH)
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.json()["detail"], PROVIDER_ELIGIBILITY_ERROR)
                    self.assertEqual(transport.methods, ["GET", "GET"])

    async def test_fresh_final_get_fails_closed_for_invalid_eligibility_authentication_and_decoding(self):
        invalid = portal(with_provider_hold(fixture("normal"), service=..., plan=None))
        for wanted, status in ((invalid, 409), (Response(401), 503), (portal(b"invalid Turbo Stream"), 502)):
            with self.subTest(status=status):
                async with self.bridge("normal", wanted, enabled=True) as (http, transport):
                    response = await http.post("/away/on", headers=AUTH)
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(transport.methods, ["GET", "GET"])
                    self.assertEqual(transport.requests[-1][2]["Cache-Control"], "no-cache")
                    self.assertFalse((self.root / "plan-state.json").exists())

    async def test_cli_and_api_agree_with_same_provider_and_local_state(self):
        state_file = self.root / "plan-state.json"
        env = {"NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE, "NEPTUNE_HOLIDAY_SERVICE_LABEL": LABEL,
               "NEPTUNE_HOME_PLAN_ID": "NBN-500-50", "NEPTUNE_STATE_FILE": str(state_file)}
        for response, local_window in (("normal", False), ("away", False), ("held-away", False), ("away", True)):
            with self.subTest(response=response, local_window=local_window):
                if local_window:
                    previous = LocalState(SERVICE, time.time() - 60, AWAY_PLAN_ID, ChangeOutcome.COMPLETED)
                    StateStore(state_file).update(SERVICE, lambda _: previous)
                transport = MockTransport(response)

                def cli_status():
                    stdout = io.StringIO()
                    with patch.dict(os.environ, env, clear=True), patch("cli._LOCAL_ENV_FILE", self.root / ".env.local"), \
                         patch("cli.PlaywrightSession", return_value=transport), redirect_stdout(stdout):
                        self.assertEqual(cli_main(["--live", "status", "--json"]), 0)
                    payload = json.loads(stdout.getvalue())
                    return {key: payload[key] for key in ("away_on", "away_off", "next_change_at")}

                async with self.bridge(response, enabled=True, home_plan_id="NBN-500-50") as (http, _):
                    rest = (await http.get("/status", headers=AUTH)).json()["eligibility"]
                    self.assertEqual(await asyncio.to_thread(cli_status), rest)
                    if local_window:
                        self.assertEqual(rest["away_off"], {"allowed": False, "reason": LOCAL_WINDOW_REASON})
                        self.assertGreater(rest["next_change_at"], time.time())
                    self.assertEqual(transport.methods, ["GET"])

    async def test_away_on_refreshes_cache_monitors_and_blocks_conflicting_requests(self):
        can_complete = asyncio.Event()

        async def completion():
            await can_complete.wait()
            return portal(fixture("away"))

        async with self.bridge("normal", "normal", "normal", Response(200), "pending-away", completion,
                               enabled=True, poll_timeout=2) as (http, transport):
            initial = (await http.get("/status", headers=AUTH)).json()
            self.assertTrue(initial["eligibility"]["away_on"]["allowed"])
            response = await http.post("/away/on", headers=AUTH)
            self.assertEqual(response.status_code, 202)
            self.assertTrue(response.json()["monitoring"])
            pending = (await http.get("/status", headers=AUTH)).json()
            self.assertEqual(pending["state"], "switching_to_away")
            self.assertEqual(pending["pending_plan"]["label"], "Away Mode")
            self.assertTrue(pending["change_pending"])
            self.assertFalse(pending["eligibility"]["away_off"]["allowed"])
            self.assertEqual((await http.post("/away/off", headers=AUTH)).status_code, 409)
            self.assertEqual(transport.methods.count("POST"), 1)
            local = StateStore(self.root / "plan-state.json").read(SERVICE)
            self.assertIsNotNone(local.last_attempt_at)
            self.assertNotIn("previous_normal_plan", json.loads((self.root / "plan-state.json").read_text()))
            can_complete.set()
            async with asyncio.timeout(1):
                while True:
                    status = (await http.get("/status", headers=AUTH)).json()
                    if not status["monitoring"]:
                        break
                    await asyncio.sleep(0.001)
            self.assertTrue(status["away_active"])
            self.assertEqual(status["last_change"]["outcome"], "completed")
            self.assertFalse(status["eligibility"]["away_off"]["allowed"])
            self.assertGreater(status["eligibility"]["next_change_at"], time.time())
            self.assertEqual(transport.methods.count("POST"), 1)

    async def test_away_off_uses_dotenv_home_plan_without_plan_history(self):
        transport = MockTransport("away", "away", Response(200), "custom-normal")
        (self.root.parent / ".env.local").write_text("NEPTUNE_HOME_PLAN_ID=TEST-NORMAL\n")
        env = {"NEPTUNE_API_TOKEN": TOKEN, "NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE,
               "NEPTUNE_HOLIDAY_SERVICE_LABEL": LABEL, "NEPTUNE_ENABLE_PLAN_CHANGES": "true",
               "NEPTUNE_SESSION_DIR": str(self.root), "NEPTUNE_STATE_FILE": str(self.root / "plan-state.json")}
        with chdir(self.root.parent), patch.dict(os.environ, env, clear=True), \
             patch("neptune.api.PlaywrightSession", return_value=transport):
            app = create_app()
        self.assertFalse((self.root / "plan-state.json").exists())
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://bridge.test") as http:
                response = await http.post("/away/off", headers=AUTH)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(transport.methods, ["GET", "GET", "POST", "GET"])
                self.assertEqual(parse_qs(transport.requests[2][3].decode())["planID"], ["TEST-NORMAL"])
                status = (await http.get("/status", headers=AUTH)).json()
                self.assertEqual(status["current_plan"]["neptune_id"], "TEST-NORMAL")
                self.assertEqual(status["last_change"]["outcome"], "completed")

    async def test_away_off_without_home_plan_and_pending_reject_before_post(self):
        pending = portal(with_provider_hold(fixture("pending-away"), service="", plan=""))
        async with self.bridge("away", pending, enabled=True) as (http, transport):
            response = await http.post("/away/off", headers=AUTH)
            self.assertEqual(response.status_code, 409)
            self.assertIn("Set NEPTUNE_HOME_PLAN_ID", response.json()["detail"])
            response = await http.post("/away/on", headers=AUTH)
            self.assertEqual(response.status_code, 409)
            self.assertIn("pending", response.json()["detail"])
            self.assertEqual(transport.methods, ["GET", "GET"])

    async def test_timed_out_post_is_not_retried_and_consumes_local_window(self):
        async with self.bridge("normal", "normal", TimeoutError(), "normal", "normal", enabled=True) as (http, transport):
            self.assertEqual((await http.post("/away/on", headers=AUTH)).status_code, 202)
            status = (await http.get("/status", headers=AUTH)).json()
            self.assertEqual(status["last_change"]["outcome"], "unconfirmed")
            self.assertEqual(transport.methods, ["GET", "GET", "POST", "GET"])
            response = await http.post("/away/on", headers=AUTH)
            self.assertEqual(response.status_code, 409)
            self.assertIn("24-hour", response.json()["detail"])
            self.assertEqual(transport.methods.count("POST"), 1)

    async def test_wrong_holiday_label_blocks_live_change(self):
        wrong = portal(fixture("normal").replace(LABEL.encode(), b"Unrelated service"))
        async with self.bridge(wrong, enabled=True) as (http, transport):
            self.assertEqual((await http.post("/away/on", headers=AUTH)).status_code, 409)
            self.assertEqual(transport.methods, ["GET"])


class ApiSettingsTests(unittest.TestCase):
    def test_environment_defaults_fail_closed_and_token_file_is_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "api-token"
            path.write_text(TOKEN + "\n")
            env = {"NEPTUNE_API_TOKEN_FILE": str(path), "NEPTUNE_HOLIDAY_SERVICE_ID": SERVICE}
            settings = ApiSettings.from_environment(env)
            self.assertFalse(settings.changes_enabled)
            self.assertEqual(settings.cache_seconds, 1800)
            self.assertNotIn(TOKEN, repr(settings))
            for extra in ({"NEPTUNE_ENABLE_PLAN_CHANGES": "yes"}, {"NEPTUNE_ENABLE_PLAN_CHANGES": "true"},
                          {"NEPTUNE_API_TOKEN": TOKEN}, {"NEPTUNE_CACHE_SECONDS": "inf"},
                          {"NEPTUNE_HOME_PLAN_ID": "SLC-NBN-10-10"}, {"NEPTUNE_HOME_PLAN_ID": "invalid/plan"}):
                with self.subTest(extra=extra), self.assertRaises(ConfigurationError):
                    ApiSettings.from_environment({**env, **extra})