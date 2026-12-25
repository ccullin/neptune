import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from neptune import Config, NeptuneClient
from neptune.config import load_service_settings
from neptune.decoder import MAX_BYTES
from neptune.exceptions import AuthenticationRequired, ConfigurationError, NeptuneError, SafetyError, UnsupportedOperation
from neptune.models import LOCAL_WINDOW_REASON, PROVIDER_ELIGIBILITY_ERROR, ChangeOutcome, PlanChangeStatus, PlanState
from neptune.playwright_auth import PlaywrightSession
from neptune.session_store import DEFAULT_SESSION_DIR
from neptune.transport import FixtureTransport

_LOCAL_ENV_FILE = Path(__file__).resolve().with_name(".env.local")


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Neptune Internet plan proof of concept (read-only).")
    parser.add_argument("--service-id")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--fixture", type=Path, default=os.environ.get("NEPTUNE_FIXTURE"))
    source.add_argument("--live", action="store_true", help="use the saved browser session for read-only portal access")
    parser.add_argument("--session-dir", type=Path, default=os.environ.get("NEPTUNE_SESSION_DIR"),
                        help="owner-only directory for the browser session (default ~/.neptune)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("login", "logout", "services", "status", "away", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name in ("away", "restore"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true", help="validate and preview (the default)")
            mode.add_argument("--execute", action="store_true", help="disabled during the read-only phase")
    return parser.parse_args(argv)


def _fixture(path: Path | None) -> FixtureTransport:
    if path is None:
        raise ConfigurationError("Select a sanitized response with --fixture, or opt into read-only portal access with --live.")
    try:
        with path.open("rb") as stream:
            body = stream.read(MAX_BYTES + 1)
    except OSError:
        raise ConfigurationError("Could not read the response fixture.") from None
    if len(body) > MAX_BYTES:
        raise ConfigurationError("The response fixture exceeds the size limit.")
    return FixtureTransport(body)


def _display_status(status: PlanChangeStatus) -> None:
    sub = status.subscription
    plan = sub.current_plan
    pending = sub.pending_change
    print(f"Service: {sub.service_label or 'Unnamed service'}")
    print(f"Current plan: {plan.label}\nPlan ID: {plan.neptune_id}\nMonthly cost: AUD ${plan.cost:.2f}")
    print(f"Download: {plan.down_mbps:g} Mbps\nUpload: {plan.up_mbps:g} Mbps")
    print(f"Pending plan: {pending.label if pending else 'None'}")
    print(f"Plan change in progress: {'Yes' if pending else 'No'}\n")
    print(f"Away Mode: {'On' if sub.away_active else 'Off'}")
    rule = status.away_off if sub.away_active else status.away_on
    if sub.plan_change_held_reason is None and rule.reason == PROVIDER_ELIGIBILITY_ERROR:
        print(f"Plan change available: Unknown\nError: {rule.reason}")
        return
    print(f"Plan change available: {'Yes' if rule.allowed else 'No'}")
    if not rule.allowed and rule.reason:
        print(f"Reason: {rule.reason}")
    if rule.reason == LOCAL_WINDOW_REASON and status.next_change_at is not None:
        try:
            end = datetime.fromtimestamp(status.next_change_at, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return  # Do not render out-of-range timestamps as dates.
        print(f"Local safety window ends: {end.isoformat(timespec='seconds')}")


async def _run(args: argparse.Namespace) -> int:
    if args.command == "services":
        raise UnsupportedOperation("Service discovery is unverified; configure the holiday service ID explicitly.")
    if args.command in ("away", "restore") and args.execute:
        raise UnsupportedOperation("Phase 2 is read-only; --execute is disabled. No POST was sent.")
    if args.command in ("login", "logout") and not args.live:
        raise UnsupportedOperation(f"Use `python3 cli.py --live {args.command}` to manage the browser session.")
    if args.command == "logout":
        # Local logout also works when Playwright or the account configuration is absent.
        auth = PlaywrightSession(None, args.session_dir or DEFAULT_SESSION_DIR)
        state = await NeptuneClient(auth, auth=auth).logout()
        message = "Local browser state removed. This does not sign you out on Neptune’s server."
        print(json.dumps({**asdict(state), "message": message}) if args.json else message)
        return 0

    settings = load_service_settings(_LOCAL_ENV_FILE, os.environ)
    defaults = Config()
    state_path = os.environ.get("NEPTUNE_STATE_FILE")
    config = Config(holiday_service_id=settings.get("NEPTUNE_HOLIDAY_SERVICE_ID"),
                    holiday_service_label=settings.get("NEPTUNE_HOLIDAY_SERVICE_LABEL"),
                    state_file=Path(state_path) if state_path else defaults.state_file,
                    home_plan_id=settings.get("NEPTUNE_HOME_PLAN_ID"))
    service_id = args.service_id if args.service_id is not None else settings.get("NEPTUNE_SERVICE_ID")
    if args.live:
        if config.holiday_service_id is None:
            raise ConfigurationError("Set NEPTUNE_HOLIDAY_SERVICE_ID in .env.local or your environment before live access.")
        if service_id is not None and service_id != config.holiday_service_id:
            raise SafetyError("Live access is restricted to the configured holiday subscription.")
        service_id = config.holiday_service_id
        def report_loader_error(message: str) -> None:
            print(message, file=sys.stderr, flush=True)

        reporter = report_loader_error if args.command == "login" and sys.stderr.isatty() else None
        auth = PlaywrightSession(service_id, args.session_dir or DEFAULT_SESSION_DIR, on_loader_error=reporter)
        client = NeptuneClient(auth, config, auth=auth)
    else:
        if service_id is None:
            raise ConfigurationError("Supply --service-id or NEPTUNE_SERVICE_ID for fixture reads.")
        client = NeptuneClient(_fixture(args.fixture), config)

    if args.command == "login":
        print("Sign in in Chromium. Once the portal opens, the script will check the holiday plan automatically. "
              "No need to open the service or Plan tab.", file=sys.stderr, flush=True)
        state = await client.login()
        message = "Browser session saved for read-only access. Run `python3 cli.py --live status`."
        print(json.dumps({**asdict(state), "message": message}) if args.json else message)
        return 0
    if args.command == "status":
        result = await client.get_plan_change_status(service_id)
        if args.live and config.holiday_service_label is not None:
            config.verify_holiday(service_id, result.subscription.service_label)
        if args.json:
            payload = asdict(result)
            payload["eligibility"] = {key: payload[key] for key in ("away_on", "away_off", "next_change_at")}
            print(json.dumps(payload))
        else:
            _display_status(result)
    else:
        change = client.set_away_mode if args.command == "away" else client.restore_normal_plan
        result = await change(service_id)
        if args.json:
            print(json.dumps(asdict(result)))
        else:
            sub = result.preview.subscription
            print(f"Service: {sub.service_label} ({sub.service_id})")
            print(f"Current plan: {sub.current_plan.label} ({sub.current_plan.neptune_id})")
            print(f"Target plan ID: {result.preview.target_plan_id}\n{result.message}")
        if result.outcome not in (ChangeOutcome.DRY_RUN, ChangeOutcome.COMPLETED):
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        return asyncio.run(_run(args))
    except NeptuneError as exc:
        if args.json:
            payload: dict[str, str | bool] = {"error": str(exc)}
            if isinstance(exc, AuthenticationRequired):
                payload["interactive_required"] = True
            if args.command == "status":
                payload["state"] = PlanState.UNKNOWN.value
            print(json.dumps(payload))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
