"""SRM-driven automatic experiment layer circuit breaker FSM module (M6)."""

from .contracts import (
    BreakerSnapshot,
    BreakerState,
    BreakerTransition,
    CoordinatedRoutingView,
    LayerBreakerStatus,
)
from .fallback_policy import (
    FALLBACK_REASON_CONTROL_SYNCED,
    FALLBACK_REASON_NO_BREAKER,
    FALLBACK_REASON_PINNED_ORIGINAL,
    FALLBACK_REASON_REBASED_CONTROL,
    FallbackAdjudication,
    adjudicate_fallback,
)
from .service import AutoCircuitBreakerService

__all__ = [
    "AutoCircuitBreakerService",
    "BreakerSnapshot",
    "BreakerState",
    "BreakerTransition",
    "FALLBACK_REASON_CONTROL_SYNCED",
    "FALLBACK_REASON_NO_BREAKER",
    "FALLBACK_REASON_PINNED_ORIGINAL",
    "FALLBACK_REASON_REBASED_CONTROL",
    "FallbackAdjudication",
    "LayerBreakerStatus",
    "adjudicate_fallback",
]
