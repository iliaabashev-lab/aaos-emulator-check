"""Покрытие кириллицы шрифтом магнитолы по таблице cmap.

Файл шрифта читается с машины в Фазе 0 (`base64` toybox, только чтение) и
разбирается здесь: контейнеры TrueType (0x00010000 и 'true'), OpenType ('OTTO')
и коллекция 'ttcf' (берётся первый шрифт), подтаблицы cmap формата 4 (BMP) и 12
(полный Юникод). Русскому интерфейсу нужны U+0410..U+044F и Ё/ё (U+0401, U+0451).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from bz3x_studio.contracts.vehicle_profile import CyrillicCoverage

# Шрифты, которые смотрит Фаза 0, по порядку. Больше 5 МБ не выгружается.
CANDIDATE_FONTS = ("Roboto-Regular.ttf", "NotoSans-Regular.ttf", "DroidSans.ttf")
MAX_FONT_BYTES = 5 * 1024 * 1024
RUSSIAN_CODEPOINTS = (*range(0x0410, 0x0450), 0x0401, 0x0451)
MISSING_SAMPLE = 32

_SFNT_TAGS = {b"\x00\x01\x00\x00", b"true", b"OTTO"}


class FontParseError(ValueError):
    """Файл не похож на шрифт или таблица cmap повреждена."""


def _unpack(fmt: str, data: bytes, offset: int) -> tuple[int, ...]:
    try:
        return struct.unpack_from(fmt, data, offset)
    except struct.error as exc:
        raise FontParseError(f"файл шрифта обрезан на смещении {offset}") from exc


def _sfnt_offset(data: bytes) -> int:
    tag = data[:4]
    if tag in _SFNT_TAGS:
        return 0
    if tag == b"ttcf":
        (count,) = _unpack(">I", data, 8)
        if count < 1:
            raise FontParseError("коллекция ttcf без шрифтов")
        (offset,) = _unpack(">I", data, 12)
        if data[offset : offset + 4] not in _SFNT_TAGS:
            raise FontParseError("первый шрифт коллекции ttcf повреждён")
        return int(offset)
    raise FontParseError(f"неизвестная подпись файла {tag!r}")


def _cmap_offset(data: bytes) -> int:
    base = _sfnt_offset(data)
    (tables,) = _unpack(">H", data, base + 4)
    for index in range(tables):
        record = base + 12 + index * 16
        tag = data[record : record + 4]
        if tag == b"cmap":
            (offset,) = _unpack(">I", data, record + 8)
            return int(offset)
    raise FontParseError("в шрифте нет таблицы cmap")


def _format4(data: bytes, offset: int) -> set[int]:
    (seg_x2,) = _unpack(">H", data, offset + 6)
    segments = seg_x2 // 2
    ends = offset + 14
    starts = ends + seg_x2 + 2
    deltas = starts + seg_x2
    ranges = deltas + seg_x2
    found: set[int] = set()
    for index in range(segments):
        (end,) = _unpack(">H", data, ends + 2 * index)
        (start,) = _unpack(">H", data, starts + 2 * index)
        (delta,) = _unpack(">h", data, deltas + 2 * index)
        range_at = ranges + 2 * index
        (range_offset,) = _unpack(">H", data, range_at)
        if start > end or start == 0xFFFF:
            continue
        # Нужна только кириллица: остальные символы сегмента не разбираются.
        for code in range(max(start, 0x0400), min(end, 0x04FF) + 1):
            if range_offset == 0:
                glyph = (code + delta) & 0xFFFF
            else:
                (glyph,) = _unpack(">H", data, range_at + range_offset + 2 * (code - start))
                if glyph:
                    glyph = (glyph + delta) & 0xFFFF
            if glyph:
                found.add(code)
    return found


def _format12(data: bytes, offset: int) -> set[int]:
    (groups,) = _unpack(">I", data, offset + 12)
    found: set[int] = set()
    for index in range(groups):
        start, end, glyph = _unpack(">III", data, offset + 16 + 12 * index)
        if end < start or end > 0x10FFFF:
            raise FontParseError("группа cmap формата 12 повреждена")
        # Нужны только кириллица и соседи: большие группы не разворачиваются целиком.
        low, high = max(start, 0x0400), min(end, 0x04FF)
        for code in range(low, high + 1):
            if glyph + (code - start):
                found.add(code)
    return found


def cmap_codepoints(data: bytes) -> set[int]:
    """Символы, у которых в шрифте есть глиф (форматы 4 и 12 платформ Unicode и Windows)."""
    cmap = _cmap_offset(data)
    (subtables,) = _unpack(">H", data, cmap + 2)
    found: set[int] = set()
    parsed = False
    for index in range(subtables):
        platform, encoding, offset = _unpack(">HHI", data, cmap + 4 + index * 8)
        if not (platform == 0 or (platform == 3 and encoding in (1, 10))):
            continue
        table = cmap + int(offset)
        (fmt,) = _unpack(">H", data, table)
        if fmt == 4:
            found |= _format4(data, table)
            parsed = True
        elif fmt == 12:
            found |= _format12(data, table)
            parsed = True
    if not parsed:
        raise FontParseError("в cmap нет подтаблиц формата 4 или 12")
    return found


@dataclass(frozen=True, slots=True)
class FontCoverage:
    coverage: CyrillicCoverage
    missing: tuple[str, ...] = ()


def russian_coverage(data: bytes) -> FontCoverage:
    """FULL: все 66 букв; PARTIAL: часть; NONE: ни одной. Повреждённый файл: UNKNOWN."""
    try:
        found = cmap_codepoints(data)
    except FontParseError:
        return FontCoverage(CyrillicCoverage.UNKNOWN)
    missing = [code for code in RUSSIAN_CODEPOINTS if code not in found]
    sample = tuple(f"U+{code:04X}" for code in missing[:MISSING_SAMPLE])
    if not missing:
        return FontCoverage(CyrillicCoverage.FULL)
    if len(missing) == len(RUSSIAN_CODEPOINTS):
        return FontCoverage(CyrillicCoverage.NONE, sample)
    return FontCoverage(CyrillicCoverage.PARTIAL, sample)


def pick_font(listing: str) -> str | None:
    """Первый шрифт из CANDIDATE_FONTS, который есть в `ls /system/fonts`."""
    names = set(listing.split())
    return next((name for name in CANDIDATE_FONTS if name in names), None)
