"""Plan rules: the one place that says what the free and paid plans allow.

Free
    Covers up to FREE_PLAN_MAX_EMPLOYEES included employees, and their signatures carry
    the "Powered by FooterPilot" link. Anyone included beyond that number is "over the
    limit": they are not written to and show as such on the employees page.

Paid
    Covers as many included employees as there are seats paid for
    (`organizations.paid_seats`), with no credit link. The admin chooses the number of
    seats; anyone included beyond it is over the limit until more seats are bought.

Which employees a plan covers is decided by a fixed order, so it does not jump around
from one run to the next: people who already have the company signature first, then
whoever FooterPilot saw first, then by address. The admin changes who is covered by
excluding people.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import Select, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import (
    ApplyStatus,
    Employee,
    EmployeeStatus,
    Organization,
    Plan,
    SubscriptionStatus,
)

# Razorpay subscription states during which the organisation is on the paid plan.
# `pending` is a failed charge that Razorpay is still retrying: the customer keeps
# the plan until the retries run out (`halted`).
PAID_STATUSES = frozenset(
    {SubscriptionStatus.AUTHENTICATED, SubscriptionStatus.ACTIVE, SubscriptionStatus.PENDING}
)

OVER_LIMIT_REASON = "Over the plan's limit. Add seats on the Billing page, or exclude someone else."


def plan_for_status(status: str | None) -> Plan:
    """The plan a subscription in this state gives. Unknown states are not paid."""
    return Plan.PAID if status in PAID_STATUSES else Plan.FREE


def seat_limit(organization: Organization) -> int:
    """How many included employees the organisation's plan covers."""
    if organization.plan == Plan.PAID and organization.paid_seats is not None:
        return organization.paid_seats
    return get_settings().free_plan_max_employees


def included() -> tuple:
    """Active and not excluded by the admin."""
    return (Employee.status == EmployeeStatus.ACTIVE, Employee.excluded.is_(False))


def covered_ids(org_id: uuid.UUID) -> Select:
    """Ids of the included employees this organisation's plan covers.

    The limit is read from the organisation's row inside the query (the same rule as
    `seat_limit`), so callers only need the organisation's id.
    """
    free_limit = get_settings().free_plan_max_employees
    limit = (
        select(
            case(
                (
                    Organization.plan == Plan.PAID,
                    func.coalesce(Organization.paid_seats, free_limit),
                ),
                else_=free_limit,
            )
        )
        .where(Organization.id == org_id)
        .scalar_subquery()
    )
    return (
        select(Employee.id)
        .where(Employee.org_id == org_id, *included())
        .order_by(Employee.applied_hash.is_(None), Employee.created_at, Employee.email, Employee.id)
        .limit(limit)
    )


def eligible(org_id: uuid.UUID) -> tuple:
    """Conditions for "gets the company signature": included, and covered by the plan."""
    return (*included(), Employee.id.in_(covered_ids(org_id)))


@dataclass(frozen=True)
class Coverage:
    """How the organisation's included employees fit its plan."""

    plan: str
    limit: int  # the free plan's limit, or the seats paid for
    included: int

    @property
    def covered(self) -> int:
        return min(self.included, self.limit)

    @property
    def over(self) -> int:
        """Included employees the plan does not cover."""
        return self.included - self.covered


async def count_included(session: AsyncSession, org_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.count()).select_from(Employee).where(Employee.org_id == org_id, *included())
    )
    return result.scalar_one()


async def coverage(session: AsyncSession, organization: Organization) -> Coverage:
    return Coverage(
        plan=organization.plan,
        limit=seat_limit(organization),
        included=await count_included(session, organization.id),
    )


MAX_SEATS = 100_000


async def suggested_seats(session: AsyncSession, org_id: uuid.UUID) -> int:
    """The number of seats that covers everyone included now (at least one)."""
    return max(1, await count_included(session, org_id))


async def refresh_coverage(session: AsyncSession, organization: Organization) -> set[uuid.UUID]:
    """Mark who is over the plan's limit and clear the mark from who no longer is.

    Returns the employees who have just come within the limit (after an upgrade, or
    because someone else was excluded or left): they now need the signature.
    """
    covered = set((await session.execute(covered_ids(organization.id))).scalars())
    rows = await session.execute(
        select(Employee).where(
            Employee.org_id == organization.id,
            # Everyone the mark could apply to, and everyone who carries it.
            (Employee.status == EmployeeStatus.ACTIVE)
            | (Employee.apply_status == ApplyStatus.OVER_LIMIT),
        )
    )
    newly_covered: set[uuid.UUID] = set()
    for employee in rows.scalars():
        marked = employee.apply_status == ApplyStatus.OVER_LIMIT
        is_included = employee.is_active and not employee.excluded
        if is_included and employee.id not in covered:
            if not marked:
                employee.apply_status = ApplyStatus.OVER_LIMIT
                employee.apply_error = OVER_LIMIT_REASON
        elif marked:
            # Covered again, or no longer included: back to what the mailbox holds.
            # `applied_hash` is untouched throughout; it still records whether our
            # signature is in the mailbox.
            employee.apply_status = (
                ApplyStatus.APPLIED if employee.applied_hash else ApplyStatus.NEVER
            )
            employee.apply_error = None
            if is_included:
                newly_covered.add(employee.id)
    await session.commit()
    return newly_covered
