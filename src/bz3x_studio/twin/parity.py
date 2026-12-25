"""Проверка режима Production-Parity на запущенном двойнике.

Разбор вывода команд отделён от их запуска, поэтому разборщики проверяются
тестами на записанных образцах вывода без эмулятора.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bz3x_studio.twin.profile import ParityMode, TwinProfile

SHELL_UID = 2000
AAOS_DEFAULT_DRIVER_ID = 10

# Имя может содержать двоеточие («Гость: 2»): берётся всё до «:флаги}» в той же строке.
_USERINFO = re.compile(r"UserInfo\{(\d+):([^}\n]*?):([0-9a-fA-F]+)\}(\s+running)?")
_CREATED = re.compile(r"created user id (\d+)")
_WM_SIZE = re.compile(r"Physical size:\s*(\d+)x(\d+)")
_WM_DENSITY = re.compile(r"Physical density:\s*(\d+)")
_DISPLAY_ID = re.compile(r"displayId (\d+)")
_DISPLAY_REAL = re.compile(r"\breal (\d+) x (\d+)")
_DISPLAY_DENSITY = re.compile(r"\bdensity (\d+) \(")
_DISPLAY_TYPE = re.compile(r", type ([A-Z_]+)")
PHYSICAL_DISPLAY_TYPES = frozenset({"INTERNAL", "EXTERNAL"})

# Пробы parity: команда adb shell. {driver} подставляется после определения водителя.
PARITY_PROBES: dict[str, tuple[str, ...]] = {
    "build_type": ("getprop", "ro.build.type"),
    "debuggable": ("getprop", "ro.debuggable"),
    "selinux": ("getenforce",),
    "shell_uid": ("id", "-u"),
    "su": ("sh", "-c", "command -v su || true"),
    "headless": ("getprop", "ro.fw.mu.headless_system_user"),
    "current_user": ("am", "get-current-user"),
    "users": ("pm", "list", "users"),
    # -e: только включённые. AAOS 11 не даёт удалить GMS у водителя, и подготовка их выключает.
    "driver_packages": ("pm", "list", "packages", "-e", "--user", "{driver}"),
    "wm_size": ("wm", "size"),
    "wm_density": ("wm", "density"),
    "displays": ("dumpsys", "display"),
}


@dataclass(frozen=True, slots=True)
class ParsedUser:
    user_id: int
    name: str
    flags_hex: str
    running: bool


def parse_user_list(text: str) -> list[ParsedUser]:
    return [
        ParsedUser(int(m.group(1)), m.group(2), m.group(3).lower(), m.group(4) is not None)
        for m in _USERINFO.finditer(text)
    ]


def parse_created_user(text: str) -> int:
    match = _CREATED.search(text)
    if match is None:
        raise ValueError(f"pm create-user не сообщил id пользователя: {text.strip()!r}")
    return int(match.group(1))


def parse_int(text: str) -> int:
    value = text.strip().splitlines()[-1].strip() if text.strip() else ""
    if not re.fullmatch(r"-?\d+", value):
        raise ValueError(f"ожидалось число, получено {text.strip()!r}")
    return int(value)


def parse_packages(text: str) -> set[str]:
    return {
        line.strip().removeprefix("package:")
        for line in text.splitlines()
        if line.strip().startswith("package:")
    }


def parse_wm_size(text: str) -> tuple[int, int]:
    match = _WM_SIZE.search(text)
    if match is None:
        raise ValueError(f"нет строки Physical size: {text.strip()!r}")
    return int(match.group(1)), int(match.group(2))


def parse_wm_density(text: str) -> int:
    match = _WM_DENSITY.search(text)
    if match is None:
        raise ValueError(f"нет строки Physical density: {text.strip()!r}")
    return int(match.group(1))


@dataclass(frozen=True, slots=True)
class DisplayFact:
    display_id: int
    name: str
    kind: str  # INTERNAL, EXTERNAL, VIRTUAL, OVERLAY, WIFI
    width_px: int
    height_px: int
    density_dpi: int | None

    @property
    def physical(self) -> bool:
        return self.kind in PHYSICAL_DISPLAY_TYPES

    @property
    def size(self) -> str:
        return f"{self.width_px}x{self.height_px}"


def parse_displays(text: str) -> tuple[DisplayFact, ...]:
    """Экраны из `dumpsys display`: каждый DisplayInfo{...} один раз по displayId.

    Тип важен: эмулятор AAOS делает второй экран из hw.display1 виртуальным
    (приложение multidisplay), а образ добавляет свою физическую приборку 528x792.
    """
    found: dict[int, DisplayFact] = {}
    for chunk in text.split('DisplayInfo{"')[1:]:
        ident = _DISPLAY_ID.search(chunk)
        real = _DISPLAY_REAL.search(chunk)
        if ident is None or real is None or int(ident.group(1)) in found:
            continue
        kind = _DISPLAY_TYPE.search(chunk)
        density = _DISPLAY_DENSITY.search(chunk)
        found[int(ident.group(1))] = DisplayFact(
            display_id=int(ident.group(1)),
            name=chunk.split('"', 1)[0],
            kind=kind.group(1) if kind else "UNKNOWN",
            width_px=int(real.group(1)),
            height_px=int(real.group(2)),
            density_dpi=int(density.group(1)) if density else None,
        )
    return tuple(found[key] for key in sorted(found))


@dataclass(frozen=True, slots=True)
class ParityFacts:
    build_type: str
    debuggable: str
    selinux: str
    shell_uid: int
    su_present: bool
    headless_system_user: bool
    current_user: int
    users: tuple[ParsedUser, ...]
    driver_packages: frozenset[str]
    center_size: tuple[int, int]
    center_density: int
    displays: tuple[DisplayFact, ...]


@dataclass(frozen=True, slots=True)
class ParityCheck:
    check_id: str
    ok: bool
    expected: str
    actual: str


@dataclass(frozen=True, slots=True)
class ParityReport:
    profile: str
    checks: tuple[ParityCheck, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


def evaluate(profile: TwinProfile, facts: ParityFacts) -> ParityReport:
    checks: list[ParityCheck] = []

    def check(check_id: str, ok: bool, expected: str, actual: object) -> None:
        checks.append(ParityCheck(check_id, ok, expected, str(actual)))

    user_build = profile.parity_mode is ParityMode.USER_BUILD
    expected_type = "user" if user_build else "userdebug"
    check("build_type", facts.build_type == expected_type, expected_type, facts.build_type)
    if user_build:
        check("debuggable", facts.debuggable == "0", "0", facts.debuggable)
        check("no_su_binary", not facts.su_present, "su отсутствует", facts.su_present)
    check("selinux_enforcing", facts.selinux == "Enforcing", "Enforcing", facts.selinux)
    check("shell_uid", facts.shell_uid == SHELL_UID, str(SHELL_UID), facts.shell_uid)
    check("headless_system_user", facts.headless_system_user, "true", facts.headless_system_user)
    user_ids = {user.user_id for user in facts.users}
    check(
        "driver_is_dynamic",
        facts.current_user not in (0, AAOS_DEFAULT_DRIVER_ID) and facts.current_user in user_ids,
        "активный водитель не 0 и не 10",
        facts.current_user,
    )
    driver = next((u for u in facts.users if u.user_id == facts.current_user), None)
    check(
        "driver_name",
        driver is not None and driver.name == profile.driver_user_name,
        profile.driver_user_name,
        driver.name if driver else "нет",
    )
    if profile.remove_gms_for_driver:
        present = sorted(set(profile.gms_packages) & facts.driver_packages)
        check("gms_absent_for_driver", not present, "нет пакетов GMS", present or "нет")
    center = profile.displays[0]
    check(
        "center_display",
        facts.center_size == (center.width_px, center.height_px)
        and facts.center_density == center.density_dpi,
        f"{center.width_px}x{center.height_px}@{center.density_dpi}",
        f"{facts.center_size[0]}x{facts.center_size[1]}@{facts.center_density}",
    )
    found = ", ".join(f"{d.size} {d.kind}" for d in facts.displays) or "нет"
    for display in profile.displays[1:]:
        size = (display.width_px, display.height_px)
        check(
            f"{display.role.value}_display",
            any((d.width_px, d.height_px) == size for d in facts.displays),
            f"{display.width_px}x{display.height_px}",
            found,
        )
    return ParityReport(profile=profile.name, checks=tuple(checks))
