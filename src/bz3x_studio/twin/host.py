"""Проверка ноутбука перед запуском двойника: память, место на диске, ускорение.

Эмулятор AAOS без аппаратной виртуализации не запускается: на Windows нужна
«Платформа низкоуровневой оболочки Windows» (WHPX) или драйвер AEHD и включённый
в BIOS VT-x/AMD-V, на Linux доступ к /dev/kvm, на macOS ничего ставить не нужно.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.contracts.vehicle_profile import LAPTOP_MIN_FREE_BYTES
from bz3x_studio.twin.catalog import SdkPackage
from bz3x_studio.twin.profile import TwinProfile
from bz3x_studio.twin.render import adb_binary, emulator_binary
from bz3x_studio.twin.sdk import is_installed

HOST_RESERVE_BYTES = 6 * 1024**3  # система ноутбука и программа оператора рядом с эмулятором


def total_memory_bytes() -> int | None:
    if sys.platform == "win32":

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullTotalPhys)
        return None
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return None


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    check_id: str
    ok: bool
    detail: str


def _gib(value: int) -> str:
    return f"{value / 1024**3:.1f} ГиБ"


def run_doctor(
    profile: TwinProfile, image: SdkPackage, sdk_root: Path, twin_home: Path
) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    memory = total_memory_bytes()
    need_memory = profile.ram_mb * 1024**2 + HOST_RESERVE_BYTES
    checks.append(
        DoctorCheck(
            "memory",
            memory is not None and memory >= need_memory,
            f"есть {_gib(memory) if memory else 'неизвестно'}, нужно не меньше {_gib(need_memory)}",
        )
    )
    probe = twin_home if twin_home.exists() else twin_home.anchor or Path.cwd()
    free = shutil.disk_usage(probe).free
    checks.append(
        DoctorCheck(
            "disk",
            free >= LAPTOP_MIN_FREE_BYTES,
            f"свободно {_gib(free)} на диске {probe}, нужно {_gib(LAPTOP_MIN_FREE_BYTES)}",
        )
    )
    for check_id, path in (("adb", adb_binary(sdk_root)), ("emulator", emulator_binary(sdk_root))):
        checks.append(
            DoctorCheck(check_id, path.is_file(), str(path) if path.is_file() else f"нет {path}")
        )
    checks.append(
        DoctorCheck(
            "system_image",
            is_installed(sdk_root, image),
            f"{image.sdk_path} r{image.revision}",
        )
    )
    emulator = emulator_binary(sdk_root)
    if emulator.is_file():
        result = subprocess.run(  # noqa: S603 (свой бинарник из SDK двойника)
            [str(emulator), "-accel-check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        lines = [line.strip() for line in (result.stdout + result.stderr).splitlines()]
        detail = " | ".join(line for line in lines if line) or f"код {result.returncode}"
        checks.append(DoctorCheck("acceleration", result.returncode == 0, detail))
    else:
        checks.append(DoctorCheck("acceleration", False, "нечем проверить: нет эмулятора"))
    return checks
