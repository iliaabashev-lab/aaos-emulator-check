"""Запросы UDS (ISO 14229) к ГУ через ELS27: отрицательные ответы, 0x78 и TesterPresent.

NRC 0x78 (ответ ещё готовится): запрос не повторяется и TesterPresent не шлётся;
обмен и поток TesterPresent делят один threading.Lock. ELM327 с версии 2.1 сам
продлевает ожидание до 5 с и печатает итоговый ответ до «>». Старые адаптеры
печатают «>» сразу после 7F xx 78: тогда программа слушает шину с фильтром
(STN: STFAC, STFPA 7E8,7FF, STM; ELM: ATCRA 7E8, ATMA), продлевает окно на 5 с после
каждого 0x78, но не дольше 60 с. Первый кадр длинного ответа в мониторе требует
управления потоком вручную: выход из монитора, ATCAF0, кадр 30 00 00 00 00 00 00 00,
ATCAF1. В finally монитор останавливается, фильтры STN очищаются, шина настраивается
заново.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from bz3x_studio.obd.isotp import Frame, IsoTpError, assemble, parse_frames
from bz3x_studio.obd.transport import ElmLink, ObdError, ObdTimeout

PENDING_EXTEND_S = 5.0
PENDING_LIMIT_S = 60.0
MONITOR_POLL_S = 0.5
REQUEST_TIMEOUT_S = 6.0
FLOW_CONTROL = "3000000000000000"

NRC_NAMES = {
    0x10: "общий отказ",
    0x11: "сервис не поддерживается",
    0x12: "подфункция не поддерживается",
    0x13: "неверная длина запроса",
    0x14: "ответ слишком длинный",
    0x21: "ЭБУ занят, повторите позже",
    0x22: "условия не выполнены",
    0x24: "нарушен порядок запросов",
    0x31: "параметр вне диапазона",
    0x33: "доступ запрещён (нужна авторизация)",
    0x35: "неверный ключ доступа",
    0x36: "превышено число попыток доступа",
    0x37: "не истекла пауза после попыток доступа",
    0x72: "сбой записи в память",
    0x78: "ответ готовится",
    0x7E: "подфункция недоступна в этой сессии",
    0x7F: "сервис недоступен в этой сессии",
}
# Отказ доступа: ни одного повтора, возврат в обычную сессию и запасной путь.
SECURITY_NRCS = frozenset({0x33, 0x35, 0x36, 0x37})
# Условия не выполнены: ни одного повтора, подсказка READY и P.
CONDITIONS_NRCS = frozenset({0x22})
# Не поддерживается: ни одного повтора, в отчёт шина и сырой ответ.
UNSUPPORTED_NRCS = frozenset({0x11, 0x12, 0x31})


class UdsError(ObdError):
    """ЭБУ не дал положительного ответа."""


class NoResponse(UdsError):
    """На запрос никто не ответил (NO DATA): не та шина или ЭБУ спит."""


class NegativeResponse(UdsError):
    def __init__(self, service: int, nrc: int, raw: bytes, bus: str | None) -> None:
        self.service = service
        self.nrc = nrc
        self.raw = raw
        self.bus = bus
        name = NRC_NAMES.get(nrc, "неизвестный код")
        super().__init__(
            f"ЭБУ отказал на сервис {service:02X}: NRC {nrc:02X} ({name}), "
            f"ответ {raw.hex().upper()}, шина {bus or '?'}"
        )

    @property
    def security(self) -> bool:
        return self.nrc in SECURITY_NRCS

    @property
    def conditions(self) -> bool:
        return self.nrc in CONDITIONS_NRCS

    @property
    def unsupported(self) -> bool:
        return self.nrc in UNSUPPORTED_NRCS


@dataclass
class Exchange:
    request: str
    response: str | None
    pending: int = 0
    monitored: bool = False


@dataclass
class UdsClient:
    link: ElmLink
    rx_id: int
    is_stn: bool
    bus: str | None = None
    # Восстановление шины и адресов после мониторинга (STFAC чистит и фильтры потока).
    reconfigure: Callable[[], None] = lambda: None
    monotonic: Callable[[], float] = time.monotonic
    lock: threading.Lock = field(default_factory=threading.Lock)
    history: list[Exchange] = field(default_factory=list)

    def request(self, hex_request: str, *, timeout_s: float = REQUEST_TIMEOUT_S) -> bytes:
        """Положительный ответ целиком (байты UDS). Отрицательный: NegativeResponse."""
        service = int(hex_request[:2], 16)
        exchange = Exchange(hex_request, None)
        self.history.append(exchange)
        with self.lock:
            answer = self.link.command(hex_request, timeout_s)
            frames, no_data, errors = parse_frames(answer, self.rx_id)
            if errors and not frames:
                raise UdsError(f"{hex_request}: адаптер сообщил {', '.join(errors)}")
            if no_data and not frames:
                raise NoResponse(f"{hex_request}: ЭБУ не ответил (NO DATA), шина {self.bus}")
            messages = assemble(frames)
            final = self._final(service, messages, exchange)
            if final is None:
                exchange.monitored = True
                final = self._monitor(service, exchange)
        exchange.response = final.hex().upper()
        if final[0] == 0x7F:
            raise NegativeResponse(service, final[2] if len(final) > 2 else 0, final, self.bus)
        if final[0] != service + 0x40:
            raise UdsError(f"{hex_request}: ответ не к этому сервису: {final.hex().upper()}")
        return final

    @staticmethod
    def _final(service: int, messages: list[bytes], exchange: Exchange) -> bytes | None:
        for message in messages:
            if len(message) >= 3 and message[0] == 0x7F and message[2] == 0x78:
                exchange.pending += 1
                continue
            if message and (message[0] == service + 0x40 or message[0] == 0x7F):
                return message
        return None

    def _monitor(self, service: int, exchange: Exchange) -> bytes:
        """Ответ после 0x78, когда адаптер уже вернул «>»: слушать шину с фильтром."""
        link = self.link
        start = self.monotonic()
        deadline = start + PENDING_EXTEND_S
        limit = start + PENDING_LIMIT_S
        if self.is_stn:
            link.command("STFAC")
            answer = link.command(f"STFPA {self.rx_id:03X},7FF")
            if "?" in answer:
                # STFAP устарела в новых прошивках STN, но в старых только она.
                link.command(f"STFAP {self.rx_id:03X},7FF")
            link.start_raw("STM")
        else:
            link.command(f"ATCRA{self.rx_id:03X}")
            link.start_raw("ATMA")
        monitoring = True
        try:
            while True:
                now = self.monotonic()
                if now >= min(deadline, limit):
                    waited = now - start
                    raise ObdTimeout(
                        f"ответ на сервис {service:02X} не пришёл за {waited:.0f} с после 0x78"
                    )
                lines = link.read_lines(MONITOR_POLL_S)
                frames, _no_data, _errors = parse_frames("\n".join(lines), self.rx_id)
                for index, frame in enumerate(frames):
                    data = frame.data
                    kind = data[0] >> 4 if data else -1
                    if kind == 1:
                        link.stop_raw()
                        monitoring = False
                        return self._flow_control([frame, *frames[index + 1 :]])
                    if kind != 0:
                        continue
                    message = assemble([frame])[0]
                    if len(message) >= 3 and message[0] == 0x7F and message[2] == 0x78:
                        exchange.pending += 1
                        deadline = min(self.monotonic() + PENDING_EXTEND_S, limit)
                        continue
                    if message[0] in (service + 0x40, 0x7F):
                        return message
        finally:
            if monitoring:
                link.stop_raw()
            if self.is_stn:
                link.command("STFAC")
            self.reconfigure()

    def _flow_control(self, received: list[Frame]) -> bytes:
        """Первый кадр пришёл в мониторе: управление потоком вручную и досборка ответа."""
        link = self.link
        link.command("ATCAF0")
        try:
            answer = link.command(FLOW_CONTROL, REQUEST_TIMEOUT_S)
        finally:
            link.command("ATCAF1")
        frames, _no_data, _errors = parse_frames(answer, self.rx_id)
        messages = assemble([*received, *frames])
        if not messages:
            raise IsoTpError("длинный ответ после 0x78 не собран")
        return messages[-1]


class TesterPresent:
    """Поток TesterPresent (3E80) раз в period_s, пока открыта расширенная сессия."""

    def __init__(self, client: UdsClient, period_s: float, request: str = "3E80") -> None:
        self._client = client
        self._period = period_s
        self._request = request
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tester-present", daemon=True)
        self.sent = 0
        self.failures: list[str] = []

    def _run(self) -> None:
        while not self._stop.wait(self._period):
            with self._client.lock:
                if self._stop.is_set():
                    return
                try:
                    # Подавленный положительный ответ: ЭБУ молчит, адаптер печатает NO DATA.
                    self._client.link.command(self._request, 2.0)
                    self.sent += 1
                except ObdError as exc:
                    self.failures.append(str(exc))

    def __enter__(self) -> TesterPresent:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
