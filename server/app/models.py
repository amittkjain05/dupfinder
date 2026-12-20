# SPDX-License-Identifier: Apache-2.0
"""Database tables."""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Volume(Base):
    """A drive: a fixed PC drive (C:, D:) or a USB drive, identified by a stable UUID."""

    __tablename__ = "volumes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))  # "fixed" | "removable"
    serial: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    host: Mapped[str | None] = mapped_column(String(200), nullable=True)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    mount_point: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    files: Mapped[list["File"]] = relationship(back_populates="volume", passive_deletes=True)


class File(Base):
    """Every scanned file (not only duplicates), so drives attached later can be compared."""

    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("volume_id", "path", name="uq_files_volume_path"),
        Index("ix_files_size_partial", "size", "partial_hash"),
        Index("ix_files_full_hash", "full_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    # Path relative to the volume root, "/" separated (drive letters can change).
    path: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger, index=True)
    mtime: Mapped[float] = mapped_column(Float)
    partial_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_scan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    volume: Mapped[Volume] = relationship(back_populates="files")


class Scan(Base):
    __tablename__ = "scans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    roots: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of relative roots
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|done|failed|stopped
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    files_seen: Mapped[int] = mapped_column(Integer, default=0)
    bytes_seen: Mapped[int] = mapped_column(BigInteger, default=0)
    files_removed: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    # Set from the web UI: "pause" or "stop". The agent checks it every couple of seconds.
    control: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # Updated on every agent call; a running scan that goes quiet is considered abandoned.
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    volume: Mapped[Volume] = relationship()


class DuplicateGroup(Base):
    """A set of files with identical content. Rebuilt after every scan; first_seen_at is kept."""

    __tablename__ = "duplicate_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # "full:<hash>" for confirmed groups, "partial:<size>:<hash>" for unconfirmed ones.
    key: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=True)
    size: Mapped[int] = mapped_column(BigInteger)
    file_count: Mapped[int] = mapped_column(Integer)
    volume_count: Mapped[int] = mapped_column(Integer)
    removable_volume_count: Mapped[int] = mapped_column(Integer)
    has_fixed: Mapped[bool] = mapped_column(Boolean)
    has_removable: Mapped[bool] = mapped_column(Boolean)
    wasted_bytes: Mapped[int] = mapped_column(BigInteger)
    # Number of different PCs the copies were last seen on.
    host_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    members: Mapped[list["DuplicateMember"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class DuplicateMember(Base):
    __tablename__ = "duplicate_members"

    group_id: Mapped[int] = mapped_column(
        ForeignKey("duplicate_groups.id", ondelete="CASCADE"), primary_key=True
    )
    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True, index=True
    )

    group: Mapped[DuplicateGroup] = relationship(back_populates="members")
    file: Mapped[File] = relationship()


class ScanRequest(Base):
    """A scan the user asked for in the web UI; the Windows agent picks it up."""

    __tablename__ = "scan_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    volume: Mapped[Volume] = relationship()


class ScanRoot(Base):
    """A folder chosen for scanning on a drive ("" = the whole drive)."""

    __tablename__ = "scan_roots"
    __table_args__ = (UniqueConstraint("volume_id", "path", name="uq_scan_roots_volume_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    path: Mapped[str] = mapped_column(Text)  # relative to the drive root, "/" separated


class BrowseRequest(Base):
    """The web UI asks the agent for the sub-folders of a folder (a small mailbox)."""

    __tablename__ = "browse_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    path: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|done|failed
    result: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of folder names
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    volume: Mapped[Volume] = relationship()


class DeleteItem(Base):
    """One duplicate copy the user chose to remove.

    Life cycle (the agent does the file work, the server only records it):
      pending -> in_progress -> trashed            (moved into the drive's DupFinder trash)
                             -> recycled           (no trash folder possible: Windows Recycle Bin)
                             -> failed / missing   (not touched / already gone)
      pending -> cancelled                         (user changed their mind)
      trashed -> restore_pending -> restored       (moved back)
      trashed -> purge_pending   -> purged         (trash emptied, permanently deleted)

    `trash_path` is written *before* the agent moves the file, so if the drive is unplugged
    half-way the agent can tell on reconnect whether the move happened.
    """

    __tablename__ = "delete_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch: Mapped[str] = mapped_column(String(36), index=True)
    volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"), index=True)
    path: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    mtime: Mapped[float] = mapped_column(Float)
    full_hash: Mapped[str] = mapped_column(String(64))
    keep_volume_id: Mapped[int] = mapped_column(ForeignKey("volumes.id", ondelete="CASCADE"))
    keep_path: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    trash_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the kept copy is on another PC, that PC's agent re-checks it and records the result.
    keep_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    keep_verify_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    volume: Mapped[Volume] = relationship(foreign_keys=[volume_id])
    keep_volume: Mapped[Volume] = relationship(foreign_keys=[keep_volume_id])


class Agent(Base):
    """Last time each agent (one per PC) asked the server for work."""

    __tablename__ = "agents"

    host: Mapped[str] = mapped_column(String(200), primary_key=True)
    last_poll_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentKey(Base):
    """A token given to one PC when it joined with a pairing code. Can be revoked."""

    __tablename__ = "agent_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))  # the PC's name
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256 hex
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PairingCode(Base):
    """Short-lived, single-use code shown in the web UI to add another PC."""

    __tablename__ = "pairing_codes"

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
