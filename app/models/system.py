"""Operational records that belong to no organisation."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, SmallInteger, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

HEARTBEAT_ID = 1


class WorkerHeartbeat(Base):
    """One row: when the worker last ran its heartbeat job.

    The heartbeat is an ordinary queued job. A recent time here therefore shows not
    only that a worker process exists, but that jobs are being taken off the queue
    and finishing.
    """

    __tablename__ = "worker_heartbeat"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=HEARTBEAT_ID)
    beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PendingFileRemoval(Base):
    """A folder of stored files that must be removed: those of a deleted account.

    Written in the same transaction that deletes the account, so the intent cannot
    be lost. The worker sweeps the folder until it has been empty for a while (a
    directory sync that was running during the deletion can still upload a photo),
    then removes this row.
    """

    __tablename__ = "pending_file_removals"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    prefix: Mapped[str] = mapped_column(Text, unique=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_swept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Sweeps that failed in a row. Back to zero after one that worked.
    failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
