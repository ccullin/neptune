from dataclasses import dataclass
from enum import StrEnum

AWAY_PLAN_ID = "SLC-NBN-10-10"


class PlanState(StrEnum):
    NORMAL = "normal"
    AWAY = "away"
    SWITCHING_TO_AWAY = "switching_to_away"
    RESTORING_NORMAL = "restoring_normal"
    UNKNOWN = "unknown"
    FAILED = "failed"


class ChangeOutcome(StrEnum):
    DRY_RUN = "dry_run"
    COMPLETED = "completed"
    REJECTED = "rejected"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class Plan:
    neptune_id: str
    label: str
    cost: float
    down_mbps: float
    up_mbps: float


@dataclass(frozen=True)
class PendingPlanChange:
    plan: Plan | None
    started_at: int | None
    reported_plan_id: str | int | None = None
    reported_label: str | None = None

    @property
    def label(self) -> str:
        return self.plan.label if self.plan else self.reported_label or "Unknown plan"


@dataclass(frozen=True)
class Subscription:
    service_id: str
    service_label: str | None
    current_plan: Plan
    pending_change: PendingPlanChange | None
    plan_change_started_at: int | None
    # Non-empty is a provider hold; empty means both routes reported no message;
    # None means the provider hold could not be determined.
    plan_change_held_reason: str | None = None

    @property
    def state(self) -> PlanState:
        if self.pending_change:
            if self.pending_change.plan is None:
                return PlanState.UNKNOWN
            target = self.pending_change.plan.neptune_id
            if target == self.current_plan.neptune_id:
                return PlanState.UNKNOWN
            if target == AWAY_PLAN_ID:
                return PlanState.SWITCHING_TO_AWAY
            if self.current_plan.neptune_id == AWAY_PLAN_ID:
                return PlanState.RESTORING_NORMAL
            return PlanState.UNKNOWN
        return PlanState.AWAY if self.current_plan.neptune_id == AWAY_PLAN_ID else PlanState.NORMAL


@dataclass(frozen=True)
class AuthenticationState:
    authenticated: bool
    interactive_required: bool = False


@dataclass(frozen=True)
class PlanChangeEligibility:
    allowed: bool
    reason: str | None = None


@dataclass(frozen=True)
class PlanChangeStatus:
    subscription: Subscription
    state: PlanState
    last_local_attempt_at: float | None
    away_on: PlanChangeEligibility
    away_off: PlanChangeEligibility
    next_change_at: float | None


@dataclass(frozen=True)
class PlanChangePreview:
    subscription: Subscription
    target_plan_id: str


@dataclass(frozen=True)
class PlanChangeResult:
    outcome: ChangeOutcome
    preview: PlanChangePreview
    state: PlanState
    subscription: Subscription | None
    message: str
