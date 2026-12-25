"""VIN и ключ автомобиля.

Ключ автомобиля (vehicle_key) нужен, чтобы VIN не попадал в имена папок, логи и
диагностические архивы: по ключу нельзя восстановить VIN, а одному VIN всегда
соответствует один ключ.
"""

from __future__ import annotations

import hashlib
import re

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
VEHICLE_KEY_RE = re.compile(r"^v-[0-9a-f]{20}$")

# Оператор часто набирает VIN на русской раскладке: похожие кириллические буквы
# заменяются латинскими до проверки формата.
_CYRILLIC_LOOKALIKES = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "Х": "X",
        "У": "Y",
    }
)
# ISO 3779 / ГОСТ 33990 / GB 16735: транслитерация букв и веса позиций для контрольной цифры.
_TRANSLIT = {
    **{str(digit): digit for digit in range(10)},
    "A": 1,
    "B": 2,
    "C": 3,
    "D": 4,
    "E": 5,
    "F": 6,
    "G": 7,
    "H": 8,
    "J": 1,
    "K": 2,
    "L": 3,
    "M": 4,
    "N": 5,
    "P": 7,
    "R": 9,
    "S": 2,
    "T": 3,
    "U": 4,
    "V": 5,
    "W": 6,
    "X": 7,
    "Y": 8,
    "Z": 9,
}
_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
_KEY_DOMAIN = b"bz3x-ru-studio/vehicle-key/v1\x00"


class InvalidVinError(ValueError):
    """VIN не соответствует формату из 17 символов."""


def normalize_vin(raw: str) -> str:
    vin = re.sub(r"[\s\-]", "", raw).upper().translate(_CYRILLIC_LOOKALIKES)
    if not VIN_RE.fullmatch(vin):
        raise InvalidVinError(
            f"VIN должен состоять из 17 символов: латинские буквы без I, O, Q и цифры. "
            f"Получено: {raw!r}"
        )
    return vin


def vin_check_digit(vin: str) -> str:
    total = sum(_TRANSLIT[char] * weight for char, weight in zip(vin, _WEIGHTS, strict=True))
    remainder = total % 11
    return "X" if remainder == 10 else str(remainder)


def vin_check_digit_ok(vin: str) -> bool:
    return vin[8] == vin_check_digit(vin)


def vehicle_key_for_vin(vin: str) -> str:
    normalized = normalize_vin(vin)
    return "v-" + hashlib.sha256(_KEY_DOMAIN + normalized.encode("ascii")).hexdigest()[:20]


def mask_vin(vin: str) -> str:
    """VIN для логов и диагностического архива: видны производитель и последние 4 знака."""
    return vin[:3] + "*" * 10 + vin[-4:]
