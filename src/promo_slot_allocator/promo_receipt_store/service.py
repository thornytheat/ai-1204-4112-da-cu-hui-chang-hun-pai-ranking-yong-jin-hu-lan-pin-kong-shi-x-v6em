"""End-to-end 7-module pipeline orchestrator and SQLite WAL receipt service."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from promo_slot_allocator.brand_freq_capper.contracts import (
    CampaignPolicySpec,
    PolicyPublishResult,
)
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.campaign_intent_scorer.contracts import PromoIntentFeature
from promo_slot_allocator.campaign_intent_scorer.service import CampaignIntentService
from promo_slot_allocator.core.promo_store import PromoSQLiteStore, load_promo_config
from promo_slot_allocator.countdown_urgency_decay.service import CountdownUrgencyService
from promo_slot_allocator.margin_floor_guard.service import MarginFloorGuardService
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing
from promo_slot_allocator.multitask_bid_ranker.service import MultitaskBidRankerService
from promo_slot_allocator.promo_receipt_store.contracts import (
    AllocationReceipt,
    LedgerSummary,
    ReceiptQueryFilter,
    VenueRunBundle,
)
from promo_slot_allocator.promo_receipt_store.receipt_ledger import SQLiteReceiptLedger
from promo_slot_allocator.slot_constraint_solver.contracts import SlotAllocationRequest
from promo_slot_allocator.slot_constraint_solver.service import SlotConstraintSolverService


def merged_exposure_map(snapshot: Any) -> dict[str, int]:
    """Flatten a merged brand/shop cap snapshot into a single audit exposure map."""
    merged: dict[str, int] = {}
    for brand_id, count in snapshot.brand_counts.items():
        merged[f"brand:{brand_id}"] = int(count)
    for shop_id, count in snapshot.shop_counts.items():
        merged[f"shop:{shop_id}"] = int(count)
    return merged


class PromoReceiptService:
    """Orchestrates M1..M7 and persists receipts, policy versions, and brand cap usage."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        config_path: str | Path | None = None,
    ) -> None:
        self.config = load_promo_config(config_path)
        self.store = PromoSQLiteStore(db_path)

        self.intent_service = CampaignIntentService(
            base_temperature=float(self.config.get("intent_temperature", 1.15))
        )
        self.ranker_service = MultitaskBidRankerService(
            ips_propensity_floor=float(self.config.get("ips_propensity_floor", 0.08)),
            ips_max_weight=float(self.config.get("ips_max_weight", 8.0)),
        )
        self.margin_service = MarginFloorGuardService.from_config_dicts(
            list(self.config.get("margin_rules", [])),
            gateway_fee_rate=str(
                self.config.get("default_policy", {}).get("gateway_fee_rate", "0.006")
            ),
        )
        self.capper_service = BrandFreqCapperService(self.store)
        self.urgency_service = CountdownUrgencyService(self.capper_service)
        self.solver_service = SlotConstraintSolverService(self.capper_service)
        self.ledger = SQLiteReceiptLedger(self.store)

        default_policy_raw = self.config.get("default_policy")
        if isinstance(default_policy_raw, dict):
            self.capper_service.ensure_default_policy(
                CampaignPolicySpec.from_dict(default_policy_raw)
            )

    def publish_campaign_policy(
        self,
        payload: dict[str, Any],
        *,
        supersede_same_campaign: bool = False,
    ) -> PolicyPublishResult:
        """Publish a new campaign policy version into SQLite WAL (propagates to M5/M6/M7)."""
        spec = CampaignPolicySpec.from_dict(payload)
        return self.capper_service.publish_policy(
            spec,
            supersede_same_campaign=supersede_same_campaign,
        )

    def rollback_campaign_policy(
        self,
        venue_id: str,
        campaign_id: str,
        *,
        target_version: int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Rollback to a prior published policy version and re-sync downstream caches."""
        result = self.capper_service.rollback_policy(
            venue_id,
            campaign_id,
            target_version=target_version,
            notes=notes,
        )
        # Force the urgency cache epoch to observe the restored hash on the next run.
        self.urgency_service.cache_stats(venue_id)
        return result.to_dict()

    def allocate_venue_slots(self, payload: dict[str, Any]) -> VenueRunBundle:
        """Execute M1->M2->M3->M4->M5->M6->M4(reserve)->M7(receipt) pipeline."""
        request_id = str(payload["request_id"])
        venue_id = str(payload.get("venue_id", self.config.get("default_venue", "double11_main_hall")))
        now_iso = str(payload["now_iso"])
        total_slots = int(payload.get("total_slots", self.config.get("default_total_slots", 12)))
        campaign_stage = str(payload.get("campaign_stage", "peak"))
        ratios = dict(payload.get("channel_ratios") or self.config.get("default_channel_ratios") or {})

        # Idempotent replay check before touching bucket state or exposure counters
        existing = self.ledger.find_by_request_id(request_id)
        if existing is not None:
            active_policy = self.capper_service.get_active_policy(venue_id, now_iso)
            snapshot = self.capper_service.get_cap_snapshot(active_policy, now_iso)
            return VenueRunBundle(
                receipt=existing,
                intent_profile={"replayed": True},
                channel_quotas={},
                rejected_reasons={},
                suppressed_expired_skus=(),
                urgency_cache_stats=self.urgency_service.cache_stats(venue_id).to_dict(),
                brand_usage_after=dict(snapshot.brand_counts),
            )

        # M1: Stabilized intent scoring
        intent_feature = PromoIntentFeature.from_dict(
            dict(payload["user_intent"]),
            campaign_stage=campaign_stage,
        )
        intent_profile = self.intent_service.score_intent(intent_feature)

        # M2: Multitask GMV + eCPM rank fusion with clipped IPS debiasing
        raw_candidates = list(payload.get("candidates") or [])
        candidates = [CandidateListing.from_dict(item) for item in raw_candidates]
        rank_summary = self.ranker_service.rank_candidates(candidates, intent_profile)

        # M4: Resolve active policy version & live brand/shop counters from SQLite WAL
        active_policy = self.capper_service.get_active_policy(venue_id, now_iso)

        # Reject records that back-fill an already closed (settled) hour bucket. The
        # active policy's campaign_id defines the bucket family for this venue.
        bucket = self.capper_service.ensure_open_bucket(
            active_policy.campaign_id, venue_id, now_iso
        )
        # Serving a later bucket settles every earlier bucket for this campaign family.
        self.capper_service.close_prior_buckets(
            active_policy.campaign_id, venue_id, now_iso
        )

        cap_snapshot = self.capper_service.get_cap_snapshot(active_policy, now_iso)
        # Freeze each entity's first-seen cap for this bucket so a mid-hour version
        # change cannot retroactively rescale an entity already serving in the hour.
        cap_snapshot = self.capper_service.bind_caps_for_snapshot(active_policy, cap_snapshot)

        # M3: Exact Decimal margin & commission floor guardrails
        guard_report = self.margin_service.evaluate_batch(
            rank_summary.ranked_listings,
            gateway_fee_rate=Decimal(active_policy.gateway_fee_rate),
        )

        # M5: Countdown urgency boost & expired suppression (auto-invalidates on policy_hash change)
        non_blocked = guard_report.approved_listings + guard_report.demoted_listings
        urgency_report = self.urgency_service.adjust_listings(
            non_blocked,
            venue_id=venue_id,
            now_iso=now_iso,
            policy=active_policy,
        )

        # M6: Integer-conserving constrained slot solver & zero-eligible safe metrics
        slot_req = SlotAllocationRequest(
            request_id=request_id,
            venue_id=venue_id,
            now_iso=now_iso,
            total_slots=total_slots,
            channel_ratios=ratios,
        )
        plan = self.solver_service.solve(
            slot_req,
            urgency_report.eligible_listings,
            policy=active_policy,
            cap_snapshot=cap_snapshot,
        )

        # M4: Persist brand/shop exposure increments into SQLite WAL
        updated_snapshot = self.capper_service.reserve_exposures(
            active_policy,
            now_iso,
            plan.brand_increments,
            plan.shop_increments,
        )

        # M7: Persist immutable allocation receipt to SQLite WAL
        receipt = self.ledger.write_receipt(
            plan,
            guard_report.blocked_listings,
            window_bucket=bucket,
            exposure_after=merged_exposure_map(updated_snapshot),
        )

        return VenueRunBundle(
            receipt=receipt,
            intent_profile=intent_profile.to_dict(),
            channel_quotas=plan.channel_quotas,
            rejected_reasons=plan.rejected_reasons,
            suppressed_expired_skus=tuple(
                item.verdict.listing.candidate.sku_id
                for item in urgency_report.suppressed_listings
            ),
            urgency_cache_stats=urgency_report.cache_stats.to_dict(),
            brand_usage_after=dict(updated_snapshot.brand_counts),
        )

    def list_receipts(self, query: ReceiptQueryFilter | None = None) -> tuple[AllocationReceipt, ...]:
        return self.ledger.query_receipts(query or ReceiptQueryFilter())

    def get_receipt(self, receipt_id: str) -> AllocationReceipt:
        return self.ledger.get_by_receipt_id(receipt_id)

    def ledger_summary(self, venue_id: str | None = None) -> LedgerSummary:
        return self.ledger.summarize(venue_id=venue_id)

    def export_receipts_manifest(
        self,
        target_path: str | Path,
        query: ReceiptQueryFilter | None = None,
    ) -> Path:
        return self.ledger.export_manifest(target_path, query=query)
