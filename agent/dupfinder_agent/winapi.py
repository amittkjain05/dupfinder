# SPDX-License-Identifier: Apache-2.0
"""Small Windows API helpers (ctypes, no extra dependencies).

On other operating systems these functions return empty results so the rest of the agent
(and the test suite) still works; use `dupfinder-agent scan --path` there.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import string
from dataclasses import dataclass

IS_WINDOWS = os.name == "nt"

DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3

# STORAGE_BUS_TYPE values that mean "external / portable"
BUS_USB = 0x07
BUS_SD = 0x0C
BUS_MMC = 0x0D
PORTABLE_BUSES = {BUS_USB, BUS_SD, BUS_MMC}

IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
FILE_SHARE_READ_WRITE = 0x1 | 0x2
OPEN_EXISTING = 3
FILE_ATTRIBUTE_HIDDEN = 0x2
SEM_FAILCRITICALERRORS = 0x0001
FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400


@dataclass
class DriveInfo:
    letter: str  # "E:"
    root: str  # "E:\\"
    drive_type: int
    bus_type: int | None
    label: str
    serial: str  # "1A2B-3C4D"
    filesystem: str
    total_bytes: int | None

    @property
    def is_portable(self) -> bool:
        return self.drive_type == DRIVE_REMOVABLE or (self.bus_type in PORTABLE_BUSES)


if IS_WINDOWS:  # pragma: no cover - exercised on Windows only
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _k32.GetLogicalDrives.restype = wintypes.DWORD
    _k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _k32.GetDriveTypeW.restype = wintypes.UINT
    _k32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    _k32.GetVolumeInformationW.restype = wintypes.BOOL
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _k32.DeviceIoControl.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _k32.SetErrorMode.argtypes = [wintypes.UINT]
    _k32.SetErrorMode.restype = wintypes.UINT
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    # Don't pop up "insert a disk" dialogs for empty card readers.
    _k32.SetErrorMode(SEM_FAILCRITICALERRORS)

    class _StoragePropertyQuery(ctypes.Structure):
        _fields_ = [
            ("PropertyId", ctypes.c_int),  # StorageDeviceProperty = 0
            ("QueryType", ctypes.c_int),  # PropertyStandardQuery = 0
            ("AdditionalParameters", ctypes.c_ubyte * 1),
        ]

    class _StorageDeviceDescriptor(ctypes.Structure):
        _fields_ = [
            ("Version", wintypes.DWORD),
            ("Size", wintypes.DWORD),
            ("DeviceType", ctypes.c_ubyte),
            ("DeviceTypeModifier", ctypes.c_ubyte),
            ("RemovableMedia", ctypes.c_ubyte),
            ("CommandQueueing", ctypes.c_ubyte),
            ("VendorIdOffset", wintypes.DWORD),
            ("ProductIdOffset", wintypes.DWORD),
            ("ProductRevisionOffset", wintypes.DWORD),
            ("SerialNumberOffset", wintypes.DWORD),
            ("BusType", ctypes.c_int),
            ("RawPropertiesLength", wintypes.DWORD),
            ("RawDeviceProperties", ctypes.c_ubyte * 1),
        ]

    def _bus_type(letter: str) -> int | None:
        handle = _k32.CreateFileW(f"\\\\.\\{letter}", 0, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None)
        if handle in (None, INVALID_HANDLE_VALUE):
            return None
        try:
            query = _StoragePropertyQuery(0, 0)
            buf = ctypes.create_string_buffer(1024)
            returned = wintypes.DWORD(0)
            ok = _k32.DeviceIoControl(
                handle,
                IOCTL_STORAGE_QUERY_PROPERTY,
                ctypes.byref(query),
                ctypes.sizeof(query),
                buf,
                ctypes.sizeof(buf),
                ctypes.byref(returned),
                None,
            )
            if not ok:
                return None
            desc = _StorageDeviceDescriptor.from_buffer_copy(buf)
            return int(desc.BusType)
        finally:
            _k32.CloseHandle(handle)

    def _volume_info(root: str) -> tuple[str, str, str] | None:
        label = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        serial = wintypes.DWORD(0)
        ok = _k32.GetVolumeInformationW(root, label, 261, ctypes.byref(serial), None, None, fs, 261)
        if not ok:
            return None  # e.g. empty card reader
        s = serial.value
        return label.value, f"{s >> 16:04X}-{s & 0xFFFF:04X}", fs.value

    def list_drives() -> list[DriveInfo]:
        mask = _k32.GetLogicalDrives()
        drives = []
        for i, ch in enumerate(string.ascii_uppercase):
            if not mask & (1 << i):
                continue
            letter, root = f"{ch}:", f"{ch}:\\"
            dtype = _k32.GetDriveTypeW(root)
            if dtype not in (DRIVE_REMOVABLE, DRIVE_FIXED):
                continue  # skip network, CD-ROM, RAM disks
            info = _volume_info(root)
            if info is None:
                continue
            try:
                total = shutil.disk_usage(root).total
            except OSError:
                total = None
            drives.append(DriveInfo(letter, root, dtype, _bus_type(letter), info[0], info[1], info[2], total))
        return drives

    def hide(path: str) -> None:
        _k32.SetFileAttributesW(path, FILE_ATTRIBUTE_HIDDEN)

    # ---- Recycle Bin (SHFileOperationW with FOF_ALLOWUNDO) ----
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _FIELDS = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),  # double-NUL-terminated list of paths
        ("pTo", ctypes.c_void_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]
    if ctypes.sizeof(ctypes.c_void_p) == 4:  # 32-bit Windows packs this struct to 1 byte

        class _SHFILEOPSTRUCTW(ctypes.Structure):
            _pack_ = 1
            _fields_ = _FIELDS
    else:

        class _SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = _FIELDS

    _shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
    _shell32.SHFileOperationW.restype = ctypes.c_int

    def recycle_bin_available(path: str) -> bool:
        """Windows keeps a Recycle Bin on fixed disks (incl. USB hard drives), not on USB sticks/SD cards.

        On drives without one, "recycling" silently deletes permanently, so we never try it there.
        """
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        return _k32.GetDriveTypeW(root) == DRIVE_FIXED

    def recycle(path: str) -> None:
        """Move one file to the Recycle Bin, without any dialog. Raises OSError on failure."""
        full = os.path.abspath(path)
        if not recycle_bin_available(full):
            raise OSError(f"{full[:3]} has no Recycle Bin")
        buf = ctypes.create_unicode_buffer(full + "\0")  # + the buffer's own NUL = double NUL
        op = _SHFILEOPSTRUCTW()
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.addressof(buf)
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        result = _shell32.SHFileOperationW(ctypes.byref(op))
        if result != 0 or op.fAnyOperationsAborted:
            raise OSError(f"Moving to the Recycle Bin failed (code {result:#x})")
        if os.path.exists(full):
            raise OSError("The file is still there after moving it to the Recycle Bin")

else:

    def list_drives() -> list[DriveInfo]:
        return []

    def hide(path: str) -> None:
        return None

    def recycle_bin_available(path: str) -> bool:
        return False

    def recycle(path: str) -> None:
        raise OSError("The Recycle Bin is only available on Windows")


def portable_drives() -> list[DriveInfo]:
    return [d for d in list_drives() if d.is_portable]


def drive_for_letter(letter: str) -> DriveInfo | None:
    letter = letter.upper().rstrip(":\\/") + ":"
    return next((d for d in list_drives() if d.letter == letter), None)
