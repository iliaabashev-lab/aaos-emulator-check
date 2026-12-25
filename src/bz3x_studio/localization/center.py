"""Модуль 1: русификация центрального экрана 14,6", уровни 1А, 1Б, 2 и 3.

Уровень 1Б обходится без оверлеев и root, поэтому подходит и для Android 11
(сборка из пакета обновления, см. PLAN.md), и для AAOS 14 двойника. План из двух
частей:

1. Языки профиля водителя `ru-RU,en-US` в пользовательской настройке
   `system_locales`. Android применяет её при запуске профиля, поэтому язык
   меняется после перезапуска магнитолы. Приложение без русских строк берёт
   английские, а не китайские строки по умолчанию. В прошивке без русского
   ставится `ru-RU,zh-CN`: штатные надписи остаются китайскими, и их переводит
   Той (английские он не переводит, решение 52).
2. Скрытие медиаприложений, которые оператор подтвердил в паспорте (раздел 2.3
   ТЗ): только категория media, не пакеты производителя и Android.

Перед планом состояние машины читается заново: шаг, который уже выполнен,
в план не попадает, а компенсация хранит то значение, что было в машине.

Уровень 1А добавляет к шагам 1Б включение наложений (RRO), уже лежащих в прошивке,
по списку config/overlays-enable.txt. Создать наложение из shell нельзя: AOSP
принимает `cmd overlay fabricate` только от root. Уровни 2 и 3 пишут в системные
разделы через root, а программа root не использует и команды разделов не отправляет
(запреты канала adb и validate_command): для них план содержит только причину отказа.

Защитный список: системные пакеты, камеры, климат, приборка, ADAS, T-Box, Bluetooth,
настройки и лаунчеры не скрываются, даже если попали в config/hide-packages.txt.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase

from bz3x_studio.contracts.rollback_manifest import (
    EnabledState,
    OverlaySetEnabled,
    PackageSetEnabled,
    PackageSetHidden,
    SettingPut,
    SettingRestore,
)
from bz3x_studio.contracts.vehicle_profile import (
    HidePolicy,
    LocalizationLevel,
    PackageRecord,
    VehicleProfile,
    allowed_localization_levels,
)
from bz3x_studio.orchestrator.actions import (
    DeviceShell,
    read_overlay_state,
    read_package_user_state,
    read_setting,
)
from bz3x_studio.orchestrator.plan import PlannedStep

MODULE = "localization.center"
TARGET_LOCALES = ("ru-RU", "en-US")
CHINESE_FIRMWARE_LOCALES = ("ru-RU", "zh-CN")
SYSTEM_LOCALES_KEY = "system_locales"
# Пакеты, которые программа не скрывает никогда (маски fnmatch, регистр важен).
PROTECTED_HIDE_MASKS = (
    "android",
    "com.android.systemui",
    "com.android.car*",
    "*camera*",
    "*hvac*",
    "*cluster*",
    "*adas*",
    "*tbox*",
    "*bluetooth*",
    "*settings*",
    "*launcher*",
)


def hide_protected(package: str) -> bool:
    lowered = package.lower()
    return any(fnmatchcase(lowered, mask) for mask in PROTECTED_HIDE_MASKS)


def safe_hide_list(names: Iterable[str]) -> frozenset[str]:
    """Список скрытия без пакетов защитного списка."""
    return frozenset(name for name in names if not hide_protected(name))


class LocalizationPlanError(ValueError):
    """План для этой машины не строится: причина в тексте."""


@dataclass(frozen=True, slots=True)
class CenterState:
    """Состояние машины для плана; читается только чтением."""

    system_locales: str | None
    hidden: frozenset[str] = frozenset()
    missing: frozenset[str] = frozenset()
    # enabled= из dumpsys для кандидатов на скрытие: 0 по умолчанию, 1 включён, 2-4 выключен.
    enabled: tuple[tuple[str, int | None], ...] = ()
    # Уровень 1А: наложение -> STATE_ENABLED / STATE_DISABLED / None (нет в машине).
    overlays: tuple[tuple[str, str | None], ...] = ()

    def enabled_code(self, package: str) -> int | None:
        return dict(self.enabled).get(package)


@dataclass(frozen=True, slots=True)
class CenterPlan:
    level: LocalizationLevel
    steps: tuple[PlannedStep, ...]
    notes: tuple[str, ...]
    # Расхождения паспорта с машиной: запись по такому плану запрещена.
    problems: tuple[str, ...] = ()


def target_locales(stock_russian: bool | None = None) -> str:
    return ",".join(CHINESE_FIRMWARE_LOCALES if stock_russian is False else TARGET_LOCALES)


def hide_candidates(
    profile: VehicleProfile, hide_list: frozenset[str] | None = None
) -> tuple[PackageRecord, ...]:
    """Медиаприложения, скрытие которых оператор подтвердил, по имени пакета.

    hide_list: текущий config/hide-packages.txt; пакет, убранный из списка после
    снятия паспорта, не скрывается. Пакеты защитного списка не скрываются никогда.
    """
    found = [
        package
        for package in profile.packages
        if package.hide_policy is HidePolicy.HIDEABLE_CONFIRMED
        and package.enabled_for_driver
        and not hide_protected(package.name)
        and (hide_list is None or package.name in hide_list)
    ]
    return tuple(sorted(found, key=lambda package: package.name))


def read_center_state(
    shell: DeviceShell,
    profile: VehicleProfile,
    overlays: Iterable[str] = (),
    hide_list: frozenset[str] | None = None,
) -> CenterState:
    driver = profile.users.driver_user_id
    locales = read_setting(shell, "system", SYSTEM_LOCALES_KEY, driver)
    hidden: set[str] = set()
    missing: set[str] = set()
    enabled: list[tuple[str, int | None]] = []
    for package in hide_candidates(profile, hide_list):
        state = read_package_user_state(shell, package.name, driver)
        if state is None or not state.installed:
            missing.add(package.name)
            continue
        enabled.append((package.name, state.enabled))
        if state.hidden or (state.enabled is not None and state.enabled >= 2):
            hidden.add(package.name)
    overlay_states = tuple((name, read_overlay_state(shell, name, driver)) for name in overlays)
    return CenterState(
        locales, frozenset(hidden), frozenset(missing), tuple(enabled), overlay_states
    )


def plan_center(
    profile: VehicleProfile,
    state: CenterState,
    *,
    level: LocalizationLevel = LocalizationLevel.L1B,
    can_hide: bool | None = None,
    hide_list: frozenset[str] | None = None,
    stock_russian: bool | None = None,
) -> CenterPlan:
    """can_hide: проба прав сказала, пускают ли shell к pm hide; None, если неизвестно.

    stock_russian: есть ли русский в штатных приложениях; от этого зависит второй язык.

    Скрытие идёт двумя необязательными шагами: pm hide и запасной pm disable-user.
    Если проба показала, что pm hide недоступен, остаётся только запасной путь.
    """
    allowed = allowed_localization_levels(profile.security, profile.overlays)
    if level not in allowed:
        raise LocalizationPlanError(
            f"Уровень {level.value} этой машине недоступен, права допускают "
            + ", ".join(item.value for item in allowed)
            + "."
        )
    if level in (LocalizationLevel.L2, LocalizationLevel.L3):
        return CenterPlan(
            level=level,
            steps=(),
            notes=(),
            problems=(
                f"Уровень {level.value} пишет в системные разделы через root. Программа root "
                "не использует и команды разделов не отправляет: выберите уровень 1A или 1B.",
            ),
        )
    base = _plan_1b(
        profile,
        state,
        level=level,
        can_hide=can_hide,
        hide_list=hide_list,
        target=target_locales(stock_russian),
    )
    if level is LocalizationLevel.L1B:
        return base
    return _with_overlays(profile, state, base)


def _with_overlays(profile: VehicleProfile, state: CenterState, base: CenterPlan) -> CenterPlan:
    """Уровень 1А: шаги 1Б и включение наложений прошивки из списка."""
    driver = profile.users.driver_user_id
    steps = list(base.steps)
    notes = list(base.notes)
    problems = list(base.problems)
    if not state.overlays:
        notes.append(
            "Список наложений config/overlays-enable.txt пуст: уровень 1A выполнен шагами 1Б."
        )
    for index, (name, current) in enumerate(state.overlays, start=1):
        if current is None:
            problems.append(f"Наложения {name} нет в машине: уберите его из overlays-enable.txt.")
            continue
        if current == "STATE_ENABLED":
            notes.append(f"Наложение {name} уже включено.")
            continue
        steps.append(
            PlannedStep(
                step_id=f"center-overlay-{index:02d}",
                module=MODULE,
                action=OverlaySetEnabled(overlay_name=name, enabled=True, user_id=driver),
                compensation=OverlaySetEnabled(overlay_name=name, enabled=False, user_id=driver),
                canary=not steps,
            )
        )
    return CenterPlan(
        level=base.level, steps=tuple(steps), notes=tuple(notes), problems=tuple(problems)
    )


def _plan_1b(
    profile: VehicleProfile,
    state: CenterState,
    *,
    level: LocalizationLevel,
    can_hide: bool | None,
    hide_list: frozenset[str] | None,
    target: str,
) -> CenterPlan:
    driver = profile.users.driver_user_id
    steps: list[PlannedStep] = []
    notes: list[str] = []
    problems: list[str] = []
    if state.system_locales == target:
        notes.append(f"Языки профиля водителя уже {target}.")
    else:
        steps.append(
            PlannedStep(
                step_id="center-locale",
                module=MODULE,
                action=SettingPut(
                    namespace="system", key=SYSTEM_LOCALES_KEY, user_id=driver, value=target
                ),
                compensation=SettingRestore(
                    namespace="system",
                    key=SYSTEM_LOCALES_KEY,
                    user_id=driver,
                    previous_value=state.system_locales,
                ),
                canary=True,
            )
        )
    index = 0
    for package in hide_candidates(profile, hide_list):
        if package.name in state.missing:
            problems.append(
                f"{package.name} в паспорте есть, а в машине у водителя не установлен: "
                "паспорт устарел, снимите его заново."
            )
            continue
        if package.name in state.hidden:
            notes.append(f"{package.name} уже скрыт или отключён.")
            continue
        index += 1
        hide_id = f"center-hide-{index:02d}"
        first = not steps
        if can_hide is not False:
            steps.append(
                PlannedStep(
                    step_id=hide_id,
                    module=MODULE,
                    action=PackageSetHidden(package=package.name, user_id=driver, hidden=True),
                    compensation=PackageSetHidden(
                        package=package.name, user_id=driver, hidden=False
                    ),
                    canary=first,
                    optional=True,
                )
            )
        previous: EnabledState = "enabled" if state.enabled_code(package.name) == 1 else "default"
        steps.append(
            PlannedStep(
                step_id=f"center-disable-{index:02d}",
                module=MODULE,
                action=PackageSetEnabled(
                    package=package.name, user_id=driver, state="disabled_user"
                ),
                compensation=PackageSetEnabled(
                    package=package.name, user_id=driver, state=previous
                ),
                canary=first and can_hide is False,
                optional=True,
                fallback_for=hide_id if can_hide is not False else None,
            )
        )
    if can_hide is False and index:
        notes.append(
            "pm hide на этой сборке закрыт для shell: приложения отключаются pm disable-user."
        )
    return CenterPlan(level=level, steps=tuple(steps), notes=tuple(notes), problems=tuple(problems))
