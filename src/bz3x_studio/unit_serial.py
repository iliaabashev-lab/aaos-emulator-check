"""Серийный номер магнитолы: один порядок чтения для паспорта, реестра, отката и поиска по кабелю.

Прошивка 16.08_R называет магнитолу по USB значением persist.product.serialno, а оно в
build.prop одно на все машины: 12345678. Про ro.serialno её скрипт USB сам допускает, что
его нет. Поэтому имя на кабеле серийником не считается, а свойства читаются по очереди.
Не прочитано ни одно: визит не останавливается, машину опознают VIN и сборка ПО.
"""

from __future__ import annotations

import re
from collections.abc import Callable

SERIAL_PROPS = (
    "ro.serialno",
    "ro.boot.serialno",
    "persist.sys.gac.serial.number",
)
# Одинаковые у всех машин заглушки: две из прошивки 16.08_R и Build.UNKNOWN самого Android.
PLACEHOLDERS = frozenset({"12345678", "1234567", "unknown"})
# В паспорт вместо номера, которого магнитола не отдала. В реестр не пишется.
NOT_READ = "serial-not-read"
_VALID = re.compile(r"[A-Za-z0-9._\-]{1,64}")


def unit_serial(read: Callable[[str], str]) -> str | None:
    """Первое пригодное значение; read возвращает значение свойства Android или пустую строку."""
    for name in SERIAL_PROPS:
        value = read(name).strip()
        if _VALID.fullmatch(value) and value not in PLACEHOLDERS:
            return value
    return None


def serial_from_props(props: dict[str, str]) -> str | None:
    return unit_serial(lambda name: props.get(name, ""))
