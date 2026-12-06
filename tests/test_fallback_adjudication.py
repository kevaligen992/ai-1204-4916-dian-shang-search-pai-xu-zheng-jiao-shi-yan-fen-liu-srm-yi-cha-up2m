"""Tests for M6 fallback-group adjudication while a breaker stays open.

Covers the system-adjudicated policy: pin the original live fallback group to
preserve stop-loss observation continuity, and re-base onto the current control
group only once the original group has been retired from the live catalog.
"""

from __future__ import annotations

import unittest

from search_ab_sentinel.auto_circuit_breaker import (
    BreakerState,
    FALLBACK_REASON_CONTROL_SYNCED,
    FALLBACK_REASON_PINNED_ORIGINAL,
    FALLBACK_REASON_REBASED_CONTROL,
    adjudicate_fallback,
)
from search_ab_sentinel.auto_circuit_breaker.contracts import LayerBreakerStatus
from search_ab_sentinel.exp_layer_catalog.contracts import (
    LayerConfig,
    VariantAllocation,
)


def _layer(control: str, variants: tuple[str, ...]) -> LayerConfig:
    allocations = tuple(
        VariantAllocation(variant_id=vid, weight_bps=10000 // len(variants))
        for vid in variants
    )
    return LayerConfig(
        layer_id="fine_rank_layer",
        experiment_id="exp_1",
        slot_id="slot_fine",
        layer_salt="salt_fine",
        control_variant_id=control,
        effective_start_ts=1000,
        effective_end_ts=2000,
        variants=allocations,
        version=2,
    )


def _breaker(state: BreakerState, fallback: str) -> LayerBreakerStatus:
    return LayerBreakerStatus(
        layer_id="fine_rank_layer",
        state=state,
        breaker_epoch=1,
        fallback_variant_id=fallback,
        consecutive_breaches=1,
        clean_probe_checks=0,
        last_chi2_stat=12.0,
        last_p_value=0.0001,
        last_reason="srm_breach_tripped",
        tripped_ts=1100,
        updated_ts=1200,
    )


class TestFallbackAdjudication(unittest.TestCase):
    def test_no_breaker_row_returns_none(self) -> None:
        layer = _layer("ctrl_new", ("ctrl_new", "treat_a"))
        self.assertIsNone(adjudicate_fallback(layer, None))

    def test_tripped_keeps_original_live_fallback_even_when_control_moves(self) -> None:
        # Catalog control group moved ctrl_old -> ctrl_new, but ctrl_old is still online.
        layer = _layer("ctrl_new", ("ctrl_old", "ctrl_new", "treat_a"))
        verdict = adjudicate_fallback(layer, _breaker(BreakerState.TRIPPED, "ctrl_old"))
        assert verdict is not None
        self.assertEqual(verdict.effective_fallback_variant_id, "ctrl_old")
        self.assertFalse(verdict.fallback_rebased)
        self.assertEqual(verdict.reason, FALLBACK_REASON_PINNED_ORIGINAL)
        self.assertEqual(verdict.requested_control_variant_id, "ctrl_new")

    def test_tripped_rebases_when_original_fallback_group_retired(self) -> None:
        # ctrl_old removed from the live variant set; traffic must not flow to a dead group.
        layer = _layer("ctrl_new", ("ctrl_new", "treat_a"))
        verdict = adjudicate_fallback(layer, _breaker(BreakerState.TRIPPED, "ctrl_old"))
        assert verdict is not None
        self.assertEqual(verdict.effective_fallback_variant_id, "ctrl_new")
        self.assertTrue(verdict.fallback_rebased)
        self.assertEqual(verdict.reason, FALLBACK_REASON_REBASED_CONTROL)

    def test_half_open_also_pins_live_original_fallback(self) -> None:
        layer = _layer("ctrl_new", ("ctrl_old", "ctrl_new"))
        verdict = adjudicate_fallback(layer, _breaker(BreakerState.HALF_OPEN, "ctrl_old"))
        assert verdict is not None
        self.assertEqual(verdict.effective_fallback_variant_id, "ctrl_old")
        self.assertEqual(verdict.reason, FALLBACK_REASON_PINNED_ORIGINAL)

    def test_closed_breaker_surfaces_synced_control_without_forcing_fallback(self) -> None:
        layer = _layer("ctrl_new", ("ctrl_old", "ctrl_new"))
        verdict = adjudicate_fallback(layer, _breaker(BreakerState.CLOSED, "ctrl_old"))
        assert verdict is not None
        self.assertEqual(verdict.effective_fallback_variant_id, "ctrl_new")
        self.assertFalse(verdict.fallback_rebased)
        self.assertEqual(verdict.reason, FALLBACK_REASON_CONTROL_SYNCED)

    def test_receipt_dict_carries_effective_group_and_rebased_flag(self) -> None:
        layer = _layer("ctrl_new", ("ctrl_new", "treat_a"))
        verdict = adjudicate_fallback(layer, _breaker(BreakerState.TRIPPED, "ctrl_old"))
        payload = verdict.to_dict()  # type: ignore[union-attr]
        self.assertEqual(payload["effective_fallback_variant_id"], "ctrl_new")
        self.assertTrue(payload["fallback_rebased"])
        self.assertEqual(payload["breaker_state"], "TRIPPED")


if __name__ == "__main__":
    unittest.main()
