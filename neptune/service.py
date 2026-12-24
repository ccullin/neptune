"""Shared REST-facing cache and operation lifecycle; plan rules stay in NeptuneClient."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .client import NeptuneClient
from .exceptions import AuthenticationRequired, NeptuneError, SafetyError, TransportError
from .models import PlanChangePreview, Subscription
from .session_store import BrowserSessionInfo

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Reading:
    revision: tuple[int, int, int]
    value: Subscription | NeptuneError
    checked_at: float
    stamp: float


class NeptuneService:
    def __init__(self, client: NeptuneClient, service_id: str, session_info: Callable[[], BrowserSessionInfo],
                 *, cache_seconds: float, changes_enabled: bool) -> None:
        self.client = client
        self.service_id = service_id
        self._session_info = session_info
        self.cache_seconds = cache_seconds
        self.changes_enabled = changes_enabled
        self._reading: _Reading | None = None
        self._last_verified: tuple[tuple[int, int, int], float] | None = None
        self._refresh_lock = asyncio.Lock()
        self._job: asyncio.Task[None] | None = None
        self.last_change: dict[str, str | bool] | None = None

    @property
    def monitoring(self) -> bool:
        return self._job is not None and not self._job.done()

    async def _session(self) -> tuple[BrowserSessionInfo | None, NeptuneError | None]:
        try:
            info = await asyncio.to_thread(self._session_info)
        except NeptuneError as exc:
            return None, exc
        if info.cookie_expires_at is not None and info.cookie_expires_at <= time.time():
            return info, AuthenticationRequired("The saved auth-session cookie has expired. Sign in again.")
        return info, None

    def _publish(self, info: BrowserSessionInfo, value: Subscription | NeptuneError) -> _Reading:
        if isinstance(value, Subscription) and self.client.config.holiday_service_label is not None:
            try:
                self.client.config.verify_holiday(value.service_id, value.service_label)
            except SafetyError as exc:
                value = exc
        if isinstance(value, NeptuneError):
            # Cached failures should not retain transport frames or offer raw exception context.
            value = value.with_traceback(None)
            value.__context__ = None
            value.__cause__ = None
        reading = _Reading(info.revision, value, time.time(), time.monotonic())
        self._reading = reading
        if isinstance(value, Subscription):
            self._last_verified = (reading.revision, reading.checked_at)
        return reading

    async def _get_reading(self, info: BrowserSessionInfo) -> _Reading:
        async with self._refresh_lock:
            old = self._reading
            if old is not None and old.revision == info.revision:
                if self.monitoring:
                    # The job supplies its own immediate and periodic GETs.
                    return old
                lifetime = self.cache_seconds
                if isinstance(old.value, NeptuneError):
                    lifetime = min(lifetime, 30)
                elif old.value.pending_change is not None:
                    lifetime = min(lifetime, self.client.config.poll_interval)
                if time.monotonic() - old.stamp < lifetime:
                    return old
            try:
                value: Subscription | NeptuneError = await self.client.get_subscription(self.service_id)
            except NeptuneError as exc:
                value = exc
            # A change poll may have published a newer reading while this GET was in flight.
            latest = self._reading
            if latest is not None and latest is not old and latest.revision == info.revision:
                return latest
            return self._publish(info, value)

    async def get_status(self) -> tuple[Subscription, float]:
        info, error = await self._session()
        if error is not None:
            raise error
        assert info is not None
        reading = await self._get_reading(info)
        if isinstance(reading.value, NeptuneError):
            raise reading.value.with_traceback(None) from None
        return reading.value, reading.checked_at

    async def get_auth_status(self) -> dict[str, str | bool | float | None]:
        info, error = await self._session()
        checked_at = None
        if error is None:
            assert info is not None
            reading = await self._get_reading(info)
            checked_at = reading.checked_at
            if isinstance(reading.value, NeptuneError):
                error = reading.value
        interactive_required = isinstance(error, AuthenticationRequired)
        verified = self._last_verified
        last_verified_at = verified[1] if info is not None and verified and info.revision == verified[0] else None
        return {
            "state": "reauthentication_required" if interactive_required else "unknown" if error else "authenticated",
            "authenticated": error is None,
            "interactive_required": interactive_required,
            "cookie_expires_at": info.cookie_expires_at if info is not None else None,
            "last_verified_at": last_verified_at,
            "last_check_at": checked_at,
            "reason": str(error) if error is not None else None,
        }

    async def change(self, away: bool) -> None:
        if not self.changes_enabled:
            raise SafetyError("Live plan changes are disabled in the bridge configuration.")
        info, error = await self._session()
        if error is not None:
            raise error
        assert info is not None
        # No await between the conflict check and task creation.
        if self.monitoring:
            raise SafetyError("A plan change is already being monitored.")
        started: asyncio.Future[NeptuneError | None] = asyncio.get_running_loop().create_future()
        self.last_change = None
        self._job = asyncio.create_task(self._track(away, info, started))
        # A caller disconnecting must not cancel polling or cause a replay.
        failure = await asyncio.shield(started)
        if failure is not None:
            raise failure

    async def _track(self, away: bool, info: BrowserSessionInfo,
                     started: asyncio.Future[NeptuneError | None]) -> None:
        async def confirm(_: PlanChangePreview) -> bool:
            # A bearer-authorized explicit REST command is the opt-in confirmation.
            return self.changes_enabled

        def on_poll(value: Subscription | NeptuneError) -> None:
            self._publish(info, value)
            if not started.done():
                # Acknowledge the attempt after the first GET, not as completion.
                started.set_result(None)

        try:
            change = self.client.set_away_mode if away else self.client.restore_normal_plan
            result = await change(self.service_id, execute=True, confirm=confirm, on_poll=on_poll)
            self.last_change = {"requested_away": away, "outcome": result.outcome.value, "message": result.message}
        except NeptuneError as exc:
            if isinstance(exc, SafetyError):
                # A fresh preflight may have contradicted the cached plan.
                self._reading = None
            else:
                self._publish(info, exc)
            self.last_change = {"requested_away": away, "outcome": "blocked", "message": str(exc)}
            if not started.done():
                started.set_result(exc)
        except asyncio.CancelledError:
            if not started.done():
                started.set_result(TransportError("Monitoring stopped. Check status before sending another command."))
            raise
        except Exception:
            # Avoid raw tracebacks that could include third-party response data.
            log.error("Unexpected failure while monitoring a Neptune plan change")
            error = TransportError("Plan change could not be verified. Check status; do not resubmit blindly.")
            self._publish(info, error)
            self.last_change = {"requested_away": away, "outcome": "unconfirmed", "message": str(error)}
            if not started.done():
                started.set_result(error)
        finally:
            if not started.done():
                started.set_result(None)

    async def close(self) -> None:
        if self._job is not None:
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)