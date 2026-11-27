"""Deployments: one run of writing the signature into mailboxes."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class DeploymentTrigger(StrEnum):
    MANUAL = "manual"  # the admin clicked Apply to everyone (or Retry failed)
    TEST = "test"  # Apply to me only
    SYNC = "sync"  # new or changed employees after a directory sync
    ENFORCE = "enforce"  # daily re-apply that undoes employees' own edits
    PLAN_CHANGE = "plan_change"  # the plan changed, so the credit link must change
    REMOVE = "remove"  # the admin took the signature out of every mailbox


class DeploymentStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"  # stopped early, for example because access was lost


IN_PROGRESS = (DeploymentStatus.QUEUED, DeploymentStatus.RUNNING)


def _one_of(column: str, enum: type[StrEnum]) -> str:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return f"{column} IN ({values})"


class Deployment(Base):
    __tablename__ = "deployments"
    __table_args__ = (
        CheckConstraint(_one_of("trigger", DeploymentTrigger), name="trigger_valid"),
        CheckConstraint(_one_of("status", DeploymentStatus), name="status_valid"),
        # The database itself guarantees that, per organisation, only one run started
        # by the admin for everyone (applying or removing) is in progress at a time.
        Index(
            "uq_deployments_one_company_wide_in_progress",
            "org_id",
            unique=True,
            postgresql_where=(
                "trigger IN ('manual', 'remove') AND status IN ('queued', 'running')"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    trigger: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(30), default=DeploymentStatus.QUEUED)
    # Counters. A mailbox that already had the right signature counts as succeeded.
    total: Mapped[int] = mapped_column(Integer, default=0)
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def processed(self) -> int:
        return self.succeeded + self.failed + self.skipped

    @property
    def in_progress(self) -> bool:
        return self.status in IN_PROGRESS


def _now() -> datetime:
    return datetime.now(UTC)


class ItemOutcome(StrEnum):
    PENDING = "pending"  # not reached yet, or its job was lost
    # Runs that apply the signature:
    APPLIED = "applied"
    SKIPPED = "skipped"
    # Runs that remove it:
    REMOVED = "removed"
    NOTHING_THERE = "nothing_there"  # already empty, or not this person's mailbox now
    LEFT_ALONE = "left_alone"  # the signature there was not the one we set
    FAILED = "failed"
    # Never reached, and settled another way: carried over into a later run, or the
    # signature was applied again so the removal no longer stands.
    SUPERSEDED = "superseded"


class DeploymentItem(Base):
    """One mailbox of one run: the run's list, and what became of each mailbox in
    that very run.

    A mailbox job acts only on a row that is still pending, and closing the row and
    adding to the run's totals happen together. So a mailbox counts once per run
    however often its job is delivered (the queue runs a job again when a worker
    died part-way).

    For a removal the list is also what the admin confirmed. A removal job empties
    a mailbox only if it has a row here, and overrides a signature the person has
    changed only if that row says the admin asked for exactly that (`forced`).
    What a removal did not reach is told from here, not from the employee's latest
    status, which may come from an earlier, unrelated attempt.

    Rows of runs that apply are only needed while the run is going and are deleted
    after a week (`prune_run_lists`). What a mailbox holds is on the employee's own
    record; applying is "latest wins", so no design revision is recorded here.
    """

    __tablename__ = "deployment_items"
    __table_args__ = (
        CheckConstraint(_one_of("outcome", ItemOutcome), name="outcome_valid"),
        UniqueConstraint("deployment_id", "employee_id", name="uq_deployment_items_mailbox"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    deployment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), index=True
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("employees.id", ondelete="CASCADE"), index=True
    )
    outcome: Mapped[str] = mapped_column(String(20), default=ItemOutcome.PENDING)
    # The admin confirmed removing whatever this mailbox holds, changed or not.
    forced: Mapped[bool] = mapped_column(Boolean, default=False)
    # The app's clock, like `employees.applied_at`, so the two can be compared: a
    # mailbox written after this is no longer the one this row was made for.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Removal runs: the mailbox's `applied_at` when this row was made, which stands
    # for the signature this row is about. The job empties the mailbox only while
    # that is still the mailbox's latest write; a signature applied since is a
    # newer one, which this row was never made for.
    expected_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
