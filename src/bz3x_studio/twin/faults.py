"""Искусственные сбои двойника (раздел 1.3 ТЗ, правило Production-Parity).

Все сбои вносятся без root: командами shell, консолью эмулятора или со стороны
ноутбука. Синтаксис сверен с AOSP (main) 06.12.2026: ActivityManagerShellCommand
(«crash [--user <USER_ID>] <PACKAGE|PID>»), ThermalManagerService («override-status
STATUS», «reset»), CarShellCommand («inject-vhal-event <property> [area] data»).
Напряжения 12 В у эмулятора нет: сбой low-voltage пишет значение в файл, который
читает имитатор источника напряжения (этап 2).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from bz3x_studio.contracts.vhal import StandardProperty, VehicleGear

BLACKHOLE_PORT = 18080
# 10.0.2.2: адрес ноутбука изнутри эмулятора.
HOST_FROM_EMULATOR = "10.0.2.2"
FILL_FILE = "/data/local/tmp/bz3x_fill"


class FaultChannel(StrEnum):
    SHELL = "shell"
    VHAL = "vhal"
    HOST = "host"


@dataclass(frozen=True, slots=True)
class Fault:
    name: str
    description: str
    channel: FaultChannel
    on: tuple[tuple[str, ...], ...]
    off: tuple[tuple[str, ...], ...]


def _vhal(prop: StandardProperty, value: str) -> tuple[str, ...]:
    return ("cmd", "car_service", "inject-vhal-event", f"0x{int(prop):08X}", value)


FAULTS: dict[str, Fault] = {
    fault.name: fault
    for fault in (
        Fault(
            "thermal-severe",
            "Перегрев SoC: статус THROTTLING_SEVERE, ожидается 30 FPS",
            FaultChannel.SHELL,
            on=(("cmd", "thermalservice", "override-status", "3"),),
            off=(("cmd", "thermalservice", "reset"),),
        ),
        Fault(
            "thermal-critical",
            "Критический перегрев SoC: статус THROTTLING_CRITICAL",
            FaultChannel.SHELL,
            on=(("cmd", "thermalservice", "override-status", "4"),),
            off=(("cmd", "thermalservice", "reset"),),
        ),
        Fault(
            "network-dead",
            "Wi-Fi подключён, трафик не идёт (туннель): прокси-«чёрная дыра»",
            FaultChannel.SHELL,
            on=(
                (
                    "settings",
                    "put",
                    "global",
                    "http_proxy",
                    f"{HOST_FROM_EMULATOR}:{BLACKHOLE_PORT}",
                ),
            ),
            off=(("settings", "put", "global", "http_proxy", ":0"),),
        ),
        Fault(
            "wifi-off",
            "Wi-Fi выключен",
            FaultChannel.SHELL,
            on=(("svc", "wifi", "disable"),),
            off=(("svc", "wifi", "enable"),),
        ),
        Fault(
            "crash-systemui",
            "Падение SystemUI",
            FaultChannel.SHELL,
            on=(("am", "crash", "com.android.systemui"),),
            off=(),
        ),
        Fault(
            "crash-carservice",
            "Падение CarService",
            FaultChannel.SHELL,
            on=(("am", "crash", "com.android.car"),),
            off=(),
        ),
        Fault(
            "vehicle-moving",
            "Машина едет 15 км/ч на D: опасные команды блокируются",
            FaultChannel.VHAL,
            on=(
                _vhal(StandardProperty.GEAR_SELECTION, str(int(VehicleGear.DRIVE))),
                _vhal(StandardProperty.PERF_VEHICLE_SPEED, "4.1667"),
            ),
            off=(
                _vhal(StandardProperty.PERF_VEHICLE_SPEED, "0"),
                _vhal(StandardProperty.GEAR_SELECTION, str(int(VehicleGear.PARK))),
            ),
        ),
        Fault(
            "disk-pressure",
            "Свободно меньше 5 ГиБ: установка блокируется",
            FaultChannel.SHELL,
            on=(),
            off=(("rm", "-f", FILL_FILE),),
        ),
        Fault(
            "low-voltage",
            "Бортсеть 12,5 В: запись ставится на паузу",
            FaultChannel.HOST,
            on=(),
            off=(),
        ),
        Fault(
            "adb-link-drop",
            "Обрыв связи: сервер adb двойника убит посреди операции",
            FaultChannel.HOST,
            on=(),
            off=(),
        ),
    )
}


def fill_command(free_kib: int, leave_mib: int) -> tuple[str, ...]:
    """Команда, которая занимает место так, чтобы осталось leave_mib МиБ свободными."""
    fill_mib = free_kib // 1024 - leave_mib
    if fill_mib <= 0:
        raise ValueError("свободного места уже меньше заданного остатка")
    return ("sh", "-c", f"dd if=/dev/zero of={FILL_FILE} bs=1048576 count={fill_mib}")


def parse_df_available_kib(text: str) -> int:
    """Последняя строка `df -k /data`: Filesystem 1K-blocks Used Available Use% Mounted."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    columns = lines[-1].split()
    return int(columns[3])


def simulated_voltage_file(twin_dir: Path) -> Path:
    return twin_dir / "state" / "voltage_12v.txt"


def write_simulated_voltage(twin_dir: Path, volts: float | None) -> Path:
    path = simulated_voltage_file(twin_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("" if volts is None else f"{volts:.2f}\n", encoding="utf-8")
    return path
