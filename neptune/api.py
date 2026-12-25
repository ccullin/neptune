"""Bearer-protected, single-service bridge for Home Assistant."""

import asyncio
import math
import os
import re
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from secrets import compare_digest

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .client import NeptuneClient
from .config import Config, load_service_settings
from .exceptions import AuthenticationRequired, ConfigurationError, NeptuneError, SafetyError
from .models import AWAY_PLAN_ID, PlanChangeEligibility
from .playwright_auth import PlaywrightSession
from .service import NeptuneService
from .session_store import DEFAULT_SESSION_DIR, BrowserSessionInfo, BrowserSessionStore

_TOKEN = re.compile(r"[!-~]{32,256}\Z")


def read_token(env: Mapping[str, str]) -> str:
    token = env.get("NEPTUNE_API_TOKEN")
    token_file = env.get("NEPTUNE_API_TOKEN_FILE")
    if token_file is not None and token is not None:
        raise ConfigurationError("Set only one of NEPTUNE_API_TOKEN and NEPTUNE_API_TOKEN_FILE.")
    if token_file is not None:
        try:
            with Path(token_file).expanduser().open(encoding="ascii") as stream:
                token = stream.read(1024).rstrip("\r\n")
        except (OSError, UnicodeError):
            raise ConfigurationError("Could not read NEPTUNE_API_TOKEN_FILE.") from None
    if token is None or _TOKEN.fullmatch(token) is None:
        raise ConfigurationError("Configure a bearer token of 32–256 visible ASCII characters (no spaces).")
    return token


def _seconds(env: Mapping[str, str], key: str, default: float) -> float:
    try:
        value = float(env.get(key, str(default)))
        if not math.isfinite(value) or value < 0:
            raise ValueError
        return value
    except ValueError:
        raise ConfigurationError(f"{key} must be a non-negative number of seconds.") from None


@dataclass(frozen=True)
class ApiSettings:
    config: Config
    token: str = field(repr=False)
    session_dir: Path = DEFAULT_SESSION_DIR
    cache_seconds: float = 1800
    changes_enabled: bool = False

    def __post_init__(self) -> None:
        if self.config.holiday_service_id is None:
            raise ConfigurationError("Set NEPTUNE_HOLIDAY_SERVICE_ID before starting the bridge.")
        if self.changes_enabled and self.config.holiday_service_label is None:
            raise ConfigurationError("Set the exact holiday service label before enabling plan changes.")
        if _TOKEN.fullmatch(self.token) is None:
            raise ConfigurationError("Configure a bearer token of 32–256 visible ASCII characters (no spaces).")
        if not math.isfinite(self.cache_seconds) or self.cache_seconds < 0:
            raise ConfigurationError("NEPTUNE_CACHE_SECONDS must be a non-negative number of seconds.")

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> "ApiSettings":
        changes = env.get("NEPTUNE_ENABLE_PLAN_CHANGES", "false").lower()
        if changes not in ("true", "false"):
            raise ConfigurationError("NEPTUNE_ENABLE_PLAN_CHANGES must be true or false.")
        return cls(
            config=Config(
                holiday_service_id=env.get("NEPTUNE_HOLIDAY_SERVICE_ID"),
                holiday_service_label=env.get("NEPTUNE_HOLIDAY_SERVICE_LABEL") or None,
                state_file=Path(env.get("NEPTUNE_STATE_FILE", str(Config().state_file))),
                poll_interval=_seconds(env, "NEPTUNE_POLL_INTERVAL", 30),
                poll_timeout=_seconds(env, "NEPTUNE_POLL_TIMEOUT", 300),
                home_plan_id=env.get("NEPTUNE_HOME_PLAN_ID") or None,
            ),
            token=read_token(env),
            session_dir=Path(env.get("NEPTUNE_SESSION_DIR", str(DEFAULT_SESSION_DIR))),
            cache_seconds=_seconds(env, "NEPTUNE_CACHE_SECONDS", 1800),
            changes_enabled=changes == "true",
        )


def create_app(settings: ApiSettings | None = None, *, client: NeptuneClient | None = None,
               session_info: Callable[[], BrowserSessionInfo] | None = None) -> FastAPI:
    if settings is None:
        env = dict(os.environ)
        env.update(load_service_settings(Path(".env.local"), env))
        settings = ApiSettings.from_environment(env)
    service_id = settings.config.holiday_service_id
    assert service_id is not None
    if client is None:
        transport = PlaywrightSession(service_id, settings.session_dir, allow_plan_changes=settings.changes_enabled)
        client = NeptuneClient(transport, settings.config)
    if session_info is None:
        store = BrowserSessionStore(settings.session_dir)

        def session_info() -> BrowserSessionInfo:
            return store.inspect(service_id)

    service = NeptuneService(client, service_id, session_info, cache_seconds=settings.cache_seconds,
                             changes_enabled=settings.changes_enabled)
    bearer = HTTPBearer(auto_error=False)
    expected_token = settings.token.encode("ascii")

    async def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        if credentials is None or not compare_digest(credentials.credentials.encode(), expected_token):
            raise HTTPException(401, "A valid bridge bearer token is required.", headers={"WWW-Authenticate": "Bearer"})

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await service.close()

    app = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize)], docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def prevent_proxy_caching(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(NeptuneError)
    async def upstream_error(_: Request, exc: NeptuneError) -> JSONResponse:
        code = 503 if isinstance(exc, AuthenticationRequired) else 409 if isinstance(exc, SafetyError) else 502
        return JSONResponse({"detail": str(exc), "interactive_required": isinstance(exc, AuthenticationRequired)},
                            status_code=code)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/auth/status")
    async def auth_status():
        return await service.get_auth_status()

    @app.get("/status")
    async def status():
        sub, checked_at = await service.get_status()
        change = await asyncio.to_thread(client.describe_subscription, sub)
        pending = sub.pending_change
        monitoring = service.monitoring

        def eligibility(rule: PlanChangeEligibility) -> dict:
            if sub.plan_change_held_reason and rule.reason == sub.plan_change_held_reason:
                # Report the provider's original message even when bridge writes are disabled.
                return asdict(rule)
            if not settings.changes_enabled:
                rule = PlanChangeEligibility(False, "Live plan changes are disabled in the bridge configuration.")
            elif monitoring:
                rule = PlanChangeEligibility(False, "A plan change is already being monitored.")
            return asdict(rule)

        return {
            "service_label": sub.service_label,
            "state": change.state.value,
            "current_plan": asdict(sub.current_plan),
            "pending_plan": None if pending is None else {**asdict(pending), "label": pending.label},
            "away_active": sub.current_plan.neptune_id == AWAY_PLAN_ID,
            "change_pending": pending is not None,
            "monitoring": monitoring,
            "changes_enabled": settings.changes_enabled,
            "eligibility": {"away_on": eligibility(change.away_on), "away_off": eligibility(change.away_off),
                            "next_change_at": change.next_change_at},
            "last_local_attempt_at": change.last_local_attempt_at,
            "last_change": service.last_change,
            "observed_at": checked_at,
        }

    async def request_change(away: bool):
        if not settings.changes_enabled:
            raise HTTPException(403, "Live plan changes are disabled in the bridge configuration.")
        await service.change(away)
        return {"attempted": True, "requested_away": away, "monitoring": service.monitoring,
                "last_change": service.last_change}

    @app.post("/away/on", status_code=202)
    async def away_on():
        return await request_change(True)

    @app.post("/away/off", status_code=202)
    async def away_off():
        return await request_change(False)

    return app