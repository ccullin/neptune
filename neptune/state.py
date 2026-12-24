"""Private, atomically replaced local safety state for one holiday service (macOS/Linux)."""

import fcntl
import json
import math
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import valid_id
from .exceptions import SafetyError
from .models import ChangeOutcome


@dataclass(frozen=True)
class LocalState:
    service_id: str
    last_attempt_at: float | None = None
    last_target: str | None = None
    outcome: ChangeOutcome | None = None


def _private(info: os.stat_result, *, directory: bool = False) -> None:
    correct_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not correct_type(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SafetyError("Local plan state requires a private, owner-only directory and regular files.")


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()

    def read(self, service_id: str) -> LocalState:
        try:
            _private(self.path.parent.lstat(), directory=True)
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
                _private(os.fstat(stream.fileno()))
                data = json.loads(stream.read(8193))
            if not isinstance(data, dict):
                raise ValueError
            # Preserve older reservations without using the legacy restore target.
            data.pop("previous_normal_plan", None)
            state = LocalState(**data)
            if state.service_id != service_id:
                raise SafetyError("The local plan state belongs to a different subscription.")
            if state.last_attempt_at is None:
                if state.last_target is not None or state.outcome is not None:
                    raise ValueError
                return state
            if (type(state.last_attempt_at) not in (int, float)
                    or not 0 < state.last_attempt_at < 2**53
                    or not math.isfinite(state.last_attempt_at) or not valid_id(state.last_target)):
                raise ValueError
            outcome = ChangeOutcome(state.outcome)
            if outcome is ChangeOutcome.DRY_RUN:
                raise ValueError
            return LocalState(state.service_id, state.last_attempt_at, state.last_target, outcome)
        except FileNotFoundError:
            return LocalState(service_id)
        except (OSError, ValueError, TypeError, RecursionError):
            raise SafetyError("Cannot safely read the local plan state; no change should be attempted.") from None

    def update(self, service_id: str, change: Callable[[LocalState], LocalState]) -> LocalState:
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(self.path.parent.lstat(), directory=True)
            fd = os.open(self.path.with_name(self.path.name + ".lock"),
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+") as lock:
                _private(os.fstat(lock.fileno()))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = change(self.read(service_id))
                self._replace(state)
                return state
        except OSError:
            raise SafetyError("Cannot lock or persist private local plan state; do not retry a submission blindly.") from None

    def _replace(self, state: LocalState) -> None:
        name = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as stream:
                name = stream.name
                json.dump(asdict(state), stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            name = None
            dir_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if name is not None:
                os.unlink(name)
