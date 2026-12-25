"""Разбор вывода команд машины для Фазы 0 и сторожевого таймера.

Вывод `dumpsys` отличается между Android 11 и 14 и у прошивок производителей,
поэтому разборщики ищут поля по именам, терпят лишние поля, другой порядок,
переносы строк и пустой ответ. Не нашли поле: None, а не исключение; решение
о том, можно ли без него писать в машину, принимает вызывающий код.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_ID_UID = re.compile(r"\buid=(\d+)")
_PERMISSION = re.compile(r"\b([a-z][\w.]*\.permission\.[A-Z0-9_]+)(?:: granted=(true|false))?")
_WAKEFULNESS = re.compile(r"\bmWakefulness=(\w+)")
_CPMS_STATE = re.compile(
    r"\b(ON|SHUTDOWN_PREPARE|WAIT_FOR_VHAL|WAIT_FOR_FINISH|SUSPEND|SIMULATE_SLEEP|"
    r"SHUTDOWN_CANCELLED|PRE_SHUTDOWN_PREPARE|POST_SHUTDOWN_PREPARE|HIBERNATION)\b"
)
_CPMS_LINE = re.compile(r"(?im)^.*mCurrentState.*$")
_VHAL_VALUE = re.compile(r"\bmValue=([^,}\s]+)|\bvalue[:=]\s*\[?([^,\]}\s]+)")
_VHAL_STRING = re.compile(r"\bstring:\s*([A-Z0-9]{17})\b")
_VHAL_ARRAY = re.compile(r"\b(?:int32|int64|float)Values:\s*\[([^\]]*)\]")
_DISPLAY_ID = re.compile(r"displayId (\d+)")
_DISPLAY_REAL = re.compile(r"\breal (\d+) x (\d+)")
_DISPLAY_DENSITY = re.compile(r"\bdensity (\d+) \((\d+(?:\.\d+)?) x (\d+(?:\.\d+)?)\)")
_DISPLAY_DENSITY_SHORT = re.compile(r"\bdensity (\d+)\b")
_DISPLAY_TYPE = re.compile(r",\s*type ([A-Z_]+)")
_DISPLAY_UNIQUE = re.compile(r'uniqueId "([^"]*)"')
_DISPLAY_FLAGS = re.compile(r"\bFLAG_[A-Z_]+")
_DISPLAY_OWNER = re.compile(r"owner (?:package )?([A-Za-z][\w.]*) \(uid (\d+)\)")
_ZONE_PAIR = re.compile(
    r"displayId\s*[=:]\s*(\d+)[^{}\n]*?displayType\s*[=:]\s*([A-Z_]+|\d+)", re.IGNORECASE
)
_ZONE_PAIR_REVERSED = re.compile(
    r"displayType\s*[=:]\s*([A-Z_]+|\d+)[^{}\n]*?displayId\s*[=:]\s*(\d+)", re.IGNORECASE
)
_CONFIG_LOCALES = re.compile(r"\b([a-z]{2,3})-r([A-Z]{2})\b|\bb\+([a-z]{2,3})(?:\+[A-Za-z0-9]+)*")
_RECORD_PACKAGE = re.compile(r"(?:pack|package|packageName|pkg)\s*[:=]\s*([A-Za-z][\w.]*)")

PHYSICAL_TYPES = frozenset({"INTERNAL", "EXTERNAL", "BUILT_IN", "HDMI"})
# CarOccupantZoneManager.DISPLAY_TYPE_*.
ZONE_DISPLAY_TYPES = {
    "0": "UNKNOWN",
    "1": "MAIN",
    "2": "INSTRUMENT_CLUSTER",
    "3": "HUD",
    "4": "INPUT",
    "5": "AUXILIARY",
}


def parse_uid(text: str) -> int | None:
    match = _ID_UID.search(text)
    return int(match.group(1)) if match else None


def parse_granted_permissions(text: str) -> frozenset[str] | None:
    """Разрешения из `dumpsys package com.android.shell`: выданные и без флага granted.

    Разрешения без `granted=` перечислены в разделе requested permissions: у
    платформенного пакета shell все они выдаются при сборке. Отказ (`granted=false`)
    перекрывает упоминание в requested.
    """
    if "Package [" not in text:
        return None
    granted: set[str] = set()
    denied: set[str] = set()
    for name, value in _PERMISSION.findall(text):
        if value == "false":
            denied.add(name)
        else:
            granted.add(name)
    return frozenset(granted - denied)


def parse_cmd_services(text: str) -> frozenset[str] | None:
    """`cmd -l`: по одному имени службы в строке."""
    names = {line.strip() for line in text.splitlines() if re.fullmatch(r"[\w.\-]+", line.strip())}
    return frozenset(names) if names else None


def parse_pm_commands(text: str) -> frozenset[str]:
    """Подкоманды из `pm help`: первые слова строк справки."""
    found: set[str] = set()
    for line in text.splitlines():
        match = re.match(r"^\s{1,4}([a-z][a-z\-]+)\b", line)
        if match:
            found.add(match.group(1))
    return frozenset(found)


def parse_df(text: str) -> tuple[int, int] | None:
    """`df -k /data`: (объём, свободно) в байтах. Длинное имя устройства бывает на своей строке."""
    tokens = [
        token
        for line in text.splitlines()
        if line.strip() and not line.lower().startswith("filesystem")
        for token in line.split()
    ]
    numbers: list[int] = []
    for token in tokens:
        if token.isdigit():
            numbers.append(int(token))
        elif numbers and len(numbers) >= 3:
            break
    if len(numbers) < 3:
        return None
    total_kib, _used_kib, free_kib = numbers[:3]
    if total_kib <= 0 or free_kib > total_kib:
        return None
    return total_kib * 1024, free_kib * 1024


def parse_wakefulness(text: str) -> str | None:
    match = _WAKEFULNESS.search(text)
    return match.group(1) if match else None


def parse_cpms_state(text: str) -> str | None:
    """Состояние CarPowerManagementService из строки mCurrentState."""
    for line in _CPMS_LINE.findall(text):
        match = _CPMS_STATE.search(line)
        if match:
            return match.group(1)
    return None


def parse_vhal_value(text: str) -> str | None:
    """Значение из `cmd car_service get-property-value` (Android 11: mValue=..., 14: value)."""
    if re.search(r"(?i)exception|error|not (available|supported)|permission", text):
        return None
    string = _VHAL_STRING.search(text)
    if string:
        return string.group(1)
    match = _VHAL_VALUE.search(text)
    if match is not None:
        return match.group(1) or match.group(2)
    # Android 13+: «int32Values: [4], floatValues: [], ...»: первое непустое значение.
    for array in _VHAL_ARRAY.finditer(text):
        first = array.group(1).split(",")[0].strip()
        if first:
            return first
    return None


@dataclass(frozen=True, slots=True)
class DisplayDetail:
    display_id: int
    name: str
    kind: str
    width_px: int
    height_px: int
    density_dpi: int | None
    xdpi: float | None
    ydpi: float | None
    unique_id: str | None
    flags: frozenset[str]
    owner_package: str | None

    @property
    def physical(self) -> bool:
        return self.kind in PHYSICAL_TYPES

    @property
    def diagonal_in(self) -> float | None:
        if not self.xdpi or not self.ydpi or self.xdpi < 20 or self.ydpi < 20:
            return None
        inches = math.hypot(self.width_px / self.xdpi, self.height_px / self.ydpi)
        return round(inches, 1) if 1 <= inches <= 60 else None


def parse_display_details(text: str) -> tuple[DisplayDetail, ...]:
    """Логические дисплеи из `dumpsys display`: каждый DisplayInfo{...} один раз по displayId."""
    found: dict[int, DisplayDetail] = {}
    for chunk in text.split('DisplayInfo{"')[1:]:
        body = chunk.split("}\n", 1)[0]
        ident = _DISPLAY_ID.search(body)
        real = _DISPLAY_REAL.search(body)
        if ident is None or real is None or int(ident.group(1)) in found:
            continue
        kind = _DISPLAY_TYPE.search(body)
        density = _DISPLAY_DENSITY.search(body)
        short = _DISPLAY_DENSITY_SHORT.search(body)
        unique = _DISPLAY_UNIQUE.search(body)
        owner = _DISPLAY_OWNER.search(body)
        found[int(ident.group(1))] = DisplayDetail(
            display_id=int(ident.group(1)),
            name=chunk.split('"', 1)[0],
            kind=kind.group(1) if kind else "UNKNOWN",
            width_px=int(real.group(1)),
            height_px=int(real.group(2)),
            density_dpi=int(density.group(1))
            if density
            else (int(short.group(1)) if short else None),
            xdpi=float(density.group(2)) if density else None,
            ydpi=float(density.group(3)) if density else None,
            unique_id=unique.group(1) if unique else None,
            flags=frozenset(_DISPLAY_FLAGS.findall(body)),
            owner_package=owner.group(1) if owner else None,
        )
    return tuple(found[key] for key in sorted(found))


def parse_occupant_displays(text: str) -> dict[int, str]:
    """Дисплей -> тип по CarOccupantZoneService (MAIN, INSTRUMENT_CLUSTER, ...)."""
    pairs: dict[int, str] = {}
    for display_id, kind in _ZONE_PAIR.findall(text):
        pairs.setdefault(int(display_id), ZONE_DISPLAY_TYPES.get(kind, kind.upper()))
    for kind, display_id in _ZONE_PAIR_REVERSED.findall(text):
        pairs.setdefault(int(display_id), ZONE_DISPLAY_TYPES.get(kind, kind.upper()))
    return pairs


def parse_config_locales(text: str) -> tuple[str, ...]:
    """Языки из `am get-config` (строка config: ...-ru-rRU,en-rUS-...) в виде ru-RU."""
    for line in text.splitlines():
        if not line.strip().startswith("config:"):
            continue
        locales: list[str] = []
        for language, region, bcp in _CONFIG_LOCALES.findall(line):
            tag = f"{language}-{region}" if language else bcp
            if tag and tag not in locales:
                locales.append(tag)
        return tuple(locales)
    return ()


@dataclass(frozen=True, slots=True)
class AudioFacts:
    focus_owners: tuple[str, ...]
    recording_packages: tuple[str, ...]


def parse_audio(dumpsys_audio: str) -> AudioFacts:
    """Владельцы аудиофокуса и активные записи с микрофона из `dumpsys audio`.

    Разделы начинаются заголовком без отступа («Audio Focus stack entries ...»,
    «RecordActivityMonitor ...») и идут до следующего заголовка без отступа.
    """
    focus: list[str] = []
    recording: list[str] = []
    section = ""
    for line in dumpsys_audio.splitlines():
        lowered = line.strip().lower()
        if "focus stack" in lowered:
            section = "focus"
            continue
        if "recordactivitymonitor" in lowered or "recording activity" in lowered:
            section = "record"
            continue
        if line and not line[0].isspace():
            section = ""
            continue
        target = focus if section == "focus" else recording if section == "record" else None
        if target is None:
            continue
        match = _RECORD_PACKAGE.search(line)
        if match and match.group(1) not in target:
            target.append(match.group(1))
    return AudioFacts(tuple(focus), tuple(recording))


def parse_pids(text: str) -> tuple[int, ...]:
    return tuple(int(token) for token in text.split() if token.isdigit())


def parse_role_holders(text: str) -> tuple[str, ...]:
    return tuple(
        line.strip() for line in text.splitlines() if re.fullmatch(r"[A-Za-z][\w.]+", line.strip())
    )
