"""Подключение ELS27 целиком и операции с ГУ: от поиска порта до служебных процедур.

open_session: порт (auto: прошлый удачный из obd_last_known.json, затем все USB-COM),
скорость и настройка адаптера, LatencyTimer FTDI, проверка кабеля 40 запросами,
ATRV с поправкой и зоной, шина HS-CAN, затем MS-CAN, пока ГУ не ответит на VIN.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from bz3x_studio.identity import mask_vin
from bz3x_studio.obd.dtc import Dtc, parse_dtc_response
from bz3x_studio.obd.elm import AdapterInfo, Attestation, BusUnavailable, ElmAdapter
from bz3x_studio.obd.power import VoltageReading, classify_voltage
from bz3x_studio.obd.profile import BusName, LoadedProfile, OperationName, ProcedureName
from bz3x_studio.obd.serial_transport import LATENCY_WARN_ABOVE_MS
from bz3x_studio.obd.transport import NoSerialPorts, ObdError, Transport, WireRecord
from bz3x_studio.obd.uds import (
    FLOW_CONTROL,
    NegativeResponse,
    NoResponse,
    TesterPresent,
    UdsClient,
    UdsError,
)

CACHE_FILE = "obd_last_known.json"
REPORT_FILE = "obd_probe_report.json"
DEFAULT_TIMEOUT_HEX = "32"
RX_LIMIT = 2000
_VIN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")

Outcome = Literal["ok", "refused", "conditions", "unsupported", "no_response", "error", "dry_run"]


@dataclass
class ObdSession:
    adapter: ElmAdapter
    loaded: LoadedProfile
    client: UdsClient
    info: AdapterInfo
    attestation: Attestation
    voltage: VoltageReading
    bus: BusName
    vin: str | None
    latency_ms: int | None
    warnings: list[str] = field(default_factory=list)
    exchanges: list[dict[str, object]] = field(default_factory=list)
    # Что закрыть вместе с портом (журнал TX/RX).
    on_close: Callable[[], None] = lambda: None

    def close(self) -> None:
        try:
            self.adapter.close()
        finally:
            self.on_close()


class WireLog:
    """TX/RX с метками времени: в память для отчёта и сразу в журнал на диск.

    Ответ с VIN скрывается до записи, в том числе когда он пришёл не вслед за запросом, а в
    мониторе после 0x78 или после ручного управления потоком.
    """

    def __init__(
        self, vin_request: str, journal: Callable[[dict[str, object]], None] | None = None
    ) -> None:
        self.exchanges: list[dict[str, object]] = []
        self._vin_request = vin_request
        self._journal = journal
        self._vin_answer = False

    def add(self, port: str, record: WireRecord) -> None:
        tx = record.tx.replace(" ", "").upper()
        service = tx.startswith(("AT", "ST"))
        if tx and not service and tx != FLOW_CONTROL:
            self._vin_answer = tx == self._vin_request
        rx = record.rx[:RX_LIMIT]
        if self._vin_answer and not service and rx:
            rx = f"(ответ с VIN скрыт, {len(rx)} знаков)"
        item: dict[str, object] = {"at": record.at, "tx": record.tx, "rx": rx, "ms": record.ms}
        if record.error is not None:
            item["error"] = record.error
        self.exchanges.append(item)
        self._write({"port": port, **item})

    def port_failed(self, port: str, error: ObdError) -> None:
        self._write({"port": port, "error": str(error)})

    def _write(self, item: dict[str, object]) -> None:
        # Полный диск не должен прервать обмен с ГУ посреди служебной процедуры.
        if self._journal is not None:
            with contextlib.suppress(OSError):
                self._journal(item)


def read_cache(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_cache(path: Path, session: ObdSession) -> None:
    data = {
        "port": session.info.port,
        "baud": session.info.baud,
        "is_stn": session.info.is_stn,
        "adapter": session.info.identity,
        "bus": session.bus,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes((json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode())
    os.replace(temporary, path)


def _ports(requested: str, cache: dict[str, object], lister: Callable[[], list[str]]) -> list[str]:
    if requested.lower() != "auto":
        return [requested]
    found = lister()
    cached = cache.get("port")
    if isinstance(cached, str) and cached in found:
        found = [cached, *[port for port in found if port != cached]]
    return found


def check_positive(op_request: str, positive: str, min_length: int, payload: bytes) -> bytes:
    expected = bytes.fromhex(positive)
    if not payload.startswith(expected):
        raise UdsError(f"{op_request}: ответ {payload.hex().upper()} не начинается с {positive}")
    if len(payload) < min_length:
        raise UdsError(f"{op_request}: ответ {len(payload)} байт, нужно не меньше {min_length}")
    return payload


def operation(session: ObdSession, name: OperationName) -> bytes:
    op = session.loaded.profile.operation(name)
    payload = session.client.request(op.request)
    return check_positive(op.request, op.positive, op.min_length, payload)


def _ascii(payload: bytes, skip: int) -> str:
    return payload[skip:].decode("ascii", errors="replace").strip("\x00 ").strip()


class VinUnreadable(ObdError):
    """ГУ ответило, но это не VIN."""


def read_vin(session: ObdSession) -> str:
    vin = _ascii(operation(session, "read_vin"), 3)[:17]
    if not _VIN.match(vin):
        raise VinUnreadable(f"VIN из ГУ не похож на VIN: {vin!r}")
    return vin


def read_mcu_serial(session: ObdSession) -> str:
    return _ascii(operation(session, "read_mcu_serial"), 3)


def read_dtcs(session: ObdSession) -> tuple[Dtc, ...]:
    return parse_dtc_response(operation(session, "read_dtc"))


def clear_dtcs(session: ObdSession) -> None:
    operation(session, "clear_dtc")


def open_session(
    port: str,
    loaded: LoadedProfile,
    *,
    transport_factory: Callable[[str], Transport],
    port_lister: Callable[[], list[str]],
    latency: Callable[[str], int | None],
    cache_path: Path | None,
    voltage_offset: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    notify: Callable[[str], None] = print,
    find_head_unit: bool = True,
    journal: Callable[[dict[str, object]], None] | None = None,
) -> ObdSession:
    """find_head_unit=False: только адаптер, кабель и напряжение (замер для run).

    journal получает каждую команду и ответ сразу после обмена, в том числе неудачные.
    При любом выходе без сеанса (ошибка, Ctrl+C) порт закрыт.
    """
    cache = read_cache(cache_path) if cache_path else {}
    candidates = _ports(port, cache, port_lister)
    if not candidates:
        raise NoSerialPorts(
            "ELS27 не найден: нет USB-COM портов. Подключите адаптер кабелем USB напрямую "
            "(не через Bluetooth) и проверьте драйвер в диспетчере устройств."
        )
    wire = WireLog(loaded.profile.operation("read_vin").request, journal)
    hint = cache.get("baud") if isinstance(cache.get("baud"), int) else None
    failures: list[str] = []
    for candidate in candidates:
        try:
            transport = transport_factory(candidate)
        except ObdError as exc:
            wire.port_failed(candidate, exc)
            failures.append(str(exc))
            continue
        adapter = ElmAdapter(
            transport,
            sleep=sleep,
            monotonic=monotonic,
            on_exchange=functools.partial(wire.add, candidate),
        )
        session: ObdSession | None = None
        try:
            try:
                info = adapter.open(hint if isinstance(hint, int) else None)
            except ObdError as exc:
                failures.append(f"{candidate}: {exc}")
                continue
            session = _finish_open(
                adapter,
                info,
                loaded,
                latency,
                voltage_offset,
                wire.exchanges,
                cache_path,
                notify,
                monotonic,
                find_head_unit,
                sleep,
            )
            return session
        finally:
            if session is None:
                adapter.close()
    raise ObdError("ELS27 не ответил: " + "; ".join(failures))


def _finish_open(
    adapter: ElmAdapter,
    info: AdapterInfo,
    loaded: LoadedProfile,
    latency: Callable[[str], int | None],
    voltage_offset: float,
    exchanges: list[dict[str, object]],
    cache_path: Path | None,
    notify: Callable[[str], None],
    monotonic: Callable[[], float],
    find_head_unit: bool,
    sleep: Callable[[float], None],
) -> ObdSession:
    warnings: list[str] = []
    kind = f"STN ({info.stn_identity})" if info.is_stn else "ELM327 без STN: MS-CAN недоступна"
    notify(f"ELS27 на {info.port}, {info.baud} бод: {info.identity}, {kind}.")
    latency_ms = latency(info.port)
    if latency_ms is not None and latency_ms > LATENCY_WARN_ABOVE_MS:
        warnings.append(
            f"LatencyTimer драйвера FTDI {latency_ms} мс (норма 1–2 мс): ответы ГУ приходят "
            "рывками. Диспетчер устройств → порт → Дополнительно → Время ожидания."
        )
    notify("Проверка кабеля: 40 запросов напряжения ...")
    attestation = adapter.attest()
    voltage = classify_voltage(attestation.voltages[-1], voltage_offset)
    notify(voltage.text())
    profile = loaded.profile
    client = UdsClient(
        adapter.link, int(profile.head_unit.rx_id, 16), info.is_stn, monotonic=monotonic
    )
    session = ObdSession(
        adapter,
        loaded,
        client,
        info,
        attestation,
        voltage,
        profile.bus_order[0],
        None,
        latency_ms,
        warnings,
        exchanges,
    )
    if voltage.zone == "red" or not find_head_unit:
        return session
    tried: list[str] = []
    # Второй круг: спавшему ГУ после первого запроса нужна пара секунд.
    for name in (*profile.bus_order, *profile.bus_order):
        if len(tried) == len(profile.bus_order):
            pause = profile.procedures["prepare_usb_service"].pause_after_s
            notify(f"ГУ не ответило сразу: жду {pause:.0f} с и спрашиваю ещё раз ...")
            sleep(pause)
        bus = profile.buses[name]
        try:
            adapter.select_bus(name, bus, profile.head_unit)
        except BusUnavailable as exc:
            tried.append(str(exc))
            continue

        def reconfigure(name: BusName = name) -> None:
            adapter.select_bus(name, profile.buses[name], profile.head_unit)

        client.bus = name
        client.reconfigure = reconfigure
        session.bus = name
        try:
            session.vin = read_vin(session)
        except (NegativeResponse, VinUnreadable) as exc:
            # ГУ на этой шине есть, но VIN не отдало: дальше работать можно, VIN из документов.
            warnings.append(f"VIN по CAN не прочитан: {exc}")
        except ObdError as exc:
            tried.append(f"{bus.title}: {exc}")
            continue
        notify(f"ГУ ответило на шине {bus.title}.")
        if cache_path is not None:
            write_cache(cache_path, session)
        return session
    raise ObdError("ГУ не ответило ни на одной шине: " + "; ".join(dict.fromkeys(tried)))


@dataclass
class ProcedureResult:
    name: str
    bus: str
    outcome: Outcome
    message: str
    steps: list[dict[str, str]] = field(default_factory=list)
    fallback: str | None = None

    def to_json(self) -> dict[str, object]:
        return asdict(self)


FALLBACK = (
    "ГУ отказало в служебной процедуре, повторять её нельзя: повторы продлевают блокировку "
    "доступа ЭБУ. Запасной путь без лишних проводов: «Отладка по USB» в меню ГУ и автопилот "
    "ещё раз (процедура не понадобится) или отладка по Wi-Fi и --adb-address IP:5039."
)


def _step(session: ObdSession, name: OperationName, steps: list[dict[str, str]]) -> bytes:
    op = session.loaded.profile.operation(name)
    try:
        payload = operation(session, name)
    except NegativeResponse as exc:
        steps.append(
            {"request": op.request, "response": exc.raw.hex().upper(), "nrc": f"{exc.nrc:02X}"}
        )
        raise
    steps.append({"request": op.request, "response": payload.hex().upper()})
    return payload


def _back_to_default(session: ObdSession, steps: list[dict[str, str]]) -> None:
    try:
        _step(session, "session_default", steps)
    except ObdError as exc:
        steps.append({"request": "1001", "response": f"не принят: {exc}"})


# Процедура → что сказать на время паузы и итог.
_PROCEDURE_TEXT: dict[ProcedureName, tuple[str, str]] = {
    "prepare_usb_service": (
        "USB-отладка включена, жду {pause:.0f} с, пока ГУ поднимет adb",
        "USB-отладка ГУ включена",
    ),
    "ecu_hard_reset": ("ГУ перезапускается, жду {pause:.0f} с", "ГУ перезапущено"),
}


def run_procedure(
    session: ObdSession,
    name: ProcedureName,
    *,
    dry_run: bool,
    sleep: Callable[[float], None] = time.sleep,
    notify: Callable[[str], None] = print,
) -> ProcedureResult:
    profile = session.loaded.profile
    procedure = profile.procedures[name]
    requests = [profile.operation(step).request for step in procedure.steps]
    if dry_run:
        return ProcedureResult(
            name, session.bus, "dry_run", "сухой прогон: " + " → ".join(requests)
        )
    if not session.voltage.write_allowed:
        return ProcedureResult(name, session.bus, "error", session.voltage.text())
    steps: list[dict[str, str]] = []
    try:
        # Шаги и порядок только из профиля: сухой прогон показывает ровно то, что уйдёт в ГУ.
        for step in procedure.steps:
            if step == "routine_usb":
                _routine_usb(session, steps)
            else:
                _step(session, step, steps)
        waiting, done = _PROCEDURE_TEXT[name]
        notify(f"{waiting.format(pause=procedure.pause_after_s)} ...")
        sleep(procedure.pause_after_s)
        return ProcedureResult(name, session.bus, "ok", done, steps)
    except NegativeResponse as exc:
        return _refused(session, name, exc, steps)
    except NoResponse as exc:
        # ГУ могло остаться в расширенной сессии: вернуть 1001, не дожидаясь таймера S3.
        _back_to_default(session, steps)
        return ProcedureResult(name, session.bus, "no_response", str(exc), steps)
    except ObdError as exc:
        _back_to_default(session, steps)
        return ProcedureResult(name, session.bus, "error", str(exc), steps)


def remeasure_voltage(session: ObdSession) -> VoltageReading:
    """Новый замер ATRV (оператор включил READY): зона и напряжение для паспорта."""
    with session.client.lock:
        raw = session.adapter.read_voltage()
    session.voltage = classify_voltage(raw, session.voltage.offset_v)
    return session.voltage


def _routine_usb(session: ObdSession, steps: list[dict[str, str]]) -> None:
    """Процедура с долгим ожиданием ответа (ATAT0, ATST) и TesterPresent из профиля."""
    adapter = session.adapter
    profile = session.loaded.profile
    timeout_hex = profile.operation("routine_usb").timeout_hex or "FF"
    alive = profile.operation("tester_present").request
    try:
        adapter.link.command("ATAT0")
        adapter.set_timeout(timeout_hex)
        with TesterPresent(session.client, profile.tester_present_period_s, alive):
            _step(session, "routine_usb", steps)
    finally:
        # Сбой адаптера здесь не заслоняет ответ ГУ: иначе отказ доступа (0x33/35/36/37)
        # выглядел бы ошибкой связи, и процедура ушла бы в ГУ ещё раз.
        try:
            adapter.link.command("ATAT1")
            adapter.set_timeout(DEFAULT_TIMEOUT_HEX)
        except ObdError as exc:
            steps.append({"request": "ATAT1, ATST32", "response": f"не принят: {exc}"})


def _refused(
    session: ObdSession, name: str, exc: NegativeResponse, steps: list[dict[str, str]]
) -> ProcedureResult:
    # Ни одного повтора: отказ доступа повторами только продлевает блокировку ЭБУ.
    _back_to_default(session, steps)
    if exc.security:
        return ProcedureResult(name, session.bus, "refused", str(exc), steps, FALLBACK)
    if exc.conditions:
        return ProcedureResult(
            name,
            session.bus,
            "conditions",
            f"{exc}. Включите READY, селектор в P, стояночный тормоз, и повторите.",
            steps,
        )
    if exc.unsupported:
        return ProcedureResult(
            name,
            session.bus,
            "unsupported",
            f"{exc}. Сырой ответ и шина записаны в отчёт.",
            steps,
            FALLBACK,
        )
    return ProcedureResult(name, session.bus, "error", str(exc), steps)


def probe_report(
    session: ObdSession,
    *,
    mcu_serial: str | None = None,
    dtc_before: Sequence[Dtc] = (),
    procedure: ProcedureResult | None = None,
) -> dict[str, object]:
    info = session.info
    return {
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "port": info.port,
        "baud": info.baud,
        "adapter": info.identity,
        "stn": info.stn_identity,
        "latency_ms": session.latency_ms,
        "attestation": {
            "requests": session.attestation.requests,
            "lost": session.attestation.lost,
            "loss_percent": session.attestation.loss_percent,
        },
        "voltage": {
            "raw_v": session.voltage.raw_v,
            "offset_v": session.voltage.offset_v,
            "volts": session.voltage.volts,
            "zone": session.voltage.zone,
        },
        "bus": session.bus,
        "profile": {"source": session.loaded.source, "sha256": session.loaded.sha256},
        "vin_masked": mask_vin(session.vin) if session.vin else None,
        "mcu_serial": mcu_serial,
        "dtc_before": [item.description for item in dtc_before],
        "procedure": procedure.to_json() if procedure else None,
        "warnings": list(session.warnings),
        "exchanges": [
            {**item, "rx": _mask(str(item["rx"]), session)} for item in session.exchanges[-400:]
        ],
    }


def _mask(rx: str, session: ObdSession) -> str:
    """VIN текстом; ответ на запрос VIN (кадры ISO-TP) скрыт раньше, в WireLog."""
    return rx.replace(session.vin, mask_vin(session.vin)) if session.vin else rx


def write_probe_report(directory: Path, report: dict[str, object]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / REPORT_FILE
    path.write_bytes((json.dumps(report, ensure_ascii=False, indent=1) + "\n").encode())
    return path
