"""Business logic for quota definitions, usage tracking, and enforcement checks."""

from __future__ import annotations

import calendar
import hashlib
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.alert import AlertState
from hecate.models.quota import (
    EnforcementMode,
    QuotaModel,
    QuotaReservationModel,
    QuotaSettlementTarget,
    QuotaUsageModel,
    QuotaWindowType,
)

logger = logging.getLogger(__name__)

_DEFAULT_WORKSPACE = uuid.UUID("00000000-0000-0000-0000-000000000000")


async def lock_quota_workspace(db: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Serialize quota and budget transactions, including empty workspaces."""
    if db.get_bind().dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(f"quota-workspace:{workspace_id}".encode()).digest()[:8], signed=True)
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    else:
        # SQLite has no advisory or row locks. A write takes its transaction lock.
        await db.execute(
            update(QuotaModel)
            .where(QuotaModel.workspace_id == workspace_id)
            .values(limit_value=QuotaModel.limit_value, updated_at=QuotaModel.updated_at)
            .execution_options(synchronize_session=False)
        )


async def current_quota_usage(db: AsyncSession, quota: QuotaModel, now: datetime) -> QuotaUsageModel | None:
    """Read the locked quota's active usage."""
    stmt = (
        select(QuotaUsageModel)
        .where(
            QuotaUsageModel.quota_id == quota.id,
            QuotaUsageModel.period_start <= now,
            QuotaUsageModel.period_end > now,
            QuotaUsageModel.deleted.is_(False),
        )
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_or_create_quota_usage(db: AsyncSession, quota: QuotaModel) -> QuotaUsageModel:
    """Create the first usage row if the locked quota has no active window."""
    now = datetime.now(UTC)
    existing = await current_quota_usage(db, quota, now)
    if existing is not None:
        return existing

    period_start, period_end = _period_bounds(quota.window_type, now)
    usage = QuotaUsageModel(
        quota_id=quota.id,
        period_start=period_start,
        period_end=period_end,
        used_value=0.0,
        workspace_id=quota.workspace_id,
    )
    db.add(usage)
    await db.flush()
    return usage


def _period_bounds(window_type: str, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Compute (period_start, period_end) for a window type at the given time."""
    now = now or datetime.now(UTC)
    if window_type == QuotaWindowType.DAILY:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=1)
    if window_type == QuotaWindowType.MONTHLY:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        days = calendar.monthrange(now.year, now.month)[1]
        return start, start + timedelta(days=days)
    start = now.replace(second=0, microsecond=0)
    return start, start + timedelta(minutes=1)


class QuotaService:
    """Service for quota management and enforcement.

    Args:
        db: Async SQLAlchemy session.
        workspace_id: Optional workspace scope.
    """

    def __init__(self, db: AsyncSession, workspace_id: uuid.UUID | None = None) -> None:
        self._db = db
        self._workspace_id = workspace_id or _DEFAULT_WORKSPACE

    async def create_quota(self, **kwargs: object) -> QuotaModel:
        """Create a new quota definition."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quota = QuotaModel(workspace_id=self._workspace_id, **kwargs)
        self._db.add(quota)
        await self._db.flush()
        return quota

    async def list_quotas(
        self,
        *,
        resource_type: str | None = None,
        scope: str | None = None,
    ) -> list[QuotaModel]:
        """List quota definitions for the current workspace."""
        stmt = select(QuotaModel).where(
            QuotaModel.workspace_id == self._workspace_id,
            QuotaModel.deleted == False,  # noqa: E712
        )
        if resource_type:
            stmt = stmt.where(QuotaModel.resource_type == resource_type)
        if scope:
            stmt = stmt.where(QuotaModel.scope == scope)
        result = await self._db.execute(
            stmt.order_by(QuotaModel.created_at, QuotaModel.id).execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def get_quota(self, quota_id: uuid.UUID) -> QuotaModel | None:
        """Get a single quota by ID."""
        stmt = (
            select(QuotaModel)
            .where(
                QuotaModel.id == quota_id,
                QuotaModel.workspace_id == self._workspace_id,
                QuotaModel.deleted.is_(False),
            )
            .execution_options(populate_existing=True)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def update_quota(self, quota_id: uuid.UUID, **kwargs: object) -> QuotaModel | None:
        """Update a quota definition."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quota = await self.get_quota(quota_id)
        if quota is None:
            return None
        for key, value in kwargs.items():
            if value is not None and hasattr(quota, key):
                setattr(quota, key, value)
        await self._db.flush()
        await self._db.refresh(quota, attribute_names=["updated_at"])
        return quota

    async def delete_quota(self, quota_id: uuid.UUID) -> bool:
        """Soft-delete a quota definition."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quota = await self.get_quota(quota_id)
        if quota is None:
            return False
        quota.deleted = True
        quota.deleted_at = datetime.now(UTC)
        await self._db.flush()
        return True

    async def get_active_quotas(self) -> list[QuotaModel]:
        """Read active definitions in the current transaction."""
        return [quota for quota in await self.list_quotas() if quota.enabled]

    async def get_or_create_usage(self, quota: QuotaModel) -> QuotaUsageModel:
        """Get or create the current usage record in the caller's transaction."""
        if quota.workspace_id != self._workspace_id:
            raise ValueError("Quota belongs to a different workspace")
        await lock_quota_workspace(self._db, self._workspace_id)
        return await get_or_create_quota_usage(self._db, quota)

    async def check_quota(
        self,
        resource_type: str,
        scope: str,
        scope_id: uuid.UUID,
        window_type: str,
    ) -> tuple[bool, float, datetime | None]:
        """Check if a request is within quota. Returns (allowed, remaining, reset_at)."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quotas = await self.get_active_quotas()
        matching = [
            q
            for q in quotas
            if q.resource_type == resource_type
            and q.scope == scope
            and q.scope_id == scope_id
            and q.window_type == window_type
        ]
        if not matching:
            return True, float("inf"), None

        quota = matching[0]
        usage = await get_or_create_quota_usage(self._db, quota)
        remaining = max(0.0, quota.limit_value - usage.used_value)

        if quota.enforcement == EnforcementMode.SOFT_ALLOW:
            return True, remaining, usage.period_end
        return remaining > 0, remaining, usage.period_end

    async def record_usage(
        self,
        resource_type: str,
        scope: str,
        scope_id: uuid.UUID,
        window_type: str,
        amount: float,
    ) -> None:
        """Record resource consumption against applicable quotas."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quotas = await self.get_active_quotas()
        matching = [
            q
            for q in quotas
            if q.resource_type == resource_type
            and q.scope == scope
            and q.scope_id == scope_id
            and q.window_type == window_type
        ]
        for quota in matching:
            usage = await get_or_create_quota_usage(self._db, quota)
            usage.used_value += amount
            usage.last_updated = datetime.now(UTC)
            await self._db.flush()

            if quota.soft_limit is not None and not usage.soft_limit_triggered and usage.used_value >= quota.soft_limit:
                usage.soft_limit_triggered = True
                await self._trigger_soft_limit_alert(quota, usage)
                logger.info(
                    "Soft limit crossed for quota %s: %.2f / %.2f",
                    quota.name,
                    usage.used_value,
                    quota.soft_limit,
                )

    async def list_usage(self, resource_type: str | None = None) -> list[dict]:
        """List current usage for all quotas in the workspace."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quotas = await self.get_active_quotas()
        if resource_type:
            quotas = [q for q in quotas if q.resource_type == resource_type]

        results: list[dict] = []
        for quota in quotas:
            usage = await get_or_create_quota_usage(self._db, quota)
            remaining = max(0.0, quota.limit_value - usage.used_value)
            utilization = round((usage.used_value / quota.limit_value) * 100, 2) if quota.limit_value > 0 else 0.0
            results.append(
                {
                    "quota_id": str(quota.id),
                    "name": quota.name,
                    "resource_type": quota.resource_type,
                    "limit_value": quota.limit_value,
                    "used_value": usage.used_value,
                    "soft_limit": quota.soft_limit,
                    "remaining": remaining,
                    "utilization_pct": utilization,
                    "period_start": usage.period_start.isoformat(),
                    "period_end": usage.period_end.isoformat(),
                    "enforcement": quota.enforcement,
                }
            )
        return results

    async def reset_quota(self, quota_id: uuid.UUID) -> bool:
        """Reset the current period's usage to zero."""
        await lock_quota_workspace(self._db, self._workspace_id)
        quota = await self.get_quota(quota_id)
        if quota is None:
            return False
        usage = await get_or_create_quota_usage(self._db, quota)
        await self._db.execute(
            update(QuotaReservationModel)
            .where(
                QuotaReservationModel.settled_usage_id == usage.id,
                QuotaReservationModel.settlement_target == QuotaSettlementTarget.APPLIED,
                QuotaReservationModel.settled.is_(True),
                QuotaReservationModel.deleted.is_(False),
                QuotaReservationModel.resource_type == quota.resource_type,
                QuotaReservationModel.scope == quota.scope,
                QuotaReservationModel.scope_id == quota.scope_id,
                QuotaReservationModel.window_type == quota.window_type,
            )
            .values(settlement_target=QuotaSettlementTarget.RESET)
        )
        usage.used_value = 0.0
        usage.soft_limit_triggered = False
        usage.last_updated = datetime.now(UTC)
        await self._db.flush()
        return True

    async def _trigger_soft_limit_alert(self, quota: QuotaModel, usage: QuotaUsageModel) -> None:
        """Create an alert event when soft limit is crossed."""
        from hecate.ops.alerts.service import AlertService

        alert_service = AlertService(self._db, workspace_id=self._workspace_id)
        utilization = round((usage.used_value / quota.limit_value) * 100, 2) if quota.limit_value > 0 else 0.0
        existing = await alert_service.get_active_event_for_rule(quota.id)
        if existing is not None:
            return

        await alert_service.create_event(
            rule_id=quota.id,
            state=AlertState.FIRING,
            current_value=utilization,
            fired_at=datetime.now(UTC),
        )
        logger.info(
            "Quota soft limit alert created for '%s' at %.1f%% utilization",
            quota.name,
            utilization,
        )
