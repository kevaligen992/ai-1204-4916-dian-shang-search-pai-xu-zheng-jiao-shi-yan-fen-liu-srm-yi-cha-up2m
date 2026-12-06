"""Multi-layer orthogonal salted hash assigner with fingerprint-invalidated routing cache (M2)."""

from .contracts import (
    AssignmentEnvelope,
    LayerAssignmentDecision,
    OrthogonalityAuditResult,
    RoutingCacheStats,
    make_decision_id,
)
from .service import SaltHashAssignerService

__all__ = [
    "AssignmentEnvelope",
    "LayerAssignmentDecision",
    "OrthogonalityAuditResult",
    "RoutingCacheStats",
    "SaltHashAssignerService",
    "make_decision_id",
]
