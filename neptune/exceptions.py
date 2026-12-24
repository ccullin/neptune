class NeptuneError(Exception):
    """An error safe to display without exposing a response body or credentials."""


class ConfigurationError(NeptuneError):
    pass


class UnsupportedOperation(NeptuneError):
    pass


class AuthenticationRequired(NeptuneError):
    pass


class DecodeError(NeptuneError):
    pass


class UnexpectedResponse(NeptuneError):
    pass


class PortalLoaderError(UnexpectedResponse):
    """Neptune reported an application error in a Single Fetch route."""


class TransportError(NeptuneError):
    pass


class SafetyError(NeptuneError):
    pass


class HTTPError(NeptuneError):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"The portal returned HTTP {status}.")
