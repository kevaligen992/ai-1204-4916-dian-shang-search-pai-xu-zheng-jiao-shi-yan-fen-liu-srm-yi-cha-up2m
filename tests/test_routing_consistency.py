"""Routing-level tests for fallback receipts, coordinated views, and retry idempotency."""

from __future__ import annotations

import threading
import unittest

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.cli import SentinelOrchestrator
from search_ab_sentinel.core import AbStateDB
from search_ab_sentinel.exp_layer_catalog import (
    ExpLayerCatalogService,
    StaleVersionConflictError,
)
from search_ab_sentinel.salt_hash_assigner import SaltHashAssignerService, make_decision_id
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


def _fine_layer_payload(control: str, variants: list[tuple[str, int]], salt: str = "salt_fine") -> dict:
    return {
        "layer_id": "fine_rank_layer",
        "experiment_id": "exp_fine_1",
        "slot_id": "slot_fine",
        "layer_salt": salt,
        "control_variant_id": control,
        "effective_start_ts": 1764806400,
        "effective_end_ts": 1765411200,
        "variants": [
            {"variant_id": vid, "weight_bps": w, "rank_profile": f"prof_{vid}"}
            for vid, w in variants
        ],
    }


def _req(request_id: str = "r1", user_id: str = "u1", ts: int = 1764900100) -> dict:
    return {
        "request_id": request_id,
        "user_id": user_id,
        "query": "running shoes",
        "category": "apparel",
        "channel": "app_ios",
        "segment": "high_freq",
        "city_tier": 1,
        "request_ts": ts,
    }


class TestFallbackRoutingReceipts(unittest.TestCase):
    def setUp(self) -> None:
        self.db = AbStateDB(":memory:")
        self.catalog = ExpLayerCatalogService(self.db)
        self.breaker = AutoCircuitBreakerService(self.db)
        self.watchdog = SrmChi2WatchdogService()
        self.assigner = SaltHashAssignerService()
        self.catalog.register_from_dict(
            _fine_layer_payload("ctrl_old", [("ctrl_old", 5000), ("treat_a", 5000)]),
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
        self.assertEqual(status.fallback_variant_id, "ctrl_old")

    def test_tripped_receipt_names_effective_fallback_group(self) -> None:
        self._trip()
        view_ts = 1764901005
        cat = self.catalog.get_active_snapshot(view_ts)
        brk = self.breaker.get_breaker_snapshot(view_ts)
        env = self.assigner.assign_request(_req("r_trip", "u_rx"), cat, brk)
        dec = next(d for d in env.decisions if d.layer_id == "fine_rank_layer")
        self.assertTrue(dec.forced_control_fallback)
        self.assertEqual(dec.variant_id, "ctrl_old")
        self.assertEqual(dec.effective_fallback_variant_id, "ctrl_old")
        self.assertEqual(dec.fallback_reason, "fallback_pinned_original_live_group")
        self.assertFalse(dec.fallback_rebased)

    def test_control_group_change_while_tripped_pins_live_original_fallback(self) -> None:
        self._trip()
        # Operator moves the default control group but keeps ctrl_old online.
        layer = self.catalog.get_layer("fine_rank_layer")
        assert layer is not None
        self.catalog.update_from_dict(
            _fine_layer_payload(
                "ctrl_new",
                [("ctrl_old", 3400), ("ctrl_new", 3300), ("treat_a", 3300)],
            ),
            expected_version=1,
            now_ts=1764901200,
        )
        # A later SRM sweep must NOT silently move the pinned fallback group.
        new_layer = self.catalog.get_layer("fine_rank_layer")
        assert new_layer is not None
        healthy = self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps=new_layer.expected_weights_bps(),
            observed_counts={"ctrl_old": 340, "ctrl_new": 330, "treat_a": 330},
            check_ts=1764901300,
        )
        status, _ = self.breaker.process_srm_report(healthy, layer=new_layer)
        self.assertEqual(status.fallback_variant_id, "ctrl_old")

        cat = self.catalog.get_active_snapshot(1764901305)
        brk = self.breaker.get_breaker_snapshot(1764901305)
        env = self.assigner.assign_request(_req("r_pin", "u_pin"), cat, brk)
        dec = next(d for d in env.decisions if d.layer_id == "fine_rank_layer")
        self.assertEqual(dec.variant_id, "ctrl_old")
        self.assertEqual(dec.effective_fallback_variant_id, "ctrl_old")
        self.assertFalse(dec.fallback_rebased)

    def test_retired_original_fallback_triggers_rebase_receipt(self) -> None:
        self._trip()
        # New catalog drops ctrl_old from the variant set entirely.
        self.catalog.update_from_dict(
            _fine_layer_payload("ctrl_new", [("ctrl_new", 5000), ("treat_a", 5000)]),
            expected_version=1,
            now_ts=1764901400,
        )
        cat = self.catalog.get_active_snapshot(1764901405)
        brk = self.breaker.get_breaker_snapshot(1764901405)
        env = self.assigner.assign_request(_req("r_rebase", "u_rebase"), cat, brk)
        dec = next(d for d in env.decisions if d.layer_id == "fine_rank_layer")
        self.assertTrue(dec.forced_control_fallback)
        self.assertEqual(dec.variant_id, "ctrl_new")
        self.assertEqual(dec.effective_fallback_variant_id, "ctrl_new")
        self.assertTrue(dec.fallback_rebased)
        self.assertEqual(dec.fallback_reason, "fallback_rebased_to_current_control_group")

    def test_explicit_fallback_sync_then_routing_uses_new_control(self) -> None:
        self._trip()
        # Operator deliberately interrupts observation to re-base the fallback.
        synced = self.breaker.sync_layer_fallback(
            "fine_rank_layer", "ctrl_new", now_ts=1764901500
        )
        self.assertEqual(synced.fallback_variant_id, "ctrl_new")
        self.catalog.update_from_dict(
            _fine_layer_payload(
                "ctrl_new",
                [("ctrl_old", 3400), ("ctrl_new", 3300), ("treat_a", 3300)],
            ),
            expected_version=1,
            now_ts=1764901500,
        )
        cat = self.catalog.get_active_snapshot(1764901505)
        brk = self.breaker.get_breaker_snapshot(1764901505)
        env = self.assigner.assign_request(_req("r_sync", "u_sync"), cat, brk)
        dec = next(d for d in env.decisions if d.layer_id == "fine_rank_layer")
        self.assertEqual(dec.variant_id, "ctrl_new")
        self.assertFalse(dec.fallback_rebased)


class TestCoordinatedRoutingView(unittest.TestCase):
    def test_view_bundles_one_generation_of_catalog_and_breaker(self) -> None:
        orch = SentinelOrchestrator(db_path=":memory:")
        try:
            orch.bootstrap_sample_catalog()
            view = orch.open_coordinated_routing_view(view_ts=1764900100)
            self.assertEqual(view.catalog_digest, view.catalog_snapshot.catalog_digest)
            self.assertEqual(view.breaker_digest, view.breaker_snapshot.breaker_digest)
            self.assertEqual(view.view_ts, 1764900100)
            payload = view.to_dict()
            self.assertIn("catalog_snapshot", payload)
            self.assertIn("breaker_snapshot", payload)
        finally:
            orch.close()

    def test_concurrent_layer_updates_stale_commit_voided(self) -> None:
        db = AbStateDB(":memory:")
        catalog = ExpLayerCatalogService(db)
        catalog.register_from_dict(
            _fine_layer_payload("ctrl_old", [("ctrl_old", 5000), ("treat_a", 5000)]),
            now_ts=1000,
        )
        barrier = threading.Barrier(2)
        outcomes: list[object] = []

        def worker(salt: str) -> None:
            barrier.wait()
            try:
                updated = catalog.update_from_dict(
                    _fine_layer_payload(
                        "ctrl_old",
                        [("ctrl_old", 5000), ("treat_a", 5000)],
                        salt=salt,
                    ),
                    expected_version=1,
                    now_ts=2000,
                )
                outcomes.append(("committed", updated.layer_salt, updated.version))
            except StaleVersionConflictError as exc:
                outcomes.append(("rejected", exc.expected_version, exc.actual_version))

        t1 = threading.Thread(target=worker, args=("salt_winner",))
        t2 = threading.Thread(target=worker, args=("salt_loser",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(outcomes), 2)
        kinds = sorted(item[0] for item in outcomes)
        self.assertEqual(kinds, ["committed", "rejected"])
        committed = next(item for item in outcomes if item[0] == "committed")
        rejected = next(item for item in outcomes if item[0] == "rejected")
        self.assertEqual(committed[2], 2)
        self.assertEqual(rejected[1:], (1, 2))
        persisted = catalog.get_layer("fine_rank_layer")
        assert persisted is not None
        self.assertEqual(persisted.version, 2)
        self.assertEqual(persisted.layer_salt, committed[1])
        db.close()


class TestAssignmentIdempotency(unittest.TestCase):
    def test_decision_id_stable_across_versions_and_epochs(self) -> None:
        id_a = make_decision_id("req_x", "fine_rank_layer")
        id_b = make_decision_id("req_x", "fine_rank_layer")
        self.assertEqual(id_a, id_b)
        self.assertNotEqual(id_a, make_decision_id("req_y", "fine_rank_layer"))

    def test_retried_search_order_not_double_counted(self) -> None:
        orch = SentinelOrchestrator(db_path=":memory:")
        try:
            orch.bootstrap_sample_catalog()
            request = _req("req_retry_1", "u_retry_1")

            view1 = orch.open_coordinated_routing_view(view_ts=1764900100)
            env1, inserted1 = orch.route_request(request, view=view1)
            first_ids = [d.decision_id for d in env1.decisions]

            # Catalog advances between the original attempt and its retry.
            fine = orch.catalog.get_layer("fine_rank_layer")
            assert fine is not None
            orch.catalog.update_from_dict(
                {**fine.to_dict(), "layer_salt": "salt_finerank_rotated_retry"},
                expected_version=fine.version,
                now_ts=1764900200,
            )
            view2 = orch.open_coordinated_routing_view(view_ts=1764900250)
            env2, inserted2 = orch.route_request(request, view=view2)
            retry_ids = [d.decision_id for d in env2.decisions]

            self.assertEqual(first_ids, retry_ids)
            self.assertGreater(inserted1, 0)
            self.assertEqual(inserted2, 0)
            counts = orch.ledger.snapshot_counts()
            self.assertEqual(counts.assignment_rows, inserted1)
            self.assertEqual(counts.unique_requests, 1)
        finally:
            orch.close()

    def test_identical_retry_through_api_reports_zero_inserted(self) -> None:
        from search_ab_sentinel.api import SentinelApiApp, dispatch

        app = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        try:
            payload = _req("api_retry_1", "u_api_retry")
            code1, body1 = dispatch("POST", "/api/v1/assign", payload, app=app)
            code2, body2 = dispatch("POST", "/api/v1/assign", payload, app=app)
            self.assertEqual(code1, 200)
            self.assertEqual(code2, 200)
            self.assertGreater(body1["ledger_rows_inserted"], 0)
            self.assertEqual(body2["ledger_rows_inserted"], 0)
            self.assertEqual(
                body1["routing_view"]["catalog_digest"],
                body2["routing_view"]["catalog_digest"],
            )
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
