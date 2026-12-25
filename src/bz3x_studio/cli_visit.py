"""Кнопка 3: визит в одну кнопку (`run`), и каталог приложений (`apps`).

Порядок визита: проверка папки переноса и файлов приложений → Фаза 0 (только
чтение) → паспорт → запреты записи → заводской архив → дозапись прерванных
прогонов → модули 1–4 → перезагрузка и проверка, что всё сохранилось → отчёт.
`--dry-run` проходит всё до планов включительно и в машину не пишет ничего:
нет визита в реестре, нет архива, нет удержания экрана.

Вспомогательные функции кнопок 2 и записи берутся из `cli` во время вызова:
так тесты подменяют подключение к машине в одном месте.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from bz3x_studio import cli as base
from bz3x_studio.apps.catalog import (
    TARGET_SDK,
    AppCatalog,
    AppRole,
    CatalogError,
    add_app,
    asset_resolver,
    dictionary_sizes,
    load_catalog,
    verify_app_files,
)
from bz3x_studio.apps.secrets import secret_resolver, token_sha256
from bz3x_studio.backup.factory import ensure_snapshot
from bz3x_studio.bundle import find_bundle
from bz3x_studio.car.connect import CAR_ADB_PORT, CarConnectError
from bz3x_studio.car.device import DebugLog
from bz3x_studio.car.driver_profile import (
    DriverProfileError,
    ensure_driver_profile,
    save_diagnostics,
)
from bz3x_studio.car.phase0 import (
    RUSSIAN_LINES,
    Capabilities,
    Probe,
    capabilities,
    capability_lines,
    out,
    outputs,
    run_phase0,
    save_phase0,
)
from bz3x_studio.car.survey import AUTOMOTIVE_FEATURE, SurveyFacts, analyze, vin_verdict
from bz3x_studio.cli_obd import measure_voltage
from bz3x_studio.contracts.vehicle_profile import LocalizationLevel, VehicleProfile
from bz3x_studio.identity import mask_vin
from bz3x_studio.introspector.profile_builder import ProfileBuildError, build_profile
from bz3x_studio.localization.audit import run_audit
from bz3x_studio.localization.center import MODULE as CENTER_MODULE
from bz3x_studio.localization.center import (
    LocalizationPlanError,
    plan_center,
    read_center_state,
    safe_hide_list,
)
from bz3x_studio.modules import MODULE_TITLES, ModulePlan, size_text
from bz3x_studio.modules.apps import plan_apps, read_apps_state
from bz3x_studio.modules.autonomy import DEFAULT_TIMEZONE, plan_autonomy, read_autonomy_state
from bz3x_studio.modules.cluster import plan_cluster, read_cluster_state
from bz3x_studio.modules.keyboard import KEYBOARD_IMES
from bz3x_studio.modules.voice import plan_voice, read_voice_state
from bz3x_studio.orchestrator.actions import (
    DEFAULT_SDK,
    SESSION_LEDGER,
    ActionContext,
    ActionError,
    Device,
    DeviceLost,
    describe_action,
)
from bz3x_studio.orchestrator.crashes import Crash, looping, new_crashes, read_crashes
from bz3x_studio.orchestrator.executor import ExecutionError
from bz3x_studio.orchestrator.invariants import AUTONOMY as AUTONOMY_CHECK
from bz3x_studio.orchestrator.invariants import (
    INVARIANTS_TIMEOUT_S,
    LOCALE,
    InvariantResult,
    check_invariants,
    failed_runs,
    take_baseline,
)
from bz3x_studio.orchestrator.plan import list_runs, load_run
from bz3x_studio.orchestrator.preflight import factory_ref, open_visit
from bz3x_studio.orchestrator.report import VisitReport, module_title, write_report
from bz3x_studio.orchestrator.session import LEASE_FILE, settle_session, write_session
from bz3x_studio.orchestrator.visit import (
    ModuleOutcome,
    Rebootable,
    applied_runs,
    execute_module,
    finish_runs,
    heartbeat_from,
    install_packages,
    locale_problem,
    overlay_changes,
    persistence_mismatches,
    read_boot_id,
    rollback_runs,
    run_states,
    unfinished_runs,
    wait_until_booted,
)
from bz3x_studio.orchestrator.watchdog import CRITICAL_PROCESSES
from bz3x_studio.registry import Vehicle
from bz3x_studio.unit_serial import serial_from_props

MODULES = ("center", "cluster", "voice", "apps", "autonomy")
AUTONOMY = "autonomy"
DECLINED = "оператор отказался от записи"
REBOOT_NOTE = "undo-reboot.json"  # откат закончен, перезагрузки после него ещё не было
CENTER_TITLE = MODULE_TITLES["center"]
# Приложения раздела 5.1 ТЗ, которых ждёт визит (MISSING_ASSETS.md, раздел 1).
# Яндекс Навигатор и Музыку водитель ставит сам из RuStore (решение владельца 14.12.2026).
EXPECTED_APPS = {"ru.vk.store": "RuStore"}
NO_TRANSLATION = (
    "Той {version} не переводит экран: в его APK нет словаря, китайские надписи останутся "
    "китайскими. Нужен Той 1.0.11 или новее (MISSING_ASSETS.md, раздел 2)."
)
SCENARIOS = {
    "A": "отдельный дисплей Android (сценарий A)",
    "B": "рисует QNX, из Android не видна (сценарий B)",
    "unknown": "домен не определён",
}


def _repo(args: argparse.Namespace) -> Path:
    return Path(args.repo) if args.repo else find_bundle().offline_repo


# --- каталог приложений ------------------------------------------------------------------


def cmd_apps(args: argparse.Namespace) -> int:
    repo = _repo(args)
    if args.action == "add":
        sdk, source = _device_sdk(args.device_sdk)
        base._print(f"Проверка набора под Android API {sdk} ({source}).")
        try:
            app = add_app(
                repo,
                Path(args.path),
                assistant=args.assistant,
                background=args.background,
                device_sdk=sdk,
            )
        except CatalogError as exc:
            raise base.CliError(str(exc)) from exc
        base._print(
            f"Добавлено: {app.package} {app.version_name or ''} (versionCode {app.version_code}), "
            f"файлов {len(app.files)}, {size_text(app.size_bytes)}."
        )
        if app.grants:
            base._print("Разрешения, которые программа выдаст: " + ", ".join(app.grants))
        if app.background:
            base._print("Работа в фоне: разрешается (appops и белый список энергосбережения).")
        for warning in app.warnings:
            base._print(f"  ВНИМАНИЕ: {warning}")
        return 0
    catalog = load_catalog(repo)
    if not catalog.apps:
        base._print(f"Каталог {repo} пуст: приложений для установки нет (MISSING_ASSETS.md).")
        return 0
    broken = 0
    for app in catalog.apps:
        problems = verify_app_files(repo, app)
        broken += bool(problems)
        role = "ассистент" if app.role is AppRole.ASSISTANT else "приложение"
        state = "файлы целы" if not problems else "; ".join(problems)
        base._print(
            f"{app.package} {app.version_name or ''} ({app.version_code}), {role}, "
            f"{size_text(app.size_bytes)}: {state}"
        )
    return 2 if broken else 0


def _device_sdk(explicit: int | None) -> tuple[int, str]:
    """API машины для проверки APK: ключ, иначе последний паспорт любой машины, иначе 30."""
    if explicit is not None:
        return explicit, "ключ --device-sdk"
    newest: tuple[float, int, str] | None = None
    for path in (base._layout().root / "vehicles").glob(f"*/phase0/*/{base.PROFILE_FILE}"):
        try:
            sdk = json.loads(path.read_text(encoding="utf-8"))["build"]["sdk_int"]
            stamp = path.stat().st_mtime
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if isinstance(sdk, int) and (newest is None or stamp > newest[0]):
            newest = (stamp, sdk, path.parent.name)
    if newest is None:
        return TARGET_SDK, "паспорта машины нет, по умолчанию Android 11"
    return newest[1], f"последний паспорт машины, {newest[2]}"


def asset_check(repo: Path, catalog: AppCatalog) -> tuple[list[str], AppCatalog]:
    """Перед визитом: каких файлов нет; приложения с повреждёнными файлами не ставятся."""
    lines: list[str] = []
    good = []
    for app in catalog.apps:
        problems = verify_app_files(repo, app)
        if problems:
            lines.append(
                f"{app.package} не будет установлен: " + "; ".join(problems) + ". "
                "Положите файлы заново командой apps add."
            )
            continue
        good.append(app)
    for app in good:
        if app.role is AppRole.ASSISTANT and not all(dictionary_sizes(repo, app).values()):
            lines.append(NO_TRANSLATION.format(version=app.version_name or app.version_code))
    if not any(app.role is AppRole.ASSISTANT for app in good):
        lines.append(
            "Нет приложения ассистента ru.bz3x.assistant (MISSING_ASSETS.md, раздел 2): "
            "модули 2 и 3 будут пропущены."
        )
    missing = [
        name for package, name in EXPECTED_APPS.items() if all(a.package != package for a in good)
    ]
    if missing:
        lines.append("Нет APK: " + ", ".join(missing) + " (MISSING_ASSETS.md, раздел 1).")
    return lines, AppCatalog(apps=tuple(good))


# --- визит ------------------------------------------------------------------------------


def _modules(text: str | None) -> tuple[str, ...]:
    if not text:
        return MODULES
    chosen = tuple(item.strip() for item in text.split(",") if item.strip())
    unknown = sorted(set(chosen) - set(MODULES))
    if unknown:
        raise base.CliError(
            f"Неизвестные модули: {', '.join(unknown)}. Есть: {', '.join(MODULES)}."
        )
    return tuple(module for module in MODULES if module in chosen)


def plan_module(
    module: str,
    device: Device,
    profile: VehicleProfile,
    caps: Capabilities,
    catalog: AppCatalog,
    planned: frozenset[str],
    *,
    timezone: str = DEFAULT_TIMEZONE,
    level: LocalizationLevel = LocalizationLevel.L1B,
) -> ModulePlan:
    sdk = profile.build.sdk_int
    can_hash = caps.has_sha256sum
    if module == "center":
        bundle = find_bundle()
        # Список скрытия читается заново и без пакетов защитного списка.
        hide_list = safe_hide_list(bundle.hide_list())
        overlays = bundle.overlay_list() if level is LocalizationLevel.L1A else ()
        try:
            center_state = read_center_state(device, profile, overlays, hide_list)
            center = plan_center(
                profile,
                center_state,
                level=level,
                can_hide=caps.can_hide,
                hide_list=hide_list,
                stock_russian=False if caps.keep_chinese else caps.stock_russian,
            )
        except LocalizationPlanError as exc:
            return ModulePlan(CENTER_MODULE, CENTER_TITLE, problems=(str(exc),))
        return ModulePlan(CENTER_MODULE, CENTER_TITLE, center.steps, center.notes, center.problems)
    if module == AUTONOMY:
        return plan_autonomy(
            profile,
            read_autonomy_state(device, profile),
            timezone=timezone,
            keyboard_in_catalog=any(app.package in KEYBOARD_IMES for app in catalog.regular),
        )
    assistant = catalog.assistant
    if module == "cluster":
        state = read_cluster_state(device, profile, assistant)
        return plan_cluster(profile, state)
    if module == "voice":
        voice = read_voice_state(device, profile, assistant)
        return plan_voice(
            profile,
            voice,
            assistant,
            sdk=sdk,
            can_hash=can_hash,
            planned=planned,
            token_sha256=token_sha256(),
        )
    apps = catalog.regular
    found = read_apps_state(device, profile, apps)
    return plan_apps(profile, found, apps, sdk=sdk, can_hash=can_hash, planned=planned)


def print_plan(plan: ModulePlan) -> None:
    base._print()
    if plan.skipped:
        base._print(f"{plan.title}: пропущен, {plan.skipped}.")
    elif plan.problems:
        base._print(f"{plan.title}: запись запрещена.")
    else:
        base._print(f"{plan.title}. Шагов: {len(plan.steps)}.")
    for number, step in enumerate(plan.steps, start=1):
        base._print(f"  {number}. {describe_action(step.action)}")
        base._print(f"     откат: {describe_action(step.compensation)}")
    for note in plan.notes:
        base._print(f"  Заметка: {note}")
    for problem in plan.problems:
        base._print(f"  СТОП: {problem}")


class VisitHooks(Protocol):
    """Шаги автопилота внутри визита: после подключения, после Фазы 0 и в конце."""

    def on_connected(self, context: _Context) -> str | None:
        """Проверка канала до чтения; текст: причина остановки."""
        ...

    def check_vin(self, probes: dict[str, Probe], context: _Context) -> str | None:
        """Сверка VIN из CAN с Android; текст: причина жёсткой остановки."""
        ...

    def after_visit(self, context: _Context) -> None:
        """Коды «до/после», отчёт ELS27 и разделы отчёта визита."""
        ...

    def restore_link(self, context: _Context) -> str | None:
        """adb пропал после перезагрузки: вернуть служебный режим USB; текст: неудача."""
        ...


@dataclasses.dataclass(frozen=True, slots=True)
class _Context:
    args: argparse.Namespace
    device: Device
    serial: str
    vehicle: Vehicle
    directory: Path
    report: VisitReport
    catalog: AppCatalog
    repo: Path
    modules: tuple[str, ...]
    log: DebugLog
    # Напряжение бортсети от ELS27 (ATRV) вместо ответа оператора; None: мультиметр.
    atrv_voltage: float | None = None
    hooks: VisitHooks | None = None


def cmd_run(args: argparse.Namespace) -> int:
    with base._open_registry() as registry:
        vehicle = base._pick_vehicle(registry, args.vin)
    if getattr(args, "atrv_voltage", None) is None:
        args.atrv_voltage = measure_voltage(args)
    return run_visit(args, vehicle)


def run_visit(args: argparse.Namespace, vehicle: Vehicle, hooks: VisitHooks | None = None) -> int:
    """Визит кнопки 3 для выбранной машины; автопилот добавляет свои шаги через hooks."""
    layout = base._layout()
    modules = _modules(args.only)
    repo = _repo(args)
    undoing = bool(getattr(args, "undo", False))
    preflight: list[str] = []
    try:
        listed = catalog = load_catalog(repo)
    except CatalogError as exc:
        if not undoing:
            raise base.CliError(str(exc)) from exc
        listed = catalog = AppCatalog()  # вернуть машину можно и без файлов приложений
    if not undoing:
        preflight, catalog = asset_check(repo, listed)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    visits_dir = layout.vehicle_dir(vehicle.vehicle_key) / "phase0"
    directory = visits_dir / stamp
    # Два нажатия в одну секунду не должны писать отчёт в одну папку.
    number = 2
    while directory.exists():
        directory = visits_dir / f"{stamp}-{number}"
        number += 1
    directory.mkdir(parents=True)
    stamp = directory.name
    model = f"{vehicle.model_name} {vehicle.model_year or ''}".strip()
    report = VisitReport(
        stamp=stamp,
        model=model,
        vin_masked=mask_vin(vehicle.vin),
        dry_run=args.dry_run,
        preflight=preflight,
        excluded=[app.package for app in listed.apps if app not in catalog.apps],
        debug_log=directory / "debug.jsonl",
        phase0_dir=directory,
    )
    base._print(f"Машина по документам: {model}, VIN {report.vin_masked}")
    for line in preflight:
        base._print(f"  ВНИМАНИЕ: {line}")
    log = DebugLog(directory / "debug.jsonl")
    try:
        with base._car_session(args, log) as (device, serial):
            report.serial = serial
            context = _Context(
                args,
                device,
                serial,
                vehicle,
                directory,
                report,
                catalog,
                repo,
                modules,
                log,
                atrv_voltage=getattr(args, "atrv_voltage", None),
                hooks=hooks,
            )
            code = _visit(context)
            if hooks is not None:
                hooks.after_visit(context)
    except Exception as exc:
        report.stop = report.stop or str(exc)
        write_report(directory, report)
        raise
    finally:
        log.close()
    path = write_report(directory, report)
    base._print()
    base._print(report.render())
    base._print(f"Отчёт сохранён: {path}")
    return code


RETRY_SAME_PLACE = (
    "Проверьте кабель USB, READY и что экран магнитолы не погас, и нажмите Enter: программа "
    "продолжит с того же места."
)

# Запреты записи, которые оператор устраняет у машины сам (READY, P, тормоз, меню OTA).
FIXABLE_BLOCKERS = frozenset(
    {
        "not_ready",
        "voltage_low",
        "voltage_high",
        "gear_not_park",
        "parking_brake_off",
        "ota_auto_update",
        "ota_pending",
        "inactive_slot",
    }
)


def _model(caps: Capabilities) -> str:
    parts = (caps.props.get("ro.product.manufacturer"), caps.props.get("ro.product.model"))
    return " ".join(part for part in parts if part) or "модель не прочитана"


def _is_car(context: _Context, probes: dict[str, Probe], caps: Capabilities) -> bool:
    """Телефон оператора на зарядке от ноутбука тоже виден по adb: в него писать нельзя.

    Машину выдаёт любой признак: серийник из реестра, Android Automotive, CarService или VIN.
    Ни одного нет: решает человек, а не догадка программы.
    """
    serial = serial_from_props(caps.props) or context.serial
    if (
        serial == context.vehicle.device_serial
        or context.serial.startswith("emulator-")
        or AUTOMOTIVE_FEATURE in out(probes, "features")
        or "car_service" in out(probes, "cmd_services")
        or "car_service" in out(probes, "services")
        or caps.props.get("persist.sys.vehicle.vin")
        or base._vhal_vin(probes)
    ):
        return True
    return base._confirm(
        f"По кабелю подключено устройство {_model(caps)}, признаков магнитолы у него нет. "
        "Это точно экран машины, а не телефон",
        assume_yes=False,
    )


def _bring_driver(context: _Context) -> str | None:
    """Гость на экране: до Фазы 0 переключить магнитолу на постоянный профиль водителя.

    Сухой прогон ничего не переключает и только пишет, что будет сделано.
    """
    args = context.args
    try:
        result = ensure_driver_profile(
            context.device,
            preferred=getattr(args, "driver_user", None),
            switch=not args.dry_run,
            sleep=base.SLEEP,
            notify=base._print,
        )
    except DeviceLost:
        raise
    except (DriverProfileError, ActionError) as exc:
        saved = save_diagnostics(context.device, context.directory)
        if getattr(exc, "fixable", True):
            context.report.retry = (
                "Выведите на экран ГУ постоянный профиль водителя (если у него пароль, его "
                "вводит владелец) и нажмите Enter."
            )
        return f"{exc} Сырой вывод о пользователях магнитолы: {saved}."
    context.report.preflight.extend(result.lines)
    return None


def _visit(context: _Context) -> int:
    args, device, report = context.args, context.device, context.report
    base._print(
        f"Машина на связи ({context.serial}). Читаю данные, в машине ничего не меняется ..."
    )
    if context.hooks is not None:
        problem = context.hooks.on_connected(context)
        if problem is not None:
            report.stop = problem
            return 2
    problem = _bring_driver(context)
    if problem is not None:
        report.stop = problem
        return 2
    probes = run_phase0(device)
    if not probes["getprop"].ok:
        raise CarConnectError(
            "Связь с машиной пропала во время чтения: "
            + (probes["getprop"].stderr.strip() or "нет ответа")
            + ". Проверьте кабель и нажмите кнопку ещё раз."
        )
    save_phase0(probes, context.directory)
    caps = capabilities(probes)
    report.capabilities = [f"{level}: {text}" for level, text in capability_lines(caps)]
    problems = caps.problems()
    if problems:
        report.stop = " ".join(problems)
        report.retry = (
            "Машина ответила не на всё. Проверьте кабель USB, дождитесь рабочего стола магнитолы "
            "и нажмите Enter: чтение повторится."
        )
        return 2
    emulator = context.serial.startswith("emulator-")
    vin_item = vin_verdict(base._vhal_vin(probes), context.vehicle.vin, emulator=emulator)
    if vin_item.level == "СТОП":
        report.stop = vin_item.text
        return 2
    if context.hooks is not None:
        conflict = context.hooks.check_vin(probes, context)
        if conflict is not None:
            report.stop = conflict
            return 2
    if getattr(args, "undo", False):
        # После отката Тоя в машине нет: обещать его перевод в этом отчёте нельзя.
        promise = ": ".join(RUSSIAN_LINES[caps.stock_russian])
        report.capabilities = [line for line in report.capabilities if line != promise]
        return _undo(context, caps)
    if not _is_car(context, probes, caps):
        report.stop = (
            f"Подключено не похожее на магнитолу устройство ({_model(caps)}), в него ничего не "
            "записано."
        )
        report.retry = "Отключите телефон от ноутбука, подключите магнитолу и нажмите Enter."
        return 2
    answers = base._operator_answers(args)
    if answers is None:
        report.stop = (
            "Нет ответов оператора о машине: запустите кнопку в окне терминала или с --answers."
        )
        return 2
    (context.directory / "answers.json").write_text(answers.to_json(), encoding="utf-8")
    try:
        built = build_profile(
            probes,
            caps,
            answers,
            registry_vin=context.vehicle.vin,
            hide_list=find_bundle().hide_list(),
            captured_at=datetime.now(UTC),
            trust_vhal_vin=not emulator,
            atrv_voltage=context.atrv_voltage,
        )
    except ProfileBuildError as exc:
        report.stop = f"Паспорт машины не собран: {exc}"
        return 2
    profile = built.profile
    (context.directory / base.PROFILE_FILE).write_text(
        profile.model_dump_json(indent=1) + "\n", encoding="utf-8"
    )
    report.fingerprint = profile.build.fingerprint
    report.driver_user_id = profile.users.driver_user_id
    report.scenario = SCENARIOS[profile.displays.scenario.value]
    report.preflight += built.notes
    report.preflight += [
        f"Ещё до записи не работало: {item}. Программа это не меняет."
        for item in profile.broken_before()
    ]
    audit = run_audit(probes, profile, context.directory)
    report.sections.append(
        (
            "Аудит локализации: как было до визита (только чтение)",
            [
                *audit.findings,
                f"Файлы: {audit.audit_path.name}, {audit.review_path.name} в папке Фазы 0.",
            ],
        )
    )
    blockers = profile.write_blockers()
    report.preflight += [f"Запись запрещена: {blocker.message}" for blocker in blockers]
    if args.dry_run:
        return _dry_run(context, profile, caps)
    if profile.head_unit is not None and profile.head_unit.timezone_command is None:
        report.warnings.append("Проба cmd alarm help не ответила: часовой пояс не меняется.")
    if blockers:
        report.stop = "Запись в машину запрещена, пока причины выше не устранены."
        if {blocker.code for blocker in blockers} <= FIXABLE_BLOCKERS:
            report.retry = "Устраните у машины: " + " ".join(b.message for b in blockers)
        return 2
    if caps.keep_chinese:
        report.warnings.append(RUSSIAN_LINES[caps.stock_russian][1])
    return _write(context, profile, caps, facts=analyze(outputs(probes)), emulator=emulator)


UNDO_REBOOT_QUESTION = (
    "Перезагрузить магнитолу, чтобы вернулся прежний язык? Если машина скачала обновление ПО "
    "и ждёт его установки, ответьте «нет» и перезапустите машину позже"
)


def _undo(context: _Context, caps: Capabilities) -> int:
    """Кнопка ОТКАТ: всё, что программа записала в эту машину, возвращается, новое первым.

    Откат идёт по журналам прогонов (WAL), как автооткат визита: каждый шаг проверяется в
    машине, обрыв связи продолжается следующим нажатием с того же шага. Затем перезагрузка,
    чтобы вернулся прежний язык. Сухой прогон только перечисляет, что будет возвращено.
    """
    args, device, report = context.args, context.device, context.report
    report.undo = True
    report.excluded = []
    vehicle = context.vehicle
    vehicle_dir = base._layout().vehicle_dir(vehicle.vehicle_key)
    pending: list[Path] = []
    plan: list[str] = []
    drivers: set[int] = set()
    fingerprints: set[str] = set()
    for directory in list_runs(vehicle_dir):
        manifest, info = load_run(directory)
        steps = manifest.rollback_plan(run_states(directory, manifest))
        if not steps:
            continue
        pending.append(directory)
        drivers.add(manifest.driver_user_id)
        fingerprints.add(manifest.build_fingerprint)
        stamp = manifest.created_at.strftime("%Y-%m-%d %H:%M UTC")
        plan.append(f"{module_title(info.module)} ({stamp}): вернуть шагов {len(steps)}")
    serial = serial_from_props(caps.props)
    if not pending:
        waiting = _reboot_due(context, device)
        text = (
            "Всё записанное уже возвращено, не хватает перезагрузки: без неё на экране русский."
            if waiting is not None
            else "Откатывать нечего: записей программы в этой машине нет или они уже возвращены."
        )
        report.sections.append(("Откат", [text]))
        if args.dry_run:
            return 0
        if vehicle.device_serial in (None, serial):
            report.warnings += settle_session(device, vehicle_dir / LEASE_FILE, base._print)
        if waiting is None:
            return 0
        report.driver_user_id = waiting
        return _undo_reboot(context, waiting)
    report.sections.append(("Что вернётся, новое первым", list(reversed(plan))))
    if vehicle.device_serial is not None and serial != vehicle.device_serial:
        report.stop = (
            f"Подключена другая магнитола: серийный номер {serial or 'не прочитан'}, у этой "
            f"машины {vehicle.device_serial}. Откат не начат."
        )
        return 2
    live = caps.props.get("ro.build.fingerprint", "")
    if fingerprints != {live}:
        report.stop = (
            f"ПО магнитолы сменилось после записи программы (сейчас {live or 'не прочитано'}). "
            "Журнал отката рассчитан на прежнюю сборку, поэтому откат не начат и в машине "
            "ничего не менялось."
        )
        return 2
    if len(drivers) != 1:
        report.stop = (
            f"Программа писала в разные профили водителя ({sorted(drivers)}): откат по одному "
            "нажатию не начат, нужен разбор по журналам (loc status)."
        )
        return 2
    driver = drivers.pop()
    report.driver_user_id = driver
    if args.dry_run:
        return 0
    question = f"Вернуть машину в состояние до программы (прогонов: {len(pending)})?"
    if not base._confirm(question, assume_yes=args.yes):
        report.stop = "Оператор отказался от отката, в машине ничего не менялось."
        return 2
    base._driver_on_screen(device, driver, context.directory)
    with base._open_registry() as registry:
        visit = open_visit(registry, vehicle.vehicle_key)
    ctx = ActionContext(
        device,
        assets=asset_resolver(context.repo, context.catalog),
        sessions_file=vehicle_dir / SESSION_LEDGER,
        secrets=secret_resolver(),
        sdk=caps.sdk or DEFAULT_SDK,
    )
    _note_reboot(context, device)
    with write_session(device, vehicle_dir / LEASE_FILE, base._print):
        try:
            done = rollback_runs(pending, ctx=ctx, notify=base._print)
        except (ActionError, ExecutionError) as exc:
            report.stop = f"Откат прерван: {exc}"
            report.retry = (
                "Проверьте кабель USB к магнитоле и нажмите Enter: откат продолжится с того "
                "же шага."
                if isinstance(exc, DeviceLost)
                else "Нажмите Enter: программа ещё раз попробует вернуть то, что не вернулось. "
                "Возвращённое вступит в силу после перезапуска магнитолы."
            )
            return 2
    report.sections.append(("Откат", done))
    if visit is not None:
        with base._open_registry() as registry:
            registry.finish_visit(visit.visit_id, status="rolled_back", pdi_status="failed")
        report.visit_status = "закрыт: откачен"
    return _undo_reboot(context, driver)


def _reboot_note(context: _Context) -> Path:
    return base._layout().vehicle_dir(context.vehicle.vehicle_key) / REBOOT_NOTE


def _note_reboot(context: _Context, device: Device) -> None:
    """Перед откатом: номер загрузки Android. Пока он тот же, прежний язык ещё не на экране."""
    path = _reboot_note(context)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"boot_id": read_boot_id(device), "driver": context.report.driver_user_id}
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")


def _reboot_due(context: _Context, device: Device) -> int | None:
    """Водитель, если откат закончен, а перезагрузки после него не было (выпал кабель)."""
    path = _reboot_note(context)
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
        driver, before = int(note["driver"]), note["boot_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if before is None or read_boot_id(device) == before:
        return driver
    path.unlink(missing_ok=True)
    return None


def _undo_reboot(context: _Context, driver: int) -> int:
    """Перезагрузка после отката: без неё откаченный язык остаётся на экране."""
    args, device, report = context.args, context.device, context.report
    later = "Прежний язык вернётся после перезапуска магнитолы."
    if args.no_reboot or not isinstance(device, Rebootable):
        report.reboot = f"не выполнялась. {later}"
        return report.exit_code()
    if not base._confirm(UNDO_REBOOT_QUESTION, assume_yes=args.yes):
        report.reboot = f"оператор отказался. {later}"
        return report.exit_code()

    def bring_driver() -> str | None:
        try:
            ensure_driver_profile(device, preferred=driver, sleep=base.SLEEP, notify=base._print)
        except DeviceLost:
            raise
        except (DriverProfileError, ActionError) as exc:
            return str(exc)
        return None

    hooks = context.hooks
    problem = wait_until_booted(
        device,
        device,
        driver_user_id=driver,
        sleep=base.SLEEP,
        notify=base._print,
        bring_driver=bring_driver,
        restore_link=None if hooks is None else lambda: hooks.restore_link(context),
    )
    if problem is not None:
        report.reboot = problem
        report.warnings.append(
            f"Откат записан, но после перезагрузки: {problem}. Если экран магнитолы не ожил "
            "за 5 минут, выключите машину, закройте её на минуту и включите снова."
        )
        return 1
    _reboot_note(context).unlink(missing_ok=True)
    report.reboot = "выполнена, магнитола загрузилась, на экране водитель."
    return report.exit_code()


def _dry_run(context: _Context, profile: VehicleProfile, caps: Capabilities) -> int:
    planned: frozenset[str] = frozenset()
    for module in context.modules:
        plan = plan_module(
            module, context.device, profile, caps, context.catalog, planned, timezone=_tz(context)
        )
        print_plan(plan)
        context.report.outcomes.append(ModuleOutcome(plan, dry_run=True))
        planned |= install_packages(plan)
    base._print()
    base._print("Сухой прогон: в машину ничего не записано.")
    return context.report.exit_code()


def _write(
    context: _Context,
    profile: VehicleProfile,
    caps: Capabilities,
    *,
    facts: SurveyFacts,
    emulator: bool,
) -> int:
    args, device, report = context.args, context.device, context.report
    stops = [
        item.text
        for item in base._record_in_registry(context.vehicle, facts, emulator=emulator)
        if item.level == "СТОП"
    ]
    if stops:
        report.stop = " ".join(stops)
        return 2
    layout = base._layout()
    vehicle_dir = layout.vehicle_dir(profile.vehicle_key)
    with base._open_registry() as registry:
        existing = open_visit(registry, profile.vehicle_key)
    if existing is None:
        idle = _nothing_to_write(context, profile, caps)
        if idle is not None:
            return idle
    with base._open_registry() as registry:
        visit = open_visit(registry, profile.vehicle_key) or registry.start_visit(
            profile, args.operator
        )
        # Отчёт и журнал adb визита лежат в папке визита: несколько нажатий одного визита
        # (пауза, повтор) рядом, по папке на нажатие.
        visit_dir = vehicle_dir / "visits" / visit.visit_id / context.directory.name
        context.log.relocate(visit_dir / "debug.jsonl")
        report.debug_log = context.log.path
        report.directory = visit_dir
        report.visit_id = visit.visit_id
        packages = [p.name for p in profile.packages if p.hide_confirmation is not None]
        backup = ensure_snapshot(
            device,
            registry,
            data_root=layout.root,
            vehicle_dir=vehicle_dir,
            profile=profile,
            visit_id=visit.visit_id,
            kind="FACTORY_ORIGINAL",
            packages=packages,
            notify=base._print,
        )
    report.preflight.append(
        f"Заводской архив {'снят' if backup.created else 'уже был'}: "
        f"{backup.backup.archive_relpath}."
    )
    factory = factory_ref(backup.backup)
    with write_session(device, vehicle_dir / LEASE_FILE, base._print):
        watchdog = base._watchdog(device, profile.users.driver_user_id)
        ctx = ActionContext(
            device,
            assets=asset_resolver(context.repo, context.catalog),
            heartbeat=heartbeat_from(watchdog.guard),
            sessions_file=vehicle_dir / SESSION_LEDGER,
            secrets=secret_resolver(),
            sdk=profile.build.sdk_int,
        )
        pending = unfinished_runs(vehicle_dir, visit.visit_id)
        if pending:
            report.resumed = finish_runs(
                pending,
                ctx=ctx,
                guard=watchdog.guard,
                canary_ok=watchdog.canary_ok,
                notify=base._print,
            )
            last = report.resumed[-1]
            if last.outcome != "applied":
                word = "снова на паузе" if last.outcome == "paused" else "откатился"
                report.stop = (
                    f"Прогон модуля {last.module} {word}: {last.detail}. "
                    "Устраните причину и нажмите кнопку ещё раз."
                )
                report.retry = RETRY_SAME_PLACE
                return 2
        together = args.yes or base._confirm(
            "Записать всё подряд и в конце один раз перезагрузить магнитолу? (нет: спрашивать "
            "перед каждым модулем)",
            assume_yes=False,
        )
        for module in context.modules:
            plan = plan_module(
                module, device, profile, caps, context.catalog, frozenset(), timezone=_tz(context)
            )
            print_plan(plan)
            if plan.skipped or plan.problems or not plan.steps:
                report.outcomes.append(ModuleOutcome(plan))
                continue
            question = f"{plan.title}: записать в машину шагов {len(plan.steps)}?"
            if not base._confirm(question, assume_yes=together):
                report.outcomes.append(ModuleOutcome(dataclasses.replace(plan, skipped=DECLINED)))
                continue
            outcome = execute_module(
                plan,
                ctx=ctx,
                profile=profile,
                factory=factory,
                vehicle_dir=vehicle_dir,
                visit_id=visit.visit_id,
                guard=watchdog.guard,
                canary_ok=watchdog.canary_ok,
                notify=base._print,
                level="1B" if module == "center" else None,
            )
            report.outcomes.append(outcome)
            if (
                module == AUTONOMY
                and outcome.result is not None
                and outcome.result.outcome == "rolled_back"
            ):
                # Слой автономности изолирован: его откат не останавливает визит.
                report.warnings.append(
                    f"{plan.title} откачен: {outcome.result.reason or 'шаг не прошёл проверку'}. "
                    "Русификация и приложения не затронуты."
                )
                continue
            if outcome.stopped:
                report.stop = (
                    f"{plan.title}: {outcome.summary}. Нажмите кнопку ещё раз: "
                    "программа продолжит с того же места."
                )
                report.retry = RETRY_SAME_PLACE
                return 2
        directories = applied_runs(vehicle_dir, visit.visit_id)
        wrote = bool(report.resumed) or any(o.result for o in report.outcomes)
        verdict = _reboot_and_verify(
            context,
            ctx,
            profile,
            directories,
            wrote=wrote,
            launcher=watchdog.launcher,
            agreed=together,
        )
    _close_visit(context, visit.visit_id, verdict)
    return report.exit_code()


def _nothing_to_write(context: _Context, profile: VehicleProfile, caps: Capabilities) -> int | None:
    """Открытого визита нет и менять нечего: визит не открывается, машина не меняется.

    Планы строятся только чтением. Если хоть одному модулю есть что записать, None:
    визит открывается обычным порядком. Иначе приёмка проходит на месте.
    """
    plans = [
        plan_module(
            module,
            context.device,
            profile,
            caps,
            context.catalog,
            frozenset(),
            timezone=_tz(context),
        )
        for module in context.modules
    ]
    if any(plan.steps for plan in plans):
        return None
    report = context.report
    for plan in plans:
        print_plan(plan)
        report.outcomes.append(ModuleOutcome(plan))
    lease = base._layout().vehicle_dir(profile.vehicle_key) / LEASE_FILE
    report.warnings += settle_session(context.device, lease, base._print)
    driver = profile.users.driver_user_id
    watchdog = base._watchdog(context.device, driver)
    ctx = ActionContext(context.device, sdk=profile.build.sdk_int)
    results = check_invariants(
        ctx,
        take_baseline(context.device, driver, watchdog.launcher),
        list,
        expect_ru="center" in context.modules,
        overlay_changes=set(),
        sleep=base.SLEEP,
        timeout_s=0.0,
    )
    report.reboot = "не нужна: изменений нет."
    report.persistence_title = "Проверка на месте"
    report.persistence = []
    report.invariants = _invariant_lines(results)
    report.invariants_failed = not all(result.ok for result in results)
    report.visit_status = "не открывался: изменений нет, машина не менялась."
    return report.exit_code()


def _invariant_lines(results: list[InvariantResult]) -> list[str]:
    return [
        f"{number}. {result.title}: "
        + ("в норме" if result.ok else "НЕ ПРОЙДЕНО: " + "; ".join(result.problems))
        + (f" (не от программы: {'; '.join(result.notes)})" if result.notes else "")
        for number, result in enumerate(results, start=1)
    ]


def _tz(context: _Context) -> str:
    return str(getattr(context.args, "timezone", None) or DEFAULT_TIMEZONE)


def _close_visit(context: _Context, visit_id: str, verdict: str) -> None:
    """Визит закрывается только на финальном исходе; пауза и недописанное оставляют его открытым.

    completed: приёмка из пяти проверок пройдена и все выбранные модули записаны или им
    нечего менять; rolled_back: приёмка не пройдена и визит откачен целиком.
    """
    report = context.report
    unfinished = [
        outcome.plan.title
        for outcome in report.outcomes
        if outcome.plan.problems
        or outcome.plan.skipped == DECLINED
        or (
            outcome.result is not None
            and outcome.result.outcome != "applied"
            and outcome.plan.module != AUTONOMY
        )
    ]
    if verdict == "open" or (verdict == "passed" and (unfinished or report.stop)):
        lost = "часть записанного не сохранилась" if report.invariants_failed else ""
        reason = (
            "; ".join(unfinished) or report.stop or lost or report.reboot or "работа не закончена"
        )
        report.visit_status = f"остаётся открытым ({reason}). Следующее нажатие его продолжит."
        return
    status: Literal["completed", "rolled_back"] = (
        "completed" if verdict == "passed" else "rolled_back"
    )
    center = any(
        o.plan.module == CENTER_MODULE and o.result is not None and o.result.outcome == "applied"
        for o in report.outcomes
    )
    assistant = context.catalog.assistant
    with base._open_registry() as registry:
        registry.finish_visit(
            visit_id,
            status=status,
            pdi_status="passed" if status == "completed" else "failed",
            localization_level=LocalizationLevel.L1B if center else None,
            assistant_version=(assistant.version_name or str(assistant.version_code))
            if assistant is not None
            else None,
        )
    words = {"completed": "закрыт: приёмка пройдена", "rolled_back": "закрыт: откачен"}
    report.visit_status = words[status]
    report.undone = status == "rolled_back"


def _reboot_and_verify(
    context: _Context,
    ctx: ActionContext,
    profile: VehicleProfile,
    directories: list[Path],
    *,
    wrote: bool,
    launcher: str | None,
    agreed: bool,
) -> str:
    """Перезагрузка и приёмка. passed / rolled_back: финальный исход; open: визит продолжится."""
    args, device, report = context.args, context.device, context.report
    driver = profile.users.driver_user_id
    baseline = take_baseline(device, driver, launcher)
    crashed_before = read_crashes(device)
    expect_ru = "center" in context.modules

    def accept(timeout_s: float) -> list[InvariantResult]:
        return check_invariants(
            ctx,
            baseline,
            lambda: persistence_mismatches(ctx, directories),
            expect_ru=expect_ru,
            overlay_changes=overlay_changes(directories),
            sleep=base.SLEEP,
            timeout_s=timeout_s,
        )

    def judged(results: list[InvariantResult]) -> str:
        verdict = _judge(context, ctx, results, directories)
        language = any(result.key == LOCALE and not result.ok for result in results)
        if verdict == "rolled_back" or (language and report.rollback):
            _reboot_after_rollback(context, driver)
        return verdict

    if not wrote and locale_problem(ctx, directories) is None:
        # В этот раз ничего не записано, язык уже применён: перезагрузка не нужна,
        # приёмка проходит на месте одним проходом.
        report.reboot = "не нужна: в этот раз ничего не записано, язык уже применён."
        report.persistence_title = "Проверка записанного раньше"
        return judged(accept(0.0))
    later = "Язык экрана сменится после перезапуска магнитолы."
    if args.no_reboot:
        report.reboot = f"не выполнялась (--no-reboot). {later}"
        return "open"
    if not isinstance(device, Rebootable):
        report.reboot = f"канал связи не умеет перезагружать машину. {later}"
        return "open"
    question = (
        "Перезагрузить магнитолу и проверить, что всё сохранилось? "
        "Оператор подтвердил, что скачанного обновления нет"
    )
    if not base._confirm(question, assume_yes=agreed):
        report.reboot = f"оператор отказался. {later}"
        return "open"

    def bring_driver() -> str | None:
        try:
            ensure_driver_profile(device, preferred=driver, sleep=base.SLEEP, notify=base._print)
        except DeviceLost:
            raise
        except (DriverProfileError, ActionError) as exc:
            saved = save_diagnostics(device, context.directory)
            return f"{exc} Сырой вывод: {saved}."
        return None

    hooks = context.hooks
    problem = wait_until_booted(
        device,
        device,
        driver_user_id=driver,
        sleep=base.SLEEP,
        notify=base._print,
        bring_driver=bring_driver,
        restore_link=None if hooks is None else lambda: hooks.restore_link(context),
    )
    if problem is not None:
        report.reboot = problem
        report.stop = (
            f"Проверка после перезагрузки не выполнена: {problem}. Когда магнитола "
            "загрузится, подключите её и нажмите кнопку ещё раз: программа проверит записанное."
        )
        report.retry = (
            "Дождитесь рабочего стола магнитолы, проверьте кабель USB и нажмите Enter: программа "
            "проверит записанное."
        )
        return "open"
    report.reboot = "выполнена, магнитола загрузилась, на экране водитель."
    base._print(f"Приёмка: 5 проверок, до {INVARIANTS_TIMEOUT_S:.0f} с ...")
    verdict = judged(accept(INVARIANTS_TIMEOUT_S))
    if verdict != "passed":
        return verdict
    return _check_crashes(context, ctx, directories, driver, crashed_before, launcher)


WALK_TEXT = (
    "Теперь проверьте штатные экраны с русским языком. Откройте на магнитоле по очереди: климат, "
    "сиденья, заряд батареи, настройки машины, камеры, радио, Bluetooth. На каждом подождите "
    "5 секунд и один раз что-нибудь переключите, например температуру, потом верните как было. "
    "Подробнее в инструкции на визит, раздел 3, шаг 7."
)
WALK_PROMPT = "Прошли все экраны? Нажмите Enter: "
CRASH_UNDO_QUESTION = (
    "Вернуть машину в состояние до визита? Да: откат и перезагрузка. Нет: оставить как есть"
)


def _attended(args: argparse.Namespace) -> bool:
    """Оператор у экрана и отвечает на вопросы (не CI и не --yes)."""
    return not args.yes and not getattr(args, "non_interactive", False) and sys.stdin.isatty()


def _check_crashes(
    context: _Context,
    ctx: ActionContext,
    directories: list[Path],
    driver: int,
    before: dict[str, Crash] | None,
    launcher: str | None,
) -> str:
    """Не падают ли приложения магнитолы с новыми настройками. passed / rolled_back / open.

    Интерфейс, служба машины или лаунчер падают по кругу: откат сам. Другое приложение:
    решает оператор, без него падение остаётся в отчёте.
    """
    device, report = context.device, context.report
    after = read_crashes(device)
    if before is None or after is None:
        report.warnings.append(
            "Журнал падений Android не прочитан: откройте климат, сиденья, заряд и настройки "
            "машины и убедитесь, что они не закрываются сами."
        )
        return "passed"
    watched = {*CRITICAL_PROCESSES, *([launcher] if launcher else [])}
    broken = looping(new_crashes(before, after), watched)
    if broken:
        report.crashes = [crash.text() for crash in broken]
        base._print("Важные процессы магнитолы падают: " + "; ".join(report.crashes))
        return _undo_visit(context, ctx, directories, driver)
    if _attended(context.args):
        base._print()
        base._print(WALK_TEXT)
        base.ask(WALK_PROMPT)
        walked = read_crashes(device)
        if walked is None:
            report.warnings.append("Журнал падений после обхода экранов не прочитан.")
        after = walked or after
    fresh = new_crashes(before, after)
    if not fresh:
        report.sections.append(
            ("Падения приложений", ["После записи ничего не падало (журнал crash Android)."])
        )
        return "passed"
    report.crashes = [crash.text() for crash in fresh]
    base._print("До записи не падали, а теперь падали:")
    for line in report.crashes:
        base._print(f"  {line}")
    if _attended(context.args) and base._confirm(CRASH_UNDO_QUESTION, assume_yes=False):
        return _undo_visit(context, ctx, directories, driver)
    return "passed"


def _undo_visit(context: _Context, ctx: ActionContext, directories: list[Path], driver: int) -> str:
    """Откат всего записанного из-за падений и ещё одна перезагрузка."""
    report = context.report
    base._print("Откатываю записанное ...")
    _note_reboot(context, ctx.device)
    try:
        report.rollback = rollback_runs(directories, ctx=ctx, notify=base._print)
    except (ActionError, ExecutionError) as exc:
        report.stop = (
            f"Откат прерван: {exc}. Подключите машину и нажмите кнопку ОТКАТ: "
            "он продолжится с того же шага."
        )
        return "open"
    report.stop = "Приложения магнитолы падали, записанное в этом визите откачено."
    _reboot_after_rollback(context, driver)
    return "rolled_back"


def _reboot_after_rollback(context: _Context, driver: int) -> None:
    """Автооткат после неудачной приёмки: ещё одна перезагрузка возвращает прежний язык.

    Без неё откаченные настройки ждали бы следующего перезапуска магнитолы, а машина
    со сном (STR) может не перезапускать её неделями.
    """
    args, device, report = context.args, context.device, context.report
    later = "Прежний язык и настройки вернутся после перезапуска магнитолы."
    if args.no_reboot or not isinstance(device, Rebootable):
        report.warnings.append(f"Записанное откачено, перезагрузка не выполнялась. {later}")
        return
    if not base._confirm(UNDO_REBOOT_QUESTION, assume_yes=args.yes):
        report.warnings.append(f"Записанное откачено, от перезагрузки оператор отказался. {later}")
        return

    def bring_driver() -> str | None:
        try:
            ensure_driver_profile(device, preferred=driver, sleep=base.SLEEP, notify=base._print)
        except DeviceLost:
            raise
        except (DriverProfileError, ActionError) as exc:
            return str(exc)
        return None

    base._print("Перезагружаю магнитолу ещё раз: откаченное вступит в силу ...")
    hooks = context.hooks
    problem = wait_until_booted(
        device,
        device,
        driver_user_id=driver,
        sleep=base.SLEEP,
        notify=base._print,
        bring_driver=bring_driver,
        restore_link=None if hooks is None else lambda: hooks.restore_link(context),
    )
    if problem is not None:
        report.warnings.append(
            f"Записанное откачено, но после второй перезагрузки: {problem}. Если экран магнитолы "
            "не ожил за 5 минут, выключите машину, закройте её на минуту и включите снова."
        )
        return
    _reboot_note(context).unlink(missing_ok=True)
    report.reboot = (
        report.reboot or "выполнена."
    ) + " После автоотката магнитола перезагружена ещё раз и загрузилась."


def _judge(
    context: _Context,
    ctx: ActionContext,
    results: list[InvariantResult],
    directories: list[Path],
) -> str:
    report = context.report
    report.persistence = [
        f"{item.module}, шаг {item.seq} ({describe_action(item.action)}): {item.text}"
        for result in results
        for item in result.mismatches
    ]
    report.invariants = _invariant_lines(results)
    to_undo = failed_runs(results, directories)
    if all(result.ok for result in results):
        return "passed"
    report.invariants_failed = True
    failed = [result for result in results if not result.ok]
    # Не осталось ничего записанного (или беда у самой системы): визит откачен целиком.
    critical = any(not result.isolated for result in failed) or (
        len(to_undo) == len(directories) and any(result.key != AUTONOMY_CHECK for result in failed)
    )
    language = any(result.key == LOCALE and not result.ok for result in results)
    if to_undo:
        _note_reboot(context, ctx.device)
    if to_undo:
        base._print("Приёмка не пройдена: откатываю записанное ...")
        try:
            report.rollback = rollback_runs(to_undo, ctx=ctx, notify=base._print)
        except (ActionError, ExecutionError) as exc:
            report.stop = (
                f"Автооткат прерван: {exc}. Подключите машину и нажмите кнопку ещё раз: "
                "откат продолжится с того же шага."
            )
            return "open"
    if critical:
        report.stop = (
            "Приёмка после перезагрузки не пройдена"
            + (", записанное в этом визите откачено." if to_undo else ".")
            + " Причины перечислены выше."
        )
        return "rolled_back" if to_undo else "open"
    if language:
        report.warnings.append(
            "Язык не закрепился: магнитола при загрузке вернула свой. Настройка языка возвращена "
            "к прежней, остальное на месте: китайские надписи переводит Той. Нажмите кнопку ещё "
            "раз, чтобы записать язык снова, или ОТКАТ, чтобы вернуть всё как было."
        )
    if all(result.ok or result.key == AUTONOMY_CHECK for result in results):
        report.warnings.append(
            "Расхождения автономности и разрешений: их прогоны откачены, остальное на месте."
        )
        return "passed"
    if not language:
        report.warnings.append(
            "Часть записанного не сохранилась после перезагрузки: эти модули откачены, остальное "
            "на месте. Нажмите кнопку ещё раз, чтобы записать их снова."
        )
    return "open"


# --- разбор аргументов --------------------------------------------------------------------


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    apps = sub.add_parser("apps", help="каталог приложений оффлайн-репозитория")
    apps_sub = apps.add_subparsers(dest="action", required=True)
    add = apps_sub.add_parser("add", help="принять APK или папку split APK в каталог")
    add.add_argument("path", help="файл .apk или папка с base.apk и split_*.apk")
    add.add_argument("--assistant", action="store_true", help="это приложение ассистента")
    add.add_argument(
        "--device-sdk",
        type=int,
        help="API Android машины (по умолчанию из последнего паспорта, без него 30)",
    )
    add.add_argument(
        "--background",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="разрешить работу в фоне (по умолчанию для навигатора, музыки и ассистента)",
    )
    listing = apps_sub.add_parser("list", help="приложения каталога и целость файлов")
    for item in (add, listing):
        item.add_argument("--repo", help="папка offline_repo (по умолчанию из папки переноса)")
    apps.set_defaults(handler=cmd_apps)

    run = sub.add_parser("run", help="кнопка 3: визит в одну кнопку, модули 1–4")
    run.add_argument("--dry-run", action="store_true", help="только планы, в машину ни байта")
    run.add_argument("--yes", action="store_true", help="без вопросов перед записью")
    run.add_argument("--only", help="модули через запятую: " + ",".join(MODULES))
    run.add_argument(
        "--no-reboot", action="store_true", help="не перезагружать магнитолу для проверки"
    )
    run.add_argument("--repo", help="папка offline_repo (по умолчанию из папки переноса)")
    run.add_argument("--vin", help="если в реестре несколько машин")
    run.add_argument("--answers", help="ответы оператора из JSON вместо вопросов")
    run.add_argument("--no-questions", action="store_true", help="не задавать вопросов")
    run.add_argument("--operator", default="оператор", help="имя оператора для реестра")
    run.add_argument("--address", help="IP машины для отладки по Wi-Fi")
    run.add_argument("--serial", help="serial устройства adb, если подключено несколько")
    run.add_argument("--adb-port", type=int, default=CAR_ADB_PORT)
    run.add_argument("--wait", type=float, default=180, help="сколько секунд ждать машину")
    run.add_argument("--allow-emulator", action="store_true", help="двойник вместо машины")
    run.add_argument("--ask-address", action="store_true", help="спросить IP для Wi-Fi")
    add_visit_options(run)
    run.set_defaults(handler=cmd_run)


def add_visit_options(parser: argparse.ArgumentParser) -> None:
    """Общие ключи визита для run и autopilot."""
    parser.add_argument(
        "--undo",
        action="store_true",
        help="кнопка ОТКАТ: вернуть всё, что программа записала в машину, и перезагрузить её",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"часовой пояс машины для слоя автономности (по умолчанию {DEFAULT_TIMEZONE})",
    )
    parser.add_argument(
        "--obd-port",
        help="ELS27 для напряжения бортсети: auto или COM-порт (без ключа: мультиметр оператора)",
    )
    parser.add_argument(
        "--voltage-offset",
        type=float,
        default=0.0,
        help="поправка ATRV к мультиметру, от -0,5 до +0,5 В",
    )
    parser.add_argument(
        "--driver-user",
        type=int,
        help="номер профиля водителя Android, если на экране гость и программа не выбрала сама",
    )
