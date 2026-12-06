"""Fallback variant adjudication for control-group changes while a layer breaker is open.

Design decision (system-adjudicated policy)
-------------------------------------------
When the default control group of a layer is edited *while its breaker is still
TRIPPED/HALF_OPEN*, two naive options each fail one requirement:

* immediately switching traffic to the new control group keeps routing in sync
  with the catalog but interrupts the in-flight stop-loss observation window;
* blindly keeping the original fallback variant preserves observation continuity
  but, once the breaker reopens (or the old group is retired), keeps sending
  traffic to a variant that no longer exists in the live catalog.

The adjudication below keeps observation continuity **as long as the original
fallback variant is still a live member of the latest layer config**, and only
re-bases the fallback onto the current control group when the original group has
gone offline (removed from the variant set or layer deactivated). Every routing
receipt records both which group actually receives the fallback traffic and why,
so the decision is auditable rather than implicit.
"""

from __future__ import annotations

from dataclasses import dataclass

from search_ab_sentinel.exp_layer_catalog.contracts import LayerConfig

from .contracts import BreakerState, LayerBreakerStatus

# Machine-readable adjudication reasons emitted on routing receipts.
FALLBACK_REASON_PINNED_ORIGINAL = "fallback_pinned_original_live_group"
FALLBACK_REASON_REBASED_CONTROL = "fallback_rebased_to_current_control_group"
FALLBACK_REASON_CONTROL_SYNCED = "fallback_synced_to_control_group"
FALLBACK_REASON_NO_BREAKER = "no_active_breaker"


@dataclass(frozen=True)
class FallbackAdjudication:
    """Explicit verdict naming the group that fallback traffic actually lands on."""

    layer_id: str
    breaker_state: BreakerState
    requested_control_variant_id: str
    configured_fallback_variant_id: str
    effective_fallback_variant_id: str
    fallback_rebased: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "layer_id": self.layer_id,
            "breaker_state": self.breaker_state.value,
            "requested_control_variant_id": self.requested_control_variant_id,
            "configured_fallback_variant_id": self.configured_fallback_variant_id,
            "effective_fallback_variant_id": self.effective_fallback_variant_id,
            "fallback_rebased": self.fallback_rebased,
            "reason": self.reason,
        }


def adjudicate_fallback(
    layer: LayerConfig,
    breaker_status: LayerBreakerStatus | None,
) -> FallbackAdjudication | None:
    """Decide which variant receives fallback traffic for one layer on one routing pass.

    Returns ``None`` when the layer has no active breaker row, in which case
    normal salted-hash routing (or crowd-default control) applies.
    """
    if breaker_status is None:
        return None

    live_variant_ids = {item.variant_id for item in layer.variants}
    current_control = layer.control_variant_id
    configured_fallback = breaker_status.fallback_variant_id
    state = breaker_status.state

    if state not in (BreakerState.TRIPPED, BreakerState.HALF_OPEN):
        # Closed breakers do not force fallback; still surface the synced group
        # so receipts stay explicit about what a future trip would use.
        return FallbackAdjudication(
            layer_id=layer.layer_id,
            breaker_state=state,
            requested_control_variant_id=current_control,
            configured_fallback_variant_id=configured_fallback,
            effective_fallback_variant_id=current_control,
            fallback_rebased=False,
            reason=FALLBACK_REASON_CONTROL_SYNCED,
        )

    if configured_fallback in live_variant_ids:
        # Original stop-loss group is still online: keep observing on it even if
        # the catalog's default control group has moved.
        return FallbackAdjudication(
            layer_id=layer.layer_id,
            breaker_state=state,
            requested_control_variant_id=current_control,
            configured_fallback_variant_id=configured_fallback,
            effective_fallback_variant_id=configured_fallback,
            fallback_rebased=False,
            reason=FALLBACK_REASON_PINNED_ORIGINAL,
        )

    # The original fallback group has been retired from the live variant set:
    # routing to it would send traffic to a dead group, so re-base onto the
    # current control group and make the switch visible in the receipt.
    return FallbackAdjudication(
        layer_id=layer.layer_id,
        breaker_state=state,
        requested_control_variant_id=current_control,
        configured_fallback_variant_id=configured_fallback,
        effective_fallback_variant_id=current_control,
        fallback_rebased=True,
        reason=FALLBACK_REASON_REBASED_CONTROL,
    )
