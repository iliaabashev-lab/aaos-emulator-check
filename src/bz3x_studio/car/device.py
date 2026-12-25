"""Канал к машине для записи: adb со своим сервером, жёсткие таймауты, журнал отладки.

Каждая команда идёт через AdbRunner: запреты канала (root, remount, setprop, su
и т. п.) проверяются всегда. Таймаут у каждой команды свой и конечный: зависшая
команда превращается в subprocess.TimeoutExpired, исполнитель считает это
пропажей связи и ставит прогон на паузу.

Журнал отладки визита (JSONL) пишет команду, код, время и начало вывода. VIN в
журнале маскируется: журнал можно отдать разработчику без данных клиента.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import IO

from bz3x_studio.contracts.common import utc_now
from bz3x_studio.identity import mask_vin, vin_check_digit_ok
from bz3x_studio.redact import redact
from bz3x_studio.twin.runner import AdbRunner, CommandResult, remote_command

DEFAULT_TIMEOUT_S = 60.0
REBOOT_TIMEOUT_S = 300.0
LOG_OUTPUT_LIMIT = 4000
_VIN_LIKE = re.compile(
    r"\b(?=[A-HJ-NPR-Z0-9]*[A-HJ-NPR-Z])(?=[A-HJ-NPR-Z0-9]*\d)[A-HJ-NPR-Z0-9]{17}\b"
)


def mask_vins(text: str) -> str:
    """Маскирует VIN с верной контрольной цифрой; похожие строки (хэши, серийники) не трогает."""

    def masked(match: re.Match[str]) -> str:
        value = match.group(0)
        return mask_vin(value) if vin_check_digit_ok(value) else value

    return _VIN_LIKE.sub(masked, text)


def scrub(value: object) -> object:
    """VIN и секреты убираются из строк на любой глубине словарей, списков и кортежей."""
    if isinstance(value, str):
        return redact(mask_vins(value))
    if isinstance(value, dict):
        return {str(scrub(key)): scrub(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(item) for item in value]
    return value


class DebugLog:
    """Журнал отладки визита: строка JSON на каждую команду, сброс на диск сразу."""

    def __init__(self, path: Path, *, clock: Callable[[], datetime] = utc_now) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._clock = clock
        self._file: IO[str] = path.open("a", encoding="utf-8")

    def write(self, kind: str, **fields: object) -> None:
        record: dict[str, object] = {"at": self._clock().isoformat(), "kind": kind}
        for key, value in fields.items():
            record[key] = scrub(value)
        self._file.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._file.flush()

    def relocate(self, path: Path) -> None:
        """Перенести журнал в папку визита (номер визита известен только после его открытия)."""
        if path == self.path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file.close()
        self.path.replace(path)
        self.path = path
        self._file = path.open("a", encoding="utf-8")

    def note(self, text: str) -> None:
        self.write("note", text=text)

    def close(self) -> None:
        self._file.close()


def _clip(text: str) -> str:
    return text if len(text) <= LOG_OUTPUT_LIMIT else text[:LOG_OUTPUT_LIMIT] + " …"


class AdbCar:
    """Машина по adb: Device для исполнителя (команда, долгая команда, передача файла)."""

    def __init__(
        self,
        runner: AdbRunner,
        *,
        log: DebugLog | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runner = runner
        self._log = log
        self._timeout_s = timeout_s
        self._monotonic = monotonic

    def _execute(self, adb_args: Sequence[str], timeout_s: float, shown: str) -> CommandResult:
        begin = self._monotonic()
        try:
            result = self._runner.execute(adb_args, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            if self._log is not None:
                self._log.write("timeout", command=shown, timeout_s=timeout_s)
            raise
        if self._log is not None:
            self._log.write(
                "adb",
                command=shown,
                code=result.returncode,
                ms=int((self._monotonic() - begin) * 1000),
                stdout=_clip(result.stdout),
                stderr=_clip(result.stderr),
            )
        return result

    def __call__(self, args: Sequence[str]) -> CommandResult:
        return self.run_long(args, self._timeout_s)

    def run_long(self, args: Sequence[str], timeout_s: float) -> CommandResult:
        command = remote_command(args)
        result = self._execute(["shell", command], timeout_s, command)
        return CommandResult(tuple(args), result.returncode, result.stdout, result.stderr)

    def push(self, local: Path, remote: str, timeout_s: float) -> CommandResult:
        return self._execute(["push", str(local), remote], timeout_s, f"push {local.name} {remote}")

    def pull(self, remote: str, local: Path, timeout_s: float = DEFAULT_TIMEOUT_S) -> CommandResult:
        """Копия файла или папки с машины на ноутбук: машина при этом не меняется."""
        return self._execute(["pull", remote, str(local)], timeout_s, f"pull {remote}")

    def reboot(self, timeout_s: float = REBOOT_TIMEOUT_S) -> CommandResult:
        """Обычная перезагрузка Android (не в загрузчик и не в recovery)."""
        return self._execute(["reboot"], timeout_s, "reboot")

    def wait_for_device(self, timeout_s: float) -> CommandResult:
        return self._execute(["wait-for-device"], timeout_s, "wait-for-device")
