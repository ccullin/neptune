"""Owner-only storage for portal cookies. No password or identity-site state is saved."""

import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exceptions import AuthenticationRequired, SafetyError

DEFAULT_SESSION_DIR = Path.home() / ".neptune"
_MAX_STATE_BYTES = 1024 * 1024
_PORTAL_DOMAINS = {"www.neptune.net.au", "neptune.net.au"}


def _private(info: os.stat_result, *, directory: bool = False) -> None:
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (not directory and info.st_nlink != 1)):
        raise SafetyError("Browser session storage requires an owner-only directory and a private regular file.")


def _portal_cookies(cookies: Any) -> list[dict[str, Any]]:
    if not isinstance(cookies, list):
        raise ValueError
    result = []
    for cookie in cookies:
        if not isinstance(cookie, dict) or not isinstance(cookie.get("domain"), str):
            raise ValueError
        if cookie["domain"].lower().removeprefix(".") in _PORTAL_DOMAINS:
            if not isinstance(cookie.get("name"), str) or not isinstance(cookie.get("value"), str):
                raise ValueError
            result.append(cookie)
    return result


@dataclass(frozen=True)
class BrowserSessionInfo:
    revision: tuple[int, int, int]
    cookie_expires_at: float | None


class BrowserSessionStore:
    def __init__(self, directory: Path) -> None:
        self.path = directory.expanduser() / "storage-state.json"

    def load(self, service_id: str) -> dict[str, Any]:
        cookies, _ = self._read(service_id)
        return {"cookies": cookies, "origins": []}

    def inspect(self, service_id: str) -> BrowserSessionInfo:
        """Return only a file revision and the advertised auth-session cookie deadline."""
        cookies, revision = self._read(service_id)
        expiries = [cookie.get("expires") for cookie in cookies if cookie["name"] == "auth-session"]
        known = [float(t) for t in expiries if type(t) in (int, float) and 0 < t <= 253_402_300_799]
        return BrowserSessionInfo(revision, min(known, default=None))

    def _read(self, service_id: str) -> tuple[list[dict[str, Any]], tuple[int, int, int]]:
        try:
            _private(self.path.parent.lstat(), directory=True)
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                _private(info)
                raw = stream.read(_MAX_STATE_BYTES + 1)
            if len(raw) > _MAX_STATE_BYTES:
                raise ValueError
            state = json.loads(raw)
            if not isinstance(state, dict):
                raise ValueError
            if state.get("service_id") != service_id:
                raise SafetyError("Saved browser state belongs to a different subscription. Run logout, then login.")
            cookies = _portal_cookies(state.get("cookies"))
        except FileNotFoundError:
            raise AuthenticationRequired("No browser session is saved. Run `python3 cli.py --live login`.") from None
        except (OSError, ValueError, RecursionError):
            raise SafetyError("Could not safely load the saved browser session. Run logout, then login.") from None
        if not cookies:
            raise AuthenticationRequired("No usable portal cookies are saved. Run login again.")
        return cookies, (info.st_dev, info.st_ino, info.st_mtime_ns)

    def save(self, service_id: str, cookies: list[dict[str, Any]]) -> None:
        temp = None
        try:
            cookies = _portal_cookies(cookies)
            if not cookies:
                raise AuthenticationRequired("The browser has no portal cookies to save. Verify the login interactively.")
            raw = json.dumps({"service_id": service_id, "cookies": cookies}, allow_nan=False).encode()
            if len(raw) > _MAX_STATE_BYTES:
                raise ValueError
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(self.path.parent.lstat(), directory=True)
            self._check_existing()
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent, delete=False) as stream:
                temp = stream.name
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            temp = None
        except (OSError, ValueError, RecursionError, TypeError):
            raise SafetyError("Could not persist the browser session in private local storage.") from None
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass

    def clear(self) -> None:
        try:
            _private(self.path.parent.lstat(), directory=True)
            _private(self.path.lstat())
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            raise SafetyError("Could not remove the saved browser session.") from None

    def _check_existing(self) -> None:
        try:
            _private(self.path.lstat())
        except FileNotFoundError:
            pass
