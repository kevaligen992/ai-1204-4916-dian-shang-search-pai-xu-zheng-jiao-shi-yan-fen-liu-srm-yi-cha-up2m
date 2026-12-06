"""Reconciliation tests for fallback receipts under control-group changes while tripped."""

from __future__ import annotations

import unittest

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.core import AbStateDB
from search_ab_sentinel.exp_layer_catalog import ExpLayerCatalogService
from search_ab_sentinel.salt_hash_assigner import SaltHashAssignerService
from search_ab_sentinel.search_exp_ledger import SearchExpLedgerService
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


def _payload(control: str, variants: list[tuple[str, int]]) -> dict:
    return {
        "layer_id": "fine_rank_layer",
        "experiment_id": "exp_fine_1",
        "slot_id": "slot_fine",
        "layer_salt": "salt_fine",
        "control_variant_id": control,
        "effective_start_ts": 1764806400,
        "effective_end_ts": 1765411200,
        "variants": [
            {"variant_id": vid, "weight_bps": w, "rank_profile": f"p_{vid}"}
            for vid, w in variants
        ],
    }


def _req(rid: str, uid: str) -> dict:
    return {
        "request_id": rid,
        "user_id": uid,
        "query": "shoes",
        "category": "apparel",
        "channel": "app_ios",
        "segment": "high_freq",
        "city_tier": 1,
        "request_ts": 1764900100,
    }


class TestFallbackReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self.db = AbStateDB(":memory:")
        self.catalog = ExpLayerCatalogService(self.db)
        self.breaker = AutoCircuitBreakerService(self.db)
        self.watchdog = SrmChi2WatchdogService()
        self.assigner = SaltHashAssignerService()
        self.ledger = SearchExpLedgerService(self.db)
        self.catalog.register_from_dict(
            _payload("ctrl_old", [("ctrl_old", 5000), ("treat_a", 5000)]),
            now_ts=1764806000,
        )
        self.breaker.initialize_layers(
            self.catalog.get_active_snapshot().layers, now_ts=1764806000
        )

    def tearDown(self) -> None:
        self.db.close()

    def _trip(self) -> None:
        layer = self.catalog.get_layer("fine_rank_layer")
        assert layer is not None
        srm = self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps=layer.expected_weights_bps(),
            observed_counts={"ctrl_old": 1300, "treat_a": 700},
            check_ts=1764901000,
        )
        status, _ = self.breaker.process_srm_report(srm, layer=layer)
        self.assertEqual(status.state.value, "TRIPPED")

    def _route_and_reconcile(self):
        cat = self.catalog.get_active_snapshot(1764902000)
        brk = self.breaker.get_breaker_snapshot(1764902000)
        envelopes = self.assigner.assign_batch(
            [_req(f"r_{i}", f"u_{i}") for i in range(5)], cat, brk
        )
        inserted = self.ledger.record_envelopes(envelopes)
        report = self.ledger.reconcile(layers=cat.layers, now_ts=1764902100)
        return inserted, report

    def test_pinned_live_original_fallback_passes_conservation(self) -> None:
        self._trip()
        # Control moves to ctrl_new but ctrl_old stays online -> pinned fallback remains valid.
        self.catalog.update_from_dict(
            _payload("ctrl_new", [("ctrl_old", 3400), ("ctrl_new", 3300), ("treat_a", 3300)]),
            expected_version=1,
            now_ts=1764901200,
        )
        inserted, report = self._route_and_reconcile()
        self.assertEqual(inserted, 5)
        self.assertTrue(report.conserved, report.layer_summaries[0].anomalies)
        summary = report.layer_summaries[0]
        self.assertEqual(summary.control_variant_id, "ctrl_new")
        self.assertEqual(summary.forced_control_fallbacks, 5)
        self.assertEqual(summary.variant_counts.get("ctrl_old"), 5)

    def test_rebased_fallback_after_retirement_passes_and_lands_online(self) -> None:
        self._trip()
        # ctrl_old retired; router rebases onto the current control group ctrl_new.
        self.catalog.update_from_dict(
            _payload("ctrl_new", [("ctrl_new", 5000), ("treat_a", 5000)]),
            expected_version=1,
            now_ts=1764901300,
        )
        inserted, report = self._route_and_reconcile()
        self.assertEqual(inserted, 5)
        self.assertTrue(report.conserved, report.layer_summaries[0].anomalies)
        summary = report.layer_summaries[0]
        self.assertEqual(summary.variant_counts.get("ctrl_new"), 5)

    def test_forced_fallback_never_targets_offline_variant(self) -> None:
        self._trip()
        self.catalog.update_from_dict(
            _payload("ctrl_new", [("ctrl_new", 5000), ("treat_a", 5000)]),
            expected_version=1,
            now_ts=1764901400,
        )
        cat = self.catalog.get_active_snapshot(1764902000)
        brk = self.breaker.get_breaker_snapshot(1764902000)
        env = self.assigner.assign_request(_req("r_probe", "u_probe"), cat, brk)
        for dec in env.decisions:
            if dec.forced_control_fallback:
                self.assertIn(dec.variant_id, {"ctrl_new", "treat_a"})
                self.assertEqual(dec.variant_id, dec.effective_fallback_variant_id)


if __name__ == "__main__":
    unittest.main()
