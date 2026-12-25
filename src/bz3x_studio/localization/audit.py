"""Аудит локализации: только чтение, два файла в папке Фазы 0.

localization_audit.json: языки профиля и работающей конфигурации, ветка прошивки,
покрытие кириллицы шрифтом, клавиатуры, наложения, часовой пояс и NTP, уровни
локализации, которые допускают права машины, и что из этого следует.

installed_packages_review.txt: каждый пакет водителя с версией, видимостью,
категорией и решением программы (скрывается, защищён, сторонний). Файл читает
оператор, когда решает, что вписать в config/hide-packages.txt.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.car.parsers import parse_config_locales
from bz3x_studio.car.phase0 import Probe, out
from bz3x_studio.contracts.vehicle_profile import (
    CyrillicCoverage,
    HidePolicy,
    VehicleProfile,
    allowed_localization_levels,
    recommended_localization_level,
)
from bz3x_studio.localization.center import TARGET_LOCALES, hide_protected

AUDIT_FILE = "localization_audit.json"
REVIEW_FILE = "installed_packages_review.txt"
# Ветка прошивки с русским пакетом обновления (флешка кнопки 0) и заводская китайская.
RUSSIAN_BRANCH = "S273"
FACTORY_BRANCH = "S222"


@dataclass(frozen=True, slots=True)
class AuditResult:
    audit_path: Path
    review_path: Path
    findings: tuple[str, ...]


def _findings(profile: VehicleProfile, config_locales: Sequence[str]) -> list[str]:
    found: list[str] = []
    branch = profile.build.oem_branch
    if branch == FACTORY_BRANCH:
        found.append(
            f"Стоит заводская прошивка {FACTORY_BRANCH}: русский пакет {RUSSIAN_BRANCH} ставится "
            "флешкой кнопки 0 (0-ФЛЕШКА), затем визит повторяется."
        )
    elif branch is None:
        found.append("Ветка прошивки не определена по ro.build.display.id.")
    if config_locales and config_locales[0] != TARGET_LOCALES[0]:
        found.append(f"Сейчас первым языком стоит {config_locales[0]}, а не {TARGET_LOCALES[0]}.")
    coverage = profile.fonts.cyrillic_coverage
    if coverage is CyrillicCoverage.NONE:
        found.append("В шрифте прошивки нет кириллицы: русский текст будет квадратами.")
    elif coverage is CyrillicCoverage.PARTIAL:
        found.append(
            "В шрифте прошивки не хватает букв: "
            + ", ".join(profile.fonts.missing_codepoints_sample)
        )
    elif coverage is CyrillicCoverage.UNKNOWN:
        found.append("Кириллица шрифта не проверена: файл шрифта не прочитан.")
    facts = profile.head_unit
    if facts is not None and facts.cyrillic_ime is False:
        found.append("Нет клавиатуры с русской раскладкой.")
    if facts is not None and facts.auto_time_zone == "1":
        found.append("Часовой пояс берётся из сети автоматически (auto_time_zone=1).")
    return found


def run_audit(probes: dict[str, Probe], profile: VehicleProfile, directory: Path) -> AuditResult:
    """Пишет оба файла аудита в directory; в машину ничего не пишется."""
    config_locales = parse_config_locales(out(probes, "config"))
    driver_settings = out(probes, "settings_driver_system")
    system_locales = next(
        (
            line.split("=", 1)[1].strip()
            for line in driver_settings.splitlines()
            if line.startswith("system_locales=")
        ),
        None,
    )
    findings = _findings(profile, config_locales)
    facts = profile.head_unit
    audit = {
        "vehicle_key": profile.vehicle_key,
        "captured_at": profile.captured_at.isoformat(),
        "firmware": {
            "fingerprint": profile.build.fingerprint,
            "display_id": facts.display_id if facts else None,
            "branch": profile.build.oem_branch,
            "russian_branch": profile.build.oem_branch == RUSSIAN_BRANCH,
            "slot_suffix": facts.slot_suffix if facts else None,
        },
        "locales": {
            "driver_system_locales": system_locales,
            "running_config": config_locales,
            "target": ",".join(TARGET_LOCALES),
        },
        "fonts": profile.fonts.model_dump(mode="json"),
        "input_methods": {
            "enabled": list(facts.input_methods) if facts else [],
            "default": facts.default_input_method if facts else None,
            "cyrillic": facts.cyrillic_ime if facts else None,
        },
        "time": {
            "timezone": facts.timezone if facts else None,
            "auto_time_zone": facts.auto_time_zone if facts else None,
            "ntp_server": facts.ntp_server if facts else None,
            "timezone_command": facts.timezone_command if facts else None,
        },
        "overlays": out(probes, "overlays").splitlines()[:200],
        "levels": {
            "allowed": [
                level.value
                for level in allowed_localization_levels(profile.security, profile.overlays)
            ],
            "recommended": recommended_localization_level(profile.security, profile.overlays).value,
        },
        "findings": findings,
    }
    directory.mkdir(parents=True, exist_ok=True)
    audit_path = directory / AUDIT_FILE
    audit_path.write_bytes((json.dumps(audit, ensure_ascii=False, indent=1) + "\n").encode())
    review_path = directory / REVIEW_FILE
    review_path.write_bytes(_review(profile).encode())
    return AuditResult(audit_path, review_path, tuple(findings))


def _review(profile: VehicleProfile) -> str:
    lines = [
        "Пакеты водителя: имя | версия | вид | категория | решение программы",
        f"Машина {profile.vehicle_key}, снято {profile.captured_at.isoformat()}",
        "",
    ]
    for package in sorted(profile.packages, key=lambda item: item.name):
        kind = "системный" if package.system else "сторонний"
        visible = "виден водителю" if package.enabled_for_driver else "скрыт или отключён"
        if package.hide_policy is HidePolicy.HIDEABLE_CONFIRMED:
            verdict = "скрывается (в списке скрытия, подтверждено)"
        elif hide_protected(package.name):
            verdict = "защищён: не скрывается никогда"
        elif package.system:
            verdict = "системный: не трогается"
        else:
            verdict = "не трогается"
        lines.append(
            f"{package.name} | {package.version_code} | {kind}, {visible} | "
            f"{package.category.value} | {verdict}"
        )
    return "\n".join(lines) + "\n"
