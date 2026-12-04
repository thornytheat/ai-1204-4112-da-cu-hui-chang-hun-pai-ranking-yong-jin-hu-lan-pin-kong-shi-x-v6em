"""SQLite WAL campaign policy registry with window overlap detection (TRAP-25) & cap counter."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import sqlite3

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapBinding,
    BrandCapSnapshot,
    CampaignPolicySpec,
    PolicyPublishResult,
    PolicyRollbackResult,
    parse_utc_iso,
)
from promo_slot_allocator.core.promo_store import (
    BucketClosedError,
    PolicyOverlapError,
    PolicyVersionConflictError,
    PromoSQLiteStore,
    RollbackTargetNotFoundError,
)


def intervals_overlap_half_open(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> bool:
    """Check whether half-open intervals [start_a, end_a) and [start_b, end_b) intersect (TRAP-25).

    Adjacent windows where end_a == start_b or end_b == start_a are strictly non-overlapping
    so midnight rollovers (e.g. [00:00, 24:00) -> [24:00, 48:00)) publish cleanly.
    """
    return start_a < end_b and start_b < end_a


def compute_window_bucket(now_iso: str, bucket_hours: int = 1) -> str:
    """Map a UTC timestamp onto its hourly/multi-hour frequency-cap bucket key.

    Multi-hour buckets are aligned to the UTC day so e.g. a 2-hour bucket maps 05:30
    onto ``T04`` rather than drifting with the hour-of-day modulo.
    """
    dt = parse_utc_iso(now_iso)
    span = max(1, bucket_hours)
    minute_of_day = dt.hour * 60 + dt.minute
    floored_minute = (minute_of_day // (span * 60)) * (span * 60)
    return f"{dt.strftime('%Y-%m-%d')}T{floored_minute // 60:02d}"


def _row_to_policy(row: sqlite3.Row) -> CampaignPolicySpec:
    return CampaignPolicySpec(
        campaign_id=str(row["campaign_id"]),
        venue_id=str(row["venue_id"]),
        version=int(row["version"]),
        effective_from=str(row["effective_from"]),
        effective_to=str(row["effective_to"]),
        ad_ratio_cap=float(row["ad_ratio_cap"]),
        flash_ratio_target=float(row["flash_ratio_target"]),
        brand_window_cap=int(row["brand_window_cap"]),
        shop_window_cap=int(row["shop_window_cap"]),
        min_ad_gap=int(row["min_ad_gap"]),
        urgency_gamma=float(row["urgency_gamma"]),
        post_deadline_penalty=float(row["post_deadline_penalty"]),
        gateway_fee_rate=str(row["gateway_fee_rate"]),
        status=str(row["status"]),
        policy_hash=str(row["policy_hash"]),
    )


class SQLitePolicyCapRegistry:
    """Transactional SQLite WAL store for campaign policies and brand/shop frequency caps."""

    def __init__(self, store: PromoSQLiteStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ publish
    def publish_policy(
        self,
        spec: CampaignPolicySpec,
        *,
        supersede_same_campaign: bool = False,
        published_at: str | None = None,
    ) -> PolicyPublishResult:
        """Persist a new policy version after enforcing window non-overlap (TRAP-25).

        Re-publishing the exact same (campaign, version) row is idempotent. Re-publishing
        a version number with *different* behaviour (a hot-fix on an already-rolled-out
        version) is rejected, so a version number never silently mutates under live
        frequency-cap state.
        """
        spec.validate()
        new_start = parse_utc_iso(spec.effective_from)
        new_end = parse_utc_iso(spec.effective_to)
        policy_hash = spec.compute_hash()
        ts_now = published_at or datetime.now(timezone.utc).isoformat()
        superseded: list[int] = []

        with self.store.transaction() as conn:
            same_version = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND campaign_id = ? AND version = ?
                """,
                (spec.venue_id, spec.campaign_id, spec.version),
            ).fetchone()
            if same_version is not None:
                if str(same_version["policy_hash"]) != policy_hash:
                    raise PolicyVersionConflictError(
                        f"Policy {spec.campaign_id}:v{spec.version} already published with "
                        f"hash {same_version['policy_hash']}; new parameters hash to {policy_hash}. "
                        "Publish a new version number instead of mutating an existing one."
                    )
                return PolicyPublishResult(
                    policy=_row_to_policy(same_version),
                    superseded_versions=(),
                    published_at=str(same_version["published_at"]),
                )

            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND status = 'active'
                ORDER BY version ASC
                """,
                (spec.venue_id,),
            ).fetchall()

            for row in rows:
                ex_start = parse_utc_iso(str(row["effective_from"]))
                ex_end = parse_utc_iso(str(row["effective_to"]))
                if not intervals_overlap_half_open(new_start, new_end, ex_start, ex_end):
                    continue
                same_campaign = str(row["campaign_id"]) == spec.campaign_id
                if supersede_same_campaign and same_campaign and int(row["version"]) < spec.version:
                    conn.execute(
                        "UPDATE promo_policies SET status = 'superseded' WHERE id = ?",
                        (int(row["id"]),),
                    )
                    superseded.append(int(row["version"]))
                else:
                    raise PolicyOverlapError(
                        f"Policy {spec.campaign_id}:v{spec.version} "
                        f"[{spec.effective_from}, {spec.effective_to}) overlaps active "
                        f"{row['campaign_id']}:v{row['version']} "
                        f"[{row['effective_from']}, {row['effective_to']}) on venue {spec.venue_id}"
                    )

            conn.execute(
                """
                INSERT INTO promo_policies (
                    campaign_id, venue_id, version, effective_from, effective_to,
                    ad_ratio_cap, flash_ratio_target, brand_window_cap, shop_window_cap,
                    min_ad_gap, urgency_gamma, post_deadline_penalty, gateway_fee_rate,
                    policy_hash, status, published_at, retired_by_rollback
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, 0)
                """,
                (
                    spec.campaign_id,
                    spec.venue_id,
                    spec.version,
                    new_start.isoformat(),
                    new_end.isoformat(),
                    spec.ad_ratio_cap,
                    spec.flash_ratio_target,
                    spec.brand_window_cap,
                    spec.shop_window_cap,
                    spec.min_ad_gap,
                    spec.urgency_gamma,
                    spec.post_deadline_penalty,
                    spec.gateway_fee_rate,
                    policy_hash,
                    ts_now,
                ),
            )

        stored = CampaignPolicySpec(
            **{
                **spec.to_dict(),
                "effective_from": new_start.isoformat(),
                "effective_to": new_end.isoformat(),
                "policy_hash": policy_hash,
                "status": "active",
            }
        )
        return PolicyPublishResult(
            policy=stored,
            superseded_versions=tuple(superseded),
            published_at=ts_now,
        )

    # ------------------------------------------------------------------- lookup
    def fetch_active_policy(self, venue_id: str, now_iso: str) -> CampaignPolicySpec | None:
        """Look up the active policy whose half-open effective window contains now_iso."""
        target = parse_utc_iso(now_iso)
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND status = 'active'
                ORDER BY version DESC, id DESC
                """,
                (venue_id,),
            ).fetchall()
        for row in rows:
            start_dt = parse_utc_iso(str(row["effective_from"]))
            end_dt = parse_utc_iso(str(row["effective_to"]))
            if start_dt <= target < end_dt:
                return _row_to_policy(row)
        return None

    def list_policies(self, venue_id: str) -> list[CampaignPolicySpec]:
        """List all policy versions for a venue ordered newest first."""
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ?
                ORDER BY version DESC, id DESC
                """,
                (venue_id,),
            ).fetchall()
        return [_row_to_policy(row) for row in rows]

    # --------------------------------------------------------------------- caps
    def load_cap_snapshot(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
    ) -> BrandCapSnapshot:
        """Read merged brand/shop exposure counters and bound caps for a bucket.

        Cross-version continuation (the governing ruling): a brand's real exposures in
        the same hour are never double counted when several policy versions served that
        hour. Counts are merged from ``brand_bucket_usage`` (the version-agnostic
        ledger); ``policy_version`` is recorded only for provenance.
        """
        brand_counts: dict[str, int] = {}
        shop_counts: dict[str, int] = {}
        brand_bindings: dict[str, BrandCapBinding] = {}
        shop_bindings: dict[str, BrandCapBinding] = {}

        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT entity_type, entity_id, exposure_count
                FROM brand_bucket_usage
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, window_bucket),
            ).fetchall()
            for row in rows:
                if row["entity_type"] == "brand":
                    brand_counts[str(row["entity_id"])] = int(row["exposure_count"])
                elif row["entity_type"] == "shop":
                    shop_counts[str(row["entity_id"])] = int(row["exposure_count"])

            binding_rows = conn.execute(
                """
                SELECT entity_type, entity_id, bound_cap, bound_version
                FROM freq_bucket_cap_binding
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, window_bucket),
            ).fetchall()
            for row in binding_rows:
                binding = BrandCapBinding(
                    entity_id=str(row["entity_id"]),
                    entity_type=str(row["entity_type"]),
                    bound_cap=int(row["bound_cap"]),
                    bound_version=int(row["bound_version"]),
                )
                if row["entity_type"] == "brand":
                    brand_bindings[str(row["entity_id"])] = binding
                elif row["entity_type"] == "shop":
                    shop_bindings[str(row["entity_id"])] = binding

        return BrandCapSnapshot(
            venue_id=venue_id,
            campaign_id=campaign_id,
            policy_version=policy_version,
            window_bucket=window_bucket,
            brand_counts=brand_counts,
            shop_counts=shop_counts,
            brand_bindings=brand_bindings,
            shop_bindings=shop_bindings,
            cross_version_merged=True,
        )

    def bind_entity_caps(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
        caps: dict[str, tuple[str, int]],
        *,
        ts_now: str | None = None,
    ) -> None:
        """Lazily bind an entity's *first-seen* cap for a bucket (sticky for the hour).

        The first policy version that touches an entity inside a bucket fixes the cap
        that governs that entity for the rest of the bucket. A later version with a
        tighter cap cannot retroactively re-evaluate and cut off a brand already
        serving under the earlier cap; a looser later cap cannot retroactively enlarge
        the hour's quota either. Bindings are never overwritten.
        """
        stamp = ts_now or datetime.now(timezone.utc).isoformat()
        if not caps:
            return
        with self.store.transaction() as conn:
            for entity_type, entity_id in caps:
                cap = caps[entity_type, entity_id]
                conn.execute(
                    """
                    INSERT INTO freq_bucket_cap_binding (
                        venue_id, campaign_id, window_bucket, entity_type, entity_id,
                        bound_cap, bound_version, bound_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(venue_id, campaign_id, window_bucket, entity_type, entity_id)
                    DO NOTHING
                    """,
                    (
                        venue_id,
                        campaign_id,
                        window_bucket,
                        entity_type,
                        entity_id,
                        int(cap),
                        int(policy_version),
                        stamp,
                    ),
                )

    def close_prior_buckets(
        self,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        *,
        closed_at: str | None = None,
    ) -> list[str]:
        """Close every earlier bucket that saw traffic once a later bucket is served.

        Called at the start of any allocation inside ``window_bucket``: every earlier
        bucket is now settled, so a later back-fill of it must be rejected (closed
        time bucket). Also advances the venue/campaign bucket watermark.
        """
        ts_now = closed_at or datetime.now(timezone.utc).isoformat()
        closed: list[str] = []
        with self.store.transaction() as conn:
            stale = conn.execute(
                """
                SELECT DISTINCT window_bucket FROM brand_bucket_usage
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket < ?
                """,
                (venue_id, campaign_id, window_bucket),
            ).fetchall()
            for stale_row in stale:
                bucket = str(stale_row["window_bucket"])
                conn.execute(
                    """
                    INSERT INTO freq_bucket_closures (venue_id, campaign_id, window_bucket, closed_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(venue_id, campaign_id, window_bucket) DO NOTHING
                    """,
                    (venue_id, campaign_id, bucket, ts_now),
                )
                closed.append(bucket)
            conn.execute(
                """
                INSERT INTO freq_bucket_watermark (venue_id, campaign_id, latest_bucket, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(venue_id, campaign_id)
                DO UPDATE SET
                    latest_bucket = MAX(latest_bucket, excluded.latest_bucket),
                    updated_at = excluded.updated_at
                """,
                (venue_id, campaign_id, window_bucket, ts_now),
            )
        return closed

    def is_bucket_closed(self, venue_id: str, campaign_id: str, window_bucket: str) -> bool:
        with self.store.read_session() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM freq_bucket_closures
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, window_bucket),
            ).fetchone()
            if row is not None:
                return True
            watermark = conn.execute(
                """
                SELECT latest_bucket FROM freq_bucket_watermark
                WHERE venue_id = ? AND campaign_id = ?
                """,
                (venue_id, campaign_id),
            ).fetchone()
        return watermark is not None and window_bucket < str(watermark["latest_bucket"])

    def list_bucket_closures(self, venue_id: str, campaign_id: str) -> list[str]:
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT window_bucket FROM freq_bucket_closures
                WHERE venue_id = ? AND campaign_id = ?
                ORDER BY window_bucket ASC
                """,
                (venue_id, campaign_id),
            ).fetchall()
        return [str(row["window_bucket"]) for row in rows]

    def increment_exposures(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
        brand_increments: dict[str, int],
        shop_increments: dict[str, int],
        *,
        bind_caps: dict[tuple[str, str], int] | None = None,
    ) -> BrandCapSnapshot:
        """Atomically increment version-scoped and cross-version exposure counters.

        Late allocations into an already-closed bucket are rejected with
        ``BucketClosedError`` and roll back the whole transaction (no partial writes).
        ``bind_caps`` maps ``(entity_type, entity_id) -> cap``; each entity's first-seen
        cap for the bucket is fixed here (never overwritten) so a later version change
        cannot retroactively rescale an entity that began serving this hour.
        """
        ts_now = datetime.now(timezone.utc).isoformat()
        with self.store.transaction() as conn:
            watermark = conn.execute(
                """
                SELECT latest_bucket FROM freq_bucket_watermark
                WHERE venue_id = ? AND campaign_id = ?
                """,
                (venue_id, campaign_id),
            ).fetchone()
            if watermark is not None and window_bucket < str(watermark["latest_bucket"]):
                raise BucketClosedError(
                    f"Bucket {window_bucket} for {venue_id}/{campaign_id} is closed "
                    f"(latest advanced to {watermark['latest_bucket']}); late allocation rejected."
                )
            closure = conn.execute(
                """
                SELECT 1 FROM freq_bucket_closures
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, window_bucket),
            ).fetchone()
            if closure is not None:
                raise BucketClosedError(
                    f"Bucket {window_bucket} for {venue_id}/{campaign_id} is closed; "
                    "late allocation rejected."
                )

            if bind_caps:
                for (entity_type, entity_id), cap in bind_caps.items():
                    conn.execute(
                        """
                        INSERT INTO freq_bucket_cap_binding (
                            venue_id, campaign_id, window_bucket, entity_type, entity_id,
                            bound_cap, bound_version, bound_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(venue_id, campaign_id, window_bucket, entity_type, entity_id)
                        DO NOTHING
                        """,
                        (
                            venue_id,
                            campaign_id,
                            window_bucket,
                            entity_type,
                            entity_id,
                            int(cap),
                            int(policy_version),
                            ts_now,
                        ),
                    )

            for entity_type, inc_map in (("brand", brand_increments), ("shop", shop_increments)):
                for entity_id, delta in inc_map.items():
                    if delta <= 0:
                        continue
                    conn.execute(
                        """
                        INSERT INTO brand_slot_usage (
                            venue_id, campaign_id, policy_version, window_bucket,
                            entity_type, entity_id, exposure_count, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)
                        DO UPDATE SET
                            exposure_count = exposure_count + excluded.exposure_count,
                            updated_at = excluded.updated_at
                        """,
                        (
                            venue_id,
                            campaign_id,
                            policy_version,
                            window_bucket,
                            entity_type,
                            entity_id,
                            int(delta),
                            ts_now,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO brand_bucket_usage (
                            venue_id, campaign_id, window_bucket,
                            entity_type, entity_id, exposure_count, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(venue_id, campaign_id, window_bucket, entity_type, entity_id)
                        DO UPDATE SET
                            exposure_count = exposure_count + excluded.exposure_count,
                            updated_at = excluded.updated_at
                        """,
                        (
                            venue_id,
                            campaign_id,
                            window_bucket,
                            entity_type,
                            entity_id,
                            int(delta),
                            ts_now,
                        ),
                    )

        return self.load_cap_snapshot(venue_id, campaign_id, policy_version, window_bucket)

    def load_version_usage(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
    ) -> tuple[dict[str, int], dict[str, int]]:
        """Per-version exposure counts (audit only; authoritative caps use merged ledger)."""
        brand: dict[str, int] = {}
        shop: dict[str, int] = {}
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT entity_type, entity_id, exposure_count
                FROM brand_slot_usage
                WHERE venue_id = ? AND campaign_id = ? AND policy_version = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, policy_version, window_bucket),
            ).fetchall()
        for row in rows:
            if row["entity_type"] == "brand":
                brand[str(row["entity_id"])] = int(row["exposure_count"])
            elif row["entity_type"] == "shop":
                shop[str(row["entity_id"])] = int(row["exposure_count"])
        return brand, shop

    # ------------------------------------------------------------------ rollback
    def rollback_policy(
        self,
        venue_id: str,
        campaign_id: str,
        *,
        target_version: int | None = None,
        requested_at: str | None = None,
        notes: str = "",
    ) -> PolicyRollbackResult:
        """Restore a previously published version after an interrupted rollout.

        Contract points:
        - Only an already-published, older version can be restored (never invented).
        - The restored version keeps its ORIGINAL hash; the superseded higher versions
          stay queryable via ``list_policies`` / ``retired_by_rollback=1`` for audit.
        - Rollback touches no exposure counters, bucket watermarks, closures, or cap
          bindings: the restored policy keeps enforcing this hour's already-merged
          usage at its own (looser or equal) cap, so rollback never re-inflates the
          hour quota.
        """
        ts_now = requested_at or datetime.now(timezone.utc).isoformat()
        with self.store.transaction() as conn:
            active_rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND campaign_id = ? AND status = 'active'
                ORDER BY version DESC, id DESC
                """,
                (venue_id, campaign_id),
            ).fetchall()
            if not active_rows:
                raise RollbackTargetNotFoundError(
                    f"No active policy for {campaign_id} on venue {venue_id}"
                )
            current_version = int(active_rows[0]["version"])
            if target_version is None:
                prior = conn.execute(
                    """
                    SELECT * FROM promo_policies
                    WHERE venue_id = ? AND campaign_id = ? AND version < ?
                    ORDER BY version DESC, id DESC LIMIT 1
                    """,
                    (venue_id, campaign_id, current_version),
                ).fetchone()
                if prior is None:
                    raise RollbackTargetNotFoundError(
                        f"No prior version < v{current_version} to roll back to"
                    )
                target_row = prior
            else:
                target_row = conn.execute(
                    """
                    SELECT * FROM promo_policies
                    WHERE venue_id = ? AND campaign_id = ? AND version = ?
                    """,
                    (venue_id, campaign_id, int(target_version)),
                ).fetchone()
                if target_row is None:
                    raise RollbackTargetNotFoundError(
                        f"Policy {campaign_id}:v{target_version} not found for rollback"
                    )

            target_ver = int(target_row["version"])
            if target_ver >= current_version:
                raise RollbackTargetNotFoundError(
                    f"Rollback target v{target_ver} must be older than active v{current_version}"
                )

            # Retire every active version above the target; mark them visibly rolled back.
            retired: list[int] = []
            for row in active_rows:
                if int(row["version"]) > target_ver:
                    conn.execute(
                        """
                        UPDATE promo_policies
                        SET status = 'superseded', retired_by_rollback = 1
                        WHERE id = ?
                        """,
                        (int(row["id"]),),
                    )
                    retired.append(int(row["version"]))

            # Reactivate the target with its original hash (no parameter drift).
            conn.execute(
                "UPDATE promo_policies SET status = 'active', retired_by_rollback = 0 WHERE id = ?",
                (int(target_row["id"]),),
            )

            event_id = "rb_" + hashlib.sha256(
                f"{venue_id}|{campaign_id}|{current_version}|{target_ver}|{ts_now}".encode("utf-8")
            ).hexdigest()[:16]
            conn.execute(
                """
                INSERT INTO policy_rollback_events (
                    event_id, venue_id, campaign_id, from_version, to_version,
                    status, requested_at, completed_at, notes
                ) VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?)
                """,
                (
                    event_id,
                    venue_id,
                    campaign_id,
                    current_version,
                    target_ver,
                    ts_now,
                    ts_now,
                    notes,
                ),
            )

        return PolicyRollbackResult(
            event_id=event_id,
            venue_id=venue_id,
            campaign_id=campaign_id,
            from_version=current_version,
            to_version=target_ver,
            retired_versions=tuple(retired),
            policy=_row_to_policy(target_row),
            requested_at=ts_now,
            completed_at=ts_now,
            notes=notes,
        )
