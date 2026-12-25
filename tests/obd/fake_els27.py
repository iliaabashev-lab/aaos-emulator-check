"""Имитатор ELS27 (ELM327 или STN2232) с головным устройством на шине CAN.

Ведёт себя как адаптер по паспортам ELM327 DS и OBDLink FRPM там, где это важно программе:
- отвечает только на своей скорости порта, на чужой молчит (мусор без «>»);
- ATZ сбрасывает эхо, заголовки и пробелы; ATI и STI; STN-команды у ELM дают «?»;
- кадры печатаются с заголовком (ATH1) пробелами или слитно (ATS0), с набивкой AA;
- длинные ответы режутся по ISO-TP, при ATCAF1 управление потоком делает адаптер;
- 0x78: «inline» (адаптер ждёт сам и печатает итог до «>») или «prompt» (печатает «>»
  сразу, итог приходит только в мониторе STM/ATMA, длинный итог ждёт ручного FC);
- монитор останавливается любым символом и печатает STOPPED;
- ГУ отвечает только на своей шине (HS-CAN ATSP6 или MS-CAN STP 53 + STPBR 500000)
  и только на запрос с заголовком 7E0;
- записывает нарушения: запись в NVM, повтор запроса во время 0x78, TesterPresent
  в это время, ATAT/ATST в момент служебной процедуры.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

NVM = ("ATPP", "STSBR", "STSATI", "STSDI", "STSAVE", "STUIL", "STUFC", "STWBR")
PendingMode = Literal["inline", "prompt"]


@dataclass
class HeadUnit:
    """ГУ: адреса 7E0/7E8, сессии, VIN, серийник MCU, коды, процедуры."""

    bus: Literal["hs_can", "ms_can"] = "hs_can"
    vin: str = "LZZ1AAAA0R0000001"
    mcu_serial: str = "MCU2026A0001234567890"
    dtcs: list[tuple[bytes, int]] = field(
        default_factory=lambda: [(bytes.fromhex("C14687"), 0x09), (bytes.fromhex("9A1155"), 0x08)]
    )
    session: str = "default"
    refuse: dict[str, int] = field(default_factory=dict)  # запрос → NRC
    pending: dict[str, tuple[int, PendingMode]] = field(default_factory=dict)
    usb_enabled: bool = False
    resets: int = 0
    on_usb: Callable[[], None] | None = None
    new_dtcs_after_usb: list[tuple[bytes, int]] = field(default_factory=list)

    def answer(self, request: bytes) -> bytes | None:
        hexed = request.hex().upper()
        service = request[0]
        if hexed in self.refuse:
            return bytes([0x7F, service, self.refuse[hexed]])
        if hexed == "1003":
            self.session = "extended"
            return bytes.fromhex("5003001E01F4")
        if hexed == "1001":
            self.session = "default"
            return bytes.fromhex("5001001E01F4")
        if hexed == "3E80":
            return None
        if hexed == "3E00":
            return bytes.fromhex("7E00")
        if hexed == "22F190":
            return bytes.fromhex("62F190") + self.vin.encode() + b"\x00\x00\x00"
        if hexed == "22F18C":
            return bytes.fromhex("62F18C") + self.mcu_serial.encode()
        if hexed == "1902FF":
            body = b"".join(code + bytes([status]) for code, status in self.dtcs)
            return bytes.fromhex("5902FF") + body
        if hexed == "14FFFFFF":
            self.dtcs.clear()
            return bytes.fromhex("54")
        if hexed == "3101FF01":
            if self.session != "extended":
                return bytes([0x7F, 0x31, 0x7F])
            self.usb_enabled = True
            self.dtcs.extend(self.new_dtcs_after_usb)
            if self.on_usb is not None:
                self.on_usb()
            return bytes.fromhex("7101FF0100")
        if hexed == "1101":
            if self.session != "extended":
                return bytes([0x7F, 0x11, 0x7F])
            self.resets += 1
            self.session = "default"
            return bytes.fromhex("5101")
        return bytes([0x7F, service, 0x11])


def segment(message: bytes) -> list[bytes]:
    """Кадры ISO-TP по 8 байт с набивкой AA."""
    if len(message) <= 7:
        frames = [bytes([len(message)]) + message]
    else:
        frames = [bytes([0x10 | (len(message) >> 8), len(message) & 0xFF]) + message[:6]]
        rest, seq = message[6:], 1
        while rest:
            frames.append(bytes([0x20 | seq]) + rest[:7])
            rest, seq = rest[7:], (seq + 1) & 0x0F
    return [frame + b"\xaa" * (8 - len(frame)) for frame in frames]


class FakeELS27:
    """Transport для ElmAdapter: write, read, скорость, часы."""

    def __init__(
        self,
        unit: HeadUnit | None = None,
        *,
        stn: bool = True,
        baud: int = 115200,
        voltage: float = 13.8,
        lose_atrv: frozenset[int] = frozenset(),
        banner_once: bool = False,
        foreign_frame: bool = False,
        name: str = "COM7",
        pending_interval_s: float = 2.0,
        ms_can_traffic: bool | None = None,
        ms_can_baud: int = 500000,
    ) -> None:
        self.pending_interval_s = pending_interval_s
        # На контактах 3 и 11 идут кадры на 500 кбит/с (по умолчанию: если ГУ там).
        self.ms_can_traffic = (
            (unit or HeadUnit()).bus == "ms_can" if ms_can_traffic is None else ms_can_traffic
        )
        self.listened = False
        self.ms_can_baud = ms_can_baud
        self.unit = unit or HeadUnit()
        self.stn = stn
        self.real_baud = baud
        self.voltage = voltage
        self.lose_atrv = lose_atrv
        self.banner_once = banner_once
        self.foreign_frame = foreign_frame
        self._name = name
        self.baud = 9600
        self.now = 0.0
        self.closed = False
        self._in = bytearray()
        self._out = bytearray()
        self.commands: list[str] = []
        self.violations: list[str] = []
        self.procedure_state: list[tuple[str, int, str]] = []
        self.atrv_count = 0
        self._reset()
        self.monitor_queue: list[bytes] = []
        self.monitoring = False
        self.awaiting_fc: list[bytes] = []
        self.pending_open: str | None = None

    # --- Transport ---------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self._name

    def set_baudrate(self, baud: int) -> None:
        self.baud = baud

    def reset_input(self) -> None:
        self._out.clear()

    def close(self) -> None:
        self.closed = True

    def clock(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def write(self, data: bytes) -> None:
        if self.baud != self.real_baud:
            self._out += b"\x00\xfe\x7f"  # мусор на чужой скорости, приглашения нет
            return
        if self.monitoring:
            self.monitoring = False
            self.monitor_queue.clear()
            self._out += b"STOPPED\r\r>"
            data = data[1:]
        for byte in data:
            if byte == 0x0D:
                line = self._in.decode("ascii")
                self._in.clear()
                self._command(line)
            else:
                self._in.append(byte)

    def read(self, size: int, timeout_s: float) -> bytes:
        if not self._out and self.monitoring and self.monitor_queue:
            frame = self.monitor_queue.pop(0)
            # ЭБУ повторяет 0x78 примерно раз в P2* (здесь 2 с): у программы идёт время.
            self.now += self.pending_interval_s
            self._out += self._show(frame) + b"\r"
            if frame[0] >> 4 == 0 and not (frame[1] == 0x7F and frame[3] == 0x78):
                self.pending_open = None
        if not self._out:
            self.now += timeout_s
            return b""
        chunk = bytes(self._out[:size])
        del self._out[:size]
        self.now += 0.001
        return chunk

    # --- адаптер -----------------------------------------------------------------------

    def _reset(self) -> None:
        self.echo = True
        self.headers = False
        self.spaces = True
        self.caf = True
        self.at = 1
        self.st = "32"
        self.protocol: str | None = None
        self.stn_baud: int | None = None
        self.header = "7DF"
        self.cra: str | None = None
        self.filters: list[str] = []

    def _reply(self, text: str) -> None:
        self._out += (text + "\r\r>").encode("ascii")

    def _command(self, raw: str) -> None:
        line = raw.strip().upper()
        compact = line.replace(" ", "")
        self.commands.append(compact)
        if self.echo:
            self._out += (raw + "\r").encode("ascii")
        if compact.startswith(NVM):
            self.violations.append(f"запись в NVM: {compact}")
            self._reply("OK")
            return
        if compact.startswith("ST"):
            self._stn(compact)
            return
        if compact.startswith("AT"):
            self._at(compact[2:])
            return
        if compact and all(c in "0123456789ABCDEF" for c in compact) and len(compact) % 2 == 0:
            if self.protocol == "STN53" and not (
                self.ms_can_traffic and self.listened and self.stn_baud == self.ms_can_baud
            ):
                self.violations.append(f"передача {compact} на MS-CAN без кадров на шине")
            self._data(bytes.fromhex(compact))
            return
        self._reply("?")

    def _identity(self) -> str:
        return "ELM327 v1.4b" if self.stn else "ELM327 v1.5"

    def _at(self, cmd: str) -> None:
        simple = {"E0": ("echo", False), "E1": ("echo", True), "H0": ("headers", False)}
        simple |= {"H1": ("headers", True), "S0": ("spaces", False), "S1": ("spaces", True)}
        simple |= {"CAF0": ("caf", False), "CAF1": ("caf", True)}
        if cmd == "Z":
            self._reset()
            self._out += f"\r\r{self._identity()}\r\r>".encode("ascii")
        elif cmd == "I":
            self._reply(self._identity())
        elif cmd in simple:
            attr, value = simple[cmd]
            setattr(self, attr, value)
            self._reply("OK")
        elif cmd in {"L0", "L1", "AL"}:
            self._reply("OK")
        elif cmd in {"AT0", "AT1", "AT2"}:
            self.at = int(cmd[2])
            self._reply("OK")
        elif cmd.startswith("ST") and len(cmd) == 4:
            self.st = cmd[2:]
            self._reply("OK")
        elif cmd == "SP6":
            self.protocol = "6"
            self._reply("OK")
        elif cmd.startswith("SH") and len(cmd) == 5:
            self.header = cmd[2:]
            self._reply("OK")
        elif cmd.startswith("CRA") and len(cmd) == 6:
            self.cra = cmd[3:]
            self._reply("OK")
        elif cmd == "CRA":
            self.cra = None
            self._reply("OK")
        elif cmd in {"CSM0", "CSM1"} or cmd.startswith(("FCSH", "FCSD", "FCSM")):
            self._reply("OK")
        elif cmd == "RV":
            self.atrv_count += 1
            if self.atrv_count in self.lose_atrv:
                return  # ответ потерян кабелем: ни строки, ни «>»
            self._reply(f"{self.voltage:.1f}V")
        elif cmd == "MA":
            self._monitor()
        else:
            self._reply("?")

    def _stn(self, cmd: str) -> None:
        if not self.stn:
            self._reply("?")
            return
        if cmd == "STI":
            self._reply("STN2232 v5.10.3")
        elif cmd.startswith("STPBR"):
            self.stn_baud = int(cmd[5:])
            self._reply("OK")
        elif cmd.startswith("STP"):
            self.protocol = "STN" + cmd[3:]
            self.listened = False
            self._reply("OK")
        elif cmd == "STFAC":
            self.filters.clear()
            self._reply("OK")
        elif cmd.startswith("STFPA"):
            self.filters.append(cmd[5:8])
            self._reply("OK")
        elif cmd.startswith(("STCFCPC", "STCFCPA")):
            self._reply("OK")
        elif cmd == "STM":
            self._monitor()
        elif cmd == "STMA":
            self.monitoring = True
            live = (
                self.protocol == "STN53"
                and self.stn_baud == self.ms_can_baud
                and self.ms_can_traffic
            )
            self.listened = live
            # Кадры других блоков на шине; без них монитор молчит.
            self.monitor_queue = [bytes.fromhex("0102030405060708")] * 2 if live else []
        else:
            self._reply("?")

    # --- шина --------------------------------------------------------------------------

    def _on_unit_bus(self) -> bool:
        if self.unit.bus == "hs_can":
            return self.protocol == "6"
        return self.protocol == "STN53" and self.stn_baud == self.ms_can_baud

    def _show(self, frame: bytes, can_id: str = "7E8") -> bytes:
        data = frame.hex().upper()
        if self.spaces:
            data = " ".join(data[i : i + 2] for i in range(0, len(data), 2))
            text = f"{can_id} {data}" if self.headers else data
        else:
            text = f"{can_id}{data}" if self.headers else data
        return text.encode("ascii")

    def _print_frames(self, frames: list[bytes]) -> None:
        lines = [self._show(frame) for frame in frames]
        self._out += b"\r".join(lines) + b"\r\r>"

    def _data(self, request: bytes) -> None:
        hexed = request.hex().upper()
        if not self.caf:
            self._raw_frame(request)
            return
        if self.pending_open is not None:
            what = "TesterPresent" if hexed.startswith("3E") else f"запрос {hexed}"
            self.violations.append(f"{what} во время ожидания 0x78 на {self.pending_open}")
        if self.protocol is None or not self._on_unit_bus() or self.header != "7E0":
            self._reply("NO DATA")
            return
        if hexed == "3101FF01":
            self.procedure_state.append((hexed, self.at, self.st))
        prefix = b""
        if self.banner_once:
            self.banner_once = False
            prefix = b"SEARCHING...\r"
        if self.foreign_frame:
            prefix += self._show(bytes.fromhex("0341057B00000000"), "7E8") + b"\r"
        answer = self.unit.answer(request)
        if answer is None:
            self._out += prefix
            self._reply("NO DATA")
            return
        count, mode = self.unit.pending.pop(hexed, (0, "inline"))
        wait = bytes([0x7F, request[0], 0x78])
        if count and mode == "prompt":
            self.pending_open = hexed
            self._out += prefix
            self._print_frames(segment(wait))
            self.monitor_queue = [segment(wait)[0] for _ in range(count - 1)]
            frames = segment(answer)
            self.monitor_queue.append(frames[0])
            self.awaiting_fc = frames[1:]
            return
        frames = [segment(wait)[0] for _ in range(count)] + segment(answer)
        self._out += prefix
        self._print_frames(frames)

    def _monitor(self) -> None:
        self.monitoring = True
        allowed = self.filters[-1] if self.filters else self.cra
        if allowed is not None and allowed != "7E8":
            self.monitor_queue.clear()

    def _raw_frame(self, frame: bytes) -> None:
        if frame[0] >> 4 == 3 and self.awaiting_fc:
            frames, self.awaiting_fc = self.awaiting_fc, []
            self.pending_open = None
            self._print_frames(frames)
            return
        self._reply("NO DATA")
