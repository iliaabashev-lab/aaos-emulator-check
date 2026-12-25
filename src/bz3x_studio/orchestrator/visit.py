"""Визит в одну кнопку: модули 1–4 по очереди, дозапись после паузы, проверка после перезагрузки.

У каждого модуля свой манифест и свой журнал (папка прогона): первый шаг модуля
пробный, откат одного модуля не задевает другие, а откат визита идёт по
прогонам в обратном порядке. План модуля строится непосредственно перед его
записью, по состоянию машины после предыдущих модулей.

Повторное нажатие кнопки после паузы (сон машины, выдернутый кабель) сначала
дописывает незаконченные прогоны: начатый откат доводится до конца, начатая
запись продолжается с того же шага.
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from bz3x_studio.car.parsers import parse_config_locales
from bz3x_studio.contracts.rollback_manifest import (
    AppLaunch,
    FactoryOriginalRef,
    InstallPackage,
    LocaleSet,
    OverlayRemove,
    OverlaySetEnabled,
    RollbackManifest,
    SettingPut,
    StepState,
    load_wal_jsonl,
)
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.localization.center import SYSTEM_LOCALES_KEY
from bz3x_studio.modules import ModulePlan
from bz3x_studio.orchestrator.actions import (
    ActionContext,
    ActionError,
    DeviceLost,
    read_package_user_state,
    run_checked,
    verify_action,
)
from bz3x_studio.orchestrator.executor import (
    CanaryCheck,
    ExecutionError,
    Executor,
    Guard,
    RollbackRequired,
    RunResult,
)
from bz3x_studio.orchestrator.invariants import Mismatch
from bz3x_studio.orchestrator.journal import WalJournal
from bz3x_studio.orchestrator.plan import (
    WAL_FILE,
    RunInfo,
    build_manifest,
    list_runs,
    load_run,
    runs_dir,
    save_run,
)
from bz3x_studio.twin.runner import CommandResult

BOOT_POLL_S = 5.0
BOOT_TIMEOUT_S = 300.0
STABLE_POLLS = 3
USER_TIMEOUT_S = 180.0
# Столько система сама выводит после загрузки начальный профиль; дальше программа переключает сама.
DRIVER_SETTLE_S = 60.0
WAIT_DEVICE_TIMEOUT_S = 300.0
# adb reboot идёт мимо штатного выключения Android, и system_server не дописывает на диск то,
# что откладывает: разрешения до 2 с, белый список энергосбережения 5 с, состояние пакетов
# 10 с. Двойник AAOS 11, 08.12.2026: разрешения, выданные за секунду до перезагрузки, пропали.
FLUSH_BEFORE_REBOOT_S = 15.0

_APPLIED = frozenset({StepState.VERIFIED, StepState.SKIPPED})
_ROLLBACK = frozenset({StepState.FAILED, StepState.COMPENSATING, StepState.COMPENSATED})
RunStatus = Literal["new", "applying", "rolling", "done"]


@runtime_checkable
class Rebootable(Protocol):
    def reboot(self) -> CommandResult: ...

    def wait_for_device(self, timeout_s: float) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class ModuleOutcome:
    plan: ModulePlan
    directory: Path | None = None
    result: RunResult | None = None
    dry_run: bool = False

    @property
    def stopped(self) -> bool:
        """Пауза или откат: следующие модули в этот раз не пишутся."""
        return self.result is not None and self.result.outcome != "applied"

    @property
    def summary(self) -> str:
        plan = self.plan
        if plan.skipped:
            return f"пропущен: {plan.skipped}"
        if plan.problems:
            return "не записан: " + "; ".join(plan.problems)
        if not plan.steps:
            return "менять нечего"
        if self.dry_run or self.result is None:
            return f"план из {len(plan.steps)} шагов, в машину не записан"
        result = self.result
        if result.outcome == "applied":
            text = f"записан, проверено шагов: {len(result.verified)}"
            if result.skipped:
                text += f", пропущено: {len(result.skipped)}"
            return text
        reason = (result.reason or "").rstrip(". ")
        if result.outcome == "paused":
            return f"пауза: {reason}"
        return f"откат выполнен (шаг {result.failed_step or 'проверки'}): {reason}"


def install_packages(plan: ModulePlan) -> frozenset[str]:
    """Пакеты, которые план ставит: следующие модули в сухом прогоне их не ставят повторно."""
    return frozenset(
        step.action.package for step in plan.steps if isinstance(step.action, InstallPackage)
    )


def heartbeat_from(guard: Guard) -> Callable[[], None]:
    """Проверка сторожа между файлами долгой заливки: пауза как потеря связи, сбой как ошибка."""

    def heartbeat() -> None:
        try:
            reason = guard()
        except RollbackRequired as exc:
            raise ActionError(str(exc)) from exc
        if reason is not None:
            raise DeviceLost(reason)

    return heartbeat


def execute_module(
    plan: ModulePlan,
    *,
    ctx: ActionContext,
    profile: VehicleProfile,
    factory: FactoryOriginalRef,
    vehicle_dir: Path,
    visit_id: str,
    guard: Guard,
    canary_ok: CanaryCheck,
    notify: Callable[[str], None],
    level: str | None = None,
) -> ModuleOutcome:
    manifest = build_manifest(profile, plan.steps, factory)
    directory = runs_dir(vehicle_dir) / str(manifest.manifest_id)
    save_run(directory, manifest, RunInfo(visit_id, plan.module, level))
    executor = Executor(
        manifest,
        WalJournal(directory / WAL_FILE, manifest),
        ctx,
        guard=guard,
        canary_ok=canary_ok,
        notify=notify,
    )
    return ModuleOutcome(plan, directory, executor.apply())


def run_states(directory: Path, manifest: RollbackManifest) -> dict[int, StepState]:
    wal = directory / WAL_FILE
    if not wal.is_file():
        return manifest.replay(())
    return manifest.replay(load_wal_jsonl(wal.read_text(encoding="utf-8")).records)


def run_status(manifest: RollbackManifest, states: dict[int, StepState]) -> RunStatus:
    """new: ни один шаг не начат; applying: запись не дописана; rolling: откат не дописан."""
    values = set(states.values())
    if values & _ROLLBACK:
        return "rolling" if manifest.rollback_plan(states) else "done"
    if values <= {StepState.PLANNED}:
        return "new"
    return "done" if values <= _APPLIED else "applying"


def unfinished_runs(vehicle_dir: Path, visit_id: str) -> list[Path]:
    """Прогоны этого визита, начатые и не доведённые до конца (запись или откат)."""
    found: list[Path] = []
    for directory in list_runs(vehicle_dir):
        manifest, info = load_run(directory)
        if info.visit_id != visit_id:
            continue
        if run_status(manifest, run_states(directory, manifest)) in ("applying", "rolling"):
            found.append(directory)
    return found


@dataclass(frozen=True, slots=True)
class Resumed:
    directory: Path
    module: str
    outcome: str
    detail: str


def finish_runs(
    directories: Sequence[Path],
    *,
    ctx: ActionContext,
    guard: Guard,
    canary_ok: CanaryCheck,
    notify: Callable[[str], None],
) -> list[Resumed]:
    """Начатый откат доводится до конца, начатая запись продолжается. Пауза останавливает."""
    done: list[Resumed] = []
    for directory in directories:
        manifest, info = load_run(directory)
        journal = WalJournal(directory / WAL_FILE, manifest)
        executor = Executor(manifest, journal, ctx, guard=guard, canary_ok=canary_ok, notify=notify)
        if run_status(manifest, journal.states) == "rolling":
            notify(f"Дописываю начатый откат прогона {manifest.manifest_id} ({info.module}) ...")
            compensated = executor.rollback()
            done.append(Resumed(directory, info.module, "rolled_back", f"шаги {list(compensated)}"))
            continue
        notify(f"Продолжаю прогон {manifest.manifest_id} ({info.module}) после паузы ...")
        result = executor.apply()
        done.append(Resumed(directory, info.module, result.outcome, result.reason or ""))
        if result.outcome != "applied":
            break
    return done


def wait_until_booted(
    device: Rebootable,
    shell: Callable[[Sequence[str]], CommandResult],
    *,
    driver_user_id: int,
    sleep: Callable[[float], None],
    notify: Callable[[str], None],
    bring_driver: Callable[[], str | None] | None = None,
    restore_link: Callable[[], str | None] | None = None,
) -> str | None:
    """Перезагрузка магнитолы и ожидание водителя на экране; None, если всё поднялось.

    bring_driver: если после загрузки на экране гость, а не водитель, программа сама
    переключает магнитолу на водителя (car/driver_profile.py); вернёт текст проблемы или None.
    restore_link: adb не вернулся после перезагрузки (служебный режим USB закрылся вместе с
    ней): автопилот снова включает его через ELS27; вернёт текст проблемы или None.
    """
    before = read_boot_id(shell)
    notify(f"Жду {FLUSH_BEFORE_REBOOT_S:.0f} с: Android сохраняет записанное на диск ...")
    try:
        run_checked(shell, "appops", "write-settings")
    except DeviceLost:
        raise
    except ActionError:
        pass  # appops уже сохранены после каждого шага, это вторая страховка
    sleep(FLUSH_BEFORE_REBOOT_S)
    notify("Перезагружаю магнитолу (обычная перезагрузка Android) ...")
    send_reboot(device)
    waited = wait_for_link(device, WAIT_DEVICE_TIMEOUT_S)
    if waited.returncode != 0 and restore_link is not None:
        notify("Магнитола не вернулась на связь по adb: снова включаю служебный режим USB ...")
        problem = restore_link()
        if problem is not None:
            return f"машина не вернулась на связь после перезагрузки: {problem}"
        waited = wait_for_link(device, WAIT_DEVICE_TIMEOUT_S)
    if waited.returncode != 0:
        return "машина не вернулась на связь после перезагрузки: " + (
            waited.stderr.strip() or "нет ответа"
        )

    def booted() -> bool:
        # Пока старая система выключается, она ещё отвечает «загрузка закончена»: засчитывается
        # только новая загрузка (другой boot_id), иначе проверка прошла бы до перезагрузки.
        if before is not None and run_checked(shell, *BOOT_ID).strip() == before:
            return False
        return run_checked(shell, "getprop", "sys.boot_completed").strip() == "1"

    if not _poll(booted, BOOT_TIMEOUT_S, sleep):
        if before is not None and read_boot_id(shell, quiet=True) == before:
            return (
                "магнитола не перезагрузилась по команде adb reboot (номер загрузки Android не "
                f"сменился за {BOOT_TIMEOUT_S:.0f} с). Перезагрузите её сами: заглушите машину, "
                "откройте и закройте дверь водителя, через минуту включите READY"
            )
        return f"магнитола не загрузилась за {BOOT_TIMEOUT_S:.0f} с"
    notify("Магнитола загрузилась, жду профиль водителя на экране ...")

    def driver_on_screen() -> bool:
        return run_checked(shell, "am", "get-current-user").strip() == str(driver_user_id)

    # Android 11 через секунды после загрузки перезапускает adbd, и связь на миг пропадает:
    # проверка записанного начинается, только когда водитель на экране STABLE_POLLS опросов подряд.
    first_wait = USER_TIMEOUT_S if bring_driver is None else DRIVER_SETTLE_S
    if _poll(driver_on_screen, first_wait, sleep, need=STABLE_POLLS):
        return None
    if bring_driver is not None:
        notify("После загрузки на экране не водитель: переключаю магнитолу на профиль водителя ...")
        try:
            problem = bring_driver()
        except ActionError as exc:
            problem = str(exc)
        if problem is not None:
            return f"после загрузки на экране не водитель, переключить не удалось: {problem}"
        if _poll(driver_on_screen, USER_TIMEOUT_S, sleep, need=STABLE_POLLS):
            return None
    return (
        f"после загрузки на экране не водитель (ждал {USER_TIMEOUT_S:.0f} с): "
        "войдите в профиль водителя и нажмите кнопку ещё раз"
    )


BOOT_ID = ("cat", "/proc/sys/kernel/random/boot_id")


def read_boot_id(
    shell: Callable[[Sequence[str]], CommandResult], *, quiet: bool = False
) -> str | None:
    """Номер текущей загрузки ядра; None, если не прочитан (тогда ожидание как раньше).

    quiet=True: и потеря связи даёт None (после неудачного ожидания, для текста причины).
    """
    try:
        value = run_checked(shell, *BOOT_ID).strip()
    except DeviceLost:
        if quiet:
            return None
        raise
    except ActionError:
        return None
    return value or None


def send_reboot(device: Rebootable) -> None:
    """adb reboot. Связь рвётся, пока команда ещё ждёт ответа, и adb может не вернуться:
    процесс снимается по таймауту, а загрузку дальше проверяет wait_for_link."""
    with contextlib.suppress(subprocess.TimeoutExpired):
        device.reboot()


def wait_for_link(device: Rebootable, timeout_s: float) -> CommandResult:
    """adb wait-for-device с ответом «нет» вместо исключения.

    Настоящий adb, не дождавшись магнитолы, кода ошибки не возвращает, а ждёт дальше: его
    процесс снимается по таймауту (subprocess.TimeoutExpired). Это значит «по кабелю
    магнитолы нет», например перезагрузка закрыла служебный режим USB.
    """
    try:
        return device.wait_for_device(timeout_s)
    except subprocess.TimeoutExpired:
        return CommandResult(
            ("wait-for-device",), 1, "", f"по кабелю магнитолы нет {timeout_s:.0f} с"
        )


def _poll(
    check: Callable[[], bool],
    timeout_s: float,
    sleep: Callable[[float], None],
    *,
    need: int = 1,
) -> bool:
    """True, когда check() прошёл need опросов подряд; ошибка связи обнуляет счёт."""
    streak = 0
    for _attempt in range(int(timeout_s // BOOT_POLL_S) + need):
        try:
            ready = check()
        except ActionError:
            # Во время загрузки adb и службы отвечают ошибкой: это ещё не сбой.
            ready = False
        streak = streak + 1 if ready else 0
        if streak >= need:
            return True
        sleep(BOOT_POLL_S)
    return False


def persistence_mismatches(ctx: ActionContext, directories: Sequence[Path]) -> list[Mismatch]:
    """Проверенные шаги визита, которых после перезагрузки нет в машине."""
    problems: list[Mismatch] = []
    for directory in directories:
        manifest, info = load_run(directory)
        states = run_states(directory, manifest)
        for step in manifest.steps:
            if states[step.seq] is not StepState.VERIFIED:
                continue
            action = step.action
            if isinstance(action, AppLaunch):
                # После загрузки экран не открыт заново: важно, что приложение не «остановлено».
                state = read_package_user_state(ctx.device, action.package, action.user_id)
                mismatch = (
                    None
                    if state is not None and state.installed and state.stopped is False
                    else f"{action.package} снова в состоянии «остановлено»"
                )
            else:
                mismatch = verify_action(ctx, action)
            if mismatch is not None:
                problems.append(Mismatch(directory, info.module, step.seq, action, mismatch))
    return problems


def overlay_changes(directories: Sequence[Path]) -> set[str]:
    """Наложения, состояние которых визит менял сам: их сравнение с прежним не нужно."""
    names: set[str] = set()
    for directory in directories:
        manifest, _info = load_run(directory)
        for step in manifest.steps:
            if isinstance(step.action, OverlaySetEnabled | OverlayRemove):
                names.add(step.action.overlay_name)
    return names


def rollback_runs(
    directories: Sequence[Path], *, ctx: ActionContext, notify: Callable[[str], None]
) -> list[str]:
    """Откат прогонов в обратном порядке; строки для отчёта. Пропажа связи: DeviceLost.

    Шаг, который машина не даёт вернуть, останавливает только свой прогон: остальные
    (в том числе язык, он записан первым и возвращается последним) всё равно откатываются.
    """
    lines: list[str] = []
    failed: list[str] = []
    for directory in reversed(directories):
        manifest, info = load_run(directory)
        executor = Executor(
            manifest, WalJournal(directory / WAL_FILE, manifest), ctx, notify=notify
        )
        try:
            compensated = executor.rollback()
        except DeviceLost:
            raise
        except ExecutionError as exc:
            notify(f"{info.module}: {exc}")
            failed.append(f"{info.module}: {exc}")
            continue
        lines.append(f"{info.module}: откачено шагов {len(compensated)}")
    if failed:
        raise ExecutionError(
            "вернулось не всё: "
            + "; ".join(failed)
            + ". Возвращено: "
            + ("; ".join(lines) or "ничего")
        )
    return lines


def applied_runs(vehicle_dir: Path, visit_id: str) -> list[Path]:
    """Прогоны визита, записанные до конца без отката: их проверяют после перезагрузки."""
    found: list[Path] = []
    for directory in list_runs(vehicle_dir):
        manifest, info = load_run(directory)
        if info.visit_id != visit_id:
            continue
        states = run_states(directory, manifest)
        values = set(states.values())
        if StepState.VERIFIED in values and not values & _ROLLBACK and values <= _APPLIED:
            found.append(directory)
    return found


def locale_problem(ctx: ActionContext, directories: Sequence[Path]) -> str | None:
    """Если визит записал языки профиля, после загрузки они должны быть в конфигурации."""
    wanted: str | None = None
    for directory in directories:
        manifest, _info = load_run(directory)
        states = run_states(directory, manifest)
        for step in manifest.steps:
            action = step.action
            if states[step.seq] is not StepState.VERIFIED:
                continue
            if isinstance(action, SettingPut) and action.key == SYSTEM_LOCALES_KEY:
                wanted = action.value.split(",")[0]
            elif isinstance(action, LocaleSet):
                wanted = action.locales[0]
    if wanted is None:
        return None
    locales = parse_config_locales(run_checked(ctx.device, "am", "get-config"))
    if locales and locales[0] == wanted:
        return None
    shown = ", ".join(locales) or "не прочитаны"
    return f"после загрузки языки интерфейса {shown}, ожидался первым {wanted}"
