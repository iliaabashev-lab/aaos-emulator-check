"""Коды неисправностей UDS (ответ 59 02) по ISO 15031-6 / SAE J2012 и сравнение «до/после»."""

from __future__ import annotations

from dataclasses import dataclass

from bz3x_studio.obd.transport import ObdError

SYSTEMS = {"P": "силовая установка", "C": "шасси", "B": "кузов", "U": "сеть обмена данными"}
# Биты статуса DTC (ISO 14229-1, D.2).
STATUS_BITS = (
    (0x01, "ошибка сейчас"),
    (0x04, "ожидает подтверждения"),
    (0x08, "подтверждена"),
    (0x80, "горит индикатор"),
)


@dataclass(frozen=True, slots=True, order=True)
class Dtc:
    code: str
    status: int

    @property
    def description(self) -> str:
        system = SYSTEMS[self.code[0]]
        flags = [text for bit, text in STATUS_BITS if self.status & bit]
        origin = "общий код" if self.code[1] in "02" else "код производителя"
        state = ", ".join(flags) or "записана в памяти"
        return f"{self.code}: {system}, {origin}; {state} (статус {self.status:02X})"


def dtc_code(high: int, middle: int, low: int) -> str:
    """Три байта DTC: буква и четыре знака по ISO 15031-6, тип сбоя через дефис."""
    letter = "PCBU"[high >> 6]
    return f"{letter}{(high >> 4) & 0x3}{high & 0xF:X}{middle >> 4:X}{middle & 0xF:X}-{low:02X}"


def parse_dtc_response(payload: bytes) -> tuple[Dtc, ...]:
    """59 02 <маска> затем записи по 4 байта: DTC (3) и статус (1)."""
    if len(payload) < 3 or payload[0] != 0x59 or payload[1] != 0x02:
        raise ObdError(f"ответ на 1902 не разобран: {payload.hex().upper()}")
    body = payload[3:]
    if len(body) % 4:
        raise ObdError(f"записи DTC не кратны 4 байтам: {payload.hex().upper()}")
    found = [
        Dtc(dtc_code(body[i], body[i + 1], body[i + 2]), body[i + 3])
        for i in range(0, len(body), 4)
    ]
    return tuple(sorted(found))


@dataclass(frozen=True, slots=True)
class DtcDiff:
    appeared: tuple[Dtc, ...]
    disappeared: tuple[Dtc, ...]
    kept: tuple[Dtc, ...]

    def lines(self) -> list[str]:
        out = [f"новая: {item.description}" for item in self.appeared]
        out += [f"ушла: {item.description}" for item in self.disappeared]
        out += [f"осталась: {item.description}" for item in self.kept]
        return out or ["кодов неисправностей нет ни до, ни после"]


def diff(before: tuple[Dtc, ...], after: tuple[Dtc, ...]) -> DtcDiff:
    old = {item.code: item for item in before}
    new = {item.code: item for item in after}
    return DtcDiff(
        appeared=tuple(new[code] for code in sorted(new.keys() - old.keys())),
        disappeared=tuple(old[code] for code in sorted(old.keys() - new.keys())),
        kept=tuple(new[code] for code in sorted(new.keys() & old.keys())),
    )
