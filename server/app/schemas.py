# SPDX-License-Identifier: Apache-2.0
"""Request/response models for the agent <-> server API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class VolumeIn(BaseModel):
    uuid: str = Field(min_length=8, max_length=36)
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["fixed", "removable"]
    serial: str | None = None
    label: str | None = None
    host: str | None = None
    total_bytes: int | None = None
    mount_point: str | None = None


class VolumeOut(BaseModel):
    uuid: str
    name: str
    kind: str
    serial: str | None
    label: str | None
    host: str | None
    total_bytes: int | None
    mount_point: str | None
    last_seen_at: datetime | None
    last_scan_at: datetime | None
    online: bool = False
    is_new: bool = False


class VolumeRename(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class MountedVolume(BaseModel):
    uuid: str
    mount_point: str


class Heartbeat(BaseModel):
    host: str
    mounted: list[MountedVolume] = []


class ScanStart(BaseModel):
    volume_uuid: str
    roots: list[str] = Field(default_factory=lambda: [""])  # "" = whole volume


class ScanStarted(BaseModel):
    scan_id: int


class FileMeta(BaseModel):
    path: str
    size: int = Field(ge=0)
    mtime: float


class FileBatch(BaseModel):
    files: list[FileMeta]


class NeedHashes(BaseModel):
    paths: list[str]


class PeerFile(BaseModel):
    volume_uuid: str
    volume_kind: str
    volume_host: str | None = None
    mount_point: str | None
    path: str
    size: int
    mtime: float


class FileHash(BaseModel):
    path: str
    partial_hash: str | None = None
    full_hash: str | None = None


class HashBatch(BaseModel):
    hashes: list[FileHash]


class ScanFinish(BaseModel):
    errors: int = 0


class ScanSummary(BaseModel):
    scan_id: int
    files_seen: int
    files_removed: int
    groups: int
    new_groups: int
    groups_on_this_volume: int


class MemberOut(BaseModel):
    file_id: int
    volume_uuid: str
    volume_name: str
    volume_kind: str
    host: str | None = None
    path: str
    display_path: str
    mtime: float
    # Set when this copy is already marked for deletion ("pending" / "in_progress").
    marked: str | None = None
    marked_message: str | None = None


class GroupOut(BaseModel):
    id: int
    confirmed: bool
    size: int
    file_count: int
    volume_count: int
    wasted_bytes: int
    first_seen_at: datetime
    members: list[MemberOut]


class ScanRequestOut(BaseModel):
    id: int
    volume_uuid: str
    volume_name: str
    status: str
    created_at: datetime


class ScanRequestUpdate(BaseModel):
    status: Literal["running", "done", "failed", "cancelled"]
    message: str | None = None


class RootsIn(BaseModel):
    roots: list[str]


class BrowseIn(BaseModel):
    path: str = ""


class BrowseResult(BaseModel):
    folders: list[str] | None = None
    error: str | None = None


class DeleteItemUpdate(BaseModel):
    status: Literal[
        "in_progress", "pending", "trashed", "recycled", "failed", "missing", "restored", "purged"
    ]
    trash_path: str | None = None
    message: str | None = None
    partial_hash: str | None = None
