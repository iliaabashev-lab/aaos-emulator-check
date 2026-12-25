"""Сборщик паспорта машины (VehicleProfile) из проб Фазы 0 и ответов оператора.

Каждый раздел паспорта ссылается на пробы, из которых он собран, и на
подтверждения оператора. Чего машина не сообщает, то паспорт помечает как
неизвестное (UNKNOWN, None), а не угадывает: решение о записи принимает
VehicleProfile.write_blockers и план модуля.
"""

from __future__ import annotations

import base64
import binascii
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from bz3x_studio import __version__
from bz3x_studio.car.attest import OperatorAnswers
from bz3x_studio.car.parsers import (
    DisplayDetail,
    parse_display_details,
    parse_occupant_displays,
    parse_vhal_value,
)
from bz3x_studio.car.phase0 import VHAL_PROBES, Capabilities, Probe, out
from bz3x_studio.car.survey import build_info_from_props
from bz3x_studio.contracts.common import INSTALLED_PACKAGE_PATTERN
from bz3x_studio.contracts.vehicle_profile import (
    BuildInfo,
    CapabilityState,
    CyrillicCoverage,
    LocalizationLevel,
    VehicleProfile,
    is_protected_package_name,
)
from bz3x_studio.contracts.vhal import IgnitionState, StandardProperty, VehicleGear, decode_prop_id
from bz3x_studio.identity import mask_vin
from bz3x_studio.introspector.fonts import FontCoverage, russian_coverage
from bz3x_studio.twin.parity import parse_wm_density
from bz3x_studio.unit_serial import NOT_READ, serial_from_props

ATT_VIN = "op-vin"
ATT_READY = "att-ready"
ATT_SEAT = "att-seat"
ATT_FACE = "att-face"
ATT_KEY = "att-key"
ATT_OTA = "att-ota"
ATT_UPDATE = "att-update"
ATT_VOLTAGE = "att-voltage"
ATT_HIDE = "att-hide-list"

_USER_FLAGS = {
    0x1: "PRIMARY",
    0x2: "ADMIN",
    0x4: "GUEST",
    0x8: "RESTRICTED",
    0x10: "INITIALIZED",
    0x20: "MANAGED_PROFILE",
    0x40: "DISABLED",
    0x80: "QUIET_MODE",
    0x100: "EPHEMERAL",
    0x200: "DEMO",
    0x400: "FULL",
    0x800: "SYSTEM",
    0x1000: "PROFILE",
}
_PACKAGE_LINE = re.compile(r"^package:([A-Za-z][\w.]*)(.*)$", re.MULTILINE)
_VERSION_FIELD = re.compile(r"versionCode:(\d+)")
_INSTALLER_FIELD = re.compile(r"installer=([A-Za-z][\w.]*)")
_INSTALLED_NAME = re.compile(INSTALLED_PACKAGE_PATTERN)


def _valid_package(name: str) -> bool:
    return len(name) <= 255 and _INSTALLED_NAME.fullmatch(name) is not None


_SERVICE_LINE = re.compile(r"^\s*\d+\s+([^:\s]+):\s*\[([^\]]*)\]", re.MULTILINE)
_OEM_SERVICE_MARKERS = ("vendor", "qnx", "vehicle", "cluster", "car", "gac", "gtmc", "hab", "ivi")
# Ветка прошивки GAC: «… S502 release-keys» и «GTMC_AY5T_AVNT_S273_260828_16.08_R».
# \b не видит границу между «_» и «S», поэтому граница задана явно.
_BRANCH = re.compile(r"(?<![A-Za-z0-9])(S\d{3})(?![0-9])")
_BRANCH_PROPS = ("ro.build.display.id", "ro.build.version.incremental", "ro.build.description")
# Клавиатуры с русской раскладкой (пакет IME из `ime list -s`).
CYRILLIC_IME_PACKAGES = frozenset(
    {
        "com.google.android.inputmethod.latin",
        "com.android.inputmethod.latin",
        "ru.yandex.androidkeyboard",
        "com.touchtype.swiftkey",
        "com.samsung.android.honeyboard",
        "org.futo.inputmethod.latin",
        "helium314.keyboard",
    }
)


class ProfileBuildError(ValueError):
    """Паспорт не собирается: причина словами для оператора."""


@dataclass(frozen=True, slots=True)
class BuiltProfile:
    profile: VehicleProfile
    notes: tuple[str, ...]


def _flags(hex_flags: str) -> tuple[str, ...]:
    value = int(hex_flags, 16) if hex_flags else 0
    return tuple(name for bit, name in _USER_FLAGS.items() if value & bit)[:16]


def _settings_map(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key.strip()] = value.strip()
    return result


def _attestation(
    attestation_id: str, statement: str, passed: bool | None, answers: OperatorAnswers
) -> dict[str, Any]:
    """passed=None: оператор ответил «не проверить» (только данные владельца)."""
    result = "unchecked" if passed is None else "passed" if passed else "failed"
    return {
        "attestation_id": attestation_id,
        "statement": statement,
        "result": result,
        "operator": answers.operator[:80] or "оператор",
        "at": answers.answered_at.isoformat(),
    }


def _probe_records(probes: dict[str, Probe]) -> list[dict[str, Any]]:
    return [
        {
            "probe_id": name,
            "argv": list(probe.argv[:64]),
            "exit_code": probe.returncode,
            "stdout_sha256": probe.stdout_sha256,
            "captured_at": probe.captured_at.isoformat(),
            "duration_ms": probe.duration_ms,
        }
        for name, probe in probes.items()
    ]


def _build(probes: dict[str, Probe], props: dict[str, str]) -> dict[str, Any]:
    try:
        build: BuildInfo = build_info_from_props(props)
    except (ValidationError, ValueError) as exc:
        raise ProfileBuildError(f"Сборка ПО не разобрана: {str(exc).splitlines()[0]}") from exc
    data = build.model_dump(mode="json")
    data["oem_branch"] = firmware_branch(props)
    return data


def firmware_branch(props: dict[str, str]) -> str | None:
    """S273, S222 и т. п. из свойств сборки; None, если ветка не указана."""
    for name in _BRANCH_PROPS:
        found = _BRANCH.search(props.get(name, ""))
        if found:
            return found.group(1)
    return None


def _ime_package(component: str) -> str:
    return component.split("/", 1)[0]


def head_unit_facts(
    probes: dict[str, Probe], props: dict[str, str], registry_vin: str
) -> dict[str, Any]:
    """Свойства головного устройства для сверки и слоя автономности (раздел head_unit)."""
    global_settings = _settings_map(out(probes, "settings_global"))
    secure = _settings_map(out(probes, "settings_driver_secure"))
    imes = tuple(
        line.strip()
        for line in out(probes, "ime_driver").splitlines()
        if "/" in line and not line.startswith(" ")
    )[:64]
    default_ime = secure.get("default_input_method") or None
    known = {_ime_package(item) for item in imes}
    if default_ime:
        known.add(_ime_package(default_ime))
    cyrillic: bool | None = bool(known & CYRILLIC_IME_PACKAGES) if known else None
    vin_prop = props.get("persist.sys.vehicle.vin", "").strip().upper()
    boot_id = out(probes, "boot_id").strip() or None
    alarm = probes.get("alarm_help")
    evidence = ["getprop", "settings_global"]
    for name in ("boot_id", "alarm_help", "ime_driver", "settings_driver_secure"):
        if name in probes:
            evidence.append(name)
    return {
        "evidence": evidence,
        "vin_prop_matches": (vin_prop == registry_vin) if len(vin_prop) == 17 else None,
        "gac_serial": props.get("persist.sys.gac.serial.number") or None,
        "tbox_sw_version": props.get("sys.vehicle.gac.tbox.swversion") or None,
        "display_id": props.get("ro.build.display.id") or None,
        "serialno": serial_from_props(props),
        "slot_suffix": props.get("ro.boot.slot_suffix") or None,
        "boot_id": boot_id[:64] if boot_id else None,
        "timezone": props.get("persist.sys.timezone") or None,
        "auto_time_zone": global_settings.get("auto_time_zone") or None,
        "ntp_server": global_settings.get("ntp_server") or None,
        "input_methods": imes,
        "default_input_method": default_ime,
        "cyrillic_ime": cyrillic,
        "timezone_command": ("set-timezone" in alarm.stdout) if alarm and alarm.ok else None,
    }


def _security(
    caps: Capabilities, props: dict[str, str], probes: dict[str, Probe]
) -> dict[str, Any]:
    boot_state = props.get("ro.boot.verifiedbootstate", "").lower()
    if boot_state not in {"green", "yellow", "orange", "red"}:
        boot_state = "unknown"
    locked: bool | None = None
    flash = props.get("ro.boot.flash.locked")
    device_state = props.get("ro.boot.vbmeta.device_state", "").lower()
    if flash in {"0", "1"}:
        locked = flash == "1"
    elif device_state in {"locked", "unlocked"}:
        locked = device_state == "locked"
    verity_mode = props.get("ro.boot.veritymode", "").lower()
    verity: bool | None = None
    if verity_mode in {"enforcing", "eio", "logging"}:
        verity = True
    elif verity_mode == "disabled":
        verity = False
    selinux = caps.selinux
    if selinux not in {"Enforcing", "Permissive", "Disabled"}:
        # Не прочитан. Паспорт принимает только сборку user, а её init не умеет запускаться
        # с выключенным SELinux; само «не прочитан» видно оператору в списке прав.
        selinux = "Enforcing"
    su_probe = probes.get("su")
    su_found = su_probe is not None and su_probe.ok and bool(su_probe.stdout.strip())
    return {
        "evidence": ["getprop", "id", "selinux", "su"],
        "verified_boot_state": boot_state,
        "bootloader_locked": locked,
        "verity_enabled": verity,
        "selinux": selinux,
        "debuggable": props.get("ro.debuggable") == "1",
        "adb_shell_uid": caps.uid,
        "root_available": caps.uid == 0 or su_found,
    }


def _overlays(caps: Capabilities, probes: dict[str, Probe]) -> dict[str, Any]:
    listing = probes.get("overlays")
    if caps.cmd_services is not None and "overlay" not in caps.cmd_services:
        manager = CapabilityState.ABSENT
    elif listing is not None and listing.ok:
        manager = CapabilityState.AVAILABLE
    elif listing is not None and re.search(
        r"(?i)security|permission", listing.stderr + listing.stdout
    ):
        manager = CapabilityState.BLOCKED
    else:
        manager = CapabilityState.UNKNOWN
    sdk = caps.sdk or 0
    help_text = out(probes, "overlay_help")
    if sdk < 31 or manager is not CapabilityState.AVAILABLE:
        fabricated = CapabilityState.ABSENT if sdk < 31 else CapabilityState.UNKNOWN
    elif "fabricate" in help_text:
        fabricated = CapabilityState.AVAILABLE
    else:
        fabricated = CapabilityState.ABSENT
    strings = (
        CapabilityState.UNKNOWN
        if fabricated is CapabilityState.AVAILABLE
        else CapabilityState.ABSENT
    )
    return {
        "evidence": ["overlays", "overlay_help", "cmd_services"],
        "overlay_manager_cmd": manager.value,
        "fabricated_overlays": fabricated.value,
        "fabricated_string_values": strings.value,
    }


def _state(value: bool | None) -> str:
    if value is None:
        return CapabilityState.UNKNOWN.value
    return (CapabilityState.AVAILABLE if value else CapabilityState.BLOCKED).value


# Размер экрана в строке `am get-config`: config: ...-xhdpi-...-2560x1440-v30.
_SCREEN_SIZE = re.compile(r"^config: \S*-(\d{3,4})x(\d{3,4})(?:-|$)", re.MULTILINE)


def _displays(probes: dict[str, Probe]) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    details = parse_display_details(out(probes, "displays"))
    zones = parse_occupant_displays(out(probes, "occupant_zones"))
    if not details:
        screen = _SCREEN_SIZE.search(out(probes, "config"))
        if screen is None:
            raise ProfileBuildError("Экраны не прочитаны (dumpsys display, am get-config).")
        width, height = int(screen.group(1)), int(screen.group(2))
        main = DisplayDetail(
            0, "", "UNKNOWN", width, height, None, None, None, None, frozenset(), None
        )
        details = (main,)
        notes.append("dumpsys display не разобран: размер экрана взят из am get-config.")
    by_id = {display.display_id: display for display in details}
    main_ids = sorted(
        display_id for display_id, kind in zones.items() if kind == "MAIN" and display_id in by_id
    )
    if main_ids:
        center_id = main_ids[0]
    elif 0 in by_id:
        # Display.DEFAULT_DISPLAY: константа Android для основного экрана.
        center_id = 0
        notes.append(
            "Зоны водителя не прочитаны: центральный экран взят как основной дисплей Android."
        )
    else:
        raise ProfileBuildError("Центральный экран не найден среди дисплеев Android.")
    cluster_ids = sorted(
        display_id
        for display_id, kind in zones.items()
        if kind == "INSTRUMENT_CLUSTER" and display_id in by_id
    )
    fallback_density = None
    try:
        fallback_density = parse_wm_density(out(probes, "wm_density"))
    except ValueError:
        fallback_density = None

    def entry(display: DisplayDetail, role: str) -> dict[str, Any] | None:
        density = display.density_dpi or (fallback_density if role == "center" else None)
        if density is None or not 80 <= density <= 800:
            return None
        if not (0 < display.width_px <= 8192 and 0 < display.height_px <= 8192):
            return None
        return {
            "display_id": display.display_id,
            "role": role,
            "width_px": display.width_px,
            "height_px": display.height_px,
            "density_dpi": density,
            "physical_diagonal_in": display.diagonal_in,
        }

    items: list[dict[str, Any]] = []
    center = entry(by_id[center_id], "center")
    if center is None:
        raise ProfileBuildError(f"У центрального экрана {center_id} не прочитана плотность.")
    items.append(center)
    for display in details:
        if display.display_id == center_id or len(items) >= 8:
            continue
        if display.display_id in cluster_ids:
            role = "cluster"
        elif display.physical or display.display_id in zones:
            role = "other"
        else:
            continue
        item = entry(display, role)
        if item is not None:
            items.append(item)
    has_cluster = any(item["role"] == "cluster" for item in items)
    if has_cluster:
        domain: str | None = "android"
    elif cluster_ids:
        domain = None
        notes.append(
            f"Дисплей приборки {cluster_ids[0]} есть в зонах водителя, но его размер или "
            "плотность не прочитаны: домен приборки неизвестен."
        )
    elif zones:
        domain = "qnx"
        notes.append(
            "Дисплея приборки среди экранов Android нет: приборку рисует другой домен (QNX)."
        )
    else:
        domain = None
        notes.append("Зоны CarOccupantZoneService не прочитаны: домен приборки неизвестен.")
    return (
        {
            "evidence": ["displays", "occupant_zones", "wm_density"],
            "android_displays": items,
            "cluster_domain": domain,
        },
        notes,
    )


def _packages(
    probes: dict[str, Probe], hide_list: tuple[str, ...]
) -> tuple[list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    driver_text = out(probes, "packages_driver")
    system = {m.group(1) for m in _PACKAGE_LINE.finditer(out(probes, "packages_system"))}
    disabled = {m.group(1) for m in _PACKAGE_LINE.finditer(out(probes, "packages_driver_disabled"))}
    installers: dict[str, str] = {}
    for match in _PACKAGE_LINE.finditer(out(probes, "packages_driver_installer")):
        installer = _INSTALLER_FIELD.search(match.group(2))
        if installer and installer.group(1) != "null" and _valid_package(installer.group(1)):
            installers[match.group(1)] = installer.group(1)
    wanted = set(hide_list)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    odd: list[str] = []
    for match in _PACKAGE_LINE.finditer(driver_text):
        name = match.group(1)
        if name in seen or len(records) >= 4096:
            continue
        seen.add(name)
        # Строка, которую паспорт не примет, не должна останавливать проверку всей машины.
        if not _valid_package(name):
            odd.append(name[:80])
            continue
        version = _VERSION_FIELD.search(match.group(2))
        record: dict[str, Any] = {
            "name": name,
            "version_code": int(version.group(1)) if version else 0,
            "system": name in system,
            "enabled_for_driver": name not in disabled,
            "installer": installers.get(name),
            "category": "system" if name in system else "unknown",
            "hide_policy": "protected",
            "hide_confirmation": None,
        }
        if name in wanted:
            # Без точки ставимого приложения не бывает: такое имя тоже не скрывается.
            if is_protected_package_name(name) or "." not in name:
                notes.append(
                    f"{name} в списке скрытия, но это пакет производителя или Android: "
                    "не скрывается."
                )
            else:
                record.update(
                    category="media", hide_policy="hideable_confirmed", hide_confirmation=ATT_HIDE
                )
        records.append(record)
    if odd:
        notes.append(
            f"Пакетов с необычным именем пропущено: {len(odd)} ({', '.join(odd[:5])}). "
            "Программа их не трогает."
        )
    hidden_or_kept = {
        m.group(1) for m in _PACKAGE_LINE.finditer(out(probes, "packages_driver_all"))
    }
    for name in sorted(wanted - seen):
        if name in hidden_or_kept:
            notes.append(f"{name} из списка скрытия у водителя уже скрыт: скрывать нечего.")
        else:
            notes.append(f"{name} из списка скрытия у водителя не установлен.")
    if not records:
        raise ProfileBuildError("Список приложений водителя не прочитан (pm list packages --user).")
    return records, notes


def _oem(probes: dict[str, Probe]) -> dict[str, Any]:
    properties: list[dict[str, Any]] = []
    bindings: list[dict[str, Any]] = []
    capability_of = {
        StandardProperty.GEAR_SELECTION: "gear_selection",
        StandardProperty.PARKING_BRAKE_ON: "parking_brake",
        StandardProperty.IGNITION_STATE: "ignition_state",
        StandardProperty.PERF_VEHICLE_SPEED: "vehicle_speed",
    }
    for name, prop in VHAL_PROBES.items():
        probe = probes.get(name)
        if probe is None or not probe.ok or parse_vhal_value(probe.stdout) is None:
            continue
        properties.append(
            {
                "prop_id": prop.value,
                "name": prop.name,
                "access": "read",
                "value_type": decode_prop_id(prop.value).value_type.value,
            }
        )
        bindings.append(
            {
                "evidence": [name],
                "capability": capability_of[prop],
                "kind": "vhal_standard",
                "prop_id": prop.value,
                "area_ids": [0],
                "writable": False,
            }
        )
    services: list[dict[str, Any]] = []
    for match in _SERVICE_LINE.finditer(out(probes, "services")):
        service, interface = match.group(1), match.group(2).strip()
        lowered = service.lower()
        if not any(marker in lowered for marker in _OEM_SERVICE_MARKERS):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-/@:]{1,160}", service) or len(services) >= 1024:
            continue
        services.append({"name": service, "interface": interface[:200] or None})
    return {"vhal_properties": properties, "services": services, "bindings": bindings}


def _font_coverage(probes: dict[str, Probe]) -> FontCoverage:
    """Кириллица по cmap выгруженного шрифта; нет файла или он не читается: UNKNOWN."""
    encoded = out(probes, "font_data")
    if not encoded:
        return FontCoverage(CyrillicCoverage.UNKNOWN)
    try:
        data = base64.b64decode("".join(encoded.split()), validate=True)
    except (binascii.Error, ValueError):
        return FontCoverage(CyrillicCoverage.UNKNOWN)
    return russian_coverage(data)


def _int_value(probes: dict[str, Probe], name: str) -> int | None:
    value = parse_vhal_value(out(probes, name))
    if value is None:
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def build_profile(
    probes: dict[str, Probe],
    caps: Capabilities,
    answers: OperatorAnswers,
    *,
    registry_vin: str,
    hide_list: tuple[str, ...] = (),
    planned_install_bytes: int = 0,
    captured_at: datetime,
    trust_vhal_vin: bool = True,
    atrv_voltage: float | None = None,
) -> BuiltProfile:
    """Паспорт из проб и ответов. trust_vhal_vin=False: двойник со своим VIN в VHAL.

    atrv_voltage: напряжение бортсети, измеренное ELS27 (ATRV); заменяет ответ оператора.
    """
    problems = caps.problems()
    if problems:
        raise ProfileBuildError(" ".join(problems))
    props = caps.props
    notes: list[str] = []
    if caps.driver_user_id is None or caps.uid is None:
        raise ProfileBuildError("Активный пользователь или права adb не прочитаны.")
    vhal_vin = parse_vhal_value(out(probes, "vhal_vin")) if trust_vhal_vin else None
    if vhal_vin is not None and re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vhal_vin):
        if vhal_vin != registry_vin:
            raise ProfileBuildError(
                f"VIN машины {mask_vin(vhal_vin)}, а в документах {mask_vin(registry_vin)}: "
                "подключена не та машина."
            )
        vin_source, vin_evidence = "vhal_info_vin", ["vhal_vin"]
    else:
        vin_source, vin_evidence = "operator_document", [ATT_VIN]
    head_unit = head_unit_facts(probes, props, registry_vin)
    if trust_vhal_vin and head_unit["vin_prop_matches"] is False:
        raise ProfileBuildError(
            "VIN в свойстве persist.sys.vehicle.vin не совпадает с документами: "
            "подключена не та машина."
        )
    serial = serial_from_props(props)
    if serial is None:
        serial = NOT_READ
        notes.append("Серийный номер магнитолы не прочитан: машину опознают VIN и сборка ПО.")
    ab_update = props.get("ro.build.ab_update") == "true"
    slot = props.get("ro.boot.slot_suffix", "")
    if ab_update and slot not in {"_a", "_b"}:
        # Слот нужен только для сверки после перезагрузки; о скачанном обновлении
        # отвечает оператор, его «нет» по-прежнему запрещает запись.
        ab_update = False
        notes.append("Активный слот A/B не прочитан: сверка слота после перезагрузки пропущена.")
    users = []
    driver_id = caps.driver_user_id
    for user in caps.users:
        users.append(
            {
                "user_id": user.user_id,
                "serial_number": user.user_id,
                "name": user.name[:64],
                "flags": list(_flags(user.flags_hex)),
                "running": user.running,
            }
        )
    if atrv_voltage is not None:
        voltage_source, voltage = "elm327_atrv", round(atrv_voltage, 2)
    elif answers.voltage_12v is not None:
        voltage_source, voltage = "operator_multimeter", answers.voltage_12v
    else:
        voltage_source, voltage = "none", None
    displays, display_notes = _displays(probes)
    notes.extend(display_notes)
    packages, package_notes = _packages(probes, hide_list)
    notes.extend(package_notes)
    features = {
        line.removeprefix("feature:").split("=")[0] for line in out(probes, "features").split()
    }
    global_settings = _settings_map(out(probes, "settings_global"))
    fonts = [
        name for name in out(probes, "fonts").split() if name.endswith((".ttf", ".otf", ".ttc"))
    ]
    font_cover = _font_coverage(probes)
    clock_text = out(probes, "clock").strip()
    clock_offset = None
    if clock_text.isdigit() and "clock" in probes:
        clock_offset = (int(clock_text) - int(probes["clock"].captured_at.timestamp())) * 1000
    captive_mode = global_settings.get("captive_portal_mode")
    captive_url = global_settings.get("captive_portal_https_url")
    wifi_text = out(probes, "wifi").lower()
    gear = _int_value(probes, "vhal_gear")
    ignition = _int_value(probes, "vhal_ignition")
    brake = parse_vhal_value(out(probes, "vhal_parking_brake"))
    attestations = [
        _attestation(
            ATT_READY, "Режим READY, селектор P, стояночный тормоз затянут", answers.ready, answers
        ),
        _attestation(
            ATT_SEAT, "Память положений сидений владельца работает", answers.seat_memory_ok, answers
        ),
        _attestation(
            ATT_FACE, "Face ID владельца работает или не настроен", answers.face_id_ok, answers
        ),
        _attestation(ATT_KEY, "Ключи владельца работают", answers.keys_ok, answers),
        _attestation(
            ATT_OTA, "Автообновление ПО по воздуху выключено", answers.ota_auto_update_off, answers
        ),
        _attestation(
            ATT_UPDATE,
            "Скачанного или ожидающего обновления нет",
            answers.no_pending_update,
            answers,
        ),
    ]
    unchecked = [item["statement"] for item in attestations if item["result"] == "unchecked"]
    if unchecked:
        notes.append(
            "Оператор не смог проверить без входа в профиль владельца: "
            + "; ".join(unchecked)
            + ". Запись разрешена, после визита проверьте это вместе с владельцем."
        )
    if vin_source == "operator_document":
        attestations.append(
            _attestation(ATT_VIN, f"VIN по документам: {mask_vin(registry_vin)}", True, answers)
        )
    if voltage is not None:
        where = "ELS27 (ATRV), разъём OBD" if voltage_source == "elm327_atrv" else "Мультиметр"
        attestations.append(
            _attestation(ATT_VOLTAGE, f"{where}: {voltage:.2f} В бортсети 12 В", True, answers)
        )
    if any(p["hide_confirmation"] for p in packages):
        attestations.append(
            _attestation(
                ATT_HIDE,
                "Скрытие медиаприложений из config/hide-packages.txt согласовано",
                True,
                answers,
            )
        )
    power_evidence = [ATT_READY] + ([ATT_VOLTAGE] if voltage is not None else [])
    power_evidence += [
        name for name in ("vhal_gear", "vhal_ignition", "vhal_parking_brake") if name in probes
    ]
    data: dict[str, Any] = {
        "profile_id": str(uuid.uuid4()),
        "tool_version": __version__,
        "captured_at": captured_at.isoformat(),
        "identity": {
            "evidence": [*vin_evidence, "getprop"],
            "vin": registry_vin,
            "vin_source": vin_source,
            "device_serial": serial,
            "model_designation": props.get("ro.product.model", "")[:40] or None,
        },
        "build": _build(probes, props),
        "slots": {
            "evidence": ["getprop", ATT_OTA, ATT_UPDATE],
            "ab_update": ab_update,
            "current_slot": slot if ab_update else None,
            "ota_state": "none" if answers.no_pending_update else "unknown",
            "ota_auto_update_disabled": answers.ota_auto_update_off,
            "inactive_slot_clean": answers.no_pending_update if ab_update else None,
        },
        "users": {
            "evidence": ["users", "current_user", "getprop"],
            "headless_system_user_mode": props.get("ro.fw.mu.headless_system_user") == "true",
            "system_user_id": 0,
            "driver_user_id": driver_id,
            "foreground_user_id": driver_id,
            "users": users,
        },
        "owner_data": {
            "seat_memory_attestation": ATT_SEAT,
            "face_id_attestation": ATT_FACE,
            "key_binding_attestation": ATT_KEY,
        },
        "storage": {
            "evidence": ["data_free"],
            "data_total_bytes": caps.data_total_bytes,
            "data_free_bytes": caps.data_free_bytes,
            "planned_install_bytes": planned_install_bytes,
        },
        "security": _security(caps, props, probes),
        "overlays": _overlays(caps, probes),
        "installer": {
            "evidence": ["pm_help", "shell_package"],
            "policy": "unknown",
            "session_install": _state(caps.can_install),
            "split_apk": _state(caps.can_install),
            "install_to_driver_user": _state(caps.can_install),
        },
        "localization_level": LocalizationLevel.L1B.value,
        "displays": displays,
        "packages": packages,
        "oem_capabilities": _oem(probes),
        "fonts": {
            "evidence": ["fonts", "font_data"] if "font_data" in probes else ["fonts"],
            "cyrillic_coverage": font_cover.coverage.value,
            "font_files_checked": len(fonts),
            "missing_codepoints_sample": list(font_cover.missing),
        },
        "network": {
            "evidence": ["features", "settings_global", "wifi", "clock"],
            "wifi_hardware": "android.hardware.wifi" in features,
            "wifi_connected": "connected to" in wifi_text or "is connected" in wifi_text,
            "captive_portal_mode": int(captive_mode) if captive_mode in {"0", "1", "2"} else None,
            "captive_portal_https_url": captive_url
            if captive_url and captive_url.startswith("https://")
            else None,
            "ntp_server": global_settings.get("ntp_server") or None,
            "clock_offset_ms": clock_offset,
        },
        "gps": {
            "evidence": ["features"],
            "gnss_present": "android.hardware.location.gps" in features,
            "has_fix": False,
            "reported_datum": "unknown",
        },
        "power": {
            "evidence": power_evidence,
            "voltage_source": voltage_source,
            "voltage_12v": voltage,
            "ignition": ignition if ignition in {s.value for s in IgnitionState} else None,
            "gear": gear if gear in {g.value for g in VehicleGear} else None,
            "parking_brake_on": None if brake is None else brake.lower() in {"true", "1"},
            "ready_attestation": ATT_READY,
        },
        "probes": _probe_records(probes),
        "attestations": attestations,
        "head_unit": head_unit,
    }
    try:
        profile = VehicleProfile.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ProfileBuildError(f"Паспорт не прошёл проверку: {where}: {first['msg']}") from exc
    return BuiltProfile(profile, tuple(notes))
