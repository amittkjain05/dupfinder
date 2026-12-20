# SPDX-License-Identifier: Apache-2.0
"""Duplicate detection and queries.

Files are compared in three steps (the agent does the hashing):
  1. size            - files with a unique size can't have a duplicate
  2. partial hash    - BLAKE3 of the first + last 64 KB (files <= 128 KB are hashed whole)
  3. full hash       - BLAKE3 of the whole file, only for files whose size + partial hash match

A group is *confirmed* when every member has the same full hash. If some member can't be
fully hashed yet (its USB drive is unplugged), the bucket is stored as an *unconfirmed*
group until that drive is scanned again.
"""

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.orm import Session

from .models import DuplicateGroup, DuplicateMember, File, Volume, utcnow

SCOPES = {
    "all": "All duplicates",
    "pc_usb": "On the PC and a USB drive",
    "usb_usb": "On two or more USB drives",
    "cross": "On two or more drives",
    "cross_pc": "On two or more PCs",
    "within": "Within a single drive",
}


@dataclass
class _Candidate:
    file_id: int
    volume_id: int
    kind: str
    host: str | None
    size: int
    partial_hash: str
    full_hash: str | None


def _bucket_query():
    bucket = (
        select(File.size, File.partial_hash)
        .where(File.partial_hash.isnot(None))
        .group_by(File.size, File.partial_hash)
        .having(func.count() > 1)
        .subquery()
    )
    return bucket


def files_needing_full_hash(session: Session, volume_id: int) -> list[File]:
    """Files on this volume that share size + partial hash with another file but lack a full hash."""
    bucket = _bucket_query()
    stmt = (
        select(File)
        .join(bucket, and_(File.size == bucket.c.size, File.partial_hash == bucket.c.partial_hash))
        .where(File.volume_id == volume_id, File.full_hash.is_(None))
        .order_by(File.path)
    )
    return list(session.scalars(stmt))


def peer_files_needing_full_hash(session: Session, volume_id: int) -> list[tuple[File, Volume]]:
    """Files on *other* drives that might duplicate a file on this drive but lack a full hash.

    The agent hashes the ones it can still reach (e.g. PC folders, other connected USB drives).
    """
    mine = (
        select(File.size, File.partial_hash)
        .where(File.volume_id == volume_id, File.partial_hash.isnot(None))
        .distinct()
        .subquery()
    )
    stmt = (
        select(File, Volume)
        .join(Volume, Volume.id == File.volume_id)
        .join(mine, and_(File.size == mine.c.size, File.partial_hash == mine.c.partial_hash))
        .where(File.volume_id != volume_id, File.full_hash.is_(None))
        .order_by(Volume.id, File.path)
    )
    return [(f, v) for f, v in session.execute(stmt).all()]


def rebuild_groups(session: Session) -> dict[str, int]:
    """Recompute duplicate groups from the files table. Keeps first_seen_at for existing groups."""
    bucket = _bucket_query()
    rows = session.execute(
        select(
            File.id, File.volume_id, Volume.kind, Volume.host, File.size, File.partial_hash, File.full_hash
        )
        .join(Volume, Volume.id == File.volume_id)
        .join(bucket, and_(File.size == bucket.c.size, File.partial_hash == bucket.c.partial_hash))
    ).all()

    buckets: dict[tuple[int, str], list[_Candidate]] = defaultdict(list)
    for r in rows:
        buckets[(r.size, r.partial_hash)].append(_Candidate(*r))

    wanted: dict[str, tuple[bool, list[_Candidate]]] = {}
    for (size, partial), members in buckets.items():
        by_full: dict[str, list[_Candidate]] = defaultdict(list)
        unhashed = []
        for m in members:
            if m.full_hash:
                by_full[m.full_hash].append(m)
            else:
                unhashed.append(m)
        for full, same in by_full.items():
            if len(same) > 1:
                wanted[f"full:{full}"] = (True, same)
        if unhashed:
            wanted[f"partial:{size}:{partial}"] = (False, members)

    # Bulk statements only: a per-group round trip took minutes on large PCs (agent timeouts).
    existing = dict(session.execute(select(DuplicateGroup.key, DuplicateGroup.id)).all())
    now = utcnow()

    stale_ids = [gid for key, gid in existing.items() if key not in wanted]
    session.execute(delete(DuplicateMember))  # re-inserted below
    for chunk in _chunks(stale_ids):
        session.execute(delete(DuplicateGroup).where(DuplicateGroup.id.in_(chunk)))

    updates, inserts, members_by_key = [], [], {}
    for key, (confirmed, members) in wanted.items():
        removable = {m.volume_id for m in members if m.kind == "removable"}
        size = members[0].size
        values = {
            "confirmed": confirmed,
            "size": size,
            "file_count": len(members),
            "volume_count": len({m.volume_id for m in members}),
            "removable_volume_count": len(removable),
            "has_removable": bool(removable),
            "has_fixed": any(m.kind == "fixed" for m in members),
            "host_count": len({m.host or "" for m in members}),
            "wasted_bytes": size * (len(members) - 1) if confirmed else 0,
            "updated_at": now,
        }
        members_by_key[key] = members
        if key in existing:
            updates.append({"id": existing[key], **values})
        else:
            inserts.append({"key": key, "first_seen_at": now, **values})

    for chunk in _chunks(updates):
        session.execute(update(DuplicateGroup), chunk)  # bulk UPDATE by primary key
    ids = {key: existing[key] for key in wanted if key in existing}
    for chunk in _chunks(inserts):
        rows = session.execute(
            insert(DuplicateGroup).returning(DuplicateGroup.key, DuplicateGroup.id), chunk
        ).all()
        ids.update(dict(rows))
    member_rows = [
        {"group_id": ids[key], "file_id": m.file_id}
        for key, members in members_by_key.items()
        for m in members
    ]
    for chunk in _chunks(member_rows, 5000):
        session.execute(insert(DuplicateMember), chunk)

    session.commit()
    return {"groups": len(wanted), "new_groups": len(inserts), "removed_groups": len(stale_ids)}


def _chunks(items: list, size: int = 2000):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def group_query(scope: str = "all", volume_uuid: str | None = None, confirmed: bool = True):
    stmt = select(DuplicateGroup).where(DuplicateGroup.confirmed.is_(confirmed))
    if scope == "pc_usb":
        stmt = stmt.where(DuplicateGroup.has_fixed.is_(True), DuplicateGroup.has_removable.is_(True))
    elif scope == "usb_usb":
        stmt = stmt.where(DuplicateGroup.removable_volume_count >= 2)
    elif scope == "cross":
        stmt = stmt.where(DuplicateGroup.volume_count >= 2)
    elif scope == "cross_pc":
        stmt = stmt.where(DuplicateGroup.host_count >= 2)
    elif scope == "within":
        stmt = stmt.where(DuplicateGroup.volume_count == 1)
    if volume_uuid:
        sub = (
            select(DuplicateMember.group_id)
            .join(File, File.id == DuplicateMember.file_id)
            .join(Volume, Volume.id == File.volume_id)
            .where(Volume.uuid == volume_uuid)
        )
        stmt = stmt.where(DuplicateGroup.id.in_(sub))
    return stmt.order_by(DuplicateGroup.wasted_bytes.desc(), DuplicateGroup.size.desc())


def display_path(volume: Volume, rel_path: str) -> str:
    """Full path using the drive's last known mount point (e.g. 'E:\\Photos\\a.jpg')."""
    mount = volume.mount_point or ""
    if len(mount) >= 2 and mount[1] == ":":  # Windows drive
        return mount.rstrip("\\/") + "\\" + rel_path.replace("/", "\\")
    if mount:
        return mount.rstrip("/") + "/" + rel_path
    return rel_path


def stats(session: Session) -> dict[str, int]:
    confirmed = DuplicateGroup.confirmed.is_(True)
    return {
        "volumes": session.scalar(select(func.count()).select_from(Volume)) or 0,
        "files": session.scalar(select(func.count()).select_from(File)) or 0,
        "groups": session.scalar(select(func.count()).where(confirmed)) or 0,
        "duplicate_files": session.scalar(
            select(func.coalesce(func.sum(DuplicateGroup.file_count), 0)).where(confirmed)
        )
        or 0,
        "wasted_bytes": session.scalar(
            select(func.coalesce(func.sum(DuplicateGroup.wasted_bytes), 0)).where(confirmed)
        )
        or 0,
        "pc_usb_groups": session.scalar(
            select(func.count()).where(
                confirmed, DuplicateGroup.has_fixed.is_(True), DuplicateGroup.has_removable.is_(True)
            )
        )
        or 0,
        "unconfirmed_groups": session.scalar(select(func.count()).where(DuplicateGroup.confirmed.is_(False)))
        or 0,
    }
