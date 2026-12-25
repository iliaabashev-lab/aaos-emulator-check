"""Пять проверок машины после перезагрузки: автоматическая приёмка визита.

1. Язык: первым в работающей конфигурации стоит ru-RU.
2. Пользователь и пакеты: на экране водитель, его флаги не изменились, установленные,
   скрытые и отключённые пакеты на месте.
3. Наложения: включённые до перезагрузки наложения включены, шаги наложений на месте.
4. Автономность и разрешения: часовой пояс, NTP, энергосбережение, appops, разрешения.
5. Лаунчер водителя работает 15 с без перезапуска, слот A/B тот же, что до записи.

Проверки повторяются до INVARIANTS_TIMEOUT_S: службы Android после загрузки
поднимаются не сразу. Не сохранившийся шаг откатывает только свой прогон: из-за одного
приложения или сброшенного языка остальное не теряется. Весь визит откатывается, когда
беда у самой системы: на экране не водитель, лаунчер не держится, сменился слот A/B.
Наложения, которые программа не трогала (дневная и ночная тема), только отмечаются.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from bz3x_studio.car.parsers import parse_config_locales, parse_pids
from bz3x_studio.contracts.rollback_manifest import (
    Action,
    AppOpSet,
    DeviceIdleWhitelist,
    LocaleSet,
    OverlayFabricate,
    OverlayRemove,
    OverlaySetEnabled,
    PermissionGrant,
    PermissionRevoke,
    SettingPut,
    SettingRestore,
    TimeZoneSet,
)
from bz3x_studio.orchestrator.actions import (
    SYSTEM_LOCALES_KEY,
    ActionContext,
    ActionError,
    DeviceLost,
    DeviceShell,
    parse_overlay_list,
    run_checked,
)
from bz3x_studio.orchestrator.plan import load_run
from bz3x_studio.twin.parity import parse_user_list

INVARIANTS_TIMEOUT_S = 120.0
INVARIANT_POLL_S = 5.0
LAUNCHER_STABLE_S = 15.0
TARGET_LOCALE = "ru-RU"
AUTONOMY_MODULE = "autonomy"
# Флаги пользователя, с которыми настройки не переживают перезагрузку или выход.
VOLATILE_USER_FLAGS = {0x4: "GUEST", 0x100: "EPHEMERAL"}

LOCALE, USERS, OVERLAYS, AUTONOMY, LAUNCHER = (
    "locale",
    "users_packages",
    "overlays",
    "autonomy",
    "launcher_slot",
)
TITLES = {
    LOCALE: "язык ru-RU",
    USERS: "пользователь и пакеты",
    OVERLAYS: "наложения",
    AUTONOMY: "автономность и разрешения",
    LAUNCHER: "лаунчер стабилен 15 с, слот A/B тот же",
}


@dataclass(frozen=True, slots=True)
class Mismatch:
    """Шаг журнала, который после перезагрузки не на месте."""

    directory: Path
    module: str
    seq: int
    action: Action
    text: str


@dataclass(frozen=True, slots=True)
class Baseline:
    """Снимок до перезагрузки: с ним сравнивается машина после загрузки."""

    driver_user_id: int
    driver_flags: int | None
    slot_suffix: str
    launcher: str | None
    overlays: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class InvariantResult:
    key: str
    problems: tuple[str, ...] = ()
    mismatches: tuple[Mismatch, ...] = ()
    # Перемены не от программы: в отчёт, приёмку не проваливают.
    notes: tuple[str, ...] = ()

    @property
    def isolated(self) -> bool:
        """Не на месте только шаги программы: откатываются их прогоны, а не весь визит."""
        return self.key == LOCALE or len(self.problems) == len(self.mismatches)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def title(self) -> str:
        return TITLES[self.key]


def _read(shell: DeviceShell, *args: str) -> str | None:
    try:
        return run_checked(shell, *args)
    except DeviceLost:
        raise
    except ActionError:
        return None


def _driver_flags(shell: DeviceShell, user_id: int) -> int | None:
    for user in parse_user_list(_read(shell, "pm", "list", "users") or ""):
        if user.user_id == user_id:
            try:
                return int(user.flags_hex or "0", 16)
            except ValueError:
                return None
    return None


def take_baseline(shell: DeviceShell, driver_user_id: int, launcher: str | None) -> Baseline:
    user = str(driver_user_id)
    if launcher is not None and not parse_pids(_read(shell, "pidof", launcher) or ""):
        # Процесс лаунчера называется иначе, чем пакет, или его нет: сравнивать не с чем.
        launcher = None
    return Baseline(
        driver_user_id=driver_user_id,
        driver_flags=_driver_flags(shell, driver_user_id),
        slot_suffix=(_read(shell, "getprop", "ro.boot.slot_suffix") or "").strip(),
        launcher=launcher,
        overlays=parse_overlay_list(_read(shell, "cmd", "overlay", "list", "--user", user) or ""),
    )


def category(module: str, action: Action) -> str:
    """К какой из пяти проверок относится шаг журнала."""
    if isinstance(action, LocaleSet) or (
        isinstance(action, SettingPut | SettingRestore) and action.key == SYSTEM_LOCALES_KEY
    ):
        return LOCALE
    if isinstance(action, OverlaySetEnabled | OverlayRemove | OverlayFabricate):
        return OVERLAYS
    if module == AUTONOMY_MODULE or isinstance(
        action,
        PermissionGrant | PermissionRevoke | AppOpSet | DeviceIdleWhitelist | TimeZoneSet,
    ):
        return AUTONOMY
    return USERS


def _locale(shell: DeviceShell, expect_ru: bool) -> tuple[str, ...]:
    if not expect_ru:
        return ()
    locales = parse_config_locales(_read(shell, "am", "get-config") or "")
    if locales and locales[0] == TARGET_LOCALE:
        return ()
    shown = ", ".join(locales) or "не прочитаны"
    return (f"языки интерфейса {shown}, первым ожидался {TARGET_LOCALE}",)


def _users(shell: DeviceShell, baseline: Baseline) -> tuple[str, ...]:
    problems: list[str] = []
    current = (_read(shell, "am", "get-current-user") or "").strip()
    if current != str(baseline.driver_user_id):
        problems.append(f"на экране пользователь {current or '?'}, а не водитель")
    flags = _driver_flags(shell, baseline.driver_user_id)
    if flags is None:
        problems.append(f"пользователя {baseline.driver_user_id} нет в pm list users")
    else:
        volatile = [name for bit, name in VOLATILE_USER_FLAGS.items() if flags & bit]
        if volatile:
            problems.append(
                f"у профиля водителя флаги {', '.join(volatile)}: настройки не сохраняются"
            )
    return tuple(problems)


def _overlays(shell: DeviceShell, baseline: Baseline, changed: set[str]) -> tuple[str, ...]:
    user = str(baseline.driver_user_id)
    now = parse_overlay_list(_read(shell, "cmd", "overlay", "list", "--user", user) or "")
    problems = [
        f"наложение {name} было включено, а теперь {'выключено' if name in now else 'пропало'}"
        for name, enabled in baseline.overlays.items()
        if enabled and name not in changed and not now.get(name, False)
    ]
    return tuple(problems)


def _launcher(
    shell: DeviceShell, baseline: Baseline, sleep: Callable[[float], None]
) -> tuple[str, ...]:
    problems: list[str] = []
    slot = (_read(shell, "getprop", "ro.boot.slot_suffix") or "").strip()
    if slot != baseline.slot_suffix:
        problems.append(
            f"активный слот {slot or '?'}, до записи был {baseline.slot_suffix or '?'}: "
            "загрузилась другая прошивка"
        )
    if baseline.launcher is None:
        return tuple(problems)
    first = parse_pids(_read(shell, "pidof", baseline.launcher) or "")
    sleep(LAUNCHER_STABLE_S)
    second = parse_pids(_read(shell, "pidof", baseline.launcher) or "")
    if not first or not second:
        problems.append(f"лаунчер {baseline.launcher} не работает")
    elif set(first).isdisjoint(second):
        problems.append(f"лаунчер {baseline.launcher} перезапустился за {LAUNCHER_STABLE_S:.0f} с")
    return tuple(problems)


def check_once(
    ctx: ActionContext,
    baseline: Baseline,
    mismatches: Sequence[Mismatch],
    *,
    expect_ru: bool,
    overlay_changes: set[str],
    sleep: Callable[[float], None],
) -> list[InvariantResult]:
    shell = ctx.device
    by_key: dict[str, list[Mismatch]] = {key: [] for key in TITLES}
    for item in mismatches:
        by_key[category(item.module, item.action)].append(item)

    def texts(key: str) -> tuple[str, ...]:
        return tuple(f"{m.module}, шаг {m.seq}: {m.text}" for m in by_key[key])

    return [
        InvariantResult(LOCALE, _locale(shell, expect_ru) + texts(LOCALE), tuple(by_key[LOCALE])),
        InvariantResult(USERS, _users(shell, baseline) + texts(USERS), tuple(by_key[USERS])),
        InvariantResult(
            OVERLAYS,
            texts(OVERLAYS),
            tuple(by_key[OVERLAYS]),
            _overlays(shell, baseline, overlay_changes),
        ),
        InvariantResult(AUTONOMY, texts(AUTONOMY), tuple(by_key[AUTONOMY])),
        InvariantResult(LAUNCHER, _launcher(shell, baseline, sleep)),
    ]


def check_invariants(
    ctx: ActionContext,
    baseline: Baseline,
    collect: Callable[[], list[Mismatch]],
    *,
    expect_ru: bool,
    overlay_changes: set[str],
    sleep: Callable[[float], None],
    timeout_s: float = INVARIANTS_TIMEOUT_S,
) -> list[InvariantResult]:
    """Повтор проверок, пока все не пройдут или не выйдет время (время сна считается)."""
    waited = 0.0

    def counted(seconds: float) -> None:
        nonlocal waited
        waited += seconds
        sleep(seconds)

    while True:
        results = check_once(
            ctx,
            baseline,
            collect(),
            expect_ru=expect_ru,
            overlay_changes=overlay_changes,
            sleep=counted,
        )
        if all(result.ok for result in results) or waited >= timeout_s:
            return results
        counted(INVARIANT_POLL_S)


def failed_runs(results: Sequence[InvariantResult], all_runs: Sequence[Path]) -> list[Path]:
    """Прогоны к откату: весь визит при беде самой системы, иначе только прогоны расхождений."""
    failed = [result for result in results if not result.ok]
    if not failed:
        return []
    if any(not result.isolated for result in failed):
        return list(all_runs)
    owners = {item.directory for result in failed for item in result.mismatches}
    if any(result.key == LOCALE for result in failed):
        # Язык записан, но магнитола показывает другой: шаг журнала на месте, прогон всё равно его.
        owners |= {path for path in all_runs if _writes_locale(path)}
    return [directory for directory in all_runs if directory in owners]


def _writes_locale(directory: Path) -> bool:
    manifest, info = load_run(directory)
    return any(category(info.module, step.action) == LOCALE for step in manifest.steps)
