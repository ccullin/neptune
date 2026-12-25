import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Literal
from urllib.parse import urlencode

from .auth import AuthProvider
from .config import DAY_SECONDS, ORIGIN, Config, plan_page_url, valid_id
from .exceptions import (
    AuthenticationRequired, ConfigurationError, NeptuneError, SafetyError, TransportError, UnsupportedOperation,
)
from .models import (
    AWAY_PLAN_ID, AuthenticationState, ChangeOutcome, PendingPlanChange, Plan, PlanChangeEligibility,
    PlanChangePreview, PlanChangeResult, PlanChangeStatus, PlanState, Subscription,
)
from .parser import parse_subscription_response
from .state import LocalState, StateStore
from .transport import Response, Transport

Confirm = Callable[[PlanChangePreview], Awaitable[bool]]
PollObserver = Callable[[Subscription | NeptuneError], None]
Operation = Literal["set", "restore"]


class NeptuneClient:
    def __init__(self, transport: Transport, config: Config | None = None,
                 *, auth: AuthProvider | None = None) -> None:
        self.config = config or Config()
        self._transport = transport
        self._auth = auth
        self._store = StateStore(self.config.state_file)

    async def login(self) -> AuthenticationState:
        if self._auth is None:
            raise UnsupportedOperation("No live authentication provider is configured.")
        return await self._auth.login()

    async def logout(self) -> AuthenticationState:
        if self._auth is None:
            raise UnsupportedOperation("No live authentication provider is configured.")
        return await self._auth.logout()

    async def get_services(self) -> list[Subscription]:
        raise UnsupportedOperation("Service discovery is unverified; supply a service ID explicitly.")

    async def _request(self, method: Literal["GET", "POST"], url: str, headers: dict[str, str],
                       *, body: bytes | None = None, timeout: float | None = None) -> Response:
        try:
            return await asyncio.wait_for(
                self._transport.request(method, url, headers=headers, body=body),
                timeout=self.config.request_timeout if timeout is None else timeout,
            )
        except TimeoutError:
            raise TransportError("The portal request timed out.") from None

    async def get_subscription(self, service_id: str) -> Subscription:
        return await self._subscription(service_id)

    async def _subscription(self, service_id: str, timeout: float | None = None) -> Subscription:
        url = plan_page_url(service_id) + ".data"
        response = await self._request("GET", url, {"Accept": "text/x-script", "Cache-Control": "no-cache"},
                                       timeout=timeout)
        return parse_subscription_response(response, service_id)

    async def get_current_plan(self, service_id: str) -> Plan:
        return (await self.get_subscription(service_id)).current_plan

    async def get_pending_plan(self, service_id: str) -> PendingPlanChange | None:
        return (await self.get_subscription(service_id)).pending_change

    async def get_plan_change_status(self, service_id: str) -> PlanChangeStatus:
        sub = await self.get_subscription(service_id)
        return await asyncio.to_thread(self.describe_subscription, sub)

    def describe_subscription(self, sub: Subscription) -> PlanChangeStatus:
        """Apply provider eligibility and current local safety rules to an observed subscription."""
        service_id = sub.service_id
        state = self._store.read(service_id) if service_id == self.config.holiday_service_id else LocalState(service_id)
        status = sub.state
        if sub.pending_change is None and sub.current_plan.neptune_id != state.last_target:
            if state.outcome is ChangeOutcome.REJECTED:
                status = PlanState.FAILED
            elif state.outcome is ChangeOutcome.UNCONFIRMED:
                status = PlanState.UNKNOWN
        now = time.time()

        def eligibility(plan_id: str | None, operation: Operation) -> PlanChangeEligibility:
            try:
                self._preview(sub, state, plan_id, operation, now)
            except SafetyError as exc:
                return PlanChangeEligibility(False, str(exc))
            return PlanChangeEligibility(True)

        timestamps = [t for t in (state.last_attempt_at, sub.plan_change_started_at) if t is not None]
        until = max(timestamps) + DAY_SECONDS if timestamps else None
        # A local window does not tell us when a provider hold (or unknown
        # eligibility) will end. Never infer a cutoff from the provider's text.
        next_change_at = until if sub.plan_change_held_reason == "" and until is not None and until > now else None
        return PlanChangeStatus(sub, status, state.last_attempt_at, eligibility(AWAY_PLAN_ID, "set"),
                                eligibility(None, "restore"), next_change_at)

    async def set_plan(self, service_id: str, plan_id: str, *, execute: bool = False,
                       confirm: Confirm | None = None, on_poll: PollObserver | None = None) -> PlanChangeResult:
        if not valid_id(plan_id):
            raise ConfigurationError("Invalid target plan ID.")
        return await self._change(service_id, plan_id, "set", execute, confirm, on_poll)

    async def set_away_mode(self, service_id: str, *, execute: bool = False,
                            confirm: Confirm | None = None, on_poll: PollObserver | None = None) -> PlanChangeResult:
        return await self.set_plan(service_id, AWAY_PLAN_ID, execute=execute, confirm=confirm, on_poll=on_poll)

    async def restore_normal_plan(self, service_id: str, *, execute: bool = False,
                                  confirm: Confirm | None = None, on_poll: PollObserver | None = None) -> PlanChangeResult:
        return await self._change(service_id, None, "restore", execute, confirm, on_poll)

    def _preview(self, sub: Subscription, state: LocalState, plan_id: str | None,
                 operation: Operation, now: float) -> PlanChangePreview:
        self.config.verify_holiday(sub.service_id, sub.service_label)
        current = sub.current_plan.neptune_id
        applicable = current == AWAY_PLAN_ID if operation == "restore" else plan_id != current
        if applicable and sub.plan_change_held_reason:
            raise SafetyError(sub.plan_change_held_reason)
        if sub.pending_change is not None:
            raise SafetyError("A plan change is already pending.")
        if operation == "restore":
            if current != AWAY_PLAN_ID:
                raise SafetyError("The service is not currently on Away Mode.")
            plan_id = self.config.home_plan_id
        if plan_id == current:
            raise SafetyError("The requested plan is already active.")
        if current == AWAY_PLAN_ID:
            if self.config.home_plan_id is None:
                raise SafetyError("Set NEPTUNE_HOME_PLAN_ID before restoring from Away Mode.")
            if plan_id != self.config.home_plan_id:
                raise SafetyError("Only the configured NEPTUNE_HOME_PLAN_ID can be restored from Away Mode.")
        if plan_id is None:
            raise SafetyError("No target plan is available.")
        for timestamp in (state.last_attempt_at, sub.plan_change_started_at):
            if timestamp is not None and now - timestamp < DAY_SECONDS:
                raise SafetyError("A known plan change or attempt is within the rolling 24-hour safety window.")
        if sub.plan_change_held_reason is None:
            raise SafetyError("Neptune did not explicitly report that the plan-change hold is clear.")
        return PlanChangePreview(sub, plan_id)

    async def _change(self, service_id: str, plan_id: str | None, operation: Operation,
                      execute: bool, confirm: Confirm | None, on_poll: PollObserver | None) -> PlanChangeResult:
        if execute and confirm is None:
            raise SafetyError("Submitting a plan change requires explicit confirmation.")
        if execute and not self._transport.supports_plan_changes:
            raise SafetyError("The configured transport is read-only; no POST sent.")
        sub = await self.get_subscription(service_id)
        state = await asyncio.to_thread(self._store.read, service_id)
        preview = self._preview(sub, state, plan_id, operation, time.time())
        if not execute:
            return PlanChangeResult(ChangeOutcome.DRY_RUN, preview, sub.state, sub, "Dry run; no POST sent.")
        if confirm is None or not await confirm(preview):
            raise SafetyError("Plan change cancelled; no POST sent.")

        # Revalidate the provider hold with an uncached GET after confirmation
        # and before reserving and submitting the single POST.
        fresh = await self.get_subscription(service_id)

        def reserve(local: LocalState) -> LocalState:
            now = time.time()
            if self._preview(fresh, local, plan_id, operation, now) != preview:
                raise SafetyError("Subscription or target changed after confirmation; no POST sent.")
            return LocalState(service_id, last_attempt_at=now, last_target=preview.target_plan_id,
                              outcome=ChangeOutcome.UNCONFIRMED)

        # Persist before issuing the only POST.
        reservation = await asyncio.to_thread(self._store.update, service_id, reserve)
        result = await self._submit_and_poll(preview, on_poll)
        if result.outcome in (ChangeOutcome.COMPLETED, ChangeOutcome.REJECTED):
            def finish(local: LocalState) -> LocalState:
                if local != reservation:
                    raise SafetyError("Local plan state changed after submission.")
                return replace(local, outcome=result.outcome)

            try:
                await asyncio.to_thread(self._store.update, service_id, finish)
            except SafetyError:
                result = replace(result, message=result.message + " Could not record the final local outcome; do not resubmit.")
        return result

    async def _submit_and_poll(self, preview: PlanChangePreview, on_poll: PollObserver | None) -> PlanChangeResult:
        service_id = preview.subscription.service_id
        target = preview.target_plan_id
        page = plan_page_url(service_id)
        form = urlencode({"subId": f"SUBSCRIPTION#{service_id}", "planID": target, "action": "update"})
        rejected = False
        try:
            response = await self._request("POST", page + ".data", {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Origin": ORIGIN, "Referer": page, "Accept": "text/x-script",
            }, body=form.encode("ascii"))
            # No POST response body has been verified. Nothing here proves completion.
            rejected = response.status in (400, 401, 403, 404, 405, 409, 422, 429)
        except TransportError:
            pass  # An ambiguous submission gets a status GET, never another POST.

        deadline = time.monotonic() + self.config.poll_timeout
        last: Subscription | None = None
        read_failed = False
        while True:
            remaining = deadline - time.monotonic()
            timeout = min(self.config.request_timeout, remaining) if remaining > 0 else self.config.request_timeout
            try:
                last = await self._subscription(service_id, timeout)
                if on_poll is not None:
                    on_poll(last)
                read_failed = False
                if last.pending_change is None:
                    if last.current_plan.neptune_id == target:
                        return PlanChangeResult(ChangeOutcome.COMPLETED, preview, last.state, last,
                                                "Expected plan is active and no change is pending.")
                    if rejected:
                        return PlanChangeResult(ChangeOutcome.REJECTED, preview, PlanState.FAILED, last,
                                                "Portal rejected the request; the expected plan is not active.")
            except NeptuneError as exc:
                if on_poll is not None:
                    on_poll(exc)
                read_failed = True
                if isinstance(exc, (AuthenticationRequired, SafetyError)):
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or rejected:
                break
            await asyncio.sleep(min(self.config.poll_interval, remaining))
            if time.monotonic() >= deadline:
                break
        state = last.state if last and last.pending_change and not read_failed else PlanState.UNKNOWN
        return PlanChangeResult(ChangeOutcome.UNCONFIRMED, preview, state, last,
                                "Completion could not be verified. Check status; the POST was not retried.")
