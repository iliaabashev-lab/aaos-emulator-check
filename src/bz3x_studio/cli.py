"""Командная строка bZ3X-RU Studio: реестр, контракты, двойник, Фаза 0, модуль 1."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import functools
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from bz3x_studio import __version__
from bz3x_studio.apps.catalog import ASSISTANT_PACKAGE, asset_resolver
from bz3x_studio.apps.catalog import load_catalog as load_app_catalog
from bz3x_studio.apps.secrets import secret_resolver
from bz3x_studio.backup.factory import BackupError, ensure_snapshot
from bz3x_studio.bundle import (
    find_bundle,
    seal_code,
    seal_runtime,
    verify_code,
    verify_runtime,
)
from bz3x_studio.car.attest import OperatorAnswers, ask_answers, load_answers, yes_no
from bz3x_studio.car.connect import (
    CAR_ADB_PORT,
    CarConnectError,
    CarLink,
    foreign_adb,
    only_one_window,
)
from bz3x_studio.car.device import AdbCar, DebugLog
from bz3x_studio.car.driver_profile import (
    DriverProfileError,
    ensure_driver_profile,
    save_diagnostics,
)
from bz3x_studio.car.parsers import parse_vhal_value
from bz3x_studio.car.phase0 import (
    Capabilities,
    Probe,
    capabilities,
    capability_lines,
    out,
    outputs,
    run_phase0,
    save_phase0,
)
from bz3x_studio.car.survey import (
    SurveyFacts,
    Verdict,
    analyze,
    render_report,
    verdicts,
    vin_verdict,
    write_survey,
)
from bz3x_studio.car.usb_driver import windows_driver_check
from bz3x_studio.contracts.rollback_manifest import RollbackManifest, StepState, load_wal_jsonl
from bz3x_studio.contracts.schema_export import export_schemas, stale_schemas
from bz3x_studio.contracts.vehicle_profile import LocalizationLevel, VehicleProfile
from bz3x_studio.identity import (
    InvalidVinError,
    mask_vin,
    normalize_vin,
    vehicle_key_for_vin,
    vin_check_digit,
    vin_check_digit_ok,
)
from bz3x_studio.introspector.profile_builder import ProfileBuildError, build_profile
from bz3x_studio.localization.center import MODULE as CENTER_MODULE
from bz3x_studio.localization.center import CenterPlan, plan_center, read_center_state
from bz3x_studio.obd.power import keep_awake
from bz3x_studio.obd.transport import ObdError
from bz3x_studio.offline_repo import (
    AssetKind,
    load_manifest,
    make_asset,
    save_manifest,
    verify_repository,
)
from bz3x_studio.orchestrator.actions import (
    SESSION_LEDGER,
    ActionContext,
    ActionError,
    Device,
    DeviceLost,
    DeviceShell,
    describe_action,
    run_checked,
)
from bz3x_studio.orchestrator.executor import STATE_LABELS, ExecutionError, Executor
from bz3x_studio.orchestrator.journal import WalJournal
from bz3x_studio.orchestrator.plan import (
    MANIFEST_FILE,
    WAL_FILE,
    RunInfo,
    build_manifest,
    list_runs,
    load_run,
    runs_dir,
    save_run,
)
from bz3x_studio.orchestrator.preflight import check_live_identity, factory_ref, open_visit
from bz3x_studio.orchestrator.session import LEASE_FILE, write_session
from bz3x_studio.orchestrator.visit import heartbeat_from
from bz3x_studio.orchestrator.watchdog import Watchdog, launcher_package
from bz3x_studio.paths import DataLayout, UnsafePathError
from bz3x_studio.redact import redact
from bz3x_studio.registry import (
    RegistryError,
    Vehicle,
    VehicleIdentityMismatch,
    VehicleRegistry,
)
from bz3x_studio.setup_bundle import run_setup
from bz3x_studio.twin import blackhole
from bz3x_studio.twin.catalog import host_platform, image_abi_for_host, load_catalog
from bz3x_studio.twin.faults import (
    BLACKHOLE_PORT,
    FAULTS,
    FaultChannel,
    fill_command,
    parse_df_available_kib,
    write_simulated_voltage,
)
from bz3x_studio.twin.host import run_doctor
from bz3x_studio.twin.parity import evaluate
from bz3x_studio.twin.profile import TwinProfile, load_twin_profile
from bz3x_studio.twin.render import adb_binary, emulator_argv, twin_environment, write_avd
from bz3x_studio.twin.runner import (
    AdbRunner,
    TwinCommandError,
    collect_parity_facts,
    provision,
)
from bz3x_studio.twin.sdk import SdkInstallError, install_package
from bz3x_studio.unit_serial import NOT_READ
from bz3x_studio.winconsole import disable_quick_edit, flush_input

SOURCE_ROOT = Path(__file__).resolve().parents[2]
ENV_TWIN_HOME = "BZ3X_TWIN_HOME"
LOW_VOLTAGE_DEFAULT_V = 12.5
DISK_PRESSURE_LEAVE_MIB = 4096
PROFILE_FILE = "profile.json"
# Пауза сторожа после пробных шагов. Тесты подменяют её, чтобы не ждать 10 секунд.
SLEEP: Callable[[float], None] = time.sleep


class CliError(RuntimeError):
    """Ошибка, понятная оператору: печатается без трассировки."""


def _print(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _layout() -> DataLayout:
    layout = DataLayout.discover()
    layout.ensure()
    return layout


def _project_path(*parts: str) -> Path:
    """Файл проекта: из текущей папки, а если его там нет, из папки исходников."""
    local = Path(*parts)
    if local.exists():
        return local
    source = SOURCE_ROOT.joinpath(*parts)
    return source if source.exists() else local


def _twin_home(layout: DataLayout) -> Path:
    override = os.environ.get(ENV_TWIN_HOME)
    return Path(override) if override else layout.twin


# --- общие --------------------------------------------------------------------------


def cmd_paths(_: argparse.Namespace) -> int:
    layout = _layout()
    _print(f"Папка данных:          {layout.root}")
    _print(f"Реестр автомобилей:    {layout.registry_db}")
    _print(f"Оффлайн-репозиторий:   {layout.offline_repo}")
    _print(f"Цифровой двойник:      {_twin_home(layout)}")
    return 0


def cmd_vin(args: argparse.Namespace) -> int:
    vin = normalize_vin(args.vin)
    ok = vin_check_digit_ok(vin)
    _print(f"VIN:              {vin}")
    _print(f"Ключ автомобиля:  {vehicle_key_for_vin(vin)}")
    _print(f"Для логов:        {mask_vin(vin)}")
    _print(
        f"Контрольная цифра (позиция 9): {vin[8]}, расчёт {vin_check_digit(vin)} -> "
        + ("сходится" if ok else "НЕ СХОДИТСЯ, проверьте VIN по табличке и документам")
    )
    return 0 if ok else 2


def cmd_schemas(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    if args.action == "export":
        for path in export_schemas(directory):
            _print(f"записано: {path}")
        return 0
    stale = stale_schemas(directory)
    if stale:
        _print("Схемы устарели: " + ", ".join(stale) + ". Выполните `schemas export`.")
        return 1
    _print("Схемы совпадают с контрактами.")
    return 0


# --- реестр -------------------------------------------------------------------------


def _open_registry() -> VehicleRegistry:
    return VehicleRegistry.open(_layout().registry_db)


def cmd_registry(args: argparse.Namespace) -> int:
    if args.action == "import":
        target = _layout().registry_db
        with VehicleRegistry.import_copy(Path(args.file), target) as registry:
            _print(f"Реестр принят: {target}, автомобилей {len(registry.list_vehicles())}.")
        return 0
    if args.action == "merge":
        with _open_registry() as registry:
            merged = registry.merge_from(Path(args.file))
            total = len(registry.list_vehicles())
        _print(
            f"Новых машин: {len(merged.added)}, дополнены данные: {len(merged.filled)}, "
            f"записей прошивок: {merged.builds_added}. Всего машин: {total}."
        )
        for vin in merged.conflicts:
            _print(f"Расходятся данные машины {mask_vin(vin)}: оставлены данные этого ноутбука.")
        return 0
    with _open_registry() as registry:
        if args.action == "add-vehicle":
            vehicle = registry.register_vehicle(
                args.vin,
                model_name=args.model,
                model_year=args.year,
                color=args.color,
                owner_name=args.owner,
            )
            _print(
                f"В реестре: {vehicle.model_name} {vehicle.model_year or ''} "
                f"VIN {vehicle.vin}, ключ {vehicle.vehicle_key}"
            )
            if not vehicle.vin_check_digit_ok:
                _print("ВНИМАНИЕ: контрольная цифра VIN не сходится. Сверьте VIN с табличкой.")
            return 0
        if args.action == "list":
            vehicles = registry.list_vehicles()
            if not vehicles:
                _print(
                    "Реестр пуст. Добавьте автомобиль: registry add-vehicle --vin ... --model ..."
                )
            for vehicle in vehicles:
                visits = registry.history(vehicle.vehicle_key)
                _print(
                    f"{vehicle.vehicle_key}  {vehicle.vin}  {vehicle.model_name} "
                    f"{vehicle.model_year or ''}  {vehicle.color or ''}  "
                    f"владелец: {vehicle.owner_name or '—'}  визитов: {len(visits)}"
                )
            return 0
        if args.action == "history":
            visits = registry.history(args.vehicle_key)
            if not visits:
                _print("Визитов пока нет.")
            for visit in visits:
                build = registry.build(visit.build_row_id)
                _print(
                    f"{visit.started_at}  {visit.status:<11} PDI: {visit.pdi_status:<11} "
                    f"ПО: {build.display_id}  уровень: {visit.localization_level or '—'}  "
                    f"пакет: {visit.localization_package or '—'}  "
                    f"ассистент: {visit.assistant_version or '—'}"
                )
            return 0
        if args.action == "export":
            path = registry.export_copy(Path(args.file))
            _print(
                f"Реестр выгружен в {path}. На другом ноутбуке его примет кнопка 1 "
                f"(или registry import {path.name} в первый раз, registry merge {path.name} потом)."
            )
            return 0
    raise CliError(f"неизвестное действие {args.action}")


# --- оффлайн-репозиторий -----------------------------------------------------------


def cmd_offline(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    repo = Path(args.repo) if args.repo else _layout().offline_repo
    manifest = load_manifest(manifest_path)
    if args.action == "add":
        asset = make_asset(
            repo,
            args.path,
            kind=AssetKind(args.kind),
            version=args.version,
            source=args.source,
            required_by=tuple(args.required_by),
            upstream_sha1=args.sha1,
            license_name=args.license,
        )
        save_manifest(manifest_path, manifest.with_asset(asset))
        _print(f"Добавлено: {asset.path}  {asset.size_bytes} байт  SHA-256 {asset.sha256}")
        return 0
    kinds = {AssetKind(kind) for kind in args.kind} if args.kind else None
    report = verify_repository(repo, manifest, only_kinds=kinds)
    _print(f"Репозиторий: {repo}. Проверено файлов: {report.checked}.")
    for title, items in (
        ("Нет файла", report.missing),
        ("Не совпадает", report.mismatched),
        ("Лишний файл", report.unexpected),
    ):
        for item in items:
            _print(f"  {title}: {item} {report.details.get(item, '')}".rstrip())
    _print("Всё совпадает с манифестом." if report.ok else "Работа заблокирована до исправления.")
    return 0 if report.ok else 1


# --- цифровой двойник ------------------------------------------------------------


def _twin_profile(args: argparse.Namespace) -> TwinProfile:
    profile = load_twin_profile(args.profile)
    vehicle_profile = getattr(args, "vehicle_profile", None)
    if vehicle_profile:
        vehicle = VehicleProfile.model_validate_json(Path(vehicle_profile).read_bytes())
        profile = profile.with_vehicle_displays(vehicle)
    ram_mb = getattr(args, "ram_mb", None)
    if ram_mb is not None:
        # Только для CI-машин с 7-8 ГБ памяти; проверки Parity от объёма памяти не зависят.
        profile = TwinProfile.model_validate({**profile.model_dump(), "ram_mb": ram_mb})
    return profile


def _tail(path: Path, lines: int = 25) -> str:
    if not path.is_file():
        return "(журнала нет)"
    text = path.read_bytes().decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def _runner(profile: TwinProfile, sdk_root: Path, *, harness: bool) -> AdbRunner:
    adb = adb_binary(sdk_root)
    if not adb.is_file():
        raise CliError(f"Нет {adb}. Сначала: twin sdk-install --profile {profile.name}")
    return AdbRunner(
        adb, server_port=profile.adb_server_port, serial=profile.serial, harness=harness
    )


def cmd_twin(args: argparse.Namespace) -> int:
    if args.action == "blackhole":
        _print(f"«Чёрная дыра» слушает 0.0.0.0:{args.port}. Остановка: Ctrl+C.")
        try:
            asyncio.run(blackhole.serve("0.0.0.0", args.port))  # noqa: S104 (нужен доступ из эмулятора)
        except KeyboardInterrupt:
            _print("Остановлено.")
        return 0
    layout = _layout()
    home = _twin_home(layout)
    sdk_root, avd_home = home / "sdk", home / "avd"
    profile = _twin_profile(args)
    host = host_platform()
    abi = image_abi_for_host(host[1])
    catalog = load_catalog()
    image = catalog.system_image(profile.image, abi)

    if args.action == "sdk-install":
        archives = Path(args.archives) if args.archives else None
        for package in (catalog.package("platform-tools"), catalog.package("emulator"), image):
            _print(f"Пакет {package.sdk_path} r{package.revision} ...")
            path = install_package(package, sdk_root, home / "cache", host, archives_dir=archives)
            _print(f"  готово: {path}")
        return 0
    if args.action == "doctor":
        checks = run_doctor(profile, image, sdk_root, home)
        for item in checks:
            _print(f"{'OK  ' if item.ok else 'FAIL'} {item.check_id:<13} {item.detail}")
        ready = all(item.ok for item in checks)
        _print("Ноутбук готов к запуску двойника." if ready else "Двойник здесь не запустится.")
        if not ready and not all(
            item.ok for item in checks if item.check_id in ("adb", "emulator")
        ):
            _print(f"Установите SDK: twin sdk-install --profile {profile.name} --archives <папка>")
        return 0 if ready else 1
    if args.action == "render":
        config = write_avd(profile, image, avd_home)
        _print(f"AVD {profile.avd_name}: {config}")
        if profile.uses_synthetic_displays:
            _print("Экраны синтетические. После Фазы 0 повторите с --vehicle-profile <паспорт>.")
        return 0
    if args.action == "up":
        write_avd(profile, image, avd_home)
        argv = emulator_argv(
            sdk_root,
            profile,
            headless=args.headless,
            gpu=args.gpu,
            wipe_data=args.wipe,
            skip_adb_auth=args.skip_adb_auth,
        )
        env = twin_environment(sdk_root, avd_home, profile.adb_server_port)
        runner = _runner(profile, sdk_root, harness=True)
        runner.start_server()
        log_path = layout.logs / f"{profile.avd_name}.emulator.log"
        with log_path.open("ab") as log:
            process = subprocess.Popen(argv, env=env, stdout=log, stderr=subprocess.STDOUT)  # noqa: S603
        _print(f"Эмулятор запущен, журнал: {log_path}. Ждём загрузку ...")
        try:
            runner.wait_for_boot(timeout_s=args.boot_timeout, alive=lambda: process.poll() is None)
        except TwinCommandError as exc:
            # Зависший эмулятор не оставляем: он держит порт и память ноутбука.
            if process.poll() is None:
                runner.run(["emu", "kill"], check=False)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
            raise CliError(f"{exc}. Конец журнала эмулятора:\n{_tail(log_path)}") from exc
        _print("Двойник загружен.")
        return 0
    if args.action == "fault":
        return _apply_fault(args, profile, lambda: _runner(profile, sdk_root, harness=True), home)
    runner = _runner(profile, sdk_root, harness=True)
    if args.action == "provision":
        state = home / "state" / f"{profile.avd_name}.json"
        driver_id = provision(runner, profile, state)
        _print(f"Профиль водителя {profile.driver_user_name}: id {driver_id}.")
        return 0
    if args.action == "parity":
        product_runner = _runner(profile, sdk_root, harness=False)
        report = evaluate(profile, collect_parity_facts(product_runner))
        for check in report.checks:
            mark = "OK  " if check.ok else "FAIL"
            _print(f"{mark} {check.check_id:<22} ожидалось: {check.expected}; есть: {check.actual}")
        if args.json:
            payload = {
                "profile": report.profile,
                "ok": report.ok,
                "checks": [asdict(check) for check in report.checks],
            }
            Path(args.json).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        _print("Production-Parity подтверждён." if report.ok else "Двойник НЕ соответствует.")
        return 0 if report.ok else 1
    if args.action == "down":
        runner.emu("kill")
        _print("Двойник остановлен.")
        return 0
    raise CliError(f"неизвестное действие {args.action}")


def _apply_fault(
    args: argparse.Namespace,
    profile: TwinProfile,
    make_runner: Callable[[], AdbRunner],
    home: Path,
) -> int:
    fault = FAULTS[args.fault]
    enable = args.state == "on"
    if fault.channel is FaultChannel.VHAL and not profile.vhal_injection:
        raise CliError(f"Сбой {fault.name} требует профиль с имитацией VHAL (parity-vhal).")
    if fault.name == "low-voltage":
        volts = (LOW_VOLTAGE_DEFAULT_V if args.value is None else args.value) if enable else None
        path = write_simulated_voltage(home, volts)
        _print(f"Имитатор 12 В: {path} = {volts if volts is not None else 'нет данных'}")
        return 0
    runner = make_runner()
    if fault.name == "adb-link-drop":
        runner.run(["kill-server"], check=False)
        _print("Сервер adb двойника остановлен: операция программы должна уйти в докачку/откат.")
        return 0
    commands = list(fault.on if enable else fault.off)
    if fault.name == "disk-pressure" and enable:
        free_kib = parse_df_available_kib(runner.shell("df", "-k", "/data"))
        leave_mib = DISK_PRESSURE_LEAVE_MIB if args.value is None else int(args.value)
        commands = [fill_command(free_kib, leave_mib)]
    for command in commands:
        runner.shell(*command)
    _print(f"{fault.name}: {'включён' if enable else 'снят'}. {fault.description}")
    return 0


# --- кнопка 1: подготовка ноутбука ------------------------------------------------


def cmd_setup(args: argparse.Namespace) -> int:
    with contextlib.ExitStack() as stack:
        log = stack.enter_context(Path(args.log).open("a", encoding="utf-8")) if args.log else None

        def say(text: str = "") -> None:
            _print(text)
            if log is not None:
                log.write(text + "\n")
                log.flush()

        say(f"--- {datetime.now(UTC).isoformat(timespec='seconds')} bz3x-studio {__version__}")
        layout = _layout()
        twin = None if args.twin == "auto" else args.twin == "yes"
        steps = run_setup(
            Path(args.bundle).resolve(),
            layout=layout,
            twin_home=_twin_home(layout),
            manifest_path=Path(args.manifest),
            twin=twin,
            notify=say,
        )
        say()
        width = max(len(step.level) for step in steps)
        for step in steps:
            say(f"{step.level:<{width}}  {step.text}")
        say()
        if any(step.level == "ОШИБКА" for step in steps):
            say("Подготовка НЕ закончена: исправьте пункт «ОШИБКА» и нажмите кнопку 1 ещё раз.")
            return 1
        say("ГОТОВО. Ноутбук подготовлен.")
        from bz3x_studio.car.windows_drivers import pending

        missing = pending(Path(args.bundle).resolve())
        if missing:
            names = ", ".join(state.package.title for state in missing)
            say(
                f"Ещё дома: ДРАЙВЕРЫ.cmd ставит в Windows драйверы ({names}). Провода и "
                "интернет не нужны, Windows спросит «Да»."
            )
        say(
            "Перед выездом нажмите САМОПРОВЕРКА. У машины АВТОПИЛОТ-ELS27: "
            "порядок в ИНСТРУКЦИЯ-НА-ВИЗИТ.txt."
        )
        return 0


# --- кнопка 2: машина, Фаза 0 (только чтение) --------------------------------------


def _pick_vehicle(registry: VehicleRegistry, vin: str | None) -> Vehicle:
    if vin:
        vehicle = registry.get_vehicle(vehicle_key_for_vin(normalize_vin(vin)))
        if vehicle is None:
            raise CliError(f"VIN {vin} нет в реестре. Добавьте машину: registry add-vehicle.")
        return vehicle
    vehicles = registry.list_vehicles()
    if not vehicles:
        raise CliError("Реестр пуст. Нажмите кнопку 1: она принимает реестр из папки переноса.")
    if len(vehicles) == 1:
        return vehicles[0]
    if not sys.stdin.isatty():
        raise CliError("В реестре несколько машин: укажите --vin.")
    for number, vehicle in enumerate(vehicles, start=1):
        _print(f"  {number}. {vehicle.model_name} {vehicle.model_year or ''}  VIN {vehicle.vin}")
    answer = ask("Номер машины: ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(vehicles):
        raise CliError(f"Нужен номер от 1 до {len(vehicles)}.")
    return vehicles[int(answer) - 1]


def _record_in_registry(vehicle: Vehicle, facts: SurveyFacts, *, emulator: bool) -> list[Verdict]:
    if emulator:
        return [Verdict("OK", "Это двойник: в реестр клиента ничего не записано.")]
    items: list[Verdict] = []
    with _open_registry() as registry:
        if facts.serialno:
            try:
                registry.bind_device_serial(vehicle.vehicle_key, facts.serialno)
            except VehicleIdentityMismatch as exc:
                return [Verdict("СТОП", str(exc))]
            items.append(Verdict("OK", "Головное устройство записано за этой машиной."))
        else:
            items.append(Verdict("ВНИМАНИЕ", "Серийный номер головного устройства не прочитан."))
        if facts.build is not None:
            newer = registry.newer_build(vehicle.vehicle_key, facts.build)
            registry.record_build(vehicle.vehicle_key, facts.build)
            if newer is None:
                items.append(Verdict("OK", "Версия ПО записана в реестр."))
            else:
                items.append(
                    Verdict(
                        "ВНИМАНИЕ",
                        f"ПО старше, чем на прошлом визите ({newer}): машину перепрошили. "
                        "Паспорт снят заново по новой прошивке, работа продолжается.",
                    )
                )
    return items


def _open_file(path: Path) -> None:
    """Открывает отчёт в программе по умолчанию; не получилось, значит путь уже напечатан."""
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined,unused-ignore]  # noqa: S606
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, str(path)])  # noqa: S603
    except OSError:
        return


def ask(prompt: str) -> str:
    """Вопрос оператору. Нажатое раньше не считается; закрытый ввод: пустой ответ."""
    flush_input()
    try:
        return input(prompt)
    except EOFError:
        return ""


def _why_not_visible(driver_dir: Path) -> str | None:
    """Почему Windows не отдаёт машину: драйвер отладки или adb другой программы."""
    return windows_driver_check(driver_dir) or foreign_adb()


def _bundle_adb() -> Path:
    """adb только из папки переноса: runtime/<платформа>/sdk/platform-tools."""
    bundle = find_bundle()
    if not bundle.adb.is_file():
        raise CliError(
            f"Нет adb в папке переноса ({bundle.adb}). Нажмите кнопку 1 (подготовка ноутбука)."
        )
    return bundle.adb


def _ask_address(args: argparse.Namespace) -> None:
    if not getattr(args, "ask_address", False) or args.address or not sys.stdin.isatty():
        return
    answer = ask(
        "Машина подключена кабелем USB: нажмите Enter. По Wi-Fi: введите её IP-адрес: "
    ).strip()
    if answer:
        args.address = answer


@contextlib.contextmanager
def _car_session(args: argparse.Namespace, log: DebugLog | None) -> Iterator[tuple[Device, str]]:
    """Машина по adb: свой сервер adb, запреты канала, таймауты, журнал отладки."""
    adb = _bundle_adb()
    _ask_address(args)
    diagnose = None
    if sys.platform == "win32" and not args.address:
        driver_dir = find_bundle().runtime / "usb_driver"
        diagnose = functools.partial(_why_not_visible, driver_dir)
    with only_one_window(_layout().root / "car.lock"), keep_awake():
        link = CarLink(adb, port=args.adb_port, notify=_print, diagnose=diagnose)
        link.start()
        try:
            serial = args.serial
            if args.address:
                serial = link.connect(args.address)
            _print("Ищу машину ...")
            serial = link.wait_for_car(
                serial=serial, allow_emulator=args.allow_emulator, timeout_s=args.wait
            )
            runner = AdbRunner(adb, server_port=args.adb_port, serial=serial, harness=False)
            yield AdbCar(runner, log=log), serial
        finally:
            link.stop()


@contextlib.contextmanager
def _car_device(args: argparse.Namespace) -> Iterator[Device]:
    """Машина для записи; журнал отладки команд пишется в logs/ папки данных."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    log = DebugLog(_layout().logs / f"car-{stamp}.jsonl")
    try:
        with _car_session(args, log) as (device, _serial):
            yield device
    finally:
        log.close()


def _operator_answers(args: argparse.Namespace) -> OperatorAnswers | None:
    if args.answers:
        return load_answers(Path(args.answers))
    if args.no_questions or not sys.stdin.isatty():
        return None
    measured = getattr(args, "atrv_voltage", None) is not None
    return ask_answers(ask, _print, args.operator, ask_voltage=not measured)


def _vhal_vin(probes: dict[str, Probe]) -> str | None:
    value = parse_vhal_value(out(probes, "vhal_vin"))
    return value if value is not None and re.fullmatch(r"[A-Z0-9]{17}", value) else None


def _passport(
    args: argparse.Namespace,
    probes: dict[str, Probe],
    caps: Capabilities,
    vehicle: Vehicle,
    directory: Path,
    *,
    emulator: bool,
) -> list[Verdict]:
    answers = _operator_answers(args)
    if answers is None:
        return [
            Verdict(
                "ВНИМАНИЕ",
                "Паспорт не собран: нет ответов оператора. Запустите кнопку 2 в окне "
                "или с --answers файл.json.",
            )
        ]
    (directory / "answers.json").write_text(answers.to_json(), encoding="utf-8")
    try:
        built = build_profile(
            probes,
            caps,
            answers,
            registry_vin=vehicle.vin,
            hide_list=find_bundle().hide_list(),
            captured_at=datetime.now(UTC),
            trust_vhal_vin=not emulator,
        )
    except ProfileBuildError as exc:
        return [Verdict("СТОП", f"Паспорт машины не собран: {exc}")]
    path = directory / PROFILE_FILE
    path.write_text(built.profile.model_dump_json(indent=1) + "\n", encoding="utf-8")
    scenario = {
        "A": "приборка отдельным дисплеем Android (сценарий A)",
        "B": "приборку рисует QNX, Android её не видит (сценарий B)",
        "unknown": "домен приборки не определён",
    }[built.profile.displays.scenario.value]
    items = [Verdict("OK", f"Паспорт машины собран ({path.name}): {scenario}.")]
    items += [Verdict("ВНИМАНИЕ", note) for note in built.notes]
    items += [
        Verdict("ВНИМАНИЕ", f"Запись будет запрещена: {blocker.message}")
        for blocker in built.profile.write_blockers()
    ]
    return items


# Что забирается у ассистента: журнал, выученные кнопки, записи режима обучения (снимки экранов).
TOY_FILES = (("toy.log", 60.0), ("carui.json", 60.0), ("ui", 900.0))


def _pull_toy(device: Device, directory: Path) -> tuple[str | None, list[str]]:
    """Файлы Тои с машины в папку toy рядом с отчётом.

    Возвращает (что забрано или None, предупреждения). Отсутствие файла не ошибка: Тоя
    может не быть на машине. Таймаут, отказ adb и сбой записи на диск ноутбука уходят
    в предупреждения отчёта кнопки 2.
    """
    if not isinstance(device, AdbCar):
        return None, []
    problems: list[str] = []
    try:
        user = run_checked(device, "am", "get-current-user").strip()
    except ActionError as exc:
        return None, [f"Файлы Тоя не забраны: пользователь не прочитан ({exc})."]
    if not user.isdigit():
        return None, [f"Файлы Тоя не забраны: пользователь не прочитан ({user!r})."]
    base = f"/storage/emulated/{user}/Android/data/{ASSISTANT_PACKAGE}/files"
    target = directory / "toy"
    target.mkdir(exist_ok=True)
    got: list[str] = []
    for name, timeout_s in TOY_FILES:
        try:
            result = device.pull(f"{base}/{name}", target, timeout_s)
        except subprocess.TimeoutExpired:
            problems.append(f"Той: {name} не забран за {timeout_s:.0f} с (кабель или машина).")
            continue
        if result.returncode == 0:
            got.append(name)
            continue
        error = (result.stderr or result.stdout).strip()
        if "No such file" not in error and "does not exist" not in error:
            problems.append(f"Той: {name} не забран: {error or 'adb вернул ошибку'}.")
    if not got:
        # Android 11 не даёт adb читать папку приложения второго пользователя: тогда
        # берутся строки Тои из журнала Android (только чтение, ключ облака туда не пишется).
        try:
            lines = run_checked(device, "logcat", "-d", "-s", "Toy")
        except ActionError as exc:
            problems.append(f"Журнал Тоя (logcat) не прочитан: {exc}.")
            lines = ""
        if lines.strip():
            (target / "logcat-Toy.txt").write_text(lines, encoding="utf-8")
            return "журнал Android (logcat, папка приложения закрыта)", problems
        with contextlib.suppress(OSError):
            target.rmdir()  # пустая папка не нужна; непустую (частичный pull) оставляем
        return None, problems
    return ", ".join(got), problems


def _car_check(args: argparse.Namespace) -> int:
    layout = _layout()
    with _open_registry() as registry:
        vehicle = _pick_vehicle(registry, args.vin)
    _print(
        f"Машина по документам: {vehicle.model_name} {vehicle.model_year or ''}, "
        f"VIN {mask_vin(vehicle.vin)}"
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    directory = layout.vehicle_dir(vehicle.vehicle_key) / "phase0" / stamp
    directory.mkdir(parents=True, exist_ok=True)
    log = DebugLog(directory / "debug.jsonl")
    try:
        with _car_session(args, log) as (device, serial):
            _print(f"Машина на связи ({serial}). Читаю данные, в машине ничего не меняется ...")
            probes = run_phase0(device)
            toy, toy_problems = _pull_toy(device, directory) if probes["getprop"].ok else (None, [])
    finally:
        log.close()
    if not probes["getprop"].ok:
        raise CarConnectError(
            "Связь с машиной пропала во время чтения: "
            + (probes["getprop"].stderr.strip() or "нет ответа")
            + ". Проверьте кабель и нажмите кнопку 2 ещё раз."
        )
    save_phase0(probes, directory)
    caps = capabilities(probes)
    facts = analyze(outputs(probes))
    emulator = serial.startswith("emulator-")
    vin_item = vin_verdict(_vhal_vin(probes), vehicle.vin, emulator=emulator)
    registry_items = (
        [] if vin_item.level == "СТОП" else _record_in_registry(vehicle, facts, emulator=emulator)
    )
    items = verdicts(facts, vin_item=vin_item, registry_items=registry_items)
    items += [Verdict(level, text) for level, text in capability_lines(caps)]
    if toy is not None:
        items.append(Verdict("OK", f"Ассистент Той: забраны {toy} (папка toy рядом с отчётом)."))
    items += [Verdict("ВНИМАНИЕ", problem) for problem in toy_problems]
    if vin_item.level != "СТОП":
        items += _passport(args, probes, caps, vehicle, directory, emulator=emulator)
    model = f"{vehicle.model_name} {vehicle.model_year or ''}".strip()
    report_text = render_report(
        model=model,
        registry_vin=vehicle.vin,
        serial=serial,
        items=items,
        directory=directory,
        stamp=stamp,
    )
    report = write_survey(
        directory, facts=facts, items=items, report_text=report_text, registry_vin=vehicle.vin
    )
    _print()
    _print(report_text)
    _print(f"Отчёт сохранён: {report}")
    if args.open:
        _open_file(report)
    return 2 if any(item.level == "СТОП" for item in items) else 0


def _latest_profile(vehicle_key: str) -> Path:
    root = _layout().vehicle_dir(vehicle_key) / "phase0"
    found = sorted(root.glob(f"*/{PROFILE_FILE}"))
    if not found:
        raise CliError("Паспорта этой машины нет: сначала нажмите кнопку 2 (проверка машины).")
    return found[-1]


def _car_backup(args: argparse.Namespace) -> int:
    layout = _layout()
    with _open_registry() as registry:
        vehicle = _pick_vehicle(registry, args.vin)
    profile_path = Path(args.profile) if args.profile else _latest_profile(vehicle.vehicle_key)
    profile = _load_profile(str(profile_path))
    if profile.vehicle_key != vehicle.vehicle_key:
        raise CliError("Паспорт снят с другой машины, чем выбрана в реестре.")
    _print(f"Паспорт: {profile_path}")
    with _car_device(args) as device:
        _require_same_car(device, profile)
        with _open_registry() as registry:
            visit = open_visit(registry, profile.vehicle_key) or registry.start_visit(
                profile, args.operator
            )
            packages = [p.name for p in profile.packages if p.hide_confirmation is not None]
            outcome = ensure_snapshot(
                device,
                registry,
                data_root=layout.root,
                vehicle_dir=layout.vehicle_dir(profile.vehicle_key),
                profile=profile,
                visit_id=visit.visit_id,
                kind="FACTORY_ORIGINAL",
                packages=packages,
                notify=_print,
            )
    backup = outcome.backup
    _print(
        f"Заводской архив {'снят' if outcome.created else 'уже был'}: {backup.archive_relpath}, "
        f"{backup.size_bytes / 1024:.0f} КБ, SHA-256 индекса {backup.index_sha256[:16]}…"
    )
    for name in outcome.failed_optional:
        _print(f"  Не прочитано (необязательная часть): {name}")
    _print("В машине ничего не изменено: архив только читает настройки и списки.")
    return 0


def cmd_car(args: argparse.Namespace) -> int:
    if args.action == "backup":
        return _car_backup(args)
    return _car_check(args)


# --- модуль 1: русификация экрана 14,6" ----------------------------------------


def _load_profile(path: str) -> VehicleProfile:
    return VehicleProfile.model_validate_json(Path(path).read_text(encoding="utf-8"))


def _confirm(question: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise CliError("Нужно подтверждение оператора: запустите в окне терминала или с --yes.")
    for _ in range(5):
        answer = yes_no(ask(f"{question} [да/нет]: "))
        if answer is not None:
            return answer
        _print("Напишите «да» или «нет» и нажмите Enter.")
    return False


def _require_same_car(
    shell: DeviceShell,
    profile: VehicleProfile,
    diagnostics: Path | None = None,
    *,
    switch: bool = True,
) -> None:
    problems = check_live_identity(
        shell,
        device_serial=profile.identity.device_serial,
        fingerprint=profile.build.fingerprint,
        driver_user_id=profile.users.driver_user_id,
        head_unit=profile.head_unit,
        check_user=False,
    )
    if problems:
        raise CliError("Машина не совпадает с паспортом. " + " ".join(problems))
    _driver_on_screen(shell, profile.users.driver_user_id, diagnostics, switch=switch)


def _driver_on_screen(
    shell: DeviceShell, driver_user_id: int, diagnostics: Path | None, *, switch: bool = True
) -> None:
    """Машина та же: гость на экране переключается на водителя, иначе остановка до записи.

    switch=False (команды только чтения): ничего не переключать, а сказать, что будет.
    """
    try:
        result = ensure_driver_profile(
            shell, preferred=driver_user_id, switch=switch, sleep=SLEEP, notify=_print
        )
    except DeviceLost:
        raise
    except (DriverProfileError, ActionError) as exc:
        text = str(exc)
        if diagnostics is not None:
            saved = save_diagnostics(shell, diagnostics)
            text += f" Сырой вывод о пользователях: {saved}."
        raise CliError(text) from exc
    for line in result.lines:
        _print(line)


def _watchdog(shell: DeviceShell, driver_user_id: int) -> Watchdog:
    """Сторож с запомненными процессами системы и лаунчера водителя."""
    try:
        home = run_checked(
            shell,
            "cmd",
            "package",
            "resolve-activity",
            "--brief",
            "--user",
            str(driver_user_id),
            "-a",
            "android.intent.action.MAIN",
            "-c",
            "android.intent.category.HOME",
        )
        launcher = launcher_package(home)
    except ActionError as exc:
        _print(f"Лаунчер водителя не определён ({exc}): сторож следит без него.")
        launcher = None
    watchdog = Watchdog(shell, driver_user_id, launcher=launcher, sleep=SLEEP, notify=_print)
    watchdog.baseline()
    return watchdog


def _print_center_plan(plan: CenterPlan) -> None:
    _print(f'Модуль 1, экран 14,6", уровень {plan.level.value}. Шагов: {len(plan.steps)}.')
    for number, step in enumerate(plan.steps, start=1):
        _print(f"  {number}. {describe_action(step.action)}")
        _print(f"     откат: {describe_action(step.compensation)}")
    for note in plan.notes:
        _print(f"  Заметка: {note}")
    for problem in plan.problems:
        _print(f"  СТОП: {problem}")


def _loc_plan(args: argparse.Namespace) -> int:
    profile = _load_profile(args.profile)
    with _car_device(args) as shell:
        _require_same_car(shell, profile, switch=False)
        plan = plan_center(
            profile, read_center_state(shell, profile), level=LocalizationLevel(args.level)
        )
    _print_center_plan(plan)
    _print("В машине ничего не изменено: это только план.")
    return 2 if plan.problems else 0


def _loc_apply(args: argparse.Namespace) -> int:
    profile = _load_profile(args.profile)
    blockers = profile.write_blockers()
    if blockers:
        for blocker in blockers:
            _print(f"  СТОП: {blocker.message}")
        raise CliError("Запись в машину запрещена, пока причины выше не устранены.")
    layout = _layout()
    with _open_registry() as registry:
        if registry.get_vehicle(profile.vehicle_key) is None:
            raise CliError("Машины из паспорта нет в реестре. Добавьте её: registry add-vehicle.")
        visit = open_visit(registry, profile.vehicle_key)
        backup = registry.factory_original(profile.vehicle_key)
    if visit is None:
        raise CliError(
            "У машины нет открытого визита. Визит открывается при снятии паспорта "
            "и заводского архива (PLAN.md, пункт 2)."
        )
    if backup is None:
        raise CliError(
            "Нет заводского архива FACTORY_ORIGINAL: без него запись запрещена, "
            "откатить машину к заводу будет не из чего."
        )
    with _car_device(args) as shell:
        _require_same_car(shell, profile)
        plan = plan_center(
            profile, read_center_state(shell, profile), level=LocalizationLevel(args.level)
        )
        _print_center_plan(plan)
        if plan.problems:
            raise CliError("Запись по этому плану запрещена: паспорт расходится с машиной.")
        if not plan.steps:
            _print('Менять нечего: экран 14,6" уже в нужном состоянии.')
            return 0
        if not _confirm(f"Записать в машину шагов: {len(plan.steps)}?", assume_yes=args.yes):
            _print("Отменено. В машине ничего не изменено.")
            return 1
        manifest = build_manifest(profile, plan.steps, factory_ref(backup))
        vehicle_dir = layout.vehicle_dir(profile.vehicle_key)
        directory = runs_dir(vehicle_dir) / str(manifest.manifest_id)
        save_run(directory, manifest, RunInfo(visit.visit_id, CENTER_MODULE, plan.level.value))
        with write_session(shell, vehicle_dir / LEASE_FILE, _print):
            watchdog = _watchdog(shell, profile.users.driver_user_id)
            executor = Executor(
                manifest,
                WalJournal(directory / WAL_FILE, manifest),
                shell,
                guard=watchdog.guard,
                canary_ok=watchdog.canary_ok,
                notify=_print,
            )
            result = executor.apply()
    _print(f"Прогон: {directory}")
    if result.outcome == "applied":
        _print("Готово, все шаги проверены в машине.")
        _print("Язык сменится после перезапуска магнитолы: выключите машину и включите снова.")
        return 0
    if result.outcome == "paused":
        _print(f"Пауза: {result.reason}")
        _print(f"Продолжить: loc resume --run {manifest.manifest_id}")
        return 2
    _print(f"Шаг {result.failed_step} не прошёл: {result.reason}")
    _print(f"Откат выполнен, шаги {list(result.compensated)} возвращены.")
    return 2


def _vehicle_run(args: argparse.Namespace) -> tuple[Vehicle, Path]:
    with _open_registry() as registry:
        vehicle = _pick_vehicle(registry, args.vin)
    directory = runs_dir(_layout().vehicle_dir(vehicle.vehicle_key)) / args.run
    if not (directory / MANIFEST_FILE).is_file():
        raise CliError(f"Прогона {args.run} у этой машины нет. Список: loc status.")
    return vehicle, directory


def _run_states(directory: Path, manifest: RollbackManifest) -> dict[int, StepState]:
    wal = directory / WAL_FILE
    if not wal.is_file():
        return manifest.replay(())
    return manifest.replay(load_wal_jsonl(wal.read_text(encoding="utf-8")).records)


def _loc_status(args: argparse.Namespace) -> int:
    with _open_registry() as registry:
        vehicle = _pick_vehicle(registry, args.vin)
    runs = list_runs(_layout().vehicle_dir(vehicle.vehicle_key))
    if not runs:
        _print("Прогонов записи у этой машины нет.")
        return 0
    for directory in runs:
        manifest, info = load_run(directory)
        states = _run_states(directory, manifest)
        stamp = manifest.created_at.strftime("%Y-%m-%d %H:%M UTC")
        _print(f"Прогон {manifest.manifest_id}  {stamp}  {info.module}")
        for step in manifest.steps:
            label = STATE_LABELS[states[step.seq]]
            _print(f"  {step.seq}. {label:<12} {describe_action(step.action)}")
    return 0


def _loc_continue(args: argparse.Namespace, *, rollback: bool) -> int:
    vehicle, directory = _vehicle_run(args)
    manifest, _ = load_run(directory)
    with _car_device(args) as shell:
        problems = check_live_identity(
            shell,
            device_serial=vehicle.device_serial or NOT_READ,
            fingerprint=manifest.build_fingerprint,
            driver_user_id=manifest.driver_user_id,
            check_user=False,
        )
        if problems:
            raise CliError("Машина не совпадает с прогоном. " + " ".join(problems))
        _driver_on_screen(shell, manifest.driver_user_id, directory)
        journal = WalJournal(directory / WAL_FILE, manifest)
        repo = find_bundle().offline_repo
        ctx = ActionContext(
            shell,
            assets=asset_resolver(repo, load_app_catalog(repo)),
            sessions_file=directory.parents[1] / SESSION_LEDGER,
            secrets=secret_resolver(),
        )
        if rollback:
            if not manifest.rollback_plan(journal.states):
                _print("Откатывать нечего: шаги прогона не начинались или уже возвращены.")
                return 0
            if not _confirm("Вернуть машину в состояние до прогона?", assume_yes=args.yes):
                _print("Отменено.")
                return 1
            with write_session(shell, directory.parents[1] / LEASE_FILE, _print):
                compensated = Executor(manifest, journal, ctx, notify=_print).rollback()
            _print(f"Откат выполнен, шаги {list(compensated)} возвращены.")
            _print("Язык вернётся после перезапуска магнитолы.")
            return 0
        with write_session(shell, directory.parents[1] / LEASE_FILE, _print):
            watchdog = _watchdog(shell, manifest.driver_user_id)
            executor = Executor(
                manifest,
                journal,
                dataclasses.replace(ctx, heartbeat=heartbeat_from(watchdog.guard)),
                guard=watchdog.guard,
                canary_ok=watchdog.canary_ok,
                notify=_print,
            )
            result = executor.apply()
    if result.outcome == "applied":
        _print("Готово, все шаги проверены в машине.")
        return 0
    _print(f"{'Пауза' if result.outcome == 'paused' else 'Откат'}: {result.reason}")
    return 2


def cmd_loc(args: argparse.Namespace) -> int:
    if args.action == "plan":
        return _loc_plan(args)
    if args.action == "apply":
        return _loc_apply(args)
    if args.action == "status":
        return _loc_status(args)
    return _loc_continue(args, rollback=args.action == "rollback")


_AFTER_USB = """
Флешка готова. Дальше:
  1. Извлеките флешку в Windows через «Безопасное извлечение устройства».
  2. Машина в режиме READY или на зарядке: прошивка идёт долго, питание не должно пропасть.
  3. Вставьте флешку в USB машины. Обновление начинает сама машина (флаг svautoupdate.flag).
  4. Не выключайте машину и не вынимайте флешку, пока машина не сообщит, что обновление
     закончено, и не перезагрузится.
  5. Выньте флешку. В настройках машины, в списке языков (语言), должен появиться «Русский».
  6. Затем два провода и кнопка АВТОПИЛОТ-ELS27 (ИНСТРУКЦИЯ-НА-ВИЗИТ.txt, пункты 1а и 2).
"""


def cmd_firmware(args: argparse.Namespace) -> int:
    """Кнопка 0: проверить прошивку и записать флешку для штатного обновления машины."""
    from bz3x_studio.firmware import (
        FirmwareError,
        drive_root,
        load_package,
        notes,
        prepare_usb,
        verify,
    )

    bundle = find_bundle()
    if args.archive and args.source:
        raise CliError("Укажите что-то одно: --archive или --source.")
    chosen = args.archive or args.source
    source = Path(chosen) if chosen else bundle.root / "firmware"
    try:
        if args.action == "check":
            package, flag = load_package(source)
            if package.archive is not None:
                _print(f"Архив: {package.archive}")
            for note in notes(package):
                _print(f"ВНИМАНИЕ  {note}")
            for block in package.blocks:
                _print(f"{package.model}: {block.ecu} → {block.target_version} ({block.file})")
            problems = verify(package, _print)
            for problem in problems:
                _print(f"ОШИБКА  {problem}")
            if not problems:
                _print(f"Прошивка цела: суммы совпали, флаг {flag.name} на месте.")
            return 2 if problems else 0
        drive = args.drive or ""
        if not drive and args.ask_drive and sys.stdin.isatty():
            _print("Вставьте пустую флешку exFAT на 8 ГБ или больше.")
            hint = (
                "Буква флешки (например E): "
                if sys.platform == "win32"
                else ("Путь к флешке (например /Volumes/USB): ")
            )
            drive = ask(hint).strip()
        if not drive:
            raise CliError("Не указана флешка: --drive E:")
        system = os.environ.get("SYSTEMDRIVE", "C:") + "\\" if sys.platform == "win32" else "/"
        forbidden = (Path(system), Path(bundle.root.anchor))
        package, written = prepare_usb(
            source, drive_root(drive), forbidden=forbidden, notify=_print
        )
    except FirmwareError as exc:
        raise CliError(str(exc)) from exc
    _print(f"Записано и сверено файлов: {len(written)} ({package.model}/ и svautoupdate.flag).")
    _print(_AFTER_USB)
    return 0


def cmd_runtime(args: argparse.Namespace) -> int:
    """Печать папки переноса: код и Python с библиотеками сверяются с манифестами."""
    bundle = find_bundle()
    if args.action == "seal":
        _print(f"Код запечатан: файлов {seal_code(bundle)} ({bundle.code_manifest}).")
        if bundle.python_dir.is_dir():
            count = seal_runtime(bundle)
            _print(f"Python и библиотеки запечатаны: файлов {count} ({bundle.runtime_manifest}).")
        return 0
    problems = verify_code(bundle)
    if bundle.python_dir.is_dir():
        problems += verify_runtime(bundle)
    else:
        problems.append(f"нет Python папки переноса: {bundle.python_dir}")
    if not bundle.adb.is_file():
        problems.append(f"нет adb: {bundle.adb}")
    for problem in problems:
        _print(f"  ОШИБКА: {problem}")
    _print("Папка переноса цела." if not problems else f"Расхождений: {len(problems)}.")
    return 2 if problems else 0


# --- разбор аргументов ---------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bz3x-studio", description="bZ3X-RU Studio")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("paths", help="показать папки данных").set_defaults(handler=cmd_paths)
    # Кнопка 3 и каталог приложений живут в cli_visit: он сам импортирует этот модуль.
    from bz3x_studio import cli_autopilot, cli_drivers, cli_obd, cli_selfcheck, cli_visit

    cli_visit.add_parsers(sub)
    cli_obd.add_parsers(sub)
    cli_autopilot.add_parsers(sub)
    cli_drivers.add_parsers(sub)
    cli_selfcheck.add_parsers(sub)

    vin = sub.add_parser("vin", help="проверить VIN и показать ключ автомобиля")
    vin.add_argument("vin")
    vin.set_defaults(handler=cmd_vin)

    schemas = sub.add_parser("schemas", help="JSON Schema контрактов")
    schemas.add_argument("action", choices=["export", "check"])
    schemas.add_argument("--dir", default=str(_project_path("schemas")))
    schemas.set_defaults(handler=cmd_schemas)

    registry = sub.add_parser("registry", help="реестр автомобилей")
    reg_sub = registry.add_subparsers(dest="action", required=True)
    add = reg_sub.add_parser("add-vehicle")
    add.add_argument("--vin", required=True)
    add.add_argument("--model", required=True)
    add.add_argument("--year", type=int)
    add.add_argument("--color")
    add.add_argument("--owner")
    reg_sub.add_parser("list")
    history = reg_sub.add_parser("history")
    history.add_argument("vehicle_key")
    for name in ("export", "import"):
        reg_sub.add_parser(name).add_argument("file")
    merge = reg_sub.add_parser("merge", help="дописать новые машины из выгрузки другого ноутбука")
    merge.add_argument("file")
    registry.set_defaults(handler=cmd_registry)

    offline = sub.add_parser("offline", help="оффлайн-репозиторий")
    off_sub = offline.add_subparsers(dest="action", required=True)
    verify = off_sub.add_parser("verify")
    verify.add_argument("--kind", action="append", choices=[k.value for k in AssetKind])
    add_asset = off_sub.add_parser("add")
    add_asset.add_argument("path", help="путь файла внутри репозитория")
    add_asset.add_argument("--kind", required=True, choices=[k.value for k in AssetKind])
    add_asset.add_argument("--version", required=True)
    add_asset.add_argument("--source", required=True)
    add_asset.add_argument("--required-by", action="append", required=True)
    add_asset.add_argument("--sha1")
    add_asset.add_argument("--license")
    for item in (verify, add_asset):
        item.add_argument("--manifest", default=str(_project_path("offline_repo", "manifest.json")))
        item.add_argument("--repo")
    offline.set_defaults(handler=cmd_offline)

    setup = sub.add_parser("setup", help="кнопка 1: подготовить ноутбук из папки переноса")
    setup.add_argument("--bundle", required=True, help="папка переноса (где offline_repo)")
    setup.add_argument(
        "--twin",
        choices=["auto", "yes", "no"],
        # Кнопка 1 на чужом ноутбуке не ставит двойника: для машины он не нужен, а распаковка
        # 7 ГБ и сбой установки эмулятора дали бы ОШИБКУ на ровном месте.
        default="no",
        help="ставить двойника для проверок программы (для машины не нужен): yes, no, auto",
    )
    setup.add_argument("--manifest", default=str(_project_path("offline_repo", "manifest.json")))
    setup.add_argument("--log", help="дописывать вывод в этот файл")
    setup.set_defaults(handler=cmd_setup)

    car = sub.add_parser("car", help="машина: Фаза 0, только чтение")
    car_sub = car.add_subparsers(dest="action", required=True)
    check = car_sub.add_parser("check", help="кнопка 2: проверить машину и сохранить отчёт")
    check.add_argument("--vin", help="если в реестре несколько машин")
    check.add_argument("--address", help="IP машины для отладки по Wi-Fi, например 192.168.1.50")
    check.add_argument("--serial", help="serial устройства adb, если подключено несколько")
    check.add_argument("--adb-port", type=int, default=CAR_ADB_PORT)
    check.add_argument("--wait", type=float, default=180, help="сколько секунд ждать машину")
    check.add_argument(
        "--allow-emulator", action="store_true", help="проверка на двойнике вместо машины"
    )
    check.add_argument("--open", action="store_true", help="открыть отчёт после проверки")
    check.add_argument(
        "--ask-address", action="store_true", help="спросить IP машины для Wi-Fi (кнопка 2)"
    )
    check.add_argument("--answers", help="ответы оператора из JSON вместо вопросов")
    check.add_argument(
        "--no-questions", action="store_true", help="не спрашивать, паспорт не собирать"
    )
    backup = car_sub.add_parser("backup", help="снять заводской архив FACTORY_ORIGINAL")
    backup.add_argument("--vin", help="если в реестре несколько машин")
    backup.add_argument("--profile", help="паспорт (по умолчанию последний с кнопки 2)")
    backup.add_argument("--address", help="IP машины для отладки по Wi-Fi")
    backup.add_argument("--serial", help="serial устройства adb")
    backup.add_argument("--adb-port", type=int, default=CAR_ADB_PORT)
    backup.add_argument("--wait", type=float, default=180)
    backup.add_argument("--allow-emulator", action="store_true", help="двойник")
    for item in (check, backup):
        item.add_argument("--operator", default="оператор", help="имя оператора для реестра")
    car.set_defaults(handler=cmd_car)

    firmware = sub.add_parser(
        "firmware", help="кнопка 0: флешка с прошивкой для штатного обновления машины"
    )
    firmware.add_argument("action", choices=["check", "usb"])
    firmware.add_argument("--source", help="архив или папка прошивки (по умолчанию firmware)")
    firmware.add_argument(
        "--archive", help="архив прошивки GTMC_AY5T_AVNT_*.zip (вместо поиска в папке firmware)"
    )
    firmware.add_argument("--drive", help="флешка: буква диска или точка монтирования")
    firmware.add_argument("--ask-drive", action="store_true", help="спросить букву флешки")
    firmware.set_defaults(handler=cmd_firmware)

    runtime = sub.add_parser("runtime", help="папка переноса: проверка или печать")
    runtime.add_argument("action", choices=["verify", "seal"])
    runtime.set_defaults(handler=cmd_runtime)

    loc = sub.add_parser(
        "loc", help="модуль 1 отдельно; статус, продолжение и откат прогонов любого модуля"
    )
    loc_sub = loc.add_subparsers(dest="action", required=True)
    loc_parsers = {
        "plan": loc_sub.add_parser("plan", help="показать план, в машине ничего не меняется"),
        "apply": loc_sub.add_parser("apply", help="записать план в машину с журналом отката"),
        "resume": loc_sub.add_parser("resume", help="продолжить прогон после паузы"),
        "rollback": loc_sub.add_parser("rollback", help="вернуть машину в состояние до прогона"),
    }
    for name in ("plan", "apply"):
        loc_parsers[name].add_argument("--profile", required=True, help="паспорт машины (JSON)")
        loc_parsers[name].add_argument(
            "--level", choices=[level.value for level in LocalizationLevel], default="1B"
        )
    for name in ("resume", "rollback"):
        loc_parsers[name].add_argument("--run", required=True, help="id прогона из loc status")
        loc_parsers[name].add_argument("--vin", help="если в реестре несколько машин")
    for name in ("apply", "resume", "rollback"):
        loc_parsers[name].add_argument("--yes", action="store_true", help="без вопроса оператору")
    for parser_item in loc_parsers.values():
        parser_item.add_argument("--address", help="IP машины для отладки по Wi-Fi")
        parser_item.add_argument("--serial", help="serial устройства adb")
        parser_item.add_argument("--adb-port", type=int, default=CAR_ADB_PORT)
        parser_item.add_argument("--wait", type=float, default=180)
        parser_item.add_argument("--allow-emulator", action="store_true", help="двойник")
    status = loc_sub.add_parser("status", help="прогоны записи и состояние шагов")
    status.add_argument("--vin", help="если в реестре несколько машин")
    loc.set_defaults(handler=cmd_loc)

    twin = sub.add_parser("twin", help="цифровой двойник AAOS")
    twin_sub = twin.add_subparsers(dest="action", required=True)
    actions = {
        name: twin_sub.add_parser(name)
        for name in (
            "sdk-install",
            "doctor",
            "render",
            "up",
            "provision",
            "parity",
            "fault",
            "down",
        )
    }
    for name, item in actions.items():
        item.add_argument("--profile", default="parity-user")
        if name in ("render", "up"):
            item.add_argument("--vehicle-profile")
        if name in ("doctor", "render", "up"):
            item.add_argument("--ram-mb", type=int, help="память AVD, МБ (для CI)")
    actions["sdk-install"].add_argument("--archives", help="папка со скачанными архивами")
    actions["up"].add_argument("--headless", action="store_true")
    actions["up"].add_argument("--gpu", default="auto")
    actions["up"].add_argument("--wipe", action="store_true")
    actions["up"].add_argument("--skip-adb-auth", action="store_true")
    actions["up"].add_argument("--boot-timeout", type=float, default=900)
    actions["parity"].add_argument("--json")
    actions["fault"].add_argument("fault", choices=sorted(FAULTS))
    actions["fault"].add_argument("state", choices=["on", "off"])
    actions["fault"].add_argument(
        "--value",
        type=float,
        help=f"low-voltage: вольты (по умолчанию {LOW_VOLTAGE_DEFAULT_V}); "
        f"disk-pressure: сколько МиБ оставить свободными (по умолчанию {DISK_PRESSURE_LEAVE_MIB})",
    )
    hole = twin_sub.add_parser("blackhole")
    hole.add_argument("--port", type=int, default=BLACKHOLE_PORT)
    twin.set_defaults(handler=cmd_twin)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    # Щелчок мышью в окне cmd не должен останавливать работу с машиной.
    disable_quick_edit()
    try:
        result: int = args.handler(args)
    except KeyboardInterrupt:
        _print(
            "\nОстановлено оператором (Ctrl+C). Если шла запись в машину, нажмите ту же "
            "кнопку ещё раз: визит допишет начатый прогон по журналу или откатит его."
        )
        return 130
    except (
        CliError,
        RegistryError,
        UnsafePathError,
        InvalidVinError,
        SdkInstallError,
        TwinCommandError,
        CarConnectError,
        ObdError,
        ActionError,
        ExecutionError,
        BackupError,
        LookupError,
        FileNotFoundError,
        ValueError,
        sqlite3.Error,
    ) as exc:
        _print(f"Ошибка: {exc}")
        return 2
    except Exception as exc:
        # Непредвиденный сбой: оператору слова, а не стек Python; стек уходит в файл.
        _print(f"Сбой программы: {type(exc).__name__}: {exc}")
        _print(
            "Записанное в машину не теряется: нажмите ту же кнопку ещё раз, визит продолжится по "
            "журналу. Вернуть всё как было: кнопка ОТКАТ."
        )
        with contextlib.suppress(OSError, UnsafePathError):
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
            path = _layout().logs / f"crash-{stamp}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(redact("".join(traceback.format_exception(exc))), encoding="utf-8")
            _print(f"Подробности для разработчика: {path}")
        return 2
    return result
