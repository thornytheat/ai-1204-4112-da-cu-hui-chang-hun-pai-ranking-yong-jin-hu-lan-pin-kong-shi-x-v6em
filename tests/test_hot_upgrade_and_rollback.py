"""Tests for hot-upgrade frequency-cap continuation, rollback recovery, and closed-bucket rejection.

These lock the governing ruling for a same-hour policy hot-upgrade:
- merged real exposures across versions within one hour (no double-counting, no
  double-cap for merchants exploiting a mid-hour version bump);
- an entity's cap is fixed the first time it is seen in a bucket, so a tightened
  v2 cannot retroactively cut off a brand already serving the hour, and a looser
  version cannot retroactively enlarge the hour;
- rollback restores the prior version, never re-inflates the hour's quota, and
  keeps the high version queryable for audit;
- late back-fill into a closed bucket is rejected with BUCKET_CLOSED.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.api import dispatch_promo_api
from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.core.promo_store import (
    BucketClosedError,
    PolicyVersionConflictError,
    PromoSQLiteStore,
    RollbackTargetNotFoundError,
)
from promo_slot_allocator.promo_receipt_store.contracts import ReceiptQueryFilter
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService

VENUE = "double11_main_hall"
CAMPAIGN = "cmp_2026_d11_peak"


def _load_sample(name: str) -> dict:
    sample_path = Path(__file__).resolve().parents[1] / "sample_data" / name
    with sample_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _policy_dict(version: int, *, brand_cap: int, shop_cap: int, campaign_id: str = CAMPAIGN) -> dict:
    return {
        "campaign_id": campaign_id,
        "venue_id": VENUE,
        "version": version,
        "effective_from": "2026-11-11T00:00:00+00:00",
        "effective_to": "2026-11-12T00:00:00+00:00",
        "ad_ratio_cap": 0.30,
        "flash_ratio_target": 0.25,
        "brand_window_cap": brand_cap,
        "shop_window_cap": shop_cap,
        "min_ad_gap": 2,
        "urgency_gamma": 0.45,
        "post_deadline_penalty": 0.15,
        "gateway_fee_rate": "0.006",
    }


class TestHotUpgradeAndRollback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_hotupgrade_")
        self.db_path = Path(self._tmp.name) / "hot.sqlite3"
        self.service = PromoReceiptService(self.db_path)
        self.sample = _load_sample("double11_venue_candidates.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -------------------------------------------------------------- merged usage
    def test_same_hour_versions_share_one_exposure_ledger(self) -> None:
        """Merged counters: v1 and v2 exposures in the same hour must not double count."""
        first = self.service.allocate_venue_slots(self.sample)
        self.assertEqual(first.receipt.policy_version, 1)
        aura_v1 = first.brand_usage_after.get("BR-AURA")

        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
        )
        second = self.service.allocate_venue_slots(
            {**self.sample, "request_id": "req_hot_same_hour", "now_iso": "2026-11-11T22:55:00+00:00"}
        )
        self.assertEqual(second.receipt.policy_version, 2)
        self.assertEqual(second.receipt.window_bucket, first.receipt.window_bucket)

        # BR-AURA already carries 2 real exposures from v1; merged view keeps them.
        self.assertEqual(second.brand_usage_after.get("BR-AURA"), aura_v1)
        # No extra BR-AURA slot survives under the tightened cap.
        self.assertEqual(
            sum(1 for s in second.receipt.slots if s.brand_id == "BR-AURA"), 0
        )
        # Per-version audit rows exist independently, but the merged ledger is authoritative.
        registry = self.service.capper_service._registry
        b1, _ = registry.load_version_usage(VENUE, CAMPAIGN, 1, first.receipt.window_bucket)
        b2, _ = registry.load_version_usage(VENUE, CAMPAIGN, 2, first.receipt.window_bucket)
        self.assertEqual(b1.get("BR-AURA"), aura_v1)
        self.assertIsNone(b2.get("BR-AURA"))
        self.assertEqual(second.receipt.exposure_after.get("brand:BR-AURA"), aura_v1)

    def test_tightened_v2_does_not_retroactively_cut_off_served_brand(self) -> None:
        """An entity's cap is fixed when first seen in the bucket; v2 tightening is not retroactive."""
        first = self.service.allocate_venue_slots(self.sample)
        # BR-AURA served twice under v1 cap=2 at T22.
        self.assertEqual(first.brand_usage_after.get("BR-AURA"), 2)

        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
        )
        # Same hour: BR-AURA's bound cap stays 2 (fixed on first sight), so it is frozen
        # at 2 rather than being "cut" by the new cap=1; it simply gets no new slots.
        second = self.service.allocate_venue_slots(
            {**self.sample, "request_id": "req_tight_2", "now_iso": "2026-11-11T22:58:00+00:00"}
        )
        self.assertEqual(second.brand_usage_after.get("BR-AURA"), 2)

        policy2 = self.service.capper_service.get_active_policy(VENUE, "2026-11-11T22:58:00+00:00")
        snap = self.service.capper_service.get_cap_snapshot(policy2, "2026-11-11T22:58:00+00:00")
        binding = snap.brand_bindings["BR-AURA"]
        self.assertEqual(binding.bound_cap, 2)
        self.assertEqual(binding.bound_version, 1)

    def test_new_entities_after_upgrade_obey_the_new_cap(self) -> None:
        """Brands first seen after v2 is live bind to v2's tighter cap."""
        # Seed the hour with a narrow slate so most brands are not yet seen.
        subset = dict(self.sample)
        subset["candidates"] = [
            c for c in self.sample["candidates"] if c["brand_id"] == "BR-AURA"
        ]
        self.service.allocate_venue_slots(subset)
        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
        )
        self.service.allocate_venue_slots(
            {**self.sample, "request_id": "req_new_entity", "now_iso": "2026-11-11T22:59:00+00:00"}
        )
        policy2 = self.service.capper_service.get_active_policy(VENUE, "2026-11-11T22:59:00+00:00")
        snap = self.service.capper_service.get_cap_snapshot(policy2, "2026-11-11T22:59:00+00:00")
        # BR-AURA was pre-existing (bound to v1's cap=2); every binding created under v2 is cap=1.
        for brand_id, binding in snap.brand_bindings.items():
            if brand_id != "BR-AURA":
                self.assertEqual(binding.bound_cap, 1)
                self.assertEqual(binding.bound_version, 2)

    # -------------------------------------------------------------- version guard
    def test_mutating_an_existing_version_number_is_rejected(self) -> None:
        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=2, shop_cap=2), supersede_same_campaign=True
        )
        with self.assertRaises(PolicyVersionConflictError):
            self.service.publish_campaign_policy(
                _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
            )

    # ---------------------------------------------------------- closed buckets
    def test_late_allocation_into_closed_bucket_is_rejected(self) -> None:
        """Once a later hour is served, back-filling an earlier bucket is BUCKET_CLOSED."""
        first = self.service.allocate_venue_slots(self.sample)  # T22
        self.assertEqual(first.receipt.window_bucket, "2026-11-11T22")

        # Serve the following hour, which settles/closes T22.
        next_hour = {
            **self.sample,
            "request_id": "req_next_hour",
            "now_iso": "2026-11-11T23:10:00+00:00",
            "candidates": [
                {**c, "countdown_end_iso": "2026-11-11T23:59:00+00:00"}
                for c in self.sample["candidates"]
            ],
        }
        self.service.allocate_venue_slots(next_hour)

        late = {
            **self.sample,
            "request_id": "req_late_backfill",
            "now_iso": "2026-11-11T22:20:00+00:00",
        }
        with self.assertRaises(BucketClosedError):
            self.service.allocate_venue_slots(late)
        # Rejected run wrote no receipt and mutated no counters.
        self.assertEqual(
            self.service.list_receipts(ReceiptQueryFilter(venue_id=VENUE)).__len__(), 2
        )
        self.assertEqual(
            self.service.capper_service._registry.list_bucket_closures(VENUE, CAMPAIGN),
            ["2026-11-11T22"],
        )

    def test_late_backfill_inside_same_still_open_bucket_is_allowed(self) -> None:
        """An earlier minute within the *current, unclosed* bucket is still accepted."""
        self.service.allocate_venue_slots(self.sample)  # 22:40 -> T22
        late_same_bucket = {
            **self.sample,
            "request_id": "req_same_bucket_earlier",
            "now_iso": "2026-11-11T22:05:00+00:00",
        }
        bundle = self.service.allocate_venue_slots(late_same_bucket)
        self.assertEqual(bundle.receipt.window_bucket, "2026-11-11T22")

    # --------------------------------------------------------------- rollback
    def test_rollback_restores_prior_version_and_keeps_high_version_auditable(self) -> None:
        self.service.allocate_venue_slots(self.sample)  # v1 active at T22
        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
        )
        # Serve a later hour under v2 so the hot version is genuinely live in traffic.
        self.service.allocate_venue_slots(
            {
                **self.sample,
                "request_id": "req_v2_hour",
                "now_iso": "2026-11-11T23:10:00+00:00",
                "candidates": [
                    {**c, "countdown_end_iso": "2026-11-11T23:59:00+00:00"}
                    for c in self.sample["candidates"]
                ],
            }
        )

        result = self.service.rollback_campaign_policy(VENUE, CAMPAIGN, notes="interrupted rollout")
        self.assertEqual(result["from_version"], 2)
        self.assertEqual(result["to_version"], 1)
        self.assertEqual(result["retired_versions"], [2])

        active = self.service.capper_service.get_active_policy(VENUE, "2026-11-11T23:40:00+00:00")
        self.assertEqual(active.version, 1)

        history = self.service.capper_service.list_policy_history(VENUE)
        high = next(h for h in history if h.version == 2)
        # High version remains queryable for audit, marked rolled back.
        self.assertEqual(high.status, "superseded")
        with self.service.store.read_session() as conn:
            row = conn.execute(
                "SELECT retired_by_rollback FROM promo_policies WHERE version = 2"
            ).fetchone()
            self.assertEqual(int(row["retired_by_rollback"]), 1)
            event = conn.execute(
                "SELECT status, from_version, to_version, notes FROM policy_rollback_events"
            ).fetchone()
            self.assertEqual(
                (event["status"], int(event["from_version"]), int(event["to_version"]), event["notes"]),
                ("completed", 2, 1, "interrupted rollout"),
            )

    def test_rollback_does_not_rescale_the_current_hour_quota(self) -> None:
        """Rolling back to a looser cap must not re-inflate an hour already bounded tightly."""
        self.service.allocate_venue_slots(self.sample)  # T22 under v1 (cap=2)
        self.service.publish_campaign_policy(
            _policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True
        )
        # T23 served under v2 => BR-AURA bound to cap=1 for this hour.
        self.service.allocate_venue_slots(
            {
                **self.sample,
                "request_id": "req_v2_t23",
                "now_iso": "2026-11-11T23:10:00+00:00",
                "candidates": [
                    {**c, "countdown_end_iso": "2026-11-11T23:59:00+00:00"}
                    for c in self.sample["candidates"]
                ],
            }
        )
        usage_before = self.service.capper_service.get_cap_snapshot(
            self.service.capper_service.get_active_policy(VENUE, "2026-11-11T23:30:00+00:00"),
            "2026-11-11T23:30:00+00:00",
        ).brand_counts.get("BR-AURA")

        self.service.rollback_campaign_policy(VENUE, CAMPAIGN, target_version=1)

        policy1 = self.service.capper_service.get_active_policy(VENUE, "2026-11-11T23:40:00+00:00")
        snap = self.service.capper_service.get_cap_snapshot(policy1, "2026-11-11T23:40:00+00:00")
        # Usage unchanged, cap binding still v2's cap=1 (not re-opened to v1 cap=2).
        self.assertEqual(snap.brand_counts.get("BR-AURA"), usage_before)
        self.assertEqual(snap.brand_bindings["BR-AURA"].bound_cap, 1)

        # A fresh allocation in the same hour cannot add a second BR-AURA slot.
        followup = self.service.allocate_venue_slots(
            {
                **self.sample,
                "request_id": "req_after_rollback",
                "now_iso": "2026-11-11T23:45:00+00:00",
                "candidates": [
                    {**c, "countdown_end_iso": "2026-11-11T23:59:00+00:00"}
                    for c in self.sample["candidates"]
                ],
            }
        )
        self.assertEqual(followup.brand_usage_after.get("BR-AURA"), usage_before)

    def test_rollback_without_prior_version_is_rejected(self) -> None:
        """A campaign whose only published version is the active one has nothing to restore."""
        only_v1 = PromoReceiptService(Path(self._tmp.name) / "only_v1.sqlite3")
        # Default seed provides v1 for CAMPAIGN; there is no v2, so request one only via target.
        with self.assertRaises(RollbackTargetNotFoundError):
            only_v1.rollback_campaign_policy(VENUE, CAMPAIGN, target_version=9)

    def test_http_rollback_endpoint(self) -> None:
        self.service.publish_campaign_policy(_policy_dict(2, brand_cap=1, shop_cap=1), supersede_same_campaign=True)
        code, body = dispatch_promo_api(
            self.service,
            "POST",
            "/api/policy/rollback",
            body={"campaign_id": CAMPAIGN, "target_version": 1, "notes": "api rollback"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "rolled_back")
        self.assertEqual(body["to_version"], 1)

        code_missing, body_missing = dispatch_promo_api(
            self.service,
            "POST",
            "/api/policy/rollback",
            body={"campaign_id": "cmp_unknown"},
        )
        self.assertEqual(code_missing, 404)
        self.assertEqual(body_missing["error"], "ROLLBACK_TARGET_NOT_FOUND")

        code_conflict, body_conflict = dispatch_promo_api(
            self.service,
            "POST",
            "/api/policy/rollback",
            body={"campaign_id": CAMPAIGN, "target_version": 5},
        )
        self.assertEqual(code_conflict, 404)


class TestLegacyMigration(unittest.TestCase):
    def test_legacy_per_version_usage_is_backfilled_once_into_merged_ledger(self) -> None:
        """Upgrading a DB written before cross-version accounting seeds the merged ledger once."""
        import sqlite3

        tmp = tempfile.TemporaryDirectory(prefix="test_legacy_")
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE brand_slot_usage (
                venue_id TEXT, campaign_id TEXT, policy_version INTEGER, window_bucket TEXT,
                entity_type TEXT, entity_id TEXT, exposure_count INTEGER, updated_at TEXT,
                PRIMARY KEY(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)
            );
            CREATE TABLE promo_policies (
                id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT, venue_id TEXT, version INTEGER,
                effective_from TEXT, effective_to TEXT, ad_ratio_cap REAL, flash_ratio_target REAL,
                brand_window_cap INTEGER, shop_window_cap INTEGER, min_ad_gap INTEGER, urgency_gamma REAL,
                post_deadline_penalty REAL, gateway_fee_rate TEXT, policy_hash TEXT, status TEXT,
                published_at TEXT, UNIQUE(venue_id, campaign_id, version)
            );
            CREATE TABLE slot_receipts (
                receipt_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, venue_id TEXT, campaign_id TEXT,
                policy_version INTEGER, policy_hash TEXT, total_slots INTEGER, allocated_slots INTEGER,
                blocked_count INTEGER, degraded_reason TEXT, payload_digest TEXT, metrics_json TEXT, created_at TEXT
            );
            CREATE TABLE receipt_slot_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, receipt_id TEXT, slot_index INTEGER, sku_id TEXT,
                brand_id TEXT, shop_id TEXT, channel TEXT, final_score REAL, net_margin_rate TEXT,
                urgency_multiplier REAL
            );
            CREATE TABLE receipt_guard_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT, receipt_id TEXT, sku_id TEXT, brand_id TEXT,
                rule_id TEXT, verdict TEXT, net_margin_rate TEXT, reason TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO brand_slot_usage VALUES "
            "('double11_main_hall','cmp_2026_d11_peak',1,'2026-11-11T22','brand','BR-AURA',2,'t')"
        )
        conn.execute(
            "INSERT INTO brand_slot_usage VALUES "
            "('double11_main_hall','cmp_2026_d11_peak',2,'2026-11-11T22','brand','BR-AURA',1,'t')"
        )
        conn.commit()
        conn.close()

        store = PromoSQLiteStore(db)
        with store.read_session() as c:
            total = c.execute(
                "SELECT SUM(exposure_count) AS n FROM brand_bucket_usage WHERE entity_id='BR-AURA'"
            ).fetchone()["n"]
            self.assertEqual(total, 3)
            self.assertIn(
                "window_bucket",
                {r["name"] for r in c.execute("PRAGMA table_info(slot_receipts)").fetchall()},
            )

        # Re-opening (as the receipt service constructor does) must not double-seed.
        PromoReceiptService(db)
        with store.read_session() as c:
            total = c.execute(
                "SELECT SUM(exposure_count) AS n FROM brand_bucket_usage WHERE entity_id='BR-AURA'"
            ).fetchone()["n"]
            self.assertEqual(total, 3)


class TestBucketWindowHelper(unittest.TestCase):
    def test_multi_hour_bucket_aligns_to_utc_day(self) -> None:
        from promo_slot_allocator.brand_freq_capper.policy_cap_registry import compute_window_bucket

        self.assertEqual(compute_window_bucket("2026-11-11T05:30:00+00:00", 2), "2026-11-11T04")
        self.assertEqual(compute_window_bucket("2026-11-11T07:10:00+00:00", 2), "2026-11-11T06")
        self.assertEqual(compute_window_bucket("2026-11-11T23:59:00+00:00", 1), "2026-11-11T23")


if __name__ == "__main__":
    unittest.main()
