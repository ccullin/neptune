import json
import unittest

from neptune import AWAY_PLAN_ID, NeptuneClient
from neptune.decoder import Special
from neptune.exceptions import (
    AuthenticationRequired, ConfigurationError, DecodeError, HTTPError, SafetyError, UnexpectedResponse,
    UnsupportedOperation,
)
from neptune.models import AuthenticationState, PlanState
from neptune.parser import PLAN_ROUTE, SERVICE_ROUTE, parse_subscription
from neptune.transport import Response
from tests.helpers import SERVICE, MockTransport, fixture, portal, with_provider_hold


class ParserTests(unittest.TestCase):
    def test_active_and_pending_plan(self):
        sub = parse_subscription(fixture("pending-away"), SERVICE)
        self.assertEqual(sub.service_label, "Holiday House")
        self.assertEqual(sub.current_plan.neptune_id, "NBN-500-50")
        self.assertEqual((sub.current_plan.cost, sub.current_plan.down_mbps, sub.current_plan.up_mbps), (90, 500, 50))
        self.assertEqual(sub.pending_change.plan.neptune_id, AWAY_PLAN_ID)
        self.assertEqual(sub.pending_change.started_at, 1798126408)
        self.assertIs(sub.state, PlanState.SWITCHING_TO_AWAY)
        self.assertIs(parse_subscription(fixture("pending-restore"), SERVICE).state, PlanState.RESTORING_NORMAL)
        self.assertIs(parse_subscription(fixture("away"), SERVICE).state, PlanState.AWAY)
        self.assertIs(parse_subscription(fixture("normal"), SERVICE).state, PlanState.NORMAL)

    def test_missing_fields_or_invalid_types_never_look_idle(self):
        normal = fixture("normal")
        pending = fixture("pending-away")
        for data in (pending.replace(b'"pending_plan_id"', b'"unknown"'),
                     pending.replace(b'1798126408', b'"not a timestamp"'),
                     normal.replace(b'"sub"', b'"other"'), normal.replace(b'"Holiday House"', b'false'),
                     normal.replace(b'"cost",90', b'"cost",true'), normal.replace(b'"plan",', b'"other",')):
            with self.subTest(data=data), self.assertRaises(UnexpectedResponse):
                parse_subscription(data, SERVICE)

    def test_missing_labels_and_pending_plan_details(self):
        normal = fixture("normal").replace(b'"label"', b'"unused_service_name"').replace(
            b'"plan_label"', b'"unused_plan_name"')
        sub = parse_subscription(normal, SERVICE)
        self.assertIsNone(sub.service_label)
        self.assertEqual(sub.current_plan.label, "NBN 500/50")
        sub = parse_subscription(fixture("pending-partial"), SERVICE)
        self.assertEqual(sub.pending_change.reported_plan_id, AWAY_PLAN_ID)
        self.assertEqual(sub.pending_change.label, "Away Mode")
        self.assertIsNone(sub.pending_change.plan)
        self.assertIs(sub.state, PlanState.UNKNOWN)

    def test_provider_hold_is_extracted_verbatim_from_either_route(self):
        reason = "You can change your plan again from 26 Dec 2026."
        self.assertEqual(parse_subscription(fixture("held-away"), SERVICE).plan_change_held_reason, reason)
        for parent, plan in ((reason, ...), (..., reason), ("Other hold", reason), (reason, None)):
            with self.subTest(parent=parent, plan=plan):
                data = with_provider_hold(fixture("away"), service=parent, plan=plan)
                self.assertEqual(parse_subscription(data, SERVICE).plan_change_held_reason, reason)

    def test_omitted_and_empty_hold_fields_mean_clear(self):
        for parent, plan in ((..., ...), ("", ""), ("", ...), (..., "")):
            with self.subTest(parent=parent, plan=plan):
                data = with_provider_hold(fixture("normal"), service=parent, plan=plan)
                self.assertEqual(parse_subscription(data, SERVICE).plan_change_held_reason, "")

    def test_invalid_hold_values_do_not_mean_clear(self):
        for parent, plan in ((None, None), (Special.UNDEFINED, Special.UNDEFINED),
                             (..., None), (None, ""), ("", False), (42, ...)):
            with self.subTest(parent=parent, plan=plan):
                data = with_provider_hold(fixture("normal"), service=parent, plan=plan)
                self.assertIsNone(parse_subscription(data, SERVICE).plan_change_held_reason)

    def test_missing_or_invalid_subscription_objects_cannot_imply_eligibility(self):
        for route in (SERVICE_ROUTE, PLAN_ROUTE):
            for invalid in (..., -5, "data"):
                wire = json.loads(fixture("normal"))
                envelope = wire[wire[0][f"_{wire.index(route)}"]]
                data = wire[envelope[f'_{wire.index("data")}']]
                key = f'_{wire.index("sub")}'
                if invalid is ...:
                    del data[key]
                else:
                    data[key] = wire.index(invalid) if isinstance(invalid, str) else invalid
                with self.subTest(route=route, invalid=invalid), self.assertRaises(UnexpectedResponse):
                    parse_subscription(json.dumps(wire).encode(), SERVICE)

    def test_subscription_id_must_match_in_both_routes(self):
        wire = json.loads(fixture("normal"))
        envelope = wire[wire[0][f"_{wire.index(PLAN_ROUTE)}"]]
        data = wire[envelope[f'_{wire.index("data")}']]
        sub = wire[data[f'_{wire.index("sub")}']]
        sub[f'_{wire.index("id")}'] = len(wire)
        wire.append("SUBSCRIPTION#different-fixture-service")
        with self.assertRaisesRegex(SafetyError, "does not match the request"):
            parse_subscription(json.dumps(wire).encode(), SERVICE)

    def test_wrong_subscription_id(self):
        with self.assertRaises(SafetyError):
            parse_subscription(fixture("normal"), "some-other-service")


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_queries(self):
        transport = MockTransport("normal", "pending-away", "pending-away")
        client = NeptuneClient(transport)
        self.assertEqual((await client.get_current_plan(SERVICE)).label, "NBN 500/50")
        self.assertEqual((await client.get_pending_plan(SERVICE)).plan.label, "Away Mode")
        self.assertIs((await client.get_plan_change_status(SERVICE)).state, PlanState.SWITCHING_TO_AWAY)
        self.assertEqual(transport.methods, ["GET"] * 3)
        self.assertEqual(transport.requests[0][1], f"https://www.neptune.net.au/portal/internet/{SERVICE}/plan.data")

    async def test_login_errors_and_challenges_require_human(self):
        for response in (Response(401), Response(403), Response(302, {"Location": "https://example.invalid/"}),
                         Response(503, {"cf-mitigated": "challenge"}),
                         portal(b'[["SingleFetchRedirect",1],{"_2":3},"redirect","/login"]', 202)):
            with self.subTest(response=response):
                transport = MockTransport(response)
                with self.assertRaises(AuthenticationRequired):
                    await NeptuneClient(transport).get_subscription(SERVICE)
                self.assertEqual(transport.methods, ["GET"])

    async def test_http_and_media_type_errors(self):
        for response, expected in ((Response(503), HTTPError),
                                   (Response(200, {"Content-Type": "text/html"}), UnexpectedResponse),
                                   (portal(b"not a Turbo Stream"), DecodeError)):
            with self.subTest(response=response), self.assertRaises(expected):
                await NeptuneClient(MockTransport(response)).get_subscription(SERVICE)

    async def test_service_discovery_and_invalid_service_are_offline(self):
        transport = MockTransport()
        client = NeptuneClient(transport)
        with self.assertRaises(UnsupportedOperation):
            await client.get_services()
        with self.assertRaises(UnsupportedOperation):
            await client.login()
        with self.assertRaises(UnsupportedOperation):
            await client.logout()
        with self.assertRaises(ConfigurationError):
            await client.get_subscription("../../invalid")
        self.assertEqual(transport.methods, [])

    async def test_auth_provider_interface(self):
        class Provider:
            async def login(self):
                return AuthenticationState(True)

            async def logout(self):
                return AuthenticationState(False)

        client = NeptuneClient(MockTransport(), auth=Provider())
        self.assertTrue((await client.login()).authenticated)
        self.assertFalse((await client.logout()).authenticated)
