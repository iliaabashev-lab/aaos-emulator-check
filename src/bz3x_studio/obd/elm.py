"""Адаптер ELS27: скорость порта, сброс, настройка, STN или ELM, проверка кабеля, ATRV, шина.

Порядок по ТЗ и паспортам ELM327 DS и OBDLink FRPM:
1. ATI на скоростях 115200, 2000000, 500000, 38400, 9600: первая, где адаптер ответил;
2. один ATZ, затем ATE0, ATL0, ATS0, ATH1, ATAL, ATCAF1, ATAT1;
3. STI: STN, только если в ответе есть «STN» и нет «?» или ERROR;
4. 40 локальных запросов (ATRV) без единой потери, иначе кабель не годится;
5. шина и адреса: ATSP6 или STP 53 + STPBR, у STN затем STFAC, ATSH/ATCRA/ATFCSH/ATFCSD/
   ATFCSM, у STN ещё STCFCPC и STCFCPA. При смене шины всё задаётся заново.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from bz3x_studio.obd.profile import Bus, BusName, Ecu
from bz3x_studio.obd.transport import ElmLink, ObdError, ObdTimeout, Transport, WireRecord

BAUD_RATES = (115200, 2000000, 500000, 38400, 9600)
SETUP_COMMANDS = ("ATE0", "ATL0", "ATS0", "ATH1", "ATAL", "ATCAF1", "ATAT1")
ATTEST_REQUESTS = 40
HANDSHAKE_TIMEOUT_S = 1.0
RESET_TIMEOUT_S = 3.0
# Нестандартная шина (MS-CAN на контактах 3 и 11): сначала молча слушать, потом передавать.
LISTEN_S = 1.5
# Скорости MS-CAN по порядку.
MS_CAN_BAUDS = (500000, 250000, 125000)
LISTEN_POLL_S = 0.5
_FRAME_LINE = re.compile(r"^[0-9A-F]{3,24}$")
FAKE_FTDI = "NON GENUINE"  # строка драйвера FTDI для поддельного чипа
_VOLTS = re.compile(r"(\d{1,2}(?:[.,]\d{1,2})?)\s*V", re.IGNORECASE)


class AdapterNotFound(ObdError):
    """Адаптер не ответил ни на одной скорости порта."""


class FakeFtdi(AdapterNotFound):
    """Драйвер FTDI узнал подделку и вместо ответов адаптера отдаёт свою строку."""


class CableRejected(ObdError):
    """Проверка кабеля: потеряны ответы на локальные запросы."""


class BusUnavailable(ObdError):
    """Шина не поддерживается этим адаптером (MS-CAN без STN)."""


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    port: str
    baud: int
    identity: str
    is_stn: bool
    stn_identity: str | None


@dataclass(frozen=True, slots=True)
class Attestation:
    requests: int
    lost: int
    voltages: tuple[float, ...]

    @property
    def loss_percent(self) -> float:
        return 100.0 * self.lost / self.requests if self.requests else 100.0


def parse_volts(text: str) -> float | None:
    match = _VOLTS.search(text)
    return float(match.group(1).replace(",", ".")) if match else None


def _is_identity(text: str) -> bool:
    upper = text.upper()
    return ("ELM327" in upper or "STN" in upper) and "?" not in upper


class ElmAdapter:
    def __init__(
        self,
        transport: Transport,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        on_exchange: Callable[[WireRecord], None] | None = None,
    ) -> None:
        self.link = ElmLink(transport, monotonic=monotonic, on_exchange=on_exchange)
        # Найденная живая скорость нестандартной шины (MS-CAN) для перенастройки.
        self.live_bauds: dict[BusName, int] = {}
        self._sleep = sleep
        self._refused_bauds: list[str] = []
        self.info: AdapterInfo | None = None
        self.bus: BusName | None = None

    @property
    def is_stn(self) -> bool:
        return self.info is not None and self.info.is_stn

    def _try_baud(self, baud: int) -> str | None:
        transport = self.link.transport
        try:
            transport.set_baudrate(baud)
        except ObdError as exc:
            # Драйвер клона может не знать 2 Мбод: остальные скорости всё равно проверяются.
            self._refused_bauds.append(str(exc))
            return None
        # Пустую строку адаптеру не шлём: ELM327 повторяет по ней прошлую команду.
        transport.reset_input()
        try:
            answer = self.link.command("ATI", HANDSHAKE_TIMEOUT_S)
        except ObdTimeout as exc:
            self._refuse_fake(exc.partial)
            return None
        self._refuse_fake(answer)
        return answer if _is_identity(answer) else None

    def _refuse_fake(self, text: str) -> None:
        if FAKE_FTDI in text.upper():
            raise FakeFtdi(
                f"{self.link.transport.name}: драйвер FTDI пишет «NON GENUINE DEVICE FOUND»: чип "
                "в адаптере поддельный, и драйвер не пускает к нему программы. С этим адаптером "
                "на этом ноутбуке работать нельзя."
            )

    def _find_baud(self, order: tuple[int, ...]) -> tuple[int, str]:
        for baud in order:
            identity = self._try_baud(baud)
            if identity is not None:
                return baud, identity
        raise AdapterNotFound(
            f"{self.link.transport.name}: адаптер не ответил на ATI ни на одной скорости "
            f"({', '.join(map(str, order))})"
            + "".join(f"; {text}" for text in dict.fromkeys(self._refused_bauds))
        )

    def open(self, baud_hint: int | None = None) -> AdapterInfo:
        """Скорость, сброс, настройка и STI. Порядок скоростей: подсказка из кэша, затем ТЗ."""
        order = tuple(dict.fromkeys([*([baud_hint] if baud_hint else []), *BAUD_RATES]))
        baud, identity = self._find_baud(order)
        # После ATZ адаптер печатает баннер и «>»; если не успел, скорость проверяется заново.
        with contextlib.suppress(ObdTimeout):
            self.link.command("ATZ", RESET_TIMEOUT_S)
        again = self._try_baud(baud)
        if again is None:
            baud, again = self._find_baud(BAUD_RATES)
        identity = again or identity
        for command in SETUP_COMMANDS:
            answer = self.link.command(command)
            if "?" in answer:
                raise ObdError(f"адаптер не принял {command}: {answer}")
        sti = self.link.command("STI")
        upper = sti.upper()
        is_stn = "STN" in upper and "?" not in upper and "ERROR" not in upper
        self.info = AdapterInfo(
            port=self.link.transport.name,
            baud=baud,
            identity=identity.splitlines()[-1],
            is_stn=is_stn,
            stn_identity=sti.splitlines()[-1] if is_stn else None,
        )
        return self.info

    def read_voltage(self) -> float:
        answer = self.link.command("ATRV")
        volts = parse_volts(answer)
        if volts is None:
            raise ObdError(f"ATRV: напряжение не разобрано: {answer!r}")
        return volts

    def attest(self, requests: int = ATTEST_REQUESTS) -> Attestation:
        """Локальные запросы без шины машины: каждый должен вернуть напряжение.

        Потеря в первом проходе может быть разовой помехой: решает второй проход.
        """
        try:
            return self._attest_once(requests)
        except CableRejected:
            return self._attest_once(requests)

    def _attest_once(self, requests: int) -> Attestation:
        lost = 0
        voltages: list[float] = []
        for _ in range(requests):
            try:
                voltages.append(self.read_voltage())
            except ObdError:
                lost += 1
                self.link.transport.reset_input()
        result = Attestation(requests, lost, tuple(voltages))
        if lost:
            raise CableRejected(
                f"кабель или адаптер теряет ответы: {lost} из {requests} "
                f"({result.loss_percent:.1f} %). Нужен прямой USB без удлинителей и хабов."
            )
        return result

    def select_bus(self, name: BusName, bus: Bus, ecu: Ecu) -> None:
        """Протокол шины и адреса ГУ. При смене шины всё задаётся заново.

        Нестандартную шину (MS-CAN) адаптер сначала молча слушает на скоростях MS_CAN_BAUDS
        и передаёт только на той, где идут правильные кадры.
        """
        if bus.stn_only and not self.is_stn:
            raise BusUnavailable(f"{bus.title}: нужен адаптер на STN, а этот ELM327")
        if bus.stn_only or bus.elm_protocol is None:
            self._setup(bus, f"STP {bus.stn_protocol}")
            if bus.stn_only:
                self._live_baud(name, bus)
            else:
                if bus.stn_baud is not None:
                    self._setup(bus, f"STPBR {bus.stn_baud}")
                self._setup(bus, "STFAC")
        else:
            self._setup(bus, f"ATSP{bus.elm_protocol}")
            if self.is_stn:
                # Порядок «шина → фильтры»: фильтры прошлой шины не должны пропускать
                # или глушить кадры на новой. STFAC чистит их до новых адресов.
                self._setup(bus, "STFAC")
        commands = [
            f"ATSH{ecu.tx_id}",
            f"ATCRA{ecu.rx_id}",
            f"ATFCSH{ecu.tx_id}",
            "ATFCSD300000",
            "ATFCSM1",
        ]
        if self.is_stn:
            commands += ["STCFCPC", f"STCFCPA {ecu.tx_id},{ecu.rx_id}"]
        for command in commands:
            self._setup(bus, command)
        self.bus = name

    def _setup(self, bus: Bus, command: str) -> None:
        answer = self.link.command(command)
        if "?" in answer or "ERROR" in answer.upper():
            raise ObdError(f"{bus.title}: адаптер не принял {command}: {answer}")

    def _live_baud(self, name: BusName, bus: Bus) -> int:
        """Скорость, на которой шина живая; найденная запоминается для перенастройки."""
        order: list[int] = []
        for baud in (self.live_bauds.get(name), bus.stn_baud, *MS_CAN_BAUDS):
            if baud is not None and baud not in order:
                order.append(baud)
        for baud in order:
            self._setup(bus, f"STPBR {baud}")
            # Порядок «шина → фильтры»: STFAC чистит фильтры прошлой шины до прослушивания.
            self._setup(bus, "STFAC")
            if self.bus_has_traffic():
                self.live_bauds[name] = baud
                return baud
        speeds = ", ".join(f"{baud // 1000}" for baud in order)
        raise BusUnavailable(
            f"{bus.title}: за {LISTEN_S:.1f} с ни одного кадра ни на одной скорости ({speeds} "
            "кбит/с), программа на эту шину не передаёт (контакты не CAN или шина спит)"
        )

    def bus_has_traffic(self) -> bool:
        """Молча послушать шину (ATCSM1: без подтверждений и кадров ошибок): идут ли кадры.

        Передача на шину с другой скоростью или на контакты, где не CAN, даёт кадры ошибок на
        чужой шине. Правильные кадры при прослушивании значат, что скорость совпала.
        BUFFER FULL тоже значит, что кадры идут, только их много.
        """
        for command in ("ATCSM1", "ATCRA"):
            if "?" in self.link.command(command):
                return False
        self.link.start_raw("STMA")
        seen = False
        try:
            for _ in range(int(LISTEN_S / LISTEN_POLL_S)):
                for line in self.link.read_lines(LISTEN_POLL_S):
                    compact = line.replace(" ", "").upper()
                    if _FRAME_LINE.match(compact) or "BUFFER FULL" in line.upper():
                        seen = True
                if seen:
                    break
        finally:
            self.link.stop_raw()
        return seen

    def set_timeout(self, hex_value: str) -> None:
        answer = self.link.command(f"ATST{hex_value}")
        if "?" in answer:
            raise ObdError(f"ATST{hex_value}: {answer}")

    def close(self) -> None:
        self.link.transport.close()
