"""Питание ноутбука и напряжение бортсети.

Windows: GetSystemPowerStatus (заряд и сеть) и SetThreadExecutionState (запрет сна на
время работы с восстановлением прежнего режима). Linux: /sys/class/power_supply.
Запись в машину разрешена при заряде ноутбука от 50 % или от сети.

Напряжение ATRV поправляется на --voltage-offset (сверка с мультиметром) не больше
чем на 0,5 В, и поправка не выводит из красной зоны: если сырое значение ниже 12,0 В,
работа блокируется при любой поправке.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.contracts.vehicle_profile import (
    READY_EXPECTED_VOLTAGE_V,
    RED_BELOW_VOLTAGE_V,
    VoltageZone,
    voltage_zone,
)
from bz3x_studio.obd.transport import ObdError

MIN_LAPTOP_PERCENT = 50
MAX_VOLTAGE_OFFSET_V = 0.5
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


@dataclass(frozen=True, slots=True)
class LaptopPower:
    percent: int | None
    on_ac: bool | None

    @property
    def write_allowed(self) -> bool:
        return bool(self.on_ac) or (self.percent is not None and self.percent >= MIN_LAPTOP_PERCENT)

    def text(self) -> str:
        charge = f"{self.percent} %" if self.percent is not None else "заряд неизвестен"
        source = {True: "от сети", False: "от батареи", None: "источник неизвестен"}[self.on_ac]
        return f"ноутбук: {charge}, {source}"


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = (
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    )


def laptop_power() -> LaptopPower:
    if sys.platform == "win32":
        status = _SystemPowerStatus()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return LaptopPower(None, None)
        percent = None if status.BatteryLifePercent == 255 else int(status.BatteryLifePercent)
        on_ac = {0: False, 1: True}.get(int(status.ACLineStatus))
        # BatteryFlag 128: батареи нет (настольный ПК) — питание только от сети.
        if status.BatteryFlag == 128:
            return LaptopPower(None, True)
        return LaptopPower(percent, on_ac)
    return _linux_power(Path("/sys/class/power_supply"))


def _linux_power(root: Path) -> LaptopPower:
    percent: int | None = None
    on_ac: bool | None = None
    if not root.is_dir():
        return LaptopPower(None, None)
    for supply in sorted(root.iterdir()):
        kind = _read(supply / "type")
        if kind == "Battery" and percent is None:
            value = _read(supply / "capacity")
            percent = int(value) if value and value.isdigit() else None
        elif kind == "Mains":
            on_ac = _read(supply / "online") == "1"
    return LaptopPower(percent, on_ac)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return None


def restore_state(previous: int) -> int:
    """Что вернуть в SetThreadExecutionState после работы.

    Прежнее состояние без ES_CONTINUOUS нельзя передавать как есть: такой вызов только
    сбрасывает таймер простоя один раз, а наш постоянный запрет сна остаётся до конца
    процесса. Поэтому возвращается ES_CONTINUOUS с прежними постоянными флагами или без них.
    """
    previous &= 0xFFFFFFFF
    if previous & ES_CONTINUOUS:
        return ES_CONTINUOUS | (previous & (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED))
    return ES_CONTINUOUS


@contextmanager
def keep_awake() -> Iterator[bool]:
    """Запрет сна Windows на время работы; после выхода прежний режим. True: запрет включён."""
    if sys.platform != "win32":
        yield False
        return
    function = ctypes.windll.kernel32.SetThreadExecutionState
    # EXECUTION_STATE — беззнаковое 32-битное: без этого ES_CONTINUOUS читается как минус.
    function.restype = ctypes.c_uint32
    function.argtypes = [ctypes.c_uint32]
    previous = int(function(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED))
    try:
        yield previous != 0
    finally:
        function(restore_state(previous))


@dataclass(frozen=True, slots=True)
class VoltageReading:
    raw_v: float
    offset_v: float
    zone: VoltageZone

    @property
    def volts(self) -> float:
        return round(self.raw_v + self.offset_v, 2)

    @property
    def write_allowed(self) -> bool:
        return self.zone == "green"

    def text(self) -> str:
        word = {"green": "зелёная", "yellow": "жёлтая", "red": "красная"}[self.zone]
        shown = f"{self.volts:.2f} В"
        if self.offset_v:
            shown += f" (ATRV {self.raw_v:.2f} В, поправка {self.offset_v:+.2f} В)"
        hint = {
            "green": "запись разрешена",
            "yellow": "только чтение: включите READY (селектор P, тормоз), DC-DC поднимет "
            "напряжение до 13,5–14,5 В",
            "red": "работа с машиной заблокирована: проверьте АКБ 12 В и генерацию DC-DC",
        }[self.zone]
        note = ""
        if self.zone == "green" and self.volts < READY_EXPECTED_VOLTAGE_V:
            note = "; ниже 13,0 В: READY, похоже, не включён"
        return f"бортсеть {shown}, зона {word}: {hint}{note}"


def check_offset(offset_v: float) -> float:
    if abs(offset_v) > MAX_VOLTAGE_OFFSET_V:
        raise ObdError(
            f"поправка напряжения {offset_v:+.2f} В больше допустимых ±{MAX_VOLTAGE_OFFSET_V} В"
        )
    return offset_v


def classify_voltage(raw_v: float, offset_v: float) -> VoltageReading:
    offset = check_offset(offset_v)
    adjusted = raw_v + offset
    zone = voltage_zone(adjusted)
    if raw_v < RED_BELOW_VOLTAGE_V:
        # Поправка не обходит нижний порог: сырое значение ниже 12,0 В всегда красное.
        zone = "red"
    return VoltageReading(raw_v, offset, zone)
