"""Команды ELS27: obd check, obd service, obd import-log и замер напряжения для run.

Порт, драйвер и часы подставляются через переменные модуля (TRANSPORT, PORTS, LATENCY,
CLOCK, LAPTOP): тесты заменяют их имитатором FakeELS27, программа берёт настоящие.
Профиль диагностики: obd_profile.json в папке данных, если оператор импортировал журнал,
иначе встроенный.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from bz3x_studio import cli as base
from bz3x_studio.car.device import DebugLog
from bz3x_studio.identity import mask_vin
from bz3x_studio.obd import power
from bz3x_studio.obd.dtc import Dtc
from bz3x_studio.obd.log_importer import import_log, read_log
from bz3x_studio.obd.profile import DEFAULT_PROFILE, LoadedProfile, load_profile
from bz3x_studio.obd.serial_transport import SerialTransport, ftdi_latency_ms, usb_ports
from bz3x_studio.obd.session import (
    CACHE_FILE,
    ObdSession,
    ProcedureResult,
    open_session,
    probe_report,
    read_dtcs,
    read_mcu_serial,
    run_procedure,
    write_probe_report,
)
from bz3x_studio.obd.transport import ObdError, Transport
from bz3x_studio.obd.uds import UdsError
from bz3x_studio.paths import DataLayout

PROFILE_FILE = "obd_profile.json"
PROCEDURES = ("prepare_usb_service", "ecu_hard_reset")


def _usb_port_names() -> list[str]:
    return [port.device for port in usb_ports()]


TRANSPORT: Callable[[str], Transport] = SerialTransport
PORTS: Callable[[], list[str]] = _usb_port_names
LATENCY: Callable[[str], int | None] = ftdi_latency_ms
CLOCK: Callable[[], float] = time.monotonic
LAPTOP: Callable[[], power.LaptopPower] = power.laptop_power


def profile_for(layout: DataLayout) -> LoadedProfile:
    path = layout.root / PROFILE_FILE
    return load_profile(path if path.is_file() else None)


def cache_path(layout: DataLayout) -> Path:
    return layout.root / CACHE_FILE


def open_obd(
    port: str | None, offset: float, layout: DataLayout, *, find_head_unit: bool = True
) -> ObdSession:
    loaded = profile_for(layout)
    base._print(f"Профиль диагностики: {loaded.source} (SHA-256 {loaded.sha256[:12]}…).")
    # Журнал пишется по ходу обмена: он остаётся, даже если адаптер не ответил или выдернут.
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    log = DebugLog(layout.logs / f"obd-{stamp}.jsonl")
    try:
        session = open_session(
            port or "auto",
            loaded,
            transport_factory=TRANSPORT,
            port_lister=PORTS,
            latency=LATENCY,
            cache_path=cache_path(layout),
            voltage_offset=offset,
            sleep=base.SLEEP,
            monotonic=CLOCK,
            notify=base._print,
            find_head_unit=find_head_unit,
            journal=lambda item: log.write("obd", **item),
        )
    except BaseException:
        log.close()
        base._print(f"Журнал обмена с адаптером: {log.path}")
        raise
    session.on_close = log.close
    for warning in session.warnings:
        base._print(f"ВНИМАНИЕ: {warning}")
    return session


def measure_voltage(args: argparse.Namespace) -> float | None:
    """run --obd-port: ATRV с поправкой вместо мультиметра; None без ключа."""
    if not getattr(args, "obd_port", None):
        return None
    session = open_obd(args.obd_port, args.voltage_offset, base._layout(), find_head_unit=False)
    try:
        return session.voltage.volts
    finally:
        session.close()


def stamp_dir(parent: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    directory = parent / stamp
    number = 2
    while directory.exists():
        directory = parent / f"{stamp}-{number}"
        number += 1
    directory.mkdir(parents=True)
    return directory


def read_snapshot(session: ObdSession) -> tuple[str | None, tuple[Dtc, ...] | None, list[str]]:
    """Серийник MCU и коды ГУ; сбой чтения не останавливает, а уходит в предупреждения."""
    problems: list[str] = []
    serial: str | None = None
    codes: tuple[Dtc, ...] | None = None
    try:
        serial = read_mcu_serial(session)
    except (UdsError, ObdError) as exc:
        problems.append(f"серийник MCU не прочитан: {exc}")
    try:
        codes = read_dtcs(session)
    except (UdsError, ObdError) as exc:
        problems.append(f"коды неисправностей не прочитаны: {exc}")
    return serial, codes, problems


def print_session(session: ObdSession) -> None:
    info = session.info
    base._print(f"Адаптер: {info.identity}" + (f", {info.stn_identity}" if info.is_stn else ""))
    base._print(f"Порт: {info.port}, {info.baud} бод; кабель: 40 из 40 ответов.")
    base._print(session.voltage.text())
    if session.vin:
        bus = session.loaded.profile.buses[session.bus].title
        base._print(f"ГУ на шине {bus}, VIN {mask_vin(session.vin)}.")


def _check(args: argparse.Namespace) -> int:
    layout = base._layout()
    session = open_obd(args.port, args.voltage_offset, layout)
    try:
        print_session(session)
        serial: str | None = None
        codes: tuple[Dtc, ...] | None = None
        if session.vin:
            serial, codes, problems = read_snapshot(session)
            for problem in problems:
                base._print(f"ВНИМАНИЕ: {problem}")
            if serial:
                base._print(f"Серийник MCU ГУ: {serial}")
            if codes is not None:
                base._print(f"Кодов неисправностей ГУ: {len(codes)}")
                for code in codes:
                    base._print(f"  {code.description}")
        directory = stamp_dir(layout.root / "obd")
        path = write_probe_report(
            directory, probe_report(session, mcu_serial=serial, dtc_before=codes or ())
        )
        base._print(f"Отчёт: {path}")
        return 0 if session.voltage.zone != "red" else 2
    finally:
        session.close()


def print_procedure(result: ProcedureResult) -> None:
    base._print(f"{result.name}: {result.message}")
    for step in result.steps:
        tail = f" (NRC {step['nrc']})" if "nrc" in step else ""
        base._print(f"  {step['request']} → {step['response']}{tail}")
    if result.fallback:
        base._print(result.fallback)


def _service(args: argparse.Namespace) -> int:
    layout = base._layout()
    dry_run = not args.apply
    session = open_obd(args.port, args.voltage_offset, layout)
    try:
        print_session(session)
        if not dry_run:
            title = session.loaded.profile.procedures[args.procedure].title
            if not base._confirm(f"{title}: выполнить на машине?", assume_yes=args.yes):
                base._print("Отменено оператором: в ГУ ничего не отправлено.")
                return 1
        result = run_procedure(
            session, args.procedure, dry_run=dry_run, sleep=base.SLEEP, notify=base._print
        )
        print_procedure(result)
        directory = stamp_dir(layout.root / "obd")
        path = write_probe_report(directory, probe_report(session, procedure=result))
        base._print(f"Отчёт: {path}")
        return 0 if result.outcome in {"ok", "dry_run"} else 2
    finally:
        session.close()


def _import(args: argparse.Namespace) -> int:
    layout = base._layout()
    loaded = load_profile()
    result = import_log(read_log(Path(args.file)), loaded.profile)
    for line in result.lines():
        base._print(line)
    if result.profile is None:
        raise base.CliError("профиль из журнала не собран")
    target = layout.root / PROFILE_FILE
    if target.is_file():
        keep = target.with_name(
            f"obd_profile-{datetime.now(UTC).strftime('%Y%m%d-%H%M%SZ')}.json.bak"
        )
        os.replace(target, keep)
        base._print(f"Прежний профиль сохранён: {keep.name}")
    data = result.profile.model_dump_json(indent=1) + "\n"
    temporary = target.with_suffix(".tmp")
    temporary.write_bytes(data.encode("utf-8"))
    os.replace(temporary, target)
    directory = stamp_dir(layout.root / "obd" / "imports")
    (directory / "import.json").write_bytes(
        (
            json.dumps(
                {"source": str(args.file), "lines": result.lines()}, ensure_ascii=False, indent=1
            )
            + "\n"
        ).encode("utf-8")
    )
    base._print(f"Профиль записан: {target} (встроенный {DEFAULT_PROFILE} не менялся).")
    return 0


def cmd_obd(args: argparse.Namespace) -> int:
    handlers = {"check": _check, "service": _service, "import-log": _import}
    return handlers[args.action](args)


def add_port_options(parser: argparse.ArgumentParser, *, name: str = "--port") -> None:
    parser.add_argument(name, default="auto", help="COM-порт ELS27 или auto (поиск по USB)")
    parser.add_argument(
        "--voltage-offset",
        type=float,
        default=0.0,
        help="поправка ATRV к мультиметру, от -0,5 до +0,5 В",
    )


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    obd = sub.add_parser("obd", help="ELS27: напряжение, VIN, коды, служебные процедуры ГУ")
    obd_sub = obd.add_subparsers(dest="action", required=True)
    check = obd_sub.add_parser("check", help="адаптер, кабель, напряжение, VIN и коды ГУ")
    add_port_options(check)
    service = obd_sub.add_parser("service", help="служебная процедура ГУ")
    service.add_argument("--procedure", required=True, choices=PROCEDURES)
    mode = service.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="только показать (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="выполнить на машине")
    service.add_argument("--yes", action="store_true", help="без вопроса перед выполнением")
    add_port_options(service)
    imported = obd_sub.add_parser("import-log", help="журнал COM-порта в профиль диагностики")
    imported.add_argument("file", help="текстовый журнал монитора порта")
    obd.set_defaults(handler=cmd_obd)
