"""Модуль 2: приборка. Только смотрит, в приборку ничего не пишет.

На приборке спидометр, передача, READY и контрольные лампы. Окно поверх них
закрыло бы их водителю, поэтому программа не открывает на дисплее приборки
ничего (SPEC_DECISIONS, решение 42). Язык на приборке-дисплее Android меняет
модуль 1: конфигурация Android общая для всех дисплеев. Приборку в QNX
(сценарий B) меняет только прошивка.

Модуль пишет в отчёт дисплеи, зоны CarOccupantZoneService и службы Android,
связанные с машиной и приборкой.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bz3x_studio.apps.catalog import CatalogApp
from bz3x_studio.car.parsers import DisplayDetail, parse_display_details, parse_occupant_displays
from bz3x_studio.contracts.vehicle_profile import ClusterScenario, DisplayRole, VehicleProfile
from bz3x_studio.modules import MODULE_TITLES, ModulePlan
from bz3x_studio.modules.packages import (
    InstalledApp,
    read_free_bytes,
    read_installed,
    read_quiet,
)
from bz3x_studio.orchestrator.actions import (
    DeviceShell,
    activity_displays,
    read_listeners,
    run_checked,
)

MODULE = "cluster"
TITLE = MODULE_TITLES[MODULE]
CLUSTER_ZONE = "INSTRUMENT_CLUSTER"
# Службы Android, через которые машина или приборка могут быть видны из Android.
_VEHICLE_SERVICE = re.compile(
    r"cluster|instrument|qnx|vehicle|gac|toyota|\bhab\b|\bivi\b|\bcar[_.]", re.IGNORECASE
)
_SERVICE_LINE = re.compile(r"^\s*\d+\s+(.+?):\s*\[", re.MULTILINE)
REPORT_LINES = 12


@dataclass(frozen=True, slots=True)
class ClusterState:
    displays: tuple[DisplayDetail, ...]
    zones: dict[int, str]
    assistant: InstalledApp | None
    listeners: frozenset[str]
    on_cluster: bool
    services: tuple[str, ...]
    cluster_service: tuple[str, ...]
    free_bytes: int | None


def read_cluster_state(
    shell: DeviceShell, profile: VehicleProfile, app: CatalogApp | None
) -> ClusterState:
    driver = profile.users.driver_user_id
    displays = parse_display_details(run_checked(shell, "dumpsys", "display"))
    zones = parse_occupant_displays(
        read_quiet(shell, "dumpsys", "car_service", "--services", "CarOccupantZoneService")
    )
    services = tuple(
        name
        for name in _SERVICE_LINE.findall(read_quiet(shell, "service", "list"))
        if _VEHICLE_SERVICE.search(name)
    )
    dump = read_quiet(shell, "dumpsys", "car_service", "--services", "InstrumentClusterService")
    cluster_lines = tuple(line.strip() for line in dump.splitlines() if line.strip())
    assistant = read_installed(shell, app.package, driver) if app is not None else None
    on_cluster = False
    if app is not None and app.cluster_activity and assistant is not None and assistant.for_driver:
        cluster = _cluster_display(profile)
        activities = read_quiet(shell, "dumpsys", "activity", "activities")
        on_cluster = cluster is not None and cluster in activity_displays(
            activities, app.cluster_activity
        )
    return ClusterState(
        displays=displays,
        zones=zones,
        assistant=assistant,
        listeners=frozenset(read_listeners(shell, driver)),
        on_cluster=on_cluster,
        services=services,
        cluster_service=cluster_lines[:REPORT_LINES],
        free_bytes=read_free_bytes(shell),
    )


def _cluster_display(profile: VehicleProfile) -> int | None:
    found = [d for d in profile.displays.android_displays if d.role is DisplayRole.CLUSTER]
    return found[0].display_id if found else None


def qnx_report(state: ClusterState) -> list[str]:
    """Что о машине и приборке видно из Android: для сценариев B и неопределённого."""
    lines: list[str] = []
    shown = ", ".join(
        f"{d.display_id} ({d.width_px}×{d.height_px}, {d.kind})" for d in state.displays
    )
    lines.append(f"Дисплеи Android: {shown or 'не прочитаны'}.")
    if state.zones:
        zones = ", ".join(f"{display}: {kind}" for display, kind in sorted(state.zones.items()))
        lines.append(f"Зоны CarOccupantZoneService: {zones}.")
    else:
        lines.append("Зоны CarOccupantZoneService не прочитаны.")
    if state.services:
        lines.append("Службы, связанные с машиной: " + ", ".join(state.services) + ".")
    else:
        lines.append("Служб, связанных с машиной и приборкой, в списке service list нет.")
    if state.cluster_service:
        lines.append("InstrumentClusterService: " + " | ".join(state.cluster_service))
    else:
        lines.append("InstrumentClusterService не отвечает или его нет.")
    return lines


def plan_cluster(profile: VehicleProfile, state: ClusterState) -> ModulePlan:
    """Приборка: только отчёт. Шагов записи нет ни в одном сценарии."""
    notes = qnx_report(state)
    scenario = profile.displays.scenario
    if scenario is ClusterScenario.B_QNX_ISOLATED:
        why = (
            "приборку рисует QNX: из Android в неё писать нечем, язык приборки задаёт "
            "прошивка QNX (сценарий B)"
        )
    elif scenario is ClusterScenario.UNKNOWN:
        why = "домен приборки не определён по паспорту: в приборку программа не пишет"
    else:
        cluster = _cluster_display(profile)
        if cluster is not None:
            info = next(d for d in profile.displays.android_displays if d.display_id == cluster)
            notes.insert(
                0,
                f"Приборка: дисплей Android {cluster} ({info.width_px}×{info.height_px}). "
                "Язык на ней меняет модуль 1: конфигурация Android общая для всех дисплеев.",
            )
        why = (
            "на дисплей приборки программа ничего не выводит: там спидометр, передача и "
            "контрольные лампы, закрывать их нельзя"
        )
    if state.on_cluster:
        notes.append(
            "На приборке открыт экран Той от прошлой версии программы: после перезагрузки "
            "магнитолы он закроется."
        )
    return ModulePlan(MODULE, TITLE, notes=tuple(notes), skipped=why)
