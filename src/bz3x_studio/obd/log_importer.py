"""Импорт журнала COM-порта (сеанс ELM327/STN или трасса CAN) в профиль диагностики.

Журнал снимается программой-монитором порта во время работы дилерского прибора или
терминала. Понимаются строки трёх видов, с любыми метками времени и направлением в начале:
- кадр CAN: «7E8 10 14 62 F1 90 4C 5A 5A» или слитно «7E8101462F1904C5A5A»;
- запрос оператора к адаптеру: «22F190», «22 F1 90», «> 3101FF01»;
- команды адаптера: ATSH/ATCRA (адреса), ATSP6, STP 53 (шина).

Кадры каждого идентификатора собираются по ISO 15765-2. Адрес ответа ГУ берётся у того
ЭБУ, кто прислал VIN (62 F1 90); адрес запроса из ATSH или из кадров запроса. Запросы
профиля, на которые в журнале есть положительный ответ, считаются подтверждёнными;
незнакомые пары запрос-ответ попадают в отчёт. Новый профиль: встроенный с адресами и
порядком шин из журнала. Без ответа на VIN профиль не пишется.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from bz3x_studio.obd.isotp import IsoTpError, Reassembler
from bz3x_studio.obd.profile import BusName, Ecu, ObdProfile, OperationName
from bz3x_studio.obd.transport import ObdError

MAX_LOG_BYTES = 64 * 1024**2
VIN_RESPONSE = bytes.fromhex("62F190")
_PREFIX = re.compile(
    r"^\s*(?:\[[^\]]*\]\s*|\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\s*|\d+[.,]\d+\s+|\d{5,}\s+|"
    r"(?:TX|RX|IN|OUT|WRITE|READ|SEND|RECV)\s*[:>-]?\s*|[<>]+\s*|->\s*|<-\s*)+",
    re.IGNORECASE,
)
_SPACED_FRAME = re.compile(r"^([0-7][0-9A-F]{2})((?:\s+[0-9A-F]{2}){1,8})\s*$")
_COMPACT_FRAME = re.compile(r"^([0-7][0-9A-F]{2})((?:[0-9A-F]{2}){1,8})$")
_REQUEST = re.compile(r"^(?:[0-9A-F]{2}\s?){1,7}$")
_AT_ADDRESS = re.compile(r"^AT\s*(SH|CRA)\s*([0-7][0-9A-F]{2})$")
_AT_BUS = re.compile(r"^(?:AT\s*SP\s*([0-9A-C])|ST\s*P\s*(\d{1,3}))$")


class LogImportError(ObdError):
    """Журнал не читается или в нём нет ответа ГУ."""


@dataclass(frozen=True, slots=True)
class Event:
    line: int
    kind: str  # frame, request, address, bus
    can_id: int | None
    data: bytes
    text: str = ""


@dataclass(frozen=True, slots=True)
class Pair:
    line: int
    request: bytes
    response: bytes | None
    pending: int

    @property
    def positive(self) -> bool:
        return self.response is not None and self.response[0] == self.request[0] + 0x40


@dataclass
class ImportResult:
    head_unit: Ecu
    bus: BusName | None
    pairs: list[Pair]
    confirmed: dict[OperationName, int]
    short: list[str] = field(default_factory=list)
    negative: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    profile: ObdProfile | None = None

    def lines(self) -> list[str]:
        unit = self.head_unit
        out = [f"ГУ: запрос {unit.tx_id}, ответ {unit.rx_id}; шина {self.bus or 'не указана'}"]
        out += [
            f"подтверждено журналом: {name} × {count}" for name, count in self.confirmed.items()
        ]
        out += [f"короткий ответ: {text}" for text in self.short]
        out += [f"отказ ЭБУ: {text}" for text in self.negative]
        out += [f"не из профиля: {text}" for text in self.unknown]
        out += [f"не собрано: {text}" for text in self.broken]
        return out


def _clean(raw: str) -> str:
    line = raw.strip().upper()
    match = _PREFIX.match(line)
    if match:
        line = line[match.end() :]
    return line.strip()


def parse_log(text: str) -> list[Event]:
    events: list[Event] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = _clean(raw)
        if not line:
            continue
        compact = line.replace(" ", "")
        if address := _AT_ADDRESS.match(compact):
            events.append(
                Event(number, "address", int(address.group(2), 16), b"", address.group(1))
            )
            continue
        if bus := _AT_BUS.match(compact):
            name = "hs_can" if bus.group(1) == "6" else "ms_can" if bus.group(2) == "53" else ""
            if name:
                events.append(Event(number, "bus", None, b"", name))
            continue
        frame = _SPACED_FRAME.match(line) or (
            _COMPACT_FRAME.match(compact) if len(compact) % 2 == 1 else None
        )
        if frame:
            data = bytes.fromhex(frame.group(2).replace(" ", ""))
            events.append(Event(number, "frame", int(frame.group(1), 16), data))
            continue
        if _REQUEST.match(line) and len(compact) % 2 == 0:
            events.append(Event(number, "request", None, bytes.fromhex(compact)))
    return events


def _messages(events: list[Event], can_id: int, broken: list[str]) -> list[tuple[int, bytes]]:
    reassembler = Reassembler()
    found: list[tuple[int, bytes]] = []
    for event in events:
        if event.kind != "frame" or event.can_id != can_id:
            continue
        try:
            message = reassembler.feed(event.data)
        except IsoTpError as exc:
            broken.append(f"строка {event.line}, {can_id:03X}: {exc}")
            reassembler = Reassembler()
            continue
        if message is not None:
            found.append((event.line, message))
    return found


def _head_unit(events: list[Event], base: Ecu, broken: list[str]) -> Ecu:
    ids = sorted({event.can_id for event in events if event.kind == "frame" and event.can_id})
    rx: int | None = None
    for can_id in ids:
        if any(m.startswith(VIN_RESPONSE) for _l, m in _messages(events, can_id, [])):
            rx = can_id
            break
    if rx is None:
        raise LogImportError(
            "в журнале нет ответа ГУ на запрос VIN (62 F1 90): профиль из него не собрать"
        )
    sh = [e.can_id for e in events if e.kind == "address" and e.text == "SH" and e.can_id]
    tx = sh[-1] if sh else None
    if tx is None and rx == int(base.rx_id, 16):
        tx = int(base.tx_id, 16)
    if tx is None and rx - 0x80 in ids:
        tx = rx - 0x80
    if tx is None:
        raise LogImportError(
            f"ГУ ответило с {rx:03X}, а адрес запроса в журнале не найден (нет ATSH и кадров)"
        )
    _messages(events, rx, broken)
    return Ecu(title=base.title, tx_id=f"{tx:03X}", rx_id=f"{rx:03X}")


def _pairs(events: list[Event], unit: Ecu) -> list[Pair]:
    tx, rx = int(unit.tx_id, 16), int(unit.rx_id, 16)
    requests = Reassembler()
    responses = Reassembler()
    pairs: list[Pair] = []
    current: tuple[int, bytes] | None = None
    pending = 0
    for event in events:
        message: bytes | None = None
        if event.kind == "request":
            message = event.data
        elif event.kind == "frame" and event.can_id == tx:
            try:
                message = requests.feed(event.data)
            except IsoTpError:
                requests = Reassembler()
            if message is not None and message[0] >> 4 == 3:
                message = None
        if message is not None:
            if current is not None and current[1] == message:
                continue  # эхо адаптера (ATE1) повторяет запрос строкой ниже
            if current is not None:
                pairs.append(Pair(current[0], current[1], None, pending))
            current, pending = (event.line, message), 0
            continue
        if event.kind != "frame" or event.can_id != rx:
            continue
        try:
            answer = responses.feed(event.data)
        except IsoTpError:
            responses = Reassembler()
            continue
        if answer is None or current is None:
            continue
        if len(answer) >= 3 and answer[0] == 0x7F and answer[2] == 0x78:
            pending += 1
            continue
        pairs.append(Pair(current[0], current[1], answer, pending))
        current, pending = None, 0
    if current is not None:
        pairs.append(Pair(current[0], current[1], None, pending))
    return pairs


def import_log(text: str, base: ObdProfile) -> ImportResult:
    events = parse_log(text)
    broken: list[str] = []
    unit = _head_unit(events, base.head_unit, broken)
    buses = [event.text for event in events if event.kind == "bus"]
    bus: BusName | None = None
    if buses:
        bus = "ms_can" if buses[-1] == "ms_can" else "hs_can"
    pairs = _pairs(events, unit)
    by_request = {op.request: name for name, op in base.operations.items()}
    confirmed: Counter[OperationName] = Counter()
    result = ImportResult(unit, bus, pairs, {}, broken=broken)
    for pair in pairs:
        request = pair.request.hex().upper()
        name = by_request.get(request)
        if pair.response is None:
            if name != "tester_present":
                result.unknown.append(f"строка {pair.line}: {request} без ответа")
            continue
        response = pair.response.hex().upper()
        if name is None:
            result.unknown.append(f"строка {pair.line}: {request} → {response}")
            continue
        op = base.operations[name]
        if pair.response[0] == 0x7F:
            result.negative.append(f"строка {pair.line}: {request} → {response}")
        elif not response.startswith(op.positive):
            result.unknown.append(
                f"строка {pair.line}: {request} → {response} (ждали {op.positive})"
            )
        elif len(pair.response) < op.min_length:
            result.short.append(
                f"строка {pair.line}: {request} → {len(pair.response)} байт, "
                f"в профиле минимум {op.min_length}"
            )
        else:
            confirmed[name] += 1
    result.confirmed = dict(sorted(confirmed.items()))
    order: tuple[BusName, ...] = base.bus_order
    if bus is not None:
        order = (bus, *[item for item in base.bus_order if item != bus])
    result.profile = base.model_copy(update={"head_unit": unit, "bus_order": order})
    ObdProfile.model_validate(result.profile.model_dump())
    return result


def read_log(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise LogImportError(f"журнал {path} не читается: {exc}") from exc
    if size > MAX_LOG_BYTES:
        raise LogImportError(f"журнал {path} больше {MAX_LOG_BYTES // 1024**2} МБ")
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")
