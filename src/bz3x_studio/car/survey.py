"""Фаза 0: что стоит в машине. Только чтение, ни одна проба ничего не меняет.

Сырой вывод каждой команды сохраняется как есть: по нему потом собирается
паспорт (vehicle_profile) и OEM-интроспектор этапа 3. Разбор отделён от запуска,
поэтому разборщики проверяются тестами на записанном выводе AAOS 14.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from bz3x_studio.contracts.vehicle_profile import BuildInfo
from bz3x_studio.identity import mask_vin
from bz3x_studio.twin.faults import parse_df_available_kib
from bz3x_studio.twin.parity import (
    DisplayFact,
    ParsedUser,
    parse_displays,
    parse_int,
    parse_packages,
    parse_user_list,
)
from bz3x_studio.unit_serial import serial_from_props

FIVE_GIB = 5 * 1024**3
# VHAL INFO_VIN (0x11100100). Читается, только если производитель открыл его для shell.
VHAL_INFO_VIN = "286261504"
AUTOMOTIVE_FEATURE = "android.hardware.type.automotive"

# Пробы: имя -> команда adb shell. Все только читают состояние.
SURVEY_PROBES: dict[str, tuple[str, ...]] = {
    "getprop": ("getprop",),
    "users": ("pm", "list", "users"),
    "current_user": ("am", "get-current-user"),
    "features": ("pm", "list", "features"),
    "packages_all": ("pm", "list", "packages", "--show-versioncode"),
    "packages_third_party": ("pm", "list", "packages", "-3", "--show-versioncode"),
    "displays": ("dumpsys", "display"),
    "sf_displays": ("dumpsys", "SurfaceFlinger", "--display-id"),
    "selinux": ("getenforce",),
    "data_free": ("df", "-k", "/data"),
    "services": ("service", "list"),
    "settings_global": ("settings", "list", "global"),
    "settings_secure": ("settings", "list", "secure"),
    "settings_system": ("settings", "list", "system"),
    "overlays": ("cmd", "overlay", "list"),
    "vhal_vin": ("cmd", "car_service", "get-property-value", VHAL_INFO_VIN),
}

_PROP = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$", re.MULTILINE)
# Эмулятор отдаёт и VIN с буквой I (1GCARVIN123456789), поэтому без фильтра букв.
_VHAL_STRING = re.compile(r"\bstring:\s*([A-Z0-9]{17})\b")


@dataclass(frozen=True, slots=True)
class ProbeOutput:
    name: str
    command: str
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True, slots=True)
class SurveyFacts:
    props: dict[str, str]
    build: BuildInfo | None
    build_error: str | None
    serialno: str | None
    automotive: bool
    headless_system_user: bool
    selinux: str
    current_user: int | None
    users: tuple[ParsedUser, ...]
    data_free_bytes: int | None
    displays: tuple[DisplayFact, ...]
    packages_total: int
    packages_third_party: int
    vhal_vin: str | None
    ab_update: bool
    slot_suffix: str
    warnings: tuple[str, ...] = field(default_factory=tuple)


def parse_getprop(text: str) -> dict[str, str]:
    return {match.group(1): match.group(2) for match in _PROP.finditer(text)}


def parse_df_free_bytes(text: str) -> int | None:
    """Свободно на /data. В AAOS 14 df показывает точку монтирования /data/user/0."""
    try:
        return parse_df_available_kib(text) * 1024
    except (ValueError, IndexError):
        return None


def parse_vhal_vin(text: str) -> str | None:
    """VIN из ответа `cmd car_service get-property-value` (поле string: ...)."""
    match = _VHAL_STRING.search(text)
    return match.group(1) if match else None


def build_info_from_props(props: dict[str, str]) -> BuildInfo:
    """Сборка ПО из getprop. Нет свойства или чужой формат: ValidationError/ValueError."""
    patch = props.get("ro.build.version.security_patch", "")
    return BuildInfo.model_validate(
        {
            "fingerprint": props.get("ro.build.fingerprint", ""),
            "build_id": props.get("ro.build.id", ""),
            "incremental": props.get("ro.build.version.incremental", ""),
            "display_id": props.get("ro.build.display.id", ""),
            "release": props.get("ro.build.version.release", ""),
            "sdk_int": int(props.get("ro.build.version.sdk", "0") or 0),
            "security_patch": date.fromisoformat(patch) if patch else None,
            "build_date_utc": int(props.get("ro.build.date.utc", "0") or 0),
            "build_type": props.get("ro.build.type", ""),
            "build_tags": props.get("ro.build.tags", ""),
            "evidence": ("getprop",),
        }
    )


Shell = Callable[[tuple[str, ...]], ProbeOutput]


def run_probes(shell: Shell) -> dict[str, ProbeOutput]:
    outputs = {name: shell(command) for name, command in SURVEY_PROBES.items()}
    try:
        driver = parse_int(outputs["current_user"].stdout)
    except ValueError:
        return outputs
    outputs["packages_driver"] = shell(
        ("pm", "list", "packages", "--show-versioncode", "--user", str(driver))
    )
    return outputs


def analyze(outputs: dict[str, ProbeOutput]) -> SurveyFacts:
    def out(name: str) -> str:
        probe = outputs.get(name)
        return probe.stdout if probe is not None and probe.ok else ""

    warnings: list[str] = []
    props = parse_getprop(out("getprop"))
    build: BuildInfo | None = None
    build_error: str | None = None
    try:
        build = build_info_from_props(props)
    except (ValidationError, ValueError) as exc:
        build_error = str(exc).splitlines()[0]
        warnings.append("Сборку ПО не удалось разобрать: " + build_error)
    try:
        current_user: int | None = parse_int(out("current_user"))
    except ValueError:
        current_user = None
        warnings.append("Не удалось узнать активного пользователя (am get-current-user).")
    features = {line.removeprefix("feature:").split("=")[0] for line in out("features").split()}
    serialno = serial_from_props(props)
    return SurveyFacts(
        props=props,
        build=build,
        build_error=build_error,
        serialno=serialno,
        automotive=AUTOMOTIVE_FEATURE in features,
        headless_system_user=props.get("ro.fw.mu.headless_system_user") == "true",
        selinux=out("selinux").strip() or "не прочитан",
        current_user=current_user,
        users=tuple(parse_user_list(out("users"))),
        data_free_bytes=parse_df_free_bytes(out("data_free")),
        displays=parse_displays(out("displays")),
        packages_total=len(parse_packages(out("packages_all"))),
        packages_third_party=len(parse_packages(out("packages_third_party"))),
        vhal_vin=parse_vhal_vin(out("vhal_vin")),
        ab_update=props.get("ro.build.ab_update") == "true",
        slot_suffix=props.get("ro.boot.slot_suffix", ""),
        warnings=tuple(warnings),
    )


def save_raw(outputs: dict[str, ProbeOutput], directory: Path) -> None:
    raw = directory / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    for name, probe in outputs.items():
        text = f"$ {probe.command}\n# код {probe.returncode}\n{probe.stdout}"
        if probe.stderr.strip():
            text += f"\n# stderr\n{probe.stderr}"
        (raw / f"{name}.txt").write_text(text, encoding="utf-8")


def _screen(display: DisplayFact) -> str:
    dpi = f" {display.density_dpi} dpi" if display.density_dpi else ""
    return f"{display.width_px}×{display.height_px}{dpi}"


def _gb(value: int) -> str:
    return f"{value / 1024**3:.1f} ГБ"


@dataclass(frozen=True, slots=True)
class Verdict:
    level: str  # OK, ВНИМАНИЕ, СТОП
    text: str


def vin_verdict(vhal_vin: str | None, registry_vin: str, *, emulator: bool) -> Verdict:
    """В тексте только маски VIN: папку отчёта оператор передаёт разработчику."""
    documents = mask_vin(registry_vin)
    if vhal_vin is None:
        return Verdict(
            "ВНИМАНИЕ",
            "VIN из машины не читается: сверьте VIN на табличке под лобовым стеклом "
            f"с документами ({documents}).",
        )
    if vhal_vin == registry_vin:
        return Verdict("OK", f"VIN машины совпал с документами ({documents}).")
    if emulator:
        return Verdict("ВНИМАНИЕ", "Двойник отдаёт свой VIN: это не машина клиента.")
    return Verdict(
        "СТОП",
        f"VIN машины {mask_vin(vhal_vin)}, а в документах {documents}: подключена не та машина.",
    )


def verdicts(
    facts: SurveyFacts, *, vin_item: Verdict, registry_items: list[Verdict]
) -> list[Verdict]:
    result: list[Verdict] = [Verdict("OK", "Связь с машиной есть: отладка открыта."), vin_item]
    result.append(
        Verdict("OK", "Это Android Automotive.")
        if facts.automotive
        else Verdict("ВНИМАНИЕ", "Нет признака Android Automotive: это не магнитола AAOS?")
    )
    if facts.build is not None:
        kind = {"user": "серийная", "userdebug": "инженерная", "eng": "инженерная"}
        result.append(
            Verdict(
                "OK",
                f"ПО: Android {facts.build.release} (API {facts.build.sdk_int}), сборка "
                f"{facts.build.display_id}, {kind.get(facts.build.build_type, '')} "
                f"({facts.build.build_type}).",
            )
        )
    else:
        result.append(Verdict("ВНИМАНИЕ", f"ПО не разобрано: {facts.build_error}"))
    # Версия прошивки GTMC (как в manifest.txt флешки): видно, стоит ли уже русская 16.08_R.
    gtmc = sorted({v for v in facts.props.values() if re.fullmatch(r"GTMC_[A-Za-z0-9_.]+", v)})
    if gtmc:
        result.append(Verdict("OK", "Прошивка магнитолы: " + ", ".join(gtmc[:3]) + "."))
    result.extend(registry_items)
    selinux_ok = facts.selinux == "Enforcing"
    result.append(Verdict("OK" if selinux_ok else "ВНИМАНИЕ", f"Защита SELinux: {facts.selinux}."))
    if facts.data_free_bytes is None:
        result.append(Verdict("ВНИМАНИЕ", "Свободное место не прочитано."))
    elif facts.data_free_bytes >= FIVE_GIB:
        result.append(Verdict("OK", f"Свободно {_gb(facts.data_free_bytes)} (нужно 5 ГБ)."))
    else:
        result.append(
            Verdict("СТОП", f"Свободно {_gb(facts.data_free_bytes)}, для работы нужно 5 ГБ.")
        )
    if facts.current_user is not None:
        driver = next((u for u in facts.users if u.user_id == facts.current_user), None)
        name = f" «{driver.name}»" if driver else ""
        result.append(Verdict("OK", f"Водитель: пользователь {facts.current_user}{name}."))
    physical = [d for d in facts.displays if d.physical]
    virtual = [d for d in facts.displays if not d.physical]
    text = f"Экраны Android: физических {len(physical)}"
    if physical:
        text += " (" + "; ".join(_screen(d) for d in physical) + ")"
    if virtual:
        text += f", виртуальных {len(virtual)} (" + "; ".join(_screen(d) for d in virtual) + ")"
    result.append(Verdict("OK" if physical else "ВНИМАНИЕ", text + "."))
    slots = f"да, активный {facts.slot_suffix}" if facts.ab_update else "нет"
    result.append(Verdict("OK", f"Слоты обновления A/B: {slots}."))
    result.append(
        Verdict(
            "OK",
            f"Приложений: {facts.packages_total}, из них установлено поверх завода: "
            f"{facts.packages_third_party}.",
        )
    )
    result.extend(Verdict("ВНИМАНИЕ", warning) for warning in facts.warnings)
    return result


def overall(items: list[Verdict]) -> str:
    levels = {item.level for item in items}
    if "СТОП" in levels:
        return "СТОП: дальше с этой машиной не работать, пока причина не устранена."
    if "ВНИМАНИЕ" in levels:
        return "Сведения собраны. Есть пункты «ВНИМАНИЕ»: их разберёт следующий этап."
    return "Сведения собраны полностью, замечаний нет."


def render_report(
    *,
    model: str,
    registry_vin: str,
    serial: str,
    items: list[Verdict],
    directory: Path,
    stamp: str,
) -> str:
    lines = [
        "bZ3X-RU Studio. Фаза 0: проверка машины (только чтение)",
        "=" * 56,
        f"Машина:   {model}, VIN {mask_vin(registry_vin)}",
        f"Устройство adb: {serial}",
        f"Время (UTC): {stamp}",
        "",
        "В машине ничего не изменено: программа только читала настройки и списки.",
        "",
    ]
    width = max(len(item.level) for item in items)
    lines += [f"{item.level:<{width}}  {item.text}" for item in items]
    lines += [
        "",
        "Итог: " + overall(items),
        "",
        f"Подробные данные: {directory / 'raw'}",
        "Эту папку целиком передайте разработчику: по ней собирается паспорт машины.",
    ]
    return "\n".join(lines) + "\n"


def write_survey(
    directory: Path,
    *,
    facts: SurveyFacts,
    items: list[Verdict],
    report_text: str,
    registry_vin: str,
) -> Path:
    payload = {
        "vin_masked": mask_vin(registry_vin),
        "verdicts": [asdict(item) for item in items],
        "build": facts.build.model_dump(mode="json") if facts.build else None,
        "build_error": facts.build_error,
        "serialno": facts.serialno,
        "automotive": facts.automotive,
        "headless_system_user": facts.headless_system_user,
        "selinux": facts.selinux,
        "current_user": facts.current_user,
        "users": [asdict(user) for user in facts.users],
        "data_free_bytes": facts.data_free_bytes,
        "displays": [asdict(display) for display in facts.displays],
        "packages_total": facts.packages_total,
        "packages_third_party": facts.packages_third_party,
        "vhal_vin_read": facts.vhal_vin is not None,
        "ab_update": facts.ab_update,
        "slot_suffix": facts.slot_suffix,
    }
    (directory / "survey.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = directory / "ОТЧЁТ.txt"
    # BOM: старый Блокнот Windows без него показывает кириллицу кракозябрами.
    report.write_text(report_text, encoding="utf-8-sig")
    return report
