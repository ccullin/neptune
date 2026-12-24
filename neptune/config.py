import math
import re
import shlex
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .exceptions import ConfigurationError, SafetyError
from .models import AWAY_PLAN_ID

ORIGIN = "https://www.neptune.net.au"
DAY_SECONDS = 24 * 60 * 60
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SERVICE_KEYS = ("NEPTUNE_HOLIDAY_SERVICE_ID", "NEPTUNE_SERVICE_ID", "NEPTUNE_HOLIDAY_SERVICE_LABEL",
                 "NEPTUNE_HOME_PLAN_ID")
_ASSIGNMENT = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")


def load_service_settings(path: Path, environment: Mapping[str, str]) -> dict[str, str]:
    """Read service and home-plan configuration as data, not shell code."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        raise ConfigurationError("Could not read .env.local as UTF-8.") from None

    values: dict[str, str] = {}
    use_holiday_id = False
    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if not match:
            raise ConfigurationError(f"Expected NAME=value on line {number} of .env.local.")
        key, raw = match.groups()
        if key not in _SERVICE_KEYS:
            continue
        try:
            tokens = shlex.split(raw, comments=True)
            if len(tokens) > 1:
                raise ValueError
        except ValueError:
            raise ConfigurationError(f"Invalid value on line {number} of .env.local; quote values with spaces.") from None
        values[key] = tokens[0] if tokens else ""
        if key == "NEPTUNE_SERVICE_ID":
            use_holiday_id = (not raw.lstrip().startswith("'") and values[key] in
                              ("$NEPTUNE_HOLIDAY_SERVICE_ID", "${NEPTUNE_HOLIDAY_SERVICE_ID}"))

    values.update({key: environment[key] for key in _SERVICE_KEYS if key in environment})
    if use_holiday_id and "NEPTUNE_SERVICE_ID" not in environment:
        values["NEPTUNE_SERVICE_ID"] = values.get("NEPTUNE_HOLIDAY_SERVICE_ID", "")
    return {key: value for key, value in values.items() if value}


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def plan_page_url(service_id: str) -> str:
    if not valid_id(service_id):
        raise ConfigurationError("Invalid service ID.")
    return f"{ORIGIN}/portal/internet/{service_id}/plan"


def valid_label(value: object) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 200
            and not any(unicodedata.category(char).startswith("C") or char in "\u2028\u2029"
                        for char in value))


@dataclass(frozen=True)
class Config:
    holiday_service_id: str | None = None
    holiday_service_label: str | None = None
    state_file: Path = field(default_factory=lambda: Path.home() / ".neptune" / "plan-state.json")
    request_timeout: float = 30.0
    poll_interval: float = 30.0
    poll_timeout: float = 300.0
    home_plan_id: str | None = None

    def __post_init__(self) -> None:
        if (not math.isfinite(self.request_timeout) or self.request_timeout <= 0
                or not math.isfinite(self.poll_interval) or self.poll_interval <= 0
                or not math.isfinite(self.poll_timeout) or self.poll_timeout < 0):
            raise ConfigurationError("Invalid request or polling timing configuration.")
        if self.holiday_service_id is not None and not valid_id(self.holiday_service_id):
            raise ConfigurationError("Invalid configured holiday service ID.")
        if self.holiday_service_label is not None and not valid_label(self.holiday_service_label):
            raise ConfigurationError("Invalid configured holiday service label.")
        if self.home_plan_id is not None and (not valid_id(self.home_plan_id) or self.home_plan_id == AWAY_PLAN_ID):
            raise ConfigurationError("NEPTUNE_HOME_PLAN_ID must be a valid plan ID other than Away Mode.")

    def verify_holiday(self, service_id: str, label: str | None) -> None:
        if self.holiday_service_id is None or self.holiday_service_label is None:
            raise SafetyError("Configure both the holiday service ID and its exact label before planning changes.")
        if (service_id, label) != (self.holiday_service_id, self.holiday_service_label):
            raise SafetyError("The selected subscription does not match the configured holiday service.")
