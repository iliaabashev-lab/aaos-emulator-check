"""Модуль 4: установка приложений водителю.

Ставится только то, что есть в каталоге оффлайн-репозитория и чего у водителя
нет. Приложение под другую версию Android или другой процессор пропускается с
записью в отчёт. Разрешения выдаются из каталога (только запрошенные самим
приложением из короткого списка), навигатору и музыке разрешается фон.
Перед заливкой свободно не меньше 2 × вес файлов + 5 ГиБ (PLAN.md, решение 1).
Клавиатура с русской раскладкой ставится, только если такой у водителя нет, и сразу
включается (modules/keyboard.py).
"""

from __future__ import annotations

from dataclasses import dataclass

from bz3x_studio.apps.apk import DEVICE_ABIS
from bz3x_studio.apps.catalog import CatalogApp
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.modules import MODULE_TITLES, ModulePlan
from bz3x_studio.modules.keyboard import (
    KEYBOARD_IMES,
    NO_IME,
    ImeState,
    keyboard_steps,
    other_cyrillic,
    read_ime_state,
)
from bz3x_studio.modules.packages import (
    BACKGROUND_OPS,
    InstalledApp,
    appop_steps,
    deviceidle_step,
    grant_steps,
    install_plan,
    read_free_bytes,
    read_installed,
    read_quiet,
    space_problem,
    with_canary,
)
from bz3x_studio.orchestrator.actions import DeviceShell, parse_deviceidle
from bz3x_studio.orchestrator.plan import PlannedStep

MODULE = "apps"
TITLE = MODULE_TITLES[MODULE]


@dataclass(frozen=True, slots=True)
class AppsState:
    installed: dict[str, InstalledApp]
    whitelist: dict[str, set[str]]
    free_bytes: int | None
    abis: tuple[str, ...]
    ime: ImeState = NO_IME


def read_apps_state(
    shell: DeviceShell, profile: VehicleProfile, apps: tuple[CatalogApp, ...]
) -> AppsState:
    driver = profile.users.driver_user_id
    installed = {
        app.package: read_installed(
            shell, app.package, driver, ops=BACKGROUND_OPS if app.background else ()
        )
        for app in apps
    }
    abilist = read_quiet(shell, "getprop", "ro.product.cpu.abilist").strip()
    abis = tuple(item.strip() for item in abilist.split(",") if item.strip()) or DEVICE_ABIS
    return AppsState(
        installed=installed,
        whitelist=parse_deviceidle(read_quiet(shell, "cmd", "deviceidle", "whitelist")),
        free_bytes=read_free_bytes(shell),
        abis=abis,
        ime=(
            read_ime_state(shell, driver)
            if any(app.package in KEYBOARD_IMES for app in apps)
            else NO_IME
        ),
    )


def incompatible(app: CatalogApp, *, sdk: int, abis: tuple[str, ...]) -> str | None:
    if app.min_sdk > sdk:
        return f"нужен Android API {app.min_sdk}, в машине API {sdk}"
    if app.abis and not set(app.abis) & set(abis):
        return f"библиотеки только для {', '.join(app.abis)}, процессор машины {abis[0]}"
    return None


def plan_apps(
    profile: VehicleProfile,
    state: AppsState,
    apps: tuple[CatalogApp, ...],
    *,
    sdk: int,
    can_hash: bool,
    planned: frozenset[str] = frozenset(),
) -> ModulePlan:
    if not apps:
        return ModulePlan(
            MODULE,
            TITLE,
            skipped="в оффлайн-репозитории нет приложений (MISSING_ASSETS.md, раздел 1)",
        )
    driver = profile.users.driver_user_id
    steps: list[PlannedStep] = []
    notes: list[str] = []
    payload = 0
    for index, app in enumerate(apps, start=1):
        reason = incompatible(app, sdk=sdk, abis=state.abis)
        if reason is not None:
            notes.append(f"{app.package} не ставится: {reason}.")
            continue
        live = state.installed.get(app.package) or InstalledApp(known=False)
        prefix = f"app-{index:02d}"
        ime = KEYBOARD_IMES.get(app.package)
        if ime is not None and not live.for_driver:
            others = other_cyrillic(profile, app.package)
            if others:
                notes.append(
                    f"{app.package} не ставится: у водителя уже есть клавиатура с русской "
                    f"раскладкой ({', '.join(others)})."
                )
                continue
        install = install_plan(
            app,
            live,
            profile,
            module=MODULE,
            prefix=prefix,
            can_hash=can_hash,
            planned=planned,
        )
        if install.refused is not None:
            notes.append(f"{app.package} не ставится: {install.refused}.")
            continue
        notes += install.notes
        payload += install.payload_bytes
        steps += install.steps
        steps += grant_steps(app, live, driver=driver, sdk=sdk, module=MODULE, prefix=prefix)
        if app.background:
            steps += appop_steps(
                app.package, live, BACKGROUND_OPS, driver=driver, module=MODULE, prefix=prefix
            )
            steps += deviceidle_step(app.package, state.whitelist, module=MODULE, prefix=prefix)
        if ime is not None:
            more, extra = keyboard_steps(
                ime, state.ime, driver=driver, module=MODULE, prefix=prefix
            )
            steps += more
            notes += extra
    space = space_problem(state.free_bytes, payload)
    if space is not None:
        return ModulePlan(MODULE, TITLE, notes=tuple(notes), problems=(space,))
    return ModulePlan(MODULE, TITLE, steps=with_canary(steps), notes=tuple(notes))
