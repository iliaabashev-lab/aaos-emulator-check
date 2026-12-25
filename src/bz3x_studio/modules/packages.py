"""Общее для модулей 2–4: приложение в машине, установка, разрешения, фоновая работа.

Установка идёт только тогда, когда у водителя пакета нет. Та же версия с теми же
файлами у другого пользователя ставится водителю командой install-existing.
Другая версия или другая сборка той же версии не ставится поверх: откатить её без
понижения версии нельзя (PLAN.md, решение 9).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from bz3x_studio.apps.catalog import CatalogApp
from bz3x_studio.car.parsers import parse_df
from bz3x_studio.contracts.rollback_manifest import (
    AppOpMode,
    AppOpSet,
    DeviceIdleWhitelist,
    InstallMethod,
    InstallPackage,
    PermissionGrant,
    PermissionRevoke,
    UninstallPackage,
)
from bz3x_studio.contracts.vehicle_profile import VehicleProfile, is_protected_package_name
from bz3x_studio.modules import size_text
from bz3x_studio.orchestrator.actions import (
    ActionError,
    DeviceLost,
    DeviceShell,
    package_known,
    parse_package_user_state,
    parse_permissions,
    parse_pm_paths,
    parse_version_code,
    read_appop,
    read_package_dump,
    read_setting,
    remote_sha256,
    run_checked,
)
from bz3x_studio.orchestrator.plan import PlannedStep

GIB = 1024**3
# Решение 1 PLAN.md: свободно не меньше 2 × вес файлов + 5 ГиБ.
RESERVE_BYTES = 5 * GIB
BACKGROUND_OPS = ("RUN_IN_BACKGROUND", "RUN_ANY_IN_BACKGROUND")
# Прежний режим appops, к которому возвращает откат; незнакомый режим считается default.
_RESTORE_MODES: dict[str, AppOpMode] = {
    "ignore": "ignore",
    "deny": "deny",
    "default": "default",
    "foreground": "foreground",
}


@dataclass(frozen=True, slots=True)
class SecureSetting:
    """Значение secure-настройки водителя; readable=False: машина не дала его прочитать."""

    readable: bool
    value: str | None = None


UNREADABLE = SecureSetting(readable=False)


def read_secure(shell: DeviceShell, key: str, user_id: int) -> SecureSetting:
    try:
        return SecureSetting(True, read_setting(shell, "secure", key, user_id))
    except DeviceLost:
        raise
    except ActionError:
        return UNREADABLE


_INSTALLED_USER = re.compile(r"^\s*User (\d+):.*\binstalled=true", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class InstalledApp:
    """Пакет в машине; known=False, если его нет ни у одного пользователя."""

    known: bool
    version_code: int | None = None
    for_driver: bool = False
    stopped: bool | None = None
    shas: frozenset[str] = frozenset()
    granted: dict[str, bool] = field(default_factory=dict)
    appops: dict[str, str] = field(default_factory=dict)

    def same_build(self, app: CatalogApp) -> bool:
        return self.version_code == app.version_code and self.shas == set(app.shas)


def read_installed(
    shell: DeviceShell, package: str, driver: int, *, ops: Sequence[str] = ()
) -> InstalledApp:
    """Только чтение: версия, файлы с SHA-256, разрешения и appops водителя."""
    dump = read_package_dump(shell, package)
    if not package_known(dump, package):
        return InstalledApp(known=False)
    state = parse_package_user_state(dump, driver)
    for_driver = bool(state is not None and state.installed)
    users = [int(item) for item in _INSTALLED_USER.findall(dump)]
    owner = driver if for_driver else (users[0] if users else None)
    shas: set[str] = set()
    if owner is not None:
        try:
            paths = parse_pm_paths(run_checked(shell, "pm", "path", "--user", str(owner), package))
        except ActionError:
            paths = []
        for path in paths:
            digest = remote_sha256(shell, path)
            if digest:
                shas.add(digest)
    appops = {op: read_appop(shell, package, op, driver) for op in ops} if for_driver else {}
    return InstalledApp(
        known=True,
        version_code=parse_version_code(dump),
        for_driver=for_driver,
        stopped=state.stopped if state is not None else None,
        shas=frozenset(shas),
        granted=parse_permissions(dump, driver) if for_driver else {},
        appops=appops,
    )


def read_quiet(shell: DeviceShell, *args: str) -> str:
    """Вывод команды или пустая строка, если машина её не знает. Пропажа связи не глушится."""
    try:
        return run_checked(shell, *args)
    except DeviceLost:
        raise
    except ActionError:
        return ""


def read_free_bytes(shell: DeviceShell) -> int | None:
    parsed = parse_df(run_checked(shell, "df", "-k", "/data"))
    return parsed[1] if parsed else None


def space_problem(free_bytes: int | None, payload_bytes: int) -> str | None:
    """Решение 1 PLAN.md; None, если места хватает или заливать нечего."""
    if payload_bytes <= 0:
        return None
    need = 2 * payload_bytes + RESERVE_BYTES
    if free_bytes is None:
        return "свободное место на /data не прочитано: заливка запрещена"
    if free_bytes < need:
        return (
            f"на /data не хватает {size_text(need - free_bytes)}: свободно "
            f"{size_text(free_bytes)}, нужно {size_text(need)} (файлы {size_text(payload_bytes)} "
            "дважды: копия во временной папке и установленная, плюс 5 ГиБ запаса)"
        )
    return None


@dataclass(frozen=True, slots=True)
class InstallPlan:
    steps: tuple[PlannedStep, ...] = ()
    notes: tuple[str, ...] = ()
    # Причина не ставить приложение; шаги тогда пусты.
    refused: str | None = None
    payload_bytes: int = 0


def install_plan(
    app: CatalogApp,
    live: InstalledApp,
    profile: VehicleProfile,
    *,
    module: str,
    prefix: str,
    can_hash: bool,
    planned: frozenset[str] = frozenset(),
) -> InstallPlan:
    """Шаг установки приложения водителю или причина его не ставить."""
    driver = profile.users.driver_user_id
    package = app.package
    record = profile.package(package)
    if is_protected_package_name(package) or (record is not None and record.system):
        return InstallPlan(refused=f"{package} в машине системный: ставить поверх запрещено")
    if package in planned:
        return InstallPlan(notes=(f"{package} ставится шагом предыдущего модуля.",))
    if live.for_driver:
        if live.same_build(app):
            return InstallPlan(notes=(f"{package} версии {app.version_code} уже установлен.",))
        return InstallPlan(refused=_other_build(app, live))
    if not can_hash:
        return InstallPlan(
            refused="на машине нет sha256sum: файлы после заливки не проверить, установка закрыта"
        )
    method: InstallMethod
    if live.known:
        if not live.same_build(app):
            return InstallPlan(refused=_other_build(app, live))
        method = "existing"
        payload = 0
    else:
        method = "session"
        payload = app.size_bytes
    step = PlannedStep(
        step_id=f"{prefix}-install",
        module=module,
        action=InstallPackage(
            package=package,
            user_id=driver,
            version_code=app.version_code,
            apk_sha256=app.shas,
            method=method,
        ),
        compensation=UninstallPackage(package=package, user_id=driver),
    )
    return InstallPlan(steps=(step,), payload_bytes=payload)


def _other_build(app: CatalogApp, live: InstalledApp) -> str:
    if live.version_code == app.version_code:
        return (
            f"в машине {app.package} той же версии {app.version_code}, но другой сборки или "
            "подписи: ставить поверх нельзя"
        )
    return (
        f"в машине {app.package} версии {live.version_code}, в репозитории {app.version_code}: "
        "другую версию поверх программа не ставит (PLAN.md, решение 9)"
    )


def grant_steps(
    app: CatalogApp, live: InstalledApp, *, driver: int, sdk: int, module: str, prefix: str
) -> list[PlannedStep]:
    """Разрешения из каталога, которых у водителя ещё нет; шаги необязательные."""
    steps: list[PlannedStep] = []
    for index, permission in enumerate(app.grants_for(sdk), start=1):
        if live.granted.get(permission):
            continue
        steps.append(
            PlannedStep(
                step_id=f"{prefix}-grant-{index:02d}",
                module=module,
                action=PermissionGrant(package=app.package, permission=permission, user_id=driver),
                compensation=PermissionRevoke(
                    package=app.package, permission=permission, user_id=driver
                ),
                optional=True,
            )
        )
    return steps


def appop_steps(
    package: str,
    live: InstalledApp,
    ops: Sequence[str],
    *,
    driver: int,
    module: str,
    prefix: str,
) -> list[PlannedStep]:
    steps: list[PlannedStep] = []
    for op in ops:
        previous = live.appops.get(op, "default")
        if previous == "allow":
            continue
        mode = _RESTORE_MODES.get(previous, "default")
        steps.append(
            PlannedStep(
                step_id=f"{prefix}-appop-{op.lower().replace('_', '-')}",
                module=module,
                action=AppOpSet(package=package, op=op, mode="allow", user_id=driver),
                compensation=AppOpSet(package=package, op=op, mode=mode, user_id=driver),
                optional=True,
            )
        )
    return steps


def deviceidle_step(
    package: str, whitelist: dict[str, set[str]], *, module: str, prefix: str
) -> list[PlannedStep]:
    kinds = whitelist.get(package, set())
    if kinds:
        return []
    return [
        PlannedStep(
            step_id=f"{prefix}-deviceidle",
            module=module,
            action=DeviceIdleWhitelist(package=package, present=True),
            compensation=DeviceIdleWhitelist(package=package, present=False),
            optional=True,
        )
    ]


def with_canary(steps: Sequence[PlannedStep]) -> tuple[PlannedStep, ...]:
    """Первый шаг модуля пробный (PLAN.md, решение 11)."""
    if not steps:
        return ()
    first = steps[0]
    head = PlannedStep(
        step_id=first.step_id,
        module=first.module,
        action=first.action,
        compensation=first.compensation,
        canary=True,
        optional=first.optional,
        fallback_for=first.fallback_for,
    )
    return (head, *steps[1:])
