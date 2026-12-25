"""Кодировка идентификаторов свойств VHAL и стандартные свойства AOSP.

Значения сверены 06.12.2026 с AOSP platform/hardware/interfaces, ветка main,
automotive/vehicle/aidl_property/android/hardware/automotive/vehicle/
(VehiclePropertyType.aidl, VehicleArea.aidl, VehiclePropertyGroup.aidl,
VehicleProperty.aidl, VehicleGear.aidl, VehicleIgnitionState.aidl).
Закрытые свойства GAC-Toyota (группа VENDOR) здесь не перечисляются: их находит
анализатор OEM-сервисов на Фазе 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum

TYPE_MASK = 0x00FF0000
AREA_MASK = 0x0F000000
GROUP_MASK = 0xF0000000


class VhalValueType(StrEnum):
    STRING = "STRING"
    BOOLEAN = "BOOLEAN"
    INT32 = "INT32"
    INT32_VEC = "INT32_VEC"
    INT64 = "INT64"
    INT64_VEC = "INT64_VEC"
    FLOAT = "FLOAT"
    FLOAT_VEC = "FLOAT_VEC"
    BYTES = "BYTES"
    MIXED = "MIXED"


class VhalArea(StrEnum):
    GLOBAL = "GLOBAL"
    WINDOW = "WINDOW"
    MIRROR = "MIRROR"
    SEAT = "SEAT"
    DOOR = "DOOR"
    WHEEL = "WHEEL"
    VENDOR = "VENDOR"


class VhalGroup(StrEnum):
    SYSTEM = "SYSTEM"
    VENDOR = "VENDOR"
    BACKPORTED = "BACKPORTED"


_TYPE_BITS = {
    0x00100000: VhalValueType.STRING,
    0x00200000: VhalValueType.BOOLEAN,
    0x00400000: VhalValueType.INT32,
    0x00410000: VhalValueType.INT32_VEC,
    0x00500000: VhalValueType.INT64,
    0x00510000: VhalValueType.INT64_VEC,
    0x00600000: VhalValueType.FLOAT,
    0x00610000: VhalValueType.FLOAT_VEC,
    0x00700000: VhalValueType.BYTES,
    0x00E00000: VhalValueType.MIXED,
}
_AREA_BITS = {
    0x01000000: VhalArea.GLOBAL,
    0x03000000: VhalArea.WINDOW,
    0x04000000: VhalArea.MIRROR,
    0x05000000: VhalArea.SEAT,
    0x06000000: VhalArea.DOOR,
    0x07000000: VhalArea.WHEEL,
    0x08000000: VhalArea.VENDOR,
}
_GROUP_BITS = {
    0x10000000: VhalGroup.SYSTEM,
    0x20000000: VhalGroup.VENDOR,
    0x30000000: VhalGroup.BACKPORTED,
}


@dataclass(frozen=True, slots=True)
class DecodedPropId:
    group: VhalGroup
    area: VhalArea
    value_type: VhalValueType


def decode_prop_id(prop_id: int) -> DecodedPropId:
    if not 0 <= prop_id <= 0xFFFFFFFF:
        raise ValueError(f"id свойства VHAL вне диапазона uint32: {prop_id}")
    try:
        return DecodedPropId(
            group=_GROUP_BITS[prop_id & GROUP_MASK],
            area=_AREA_BITS[prop_id & AREA_MASK],
            value_type=_TYPE_BITS[prop_id & TYPE_MASK],
        )
    except KeyError as exc:
        raise ValueError(f"неизвестные биты в id свойства VHAL 0x{prop_id:08X}") from exc


class StandardProperty(IntEnum):
    INFO_VIN = 0x11100100
    PERF_VEHICLE_SPEED = 0x11600207
    GEAR_SELECTION = 0x11400400
    PARKING_BRAKE_ON = 0x11200402
    NIGHT_MODE = 0x11200407
    IGNITION_STATE = 0x11400409
    EV_BATTERY_LEVEL = 0x11600309
    ENV_OUTSIDE_TEMPERATURE = 0x11600703
    HVAC_FAN_SPEED = 0x15400500
    HVAC_TEMPERATURE_SET = 0x15600503
    HVAC_DEFROSTER = 0x13200504
    HVAC_AC_ON = 0x15200505
    HVAC_RECIRC_ON = 0x15200508
    HVAC_SEAT_TEMPERATURE = 0x1540050B
    HVAC_STEERING_WHEEL_HEAT = 0x1140050D
    HVAC_POWER_ON = 0x15200510
    WINDOW_POS = 0x13400BC0
    CABIN_LIGHTS_SWITCH = 0x11400F02


class VehicleGear(IntEnum):
    UNKNOWN = 0x0000
    NEUTRAL = 0x0001
    REVERSE = 0x0002
    PARK = 0x0004
    DRIVE = 0x0008


class IgnitionState(IntEnum):
    UNDEFINED = 0
    LOCK = 1
    OFF = 2
    ACC = 3
    ON = 4
    START = 5
