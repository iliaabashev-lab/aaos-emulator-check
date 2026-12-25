"""Подтверждения оператора, которые машина сама не сообщает (экраны 2 и 3 ТЗ).

Вопросы задаются в окне кнопки; для прогона без человека (тесты, повтор) ответы
берутся из JSON-файла. Ответ «нет» не останавливает чтение машины: он попадает
в паспорт и запрещает запись (VehicleProfile.write_blockers).

Три вопроса о данных владельца (память сидений, Face ID, ключи) проверяются в его профиле,
а войти туда у машины можно не всегда. На них есть третий ответ «не проверить» (None):
запись разрешена, в отчёте предупреждение проверить это вместе с владельцем. READY, OTA
и напряжение остаются только «да» или «нет».
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from bz3x_studio.contracts.common import utc_now

MIN_VOLTAGE_V = 13.0


@dataclass(frozen=True, slots=True)
class OperatorAnswers:
    operator: str
    ready: bool
    voltage_12v: float | None
    seat_memory_ok: bool | None
    face_id_ok: bool | None
    keys_ok: bool | None
    ota_auto_update_off: bool
    no_pending_update: bool
    answered_at: datetime

    def to_json(self) -> str:
        data = asdict(self)
        data["answered_at"] = self.answered_at.isoformat()
        return json.dumps(data, ensure_ascii=False, indent=1) + "\n"


QUESTIONS: tuple[tuple[str, str], ...] = (
    ("ready", "Машина в режиме READY, селектор в P, стояночный тормоз затянут"),
    ("seat_memory_ok", "Память положений сидений у владельца работает (проверено до начала)"),
    ("face_id_ok", "Распознавание лица (Face ID) у владельца работает или не настроено"),
    ("keys_ok", "Ключи владельца (карта, телефон, брелок) работают"),
    (
        "ota_auto_update_off",
        "В меню машины выключено автообновление ПО по воздуху (или такого пункта в меню нет)",
    ),
    ("no_pending_update", "В меню обновлений нет скачанного или ожидающего установки обновления"),
)
# Вопросы, на которые без входа в профиль владельца можно ответить «не проверить».
OWNER_KEYS = frozenset({"seat_memory_ok", "face_id_ok", "keys_ok"})
_UNCHECKED_WORDS = frozenset(
    {"не проверить", "не проверено", "не могу проверить", "не знаю", "нп", "?", "-"}
)


def _owner_value(data: dict[str, object], key: str) -> bool | None:
    value = data[key]
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(f"{key}: ожидалось true, false или null, получено {value!r}")


def _strict(data: dict[str, object], key: str) -> bool:
    value = data[key]
    if isinstance(value, bool):
        return value
    raise ValueError(f"{key}: ожидалось true или false, получено {value!r}")


def load_answers(path: Path) -> OperatorAnswers:
    data = json.loads(path.read_text(encoding="utf-8"))
    stamp = data.get("answered_at")
    return OperatorAnswers(
        operator=str(data.get("operator") or "оператор"),
        ready=_strict(data, "ready"),
        voltage_12v=None if data.get("voltage_12v") is None else float(data["voltage_12v"]),
        seat_memory_ok=_owner_value(data, "seat_memory_ok"),
        face_id_ok=_owner_value(data, "face_id_ok"),
        keys_ok=_owner_value(data, "keys_ok"),
        ota_auto_update_off=_strict(data, "ota_auto_update_off"),
        no_pending_update=_strict(data, "no_pending_update"),
        answered_at=datetime.fromisoformat(stamp) if stamp else utc_now(),
    )


def yes_no(answer: str) -> bool | None:
    """Да или нет, в том числе набранные в английской раскладке (lf, ytn); None: не понято."""
    word = answer.strip().lower().rstrip(".!")
    if word in {"да", "д", "lf", "l", "ok", "ок", "yes", "y"}:
        return True
    if word in {"нет", "н", "ytn", "no", "n"}:
        return False
    return None


def _yes(answer: str, *, allow_unchecked: bool = False) -> tuple[bool, bool | None]:
    """(понят ли ответ, значение): None — «не проверить», только если это разрешено."""
    word = " ".join(answer.strip().lower().replace("ё", "е").split())
    plain = yes_no(answer)
    if plain is not None:
        return True, plain
    if allow_unchecked and word in _UNCHECKED_WORDS:
        return True, None
    return False, None


def ask_answers(
    ask: Callable[[str], str],
    say: Callable[[str], None],
    operator: str,
    *,
    ask_voltage: bool = True,
) -> OperatorAnswers:
    """Вопросы оператору по одному; неверный ответ спрашивается снова.

    ask_voltage=False: напряжение уже измерил ELS27 (ATRV), мультиметр не нужен.
    """
    say(
        "Перед работой ответьте на вопросы о машине (да/нет). Про сиденья, Face ID и ключи "
        "можно ответить «не проверить», если без входа в профиль владельца это не проверить."
    )
    values: dict[str, bool | None] = {}
    for key, question in QUESTIONS:
        owner = key in OWNER_KEYS
        hint = "да/нет/не проверить" if owner else "да/нет"
        while True:
            understood, answer = _yes(ask(f"{question}? [{hint}]: "), allow_unchecked=owner)
            if understood:
                values[key] = answer
                break
            say("Ответьте «да», «нет» или «не проверить»." if owner else "Ответьте «да» или «нет».")
    voltage: float | None = None
    while ask_voltage:
        text = ask(
            "Напряжение 12 В на клеммах АКБ по мультиметру, вольт (пусто, если мультиметра нет): "
        ).strip()
        if not text:
            break
        normalized = text.replace(",", ".")
        if re.fullmatch(r"\d{1,2}(\.\d{1,2})?", normalized) and 0 < float(normalized) <= 20:
            voltage = float(normalized)
            break
        say("Нужно число, например 13,6.")
    return OperatorAnswers(
        operator=operator,
        ready=values["ready"] is True,
        voltage_12v=voltage,
        seat_memory_ok=values["seat_memory_ok"],
        face_id_ok=values["face_id_ok"],
        keys_ok=values["keys_ok"],
        ota_auto_update_off=values["ota_auto_update_off"] is True,
        no_pending_update=values["no_pending_update"] is True,
        answered_at=utc_now(),
    )
