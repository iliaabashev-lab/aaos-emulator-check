"""Клавиатура с русской раскладкой из каталога (часть модуля 4).

Ставится, только если у водителя нет другой клавиатуры с русской раскладкой: привычную
клавиатуру программа не подменяет. После установки служба ввода дописывается в
secure-настройку enabled_input_methods водителя (чужие клавиатуры остаются) и становится
клавиатурой по умолчанию (default_input_method). Водитель печатает по-русски без похода в
настройки, которые на ГУ бывают урезаны. Откат возвращает обе настройки и удаляет приложение.

Служба ввода берётся из таблицы KEYBOARD_IMES: имя сверено по манифесту APK
(служба с правом BIND_INPUT_METHOD). Идентификатор пишется в коротком виде
`пакет/.Класс`, так его хранит Android (ComponentName.flattenToShortString).
"""

from __future__ import annotations

from dataclasses import dataclass

from bz3x_studio.contracts.rollback_manifest import SettingPut, SettingRestore, expand_component
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.introspector.profile_builder import CYRILLIC_IME_PACKAGES
from bz3x_studio.modules.packages import UNREADABLE, SecureSetting, read_secure
from bz3x_studio.orchestrator.actions import ENABLED_IMES_KEY, DeviceShell, ime_ids
from bz3x_studio.orchestrator.plan import PlannedStep

# HeliBoard 4.2 (github.com/HeliBorg/HeliBoard): служба helium314.keyboard.latin.LatinIME.
KEYBOARD_IMES: dict[str, str] = {"helium314.keyboard": "helium314.keyboard/.latin.LatinIME"}
ENABLED_KEY = ENABLED_IMES_KEY
DEFAULT_KEY = "default_input_method"


@dataclass(frozen=True, slots=True)
class ImeState:
    """Настройки клавиатур водителя; по умолчанию «не прочитаны»."""

    enabled: SecureSetting = UNREADABLE
    default: SecureSetting = UNREADABLE


NO_IME = ImeState()


def read_ime_state(shell: DeviceShell, driver: int) -> ImeState:
    return ImeState(
        enabled=read_secure(shell, ENABLED_KEY, driver),
        default=read_secure(shell, DEFAULT_KEY, driver),
    )


def _package(component: str) -> str:
    return component.split("/", 1)[0].strip()


def other_cyrillic(profile: VehicleProfile, package: str) -> list[str]:
    """Клавиатуры водителя с русской раскладкой, кроме нашей (по паспорту Фазы 0)."""
    facts = profile.head_unit
    if facts is None:
        return []
    found = [*facts.input_methods]
    if facts.default_input_method:
        found.append(facts.default_input_method)
    result: list[str] = []
    for item in found:
        name = _package(item)
        if name != package and name in CYRILLIC_IME_PACKAGES and item not in result:
            result.append(item)
    return result


def keyboard_steps(
    ime: str, state: ImeState, *, driver: int, module: str, prefix: str
) -> tuple[list[PlannedStep], list[str]]:
    """Включить службу ввода у водителя и сделать её клавиатурой по умолчанию."""
    if not state.enabled.readable or not state.default.readable:
        return [], [
            "Настройки клавиатур водителя не читаются: включите клавиатуру HeliBoard вручную "
            "(Настройки → Система → Языки и ввод)."
        ]
    full = expand_component(ime)
    steps: list[PlannedStep] = []
    current = state.enabled.value
    if full not in ime_ids(current):
        items = [item for item in (current or "").split(":") if item]
        steps.append(
            PlannedStep(
                step_id=f"{prefix}-ime-enable",
                module=module,
                action=SettingPut(
                    namespace="secure",
                    key=ENABLED_KEY,
                    user_id=driver,
                    value=":".join([*items, ime]),
                ),
                compensation=SettingRestore(
                    namespace="secure", key=ENABLED_KEY, user_id=driver, previous_value=current
                ),
                optional=True,
            )
        )
    previous = state.default.value
    if previous is None or "/" not in previous or expand_component(previous) != full:
        steps.append(
            PlannedStep(
                step_id=f"{prefix}-ime-default",
                module=module,
                action=SettingPut(namespace="secure", key=DEFAULT_KEY, user_id=driver, value=ime),
                compensation=SettingRestore(
                    namespace="secure", key=DEFAULT_KEY, user_id=driver, previous_value=previous
                ),
                optional=True,
            )
        )
    if not steps:
        return [], []
    return steps, [
        "Клавиатура HeliBoard будет включена и выбрана по умолчанию: русская и английская "
        "раскладки, язык меняется кнопкой с глобусом или долгим нажатием пробела."
    ]
