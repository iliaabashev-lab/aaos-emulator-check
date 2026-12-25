"""Сборка сообщений ISO 15765-2 (ISO-TP) из строк ELM327 с заголовками (ATH1).

Адаптер печатает кадр строкой «7E8 10 14 62 F1 90 4C 5A 5A» (ATS1) или слитно
«7E8101462F1904C5A5A» (ATS0). Баннеры и служебные строки пропускаются, кадры чужих
идентификаторов отбрасываются, номера последовательных кадров сверяются, длина
сообщения должна совпасть точно: недобор кадров даёт ошибку, а не обрезанный ответ.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bz3x_studio.obd.transport import ObdError

# Ответы адаптера без данных шины.
_BANNERS = re.compile(
    r"^(SEARCHING\.*|BUS INIT.*|OK|STOPPED|ELM327.*|STN\d+.*|ATZ|LV RESET|ACT ALERT|"
    r"BUFFER FULL|BUS BUSY|BUS ERROR|CAN ERROR|DATA ERROR|<RX ERROR|FB ERROR|"
    r"UNABLE TO CONNECT|NO DATA|\?|>)$",
    re.IGNORECASE,
)
_ERRORS = re.compile(
    r"^(BUFFER FULL|BUS BUSY|BUS ERROR|CAN ERROR|DATA ERROR|<RX ERROR|FB ERROR|"
    r"UNABLE TO CONNECT|\?)$",
    re.IGNORECASE,
)
_FRAME = re.compile(r"^([0-9A-F]{3})((?:[0-9A-F]{2}){1,8})$")


class IsoTpError(ObdError):
    """Кадры пришли не по порядку, не той длины или адаптер сообщил об ошибке шины."""


@dataclass(frozen=True, slots=True)
class Frame:
    can_id: int
    data: bytes


def parse_frames(text: str, rx_id: int) -> tuple[list[Frame], bool, list[str]]:
    """Кадры с rx_id, признак NO DATA и строки ошибок адаптера."""
    frames: list[Frame] = []
    no_data = False
    errors: list[str] = []
    for raw in text.splitlines():
        line = raw.strip().upper()
        if not line:
            continue
        compact = line.replace(" ", "")
        if _BANNERS.match(line) or _BANNERS.match(compact):
            if compact == "NODATA":
                no_data = True
            if _ERRORS.match(line):
                errors.append(line)
            continue
        match = _FRAME.match(compact)
        if match is None:
            continue
        can_id = int(match.group(1), 16)
        if can_id != rx_id:
            continue
        frames.append(Frame(can_id, bytes.fromhex(match.group(2))))
    return frames, no_data, errors


class Reassembler:
    """Пошаговая сборка сообщений одного идентификатора (для журналов и монитора)."""

    def __init__(self) -> None:
        self._pending: bytearray | None = None
        self._expected = 0
        self._next_seq = 1

    @property
    def pending(self) -> tuple[int, int] | None:
        """(получено байт, ожидается байт) незаконченного сообщения."""
        if self._pending is None:
            return None
        return len(self._pending), self._expected

    def feed(self, data: bytes) -> bytes | None:
        """Кадр данных CAN; готовое сообщение или None, пока сообщение не собрано."""
        if not data:
            return None
        kind = data[0] >> 4
        if kind == 0:
            if self._pending is not None:
                raise IsoTpError("одиночный кадр посреди многокадрового сообщения")
            length = data[0] & 0x0F
            if length == 0 or length > len(data) - 1:
                raise IsoTpError(f"одиночный кадр с неверной длиной {length}: {data.hex()}")
            return bytes(data[1 : 1 + length])
        if kind == 1:
            if self._pending is not None:
                raise IsoTpError("новое сообщение до конца предыдущего")
            if len(data) < 2:
                raise IsoTpError(f"первый кадр короче двух байт: {data.hex()}")
            self._expected = ((data[0] & 0x0F) << 8) | data[1]
            if self._expected < 8:
                raise IsoTpError(f"первый кадр с длиной {self._expected}: так не бывает")
            self._pending = bytearray(data[2:])
            self._next_seq = 1
        elif kind == 2:
            if self._pending is None:
                raise IsoTpError("последовательный кадр без первого")
            seq = data[0] & 0x0F
            if seq != self._next_seq:
                raise IsoTpError(
                    f"кадр {seq} пришёл вместо {self._next_seq}: часть ответа потеряна"
                )
            self._pending += data[1:]
            self._next_seq = (self._next_seq + 1) & 0x0F
        else:
            # Управление потоком (0x3x) идёт в обратную сторону, в сообщение не входит.
            return None
        if self._pending is not None and len(self._pending) >= self._expected:
            message = bytes(self._pending[: self._expected])
            self._pending = None
            return message
        return None


def assemble(frames: list[Frame]) -> list[bytes]:
    """Сообщения из кадров по порядку. Незаконченное многокадровое сообщение: IsoTpError."""
    reassembler = Reassembler()
    messages = [
        message for frame in frames if (message := reassembler.feed(frame.data)) is not None
    ]
    if reassembler.pending is not None:
        got, expected = reassembler.pending
        raise IsoTpError(f"сообщение оборвано: получено {got} из {expected} байт")
    return messages
