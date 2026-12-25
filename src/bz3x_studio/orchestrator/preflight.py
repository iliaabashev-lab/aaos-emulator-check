"""Проверки перед записью и откатом: та ли машина, та ли сборка, тот ли профиль на экране.

Паспорт снимается заранее, а пишется в машину позже. Между ними можно подключить
другую машину, обновить ПО или переключить профиль, поэтому перед записью эти три
факта читаются заново.
"""

from __future__ import annotations

from bz3x_studio.contracts.rollback_manifest import FactoryOriginalRef
from bz3x_studio.contracts.vehicle_profile import HeadUnitFacts
from bz3x_studio.orchestrator.actions import DeviceShell, run_checked
from bz3x_studio.registry import Backup, VehicleRegistry, Visit
from bz3x_studio.unit_serial import NOT_READ, unit_serial


def check_live_identity(
    shell: DeviceShell,
    *,
    device_serial: str,
    fingerprint: str,
    driver_user_id: int,
    head_unit: HeadUnitFacts | None = None,
    check_user: bool = True,
) -> list[str]:
    """Расхождения машины с паспортом или манифестом; пустой список, если всё совпало.

    head_unit: факты Фазы 0 из паспорта. Сверяются серийник GAC, ro.build.display.id и
    активный слот A/B: другой слот при той же сборке значит, что ГУ загрузилось с
    другого раздела, и паспорт к нему не относится.
    """
    problems: list[str] = []
    serial = unit_serial(lambda name: run_checked(shell, "getprop", name))
    if (serial or NOT_READ) != device_serial:
        problems.append(
            f"Серийный номер магнитолы {serial or 'не прочитан'}, в паспорте {device_serial}: "
            "подключена другая машина."
        )
    live = run_checked(shell, "getprop", "ro.build.fingerprint").strip()
    if live != fingerprint:
        problems.append(
            f"В машине ПО {live or 'не прочитано'}, а паспорт снят со сборки {fingerprint}: "
            "снимите паспорт заново."
        )
    if head_unit is not None:
        problems += _head_unit_problems(shell, head_unit)
    if not check_user:
        # Профиль на экране сверяет и при необходимости переключает car/driver_profile.py.
        return problems
    current = run_checked(shell, "am", "get-current-user").strip()
    if current != str(driver_user_id):
        problems.append(
            f"На экране пользователь {current or 'не прочитан'}, водитель {driver_user_id}: "
            "войдите в профиль водителя."
        )
    return problems


_HEAD_UNIT_PROPS = (
    (
        "gac_serial",
        "persist.sys.gac.serial.number",
        "Серийник GAC ГУ {live}, в паспорте {saved}: подключено другое ГУ.",
    ),
    (
        "display_id",
        "ro.build.display.id",
        "Сборка ГУ {live}, в паспорте {saved}: ГУ перепрошито, снимите паспорт заново.",
    ),
    (
        "slot_suffix",
        "ro.boot.slot_suffix",
        "Активный слот A/B {live}, в паспорте {saved}: ГУ загрузилось с другого раздела, "
        "снимите паспорт заново.",
    ),
)


def _head_unit_problems(shell: DeviceShell, head_unit: HeadUnitFacts) -> list[str]:
    problems: list[str] = []
    for field, prop, text in _HEAD_UNIT_PROPS:
        saved = getattr(head_unit, field)
        if not saved:
            continue
        live = run_checked(shell, "getprop", prop).strip()
        if live != saved:
            problems.append(text.format(live=live or "не прочитан", saved=saved))
    return problems


def open_visit(registry: VehicleRegistry, vehicle_key: str) -> Visit | None:
    return next((visit for visit in registry.history(vehicle_key) if visit.status == "open"), None)


def factory_ref(backup: Backup) -> FactoryOriginalRef:
    if backup.kind != "FACTORY_ORIGINAL":
        raise ValueError(f"бэкап {backup.backup_id} не заводской архив, а {backup.kind}")
    return FactoryOriginalRef.model_validate(
        {
            "backup_id": backup.backup_id,
            "content": backup.content,
            "archive_relpath": backup.archive_relpath,
            "index_sha256": backup.index_sha256,
            "created_at": backup.created_at,
        }
    )
