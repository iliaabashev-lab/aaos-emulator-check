"""Модуль 3: голосовой ассистент (часть студии).

Роль ассистента и штатный голосовой движок не меняются: кнопка на руле и
штатный ассистент остаются как были (PLAN.md, решение 8). Модуль ставит
приложение ассистента водителю, выдаёт RECORD_AUDIO, разрешает работу в фоне
(appops и белый список deviceidle) и один раз запускает приложение, чтобы оно
вышло из состояния «остановлено» и получало событие загрузки.

Кнопки экранов машины Той нажимает через свою службу спецвозможностей CarUi: модуль
дописывает её в secure-настройку enabled_accessibility_services водителя, не трогая чужие
службы, и включает accessibility_enabled. Откат возвращает прежние значения.

Ключ облака (config/toy-token.txt) передаётся приложению командой am start. В план и журнал
отката попадают только имя ключа и его SHA-256; приложение пишет SHA-256 полученного ключа в
свою папку, поэтому повторный визит шаг не повторяет.

Перед записью читаются аудиофокус и активные записи с микрофона: если штатный
движок держит микрофон, это попадает в отчёт.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from bz3x_studio.apps.catalog import CatalogApp
from bz3x_studio.car.parsers import AudioFacts, parse_audio, parse_role_holders
from bz3x_studio.contracts.rollback_manifest import (
    AppConfigure,
    AppForceStop,
    AppLaunch,
    SettingPut,
    SettingRestore,
    expand_component,
)
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.modules import MODULE_TITLES, ModulePlan
from bz3x_studio.modules.packages import (
    BACKGROUND_OPS,
    UNREADABLE,
    InstalledApp,
    SecureSetting,
    appop_steps,
    deviceidle_step,
    grant_steps,
    install_plan,
    read_free_bytes,
    read_installed,
    read_quiet,
    read_secure,
    space_problem,
    with_canary,
)
from bz3x_studio.orchestrator.actions import (
    DeviceShell,
    parse_deviceidle,
    read_config_marker,
)
from bz3x_studio.orchestrator.plan import PlannedStep

MODULE = "voice"
TITLE = MODULE_TITLES[MODULE]
ASSISTANT_ROLE = "android.app.role.ASSISTANT"
VOICE_OPS = ("SYSTEM_ALERT_WINDOW", "WRITE_SETTINGS", *BACKGROUND_OPS)
CAR_UI = ".CarUi"
A11Y_SERVICES = "enabled_accessibility_services"
A11Y_ENABLED = "accessibility_enabled"
TOKEN_SECRET: Final = "toy_token"  # noqa: S105 - имя секрета, не значение


@dataclass(frozen=True, slots=True)
class VoiceState:
    assistant: InstalledApp | None
    whitelist: dict[str, set[str]]
    audio: AudioFacts
    role_holders: tuple[str, ...]
    free_bytes: int | None
    a11y_services: SecureSetting = UNREADABLE
    a11y_enabled: SecureSetting = UNREADABLE
    token_marker: str | None = None


def read_voice_state(
    shell: DeviceShell, profile: VehicleProfile, app: CatalogApp | None
) -> VoiceState:
    driver = profile.users.driver_user_id
    assistant = (
        read_installed(shell, app.package, driver, ops=VOICE_OPS) if app is not None else None
    )
    roles = read_quiet(
        shell, "cmd", "role", "get-role-holders", "--user", str(driver), ASSISTANT_ROLE
    )
    return VoiceState(
        assistant=assistant,
        whitelist=parse_deviceidle(read_quiet(shell, "cmd", "deviceidle", "whitelist")),
        audio=parse_audio(read_quiet(shell, "dumpsys", "audio")),
        role_holders=parse_role_holders(roles),
        free_bytes=read_free_bytes(shell),
        a11y_services=read_secure(shell, A11Y_SERVICES, driver),
        a11y_enabled=read_secure(shell, A11Y_ENABLED, driver),
        token_marker=(
            read_config_marker(shell, app.package, driver)
            if app is not None and assistant is not None and assistant.for_driver
            else None
        ),
    )


def accessibility_steps(
    package: str, state: VoiceState, *, driver: int
) -> tuple[list[PlannedStep], list[str]]:
    """Служба CarUi в списке спецвозможностей водителя и общий выключатель спецвозможностей."""
    service = expand_component(f"{package}/{CAR_UI}")
    if not state.a11y_services.readable or not state.a11y_enabled.readable:
        return [], [
            "Настройки спецвозможностей не читаются: службу «Той, кнопки машины» водитель "
            "включит сам в Настройки → Спецвозможности."
        ]
    current = state.a11y_services.value
    names = [item for item in (current or "").split(":") if item]
    steps: list[PlannedStep] = []
    if service not in {expand_component(item) for item in names if "/" in item}:
        steps.append(
            PlannedStep(
                step_id="voice-carui",
                module=MODULE,
                action=SettingPut(
                    namespace="secure",
                    key=A11Y_SERVICES,
                    user_id=driver,
                    value=":".join([*names, service]),
                ),
                compensation=SettingRestore(
                    namespace="secure", key=A11Y_SERVICES, user_id=driver, previous_value=current
                ),
                optional=True,
            )
        )
    if state.a11y_enabled.value != "1":
        steps.append(
            PlannedStep(
                step_id="voice-a11y-on",
                module=MODULE,
                action=SettingPut(namespace="secure", key=A11Y_ENABLED, user_id=driver, value="1"),
                compensation=SettingRestore(
                    namespace="secure",
                    key=A11Y_ENABLED,
                    user_id=driver,
                    previous_value=state.a11y_enabled.value,
                ),
                optional=True,
            )
        )
    return steps, []


def audio_notes(state: VoiceState, package: str | None) -> list[str]:
    notes: list[str] = []
    if state.role_holders:
        notes.append(
            "Роль ассистента у " + ", ".join(state.role_holders) + ": программа её не меняет, "
            "кнопка на руле работает как раньше."
        )
    else:
        notes.append("Роль ассистента не назначена или не читается: программа её не трогает.")
    if state.audio.focus_owners:
        notes.append("Аудиофокус сейчас у: " + ", ".join(state.audio.focus_owners) + ".")
    others = [name for name in state.audio.recording_packages if name != package]
    if others:
        notes.append(
            "Микрофон сейчас записывает " + ", ".join(others) + ": пока штатный движок держит "
            "микрофон, ассистент его не получит."
        )
    else:
        notes.append("Активных записей с микрофона нет.")
    return notes


def plan_voice(
    profile: VehicleProfile,
    state: VoiceState,
    app: CatalogApp | None,
    *,
    sdk: int,
    can_hash: bool,
    planned: frozenset[str] = frozenset(),
    token_sha256: str | None = None,
) -> ModulePlan:
    """token_sha256: SHA-256 ключа облака из папки переноса или None, если ключа там нет."""
    notes = audio_notes(state, app.package if app is not None else None)
    if app is None:
        return ModulePlan(
            MODULE,
            TITLE,
            notes=tuple(notes),
            skipped=(
                "нет приложения ассистента ru.bz3x.assistant в оффлайн-репозитории "
                "(MISSING_ASSETS.md, раздел 2)"
            ),
        )
    driver = profile.users.driver_user_id
    current = state.assistant or InstalledApp(known=False)
    install = install_plan(
        app,
        current,
        profile,
        module=MODULE,
        prefix="voice-assistant",
        can_hash=can_hash,
        planned=planned,
    )
    if install.refused is not None:
        return ModulePlan(
            MODULE, TITLE, notes=tuple(notes), skipped=f"ассистент не ставится: {install.refused}"
        )
    notes += install.notes
    space = space_problem(state.free_bytes, install.payload_bytes)
    if space is not None:
        return ModulePlan(MODULE, TITLE, notes=tuple(notes), problems=(space,))
    steps: list[PlannedStep] = list(install.steps)
    steps += grant_steps(app, current, driver=driver, sdk=sdk, module=MODULE, prefix="voice")
    steps += appop_steps(
        app.package, current, VOICE_OPS, driver=driver, module=MODULE, prefix="voice"
    )
    if app.background:
        steps += deviceidle_step(app.package, state.whitelist, module=MODULE, prefix="voice")
    a11y, a11y_notes = accessibility_steps(app.package, state, driver=driver)
    steps += a11y
    notes += a11y_notes
    if app.launch is not None and current.stopped is not False:
        steps.append(
            PlannedStep(
                step_id="voice-launch",
                module=MODULE,
                action=AppLaunch(component=app.launch, user_id=driver),
                compensation=AppForceStop(package=app.package, user_id=driver),
            )
        )
    if app.launch is not None and token_sha256 is not None and state.token_marker != token_sha256:
        steps.append(
            PlannedStep(
                step_id="voice-token",
                module=MODULE,
                action=AppConfigure(
                    component=app.launch,
                    user_id=driver,
                    secret=TOKEN_SECRET,
                    secret_sha256=token_sha256,
                ),
                compensation=AppForceStop(package=app.package, user_id=driver),
            )
        )
    elif token_sha256 is None:
        notes.append(
            "Ключа облака нет в config/toy-token.txt: Той будет отвечать только на команды "
            "машины без облака, пока ключ не передан."
        )
    if not steps:
        notes.append("Ассистент уже установлен и настроен.")
    return ModulePlan(MODULE, TITLE, steps=with_canary(steps), notes=tuple(notes))
