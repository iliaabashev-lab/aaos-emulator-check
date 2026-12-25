"""Слой автономности: машина живёт в России без китайских серверов времени и без сна приложений.

Отдельный прогон со своим журналом после модулей 1–4. Откат слоя не трогает
русификацию и приложения; отказ прав (SELinux, серийная сборка) у шагов слоя
даёт предупреждение в отчёте, а не остановку визита.

Шаги (все необязательные):
- auto_time_zone=0: часовой пояс не берётся у китайской сотовой сети или T-Box;
- часовой пояс `cmd alarm set-timezone`, если shell это умеет (проба alarm_help);
- NTP ntp.msk-ix.ru вместо серверов производителя;
- белый список энергосбережения и фоновые appops для навигатора и Тоя.
Клавиатуру с русской раскладкой ставит и включает модуль 4 (modules/keyboard.py), если она
есть в каталоге; без неё слой только пишет в отчёт, что клавиатуры нет.
"""

from __future__ import annotations

from dataclasses import dataclass

from bz3x_studio.apps.catalog import ASSISTANT_PACKAGE
from bz3x_studio.contracts.rollback_manifest import (
    Action,
    AppOpMode,
    AppOpSet,
    DeviceIdleWhitelist,
    SettingPut,
    SettingRestore,
    TimeZoneSet,
)
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.modules import ModulePlan
from bz3x_studio.modules.packages import BACKGROUND_OPS
from bz3x_studio.orchestrator.actions import (
    TIMEZONE_PROP,
    ActionError,
    DeviceLost,
    DeviceShell,
    read_appop,
    read_deviceidle,
    read_package_user_state,
    read_setting,
    run_checked,
)
from bz3x_studio.orchestrator.plan import PlannedStep

MODULE = "autonomy"
TITLE = "Слой автономности"
DEFAULT_TIMEZONE = "Europe/Moscow"
NTP_SERVER = "ntp.msk-ix.ru"
NAVIGATOR_PACKAGE = "ru.yandex.yandexnavi"
BACKGROUND_TARGETS = (NAVIGATOR_PACKAGE, ASSISTANT_PACKAGE)
_RESTORE_MODES: dict[str, AppOpMode] = {
    "allow": "allow",
    "ignore": "ignore",
    "deny": "deny",
    "foreground": "foreground",
}


@dataclass(frozen=True, slots=True)
class AppBackground:
    package: str
    deviceidle: bool
    appops: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class AutonomyState:
    timezone: str | None
    auto_time_zone: str | None
    ntp_server: str | None
    apps: tuple[AppBackground, ...] = ()


def _quiet(shell: DeviceShell, *args: str) -> str | None:
    try:
        return run_checked(shell, *args).strip() or None
    except DeviceLost:
        raise
    except ActionError:
        return None


def read_autonomy_state(shell: DeviceShell, profile: VehicleProfile) -> AutonomyState:
    driver = profile.users.driver_user_id
    whitelist = read_deviceidle(shell)
    apps: list[AppBackground] = []
    for package in BACKGROUND_TARGETS:
        state = read_package_user_state(shell, package, driver)
        if state is None or not state.installed:
            continue
        ops = tuple((op, read_appop(shell, package, op, driver)) for op in BACKGROUND_OPS)
        apps.append(AppBackground(package, "user" in whitelist.get(package, set()), ops))
    return AutonomyState(
        timezone=_quiet(shell, "getprop", TIMEZONE_PROP),
        auto_time_zone=read_setting(shell, "global", "auto_time_zone", None),
        ntp_server=read_setting(shell, "global", "ntp_server", None),
        apps=tuple(apps),
    )


def plan_autonomy(
    profile: VehicleProfile,
    state: AutonomyState,
    *,
    timezone: str = DEFAULT_TIMEZONE,
    keyboard_in_catalog: bool = False,
) -> ModulePlan:
    driver = profile.users.driver_user_id
    facts = profile.head_unit
    steps: list[PlannedStep] = []
    notes: list[str] = []

    def add(step_id: str, action: Action, compensation: Action) -> None:
        steps.append(
            PlannedStep(
                step_id=f"autonomy-{step_id}",
                module=MODULE,
                action=action,
                compensation=compensation,
                canary=not steps,
                optional=True,
            )
        )

    if state.auto_time_zone != "0":
        add(
            "auto-tz",
            SettingPut(namespace="global", key="auto_time_zone", user_id=None, value="0"),
            SettingRestore(
                namespace="global",
                key="auto_time_zone",
                user_id=None,
                previous_value=state.auto_time_zone,
            ),
        )
    if state.timezone == timezone:
        notes.append(f"Часовой пояс уже {timezone}.")
    elif facts is None or facts.timezone_command is not True:
        notes.append(
            f"Часовой пояс {state.timezone or 'не прочитан'}: shell этой сборки не меняет пояс "
            f"(нет cmd alarm set-timezone). Поставьте {timezone} в настройках вручную."
        )
    elif not state.timezone:
        notes.append(
            "Текущий часовой пояс не прочитан: без него нечем откатить смену, пояс не меняется."
        )
    else:
        add("timezone", TimeZoneSet(zone=timezone), TimeZoneSet(zone=state.timezone))
    if state.ntp_server != NTP_SERVER:
        add(
            "ntp",
            SettingPut(namespace="global", key="ntp_server", user_id=None, value=NTP_SERVER),
            SettingRestore(
                namespace="global", key="ntp_server", user_id=None, previous_value=state.ntp_server
            ),
        )
    for app in state.apps:
        prefix = "navi" if app.package == NAVIGATOR_PACKAGE else "toy"
        if not app.deviceidle:
            add(
                f"{prefix}-deviceidle",
                DeviceIdleWhitelist(package=app.package, present=True),
                DeviceIdleWhitelist(package=app.package, present=False),
            )
        for op, mode in app.appops:
            if mode == "allow":
                continue
            add(
                f"{prefix}-{op.lower().replace('_', '-')}",
                AppOpSet(package=app.package, op=op, mode="allow", user_id=driver),
                AppOpSet(
                    package=app.package,
                    op=op,
                    mode=_RESTORE_MODES.get(mode, "default"),
                    user_id=driver,
                ),
            )
    if not any(app.package == NAVIGATOR_PACKAGE for app in state.apps):
        notes.append(
            "Яндекс Навигатора у водителя пока нет: водитель поставит его из RuStore. Работу в "
            "фоне ему включит следующий запуск кнопки 3 или автопилота."
        )
    if facts is not None and facts.cyrillic_ime is False and not keyboard_in_catalog:
        notes.append(
            "Клавиатуры с русской раскладкой у водителя нет ("
            + (", ".join(facts.input_methods) or "список пуст")
            + "): в каталоге нет клавиатуры, водитель поставит её из RuStore."
        )
    return ModulePlan(MODULE, TITLE, tuple(steps), tuple(notes))
