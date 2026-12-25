"""Parse the Single Fetch routes and subscription fields used by the portal."""

import math
from typing import Any

from .config import valid_id, valid_label
from .decoder import DeferredValue, Special, TaggedValue, decode
from .exceptions import AuthenticationRequired, HTTPError, PortalLoaderError, SafetyError, UnexpectedResponse
from .models import PendingPlanChange, Plan, Subscription
from .transport import Response

SERVICE_ROUTE = "routes/portal.internet_.$id"
PLAN_ROUTE = SERVICE_ROUTE + ".plan"


def _mapping(value: Any) -> dict[str, Any]:
    seen: set[int] = set()
    while isinstance(value, DeferredValue) and value.settled and not value.rejected and id(value) not in seen:
        seen.add(id(value))
        value = value.value
    if not isinstance(value, dict):
        raise UnexpectedResponse("Expected a portal data object.")
    return value


def _route(root: dict[str, Any], key: str) -> dict[str, Any]:
    route = _mapping(root.get(key))
    error = route.get("error")
    if isinstance(error, TaggedValue) and error.tag == "ErrorResponse" and error.values[1] in (401, 403):
        raise AuthenticationRequired("The portal loader denied access. Run login again to verify your session.")
    if "redirect" in route:
        raise UnexpectedResponse("The portal did not return usable subscription route data.")
    name = "service" if key == SERVICE_ROUTE else "plan"
    if "error" in route:
        raise PortalLoaderError(f"Neptune’s {name} loader failed during the holiday subscription check.")
    data = _mapping(route.get("data"))
    if "error" in data:
        raise PortalLoaderError(f"Neptune’s {name} loader returned an application error during the holiday subscription check.")
    return data


def _absent(value: Any) -> bool:
    return value is None or value is Special.UNDEFINED


def _plan(data: Any, label: Any) -> Plan:
    fields = _mapping(data)
    plan_id = fields.get("neptune_id")
    if not valid_id(plan_id):
        raise UnexpectedResponse("The portal returned an invalid plan ID.")
    numbers = [fields.get(key) for key in ("cost", "down_mbps", "up_mbps")]
    if not all(type(n) in (int, float) and 0 <= n < 2**53 and math.isfinite(n) for n in numbers):
        raise UnexpectedResponse("The portal returned invalid plan cost or speed data.")
    cost, down, up = map(float, numbers)
    if _absent(label) or label == "":
        label = f"NBN {down:g}/{up:g}"
    if not valid_label(label):
        raise UnexpectedResponse("The portal returned an invalid plan label.")
    return Plan(plan_id, label, cost, down, up)


def _root(body: bytes) -> Any:
    decoded = decode(body)
    if isinstance(decoded, TaggedValue) and decoded.tag == "SingleFetchRedirect":
        raise AuthenticationRequired("The portal requested a redirect. Run login again to verify your session.")
    return decoded


def _fields(root: Any, service_id: str) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    root = _mapping(root)
    # Both published portal components read loaderData.sub. Don't use their
    # address-derived title for an unnamed service (it may be personal data).
    service = _mapping(_route(root, SERVICE_ROUTE).get("sub"))
    plan = _mapping(_route(root, PLAN_ROUTE).get("sub"))
    expected_id = f"SUBSCRIPTION#{service_id}"
    if service.get("id") != expected_id or plan.get("id") != expected_id:
        raise SafetyError("The portal subscription ID is missing or does not match the request.")
    label = service.get("label")
    if _absent(label) or label == "":
        label = None
    elif not valid_label(label):
        raise UnexpectedResponse("The portal returned an invalid service label.")
    return label, service, plan


def _provider_hold(service: dict[str, Any], plan: dict[str, Any]) -> str | None:
    key = "plan_change_held_reason"
    # The plan route takes precedence if both report different messages, but a
    # hold in either route is binding. Both subscriptions are validated first.
    for reason in (plan.get(key), service.get(key)):
        if isinstance(reason, str) and reason:
            return reason
    # Neptune omits the field when unrestricted. Treat only omission and the
    # explicit empty string as clear, not null, undefined, or malformed values.
    if all(key not in sub or sub[key] == "" for sub in (plan, service)):
        return ""
    return None


def _subscription(root: Any, service_id: str) -> Subscription:
    label, service, fields = _fields(root, service_id)
    current = _plan(fields.get("plan"), fields.get("plan_label"))
    started_at = fields.get("plan_change_started_at")
    if _absent(started_at) or (type(started_at) is int and started_at == 0):
        started_at = None
    if started_at is not None and (type(started_at) is not int or not 0 <= started_at < 2**53):
        raise UnexpectedResponse("The portal returned an invalid plan change timestamp.")

    pending = fields.get("pending_plan")
    pending_label = fields.get("pending_plan_label")
    if _absent(pending_label) or pending_label == "":
        pending_label = None
    elif not valid_label(pending_label):
        raise UnexpectedResponse("The portal returned an invalid pending plan label.")
    # The portal checks pending_plan_id first, even if plan details are absent.
    pending_id = fields.get("pending_plan_id")
    if _absent(pending_id) or pending_id == "":
        pending_id = None
    elif not (valid_label(pending_id) or (type(pending_id) is int and 0 < pending_id < 2**53)):
        raise UnexpectedResponse("The portal returned an invalid pending plan identifier.")

    change = None
    if _absent(pending):
        if pending_id is not None:
            change = PendingPlanChange(None, started_at, pending_id, pending_label)
        elif pending_label is not None:
            raise UnexpectedResponse("The portal returned inconsistent pending plan fields.")
    else:
        if pending_id is None:
            raise UnexpectedResponse("The portal returned plan details without a pending plan identifier.")
        target = _plan(pending, pending_label)
        change = PendingPlanChange(target, started_at, pending_id, pending_label)
    return Subscription(service_id, label, current, change, started_at, _provider_hold(service, fields))


def parse_subscription(body: bytes, service_id: str) -> Subscription:
    return _subscription(_root(body), service_id)


def _response_root(response: Response) -> Any:
    if response.header("cf-mitigated").lower() == "challenge":
        raise AuthenticationRequired("The portal requires a browser challenge. Complete it in the normal browser login.")
    if response.status in (401, 403) or 300 <= response.status < 400:
        raise AuthenticationRequired("Portal access was denied or redirected. Run login again to verify your session.")
    if response.status not in (200, 202):
        raise HTTPError(response.status)
    if response.header("content-type").split(";", 1)[0].strip().lower() != "text/x-script":
        raise UnexpectedResponse("Expected portal Single Fetch data, not HTML or another media type. Verify the browser session.")
    root = _root(response.body)  # Remix can encode redirects in a 202 response.
    if response.status != 200:
        raise UnexpectedResponse("The portal returned an unexpected subscription status.")
    return root


def parse_subscription_response(response: Response, service_id: str) -> Subscription:
    return _subscription(_response_root(response), service_id)


def verify_subscription_session(response: Response, service_id: str) -> None:
    """Verify the selected service is accessible without requiring every plan field."""
    _fields(_response_root(response), service_id)
