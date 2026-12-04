"""Service facade for campaign policy registry and brand/shop frequency caps."""

from __future__ import annotations

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
    CapCheckDecision,
    PolicyPublishResult,
    PolicyRollbackResult,
)
from promo_slot_allocator.brand_freq_capper.policy_cap_registry import (
    SQLitePolicyCapRegistry,
    compute_window_bucket,
)
from promo_slot_allocator.core.promo_store import (
    BucketClosedError,
    PromoAllocatorError,
    PromoSQLiteStore,
)


class BrandFreqCapperService:
    """Manages versioned campaign policies and live SQLite WAL brand/shop slot counters."""

    def __init__(self, store: PromoSQLiteStore, *, bucket_hours: int = 1) -> None:
        self.store = store
        self.bucket_hours = max(1, int(bucket_hours))
        self._registry = SQLitePolicyCapRegistry(store)

    def publish_policy(
        self,
        spec: CampaignPolicySpec,
        *,
        supersede_same_campaign: bool = False,
    ) -> PolicyPublishResult:
        """Publish a versioned policy while enforcing effective-window non-overlap."""
        return self._registry.publish_policy(
            spec,
            supersede_same_campaign=supersede_same_campaign,
        )

    def rollback_policy(
        self,
        venue_id: str,
        campaign_id: str,
        *,
        target_version: int | None = None,
        notes: str = "",
    ) -> PolicyRollbackResult:
        """Restore a prior published version without touching this hour's quota state."""
        return self._registry.rollback_policy(
            venue_id,
            campaign_id,
            target_version=target_version,
            notes=notes,
        )

    def ensure_default_policy(self, spec: CampaignPolicySpec) -> CampaignPolicySpec:
        """Seed default policy if no active policy covers its start timestamp."""
        existing = self._registry.fetch_active_policy(spec.venue_id, spec.effective_from)
        if existing is not None:
            return existing
        return self.publish_policy(spec).policy

    def get_active_policy(self, venue_id: str, now_iso: str) -> CampaignPolicySpec:
        """Fetch active campaign policy for venue at timestamp or raise."""
        policy = self._registry.fetch_active_policy(venue_id, now_iso)
        if policy is None:
            raise PromoAllocatorError(
                f"No active campaign policy for venue={venue_id} at {now_iso}",
                code="POLICY_NOT_FOUND",
            )
        return policy

    def list_policy_history(self, venue_id: str) -> tuple[CampaignPolicySpec, ...]:
        """Return all historical and active policies for a venue."""
        return tuple(self._registry.list_policies(venue_id))

    def current_bucket(self, now_iso: str) -> str:
        return compute_window_bucket(now_iso, self.bucket_hours)

    def ensure_open_bucket(self, campaign_id: str, venue_id: str, now_iso: str) -> str:
        """Resolve the current bucket and reject allocation into an already closed bucket."""
        bucket = self.current_bucket(now_iso)
        if self._registry.is_bucket_closed(venue_id, campaign_id, bucket):
            raise BucketClosedError(
                f"Bucket {bucket} for {venue_id}/{campaign_id} is closed; "
                "late allocation record rejected."
            )
        return bucket

    def close_prior_buckets(self, campaign_id: str, venue_id: str, now_iso: str) -> list[str]:
        """Settle all earlier buckets once a later bucket is served."""
        bucket = self.current_bucket(now_iso)
        return self._registry.close_prior_buckets(venue_id, campaign_id, bucket)

    def get_cap_snapshot(
        self,
        policy: CampaignPolicySpec,
        now_iso: str,
    ) -> BrandCapSnapshot:
        """Fetch merged cross-version brand/shop counters and bound caps for the bucket."""
        bucket = self.current_bucket(now_iso)
        return self._registry.load_cap_snapshot(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            bucket,
        )

    def bind_caps_for_snapshot(
        self,
        policy: CampaignPolicySpec,
        snapshot: BrandCapSnapshot,
    ) -> BrandCapSnapshot:
        """Fix first-seen caps for every entity present in the merged snapshot."""
        caps: dict[tuple[str, str], int] = {}
        for brand_id in snapshot.brand_counts:
            caps[("brand", brand_id)] = policy.brand_window_cap
        for shop_id in snapshot.shop_counts:
            caps[("shop", shop_id)] = policy.shop_window_cap
        if not caps:
            return snapshot
        self._registry.bind_entity_caps(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            snapshot.window_bucket,
            caps,
        )
        return self._registry.load_cap_snapshot(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            snapshot.window_bucket,
        )

    def evaluate_brand_quota(
        self,
        brand_id: str,
        shop_id: str,
        policy: CampaignPolicySpec,
        snapshot: BrandCapSnapshot,
        *,
        pending_brand_counts: dict[str, int] | None = None,
        pending_shop_counts: dict[str, int] | None = None,
    ) -> CapCheckDecision:
        """Check whether placing an item violates merged + in-flight brand/shop caps.

        Caps use the bucket binding fixed when the entity was first seen (falling back
        to the active policy's caps for brand-new entities), so a mid-hour version
        change cannot retroactively cut off a brand already serving under the older
        cap, and a looser version cannot retroactively raise an already-bound cap.
        """
        pending_b = (pending_brand_counts or {}).get(brand_id, 0)
        pending_s = (pending_shop_counts or {}).get(shop_id, 0)
        used_b = snapshot.brand_counts.get(brand_id, 0) + pending_b
        used_s = snapshot.shop_counts.get(shop_id, 0) + pending_s
        brand_cap = snapshot.brand_cap_for(brand_id, policy)
        shop_cap = snapshot.shop_cap_for(shop_id, policy)

        if used_b >= brand_cap:
            return CapCheckDecision(
                allowed=False,
                brand_id=brand_id,
                shop_id=shop_id,
                brand_used=used_b,
                brand_cap=brand_cap,
                shop_used=used_s,
                shop_cap=shop_cap,
                reason="brand_cap_exhausted",
            )
        if used_s >= shop_cap:
            return CapCheckDecision(
                allowed=False,
                brand_id=brand_id,
                shop_id=shop_id,
                brand_used=used_b,
                brand_cap=brand_cap,
                shop_used=used_s,
                shop_cap=shop_cap,
                reason="shop_cap_exhausted",
            )
        return CapCheckDecision(
            allowed=True,
            brand_id=brand_id,
            shop_id=shop_id,
            brand_used=used_b,
            brand_cap=brand_cap,
            shop_used=used_s,
            shop_cap=shop_cap,
            reason="within_cap",
        )

    def reserve_exposures(
        self,
        policy: CampaignPolicySpec,
        now_iso: str,
        brand_increments: dict[str, int],
        shop_increments: dict[str, int],
    ) -> BrandCapSnapshot:
        """Persist slot exposure increments into SQLite WAL for subsequent requests.

        Also fixes the first-seen cap for every entity touched this call, including
        brands/shops introduced for the first time in this bucket. Rejected when the
        target bucket is already closed (late back-fill).
        """
        bucket = self.current_bucket(now_iso)
        bind_caps: dict[tuple[str, str], int] = {}
        for brand_id in brand_increments:
            if brand_id:
                bind_caps[("brand", brand_id)] = policy.brand_window_cap
        for shop_id in shop_increments:
            if shop_id:
                bind_caps[("shop", shop_id)] = policy.shop_window_cap
        return self._registry.increment_exposures(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            bucket,
            brand_increments,
            shop_increments,
            bind_caps=bind_caps,
        )
