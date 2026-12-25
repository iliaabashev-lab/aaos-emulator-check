"""Падения приложений магнитолы: сравнение журнала Android до записи и после перезагрузки.

Штатные экраны bZ3X писались под китайский язык. С русским приложение может упасть,
например, на числе с запятой («22,5»), а настройки и лаунчер при этом в порядке, и пять
проверок приёмки ничего не заметят. Буфер crash (logcat -b crash) живёт в памяти и после
перезагрузки пуст: всё, что в нём есть, случилось уже с записанными настройками. Только чтение.

Формат строк: RuntimeInit («FATAL EXCEPTION: main», «Process: имя, PID: число», причина) и
debuggerd («pid: 1, tid: 1, name: x  >>> имя <<<»).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from bz3x_studio.orchestrator.actions import ActionError, DeviceShell, run_checked

CRASH_LOG = ("logcat", "-b", "crash", "-d")
# Столько падений важного процесса после перезагрузки означают, что он падает по кругу.
LOOP_COUNT = 2
SYSTEM_SERVER = "system_server"

_SYSTEM = "FATAL EXCEPTION IN SYSTEM PROCESS"
_JAVA = re.compile(r"AndroidRuntime\s*:\s+Process: (?P<name>[^\s,]+)")
_NATIVE = re.compile(r">>> (?P<name>\S+)[^<]* <<<")
_REASON = re.compile(r"AndroidRuntime\s*:\s+(?P<text>\S.*)")
_REASON_LIMIT = 160


@dataclass(frozen=True, slots=True)
class Crash:
    """Процесс, который падал: сколько раз и причина первого падения."""

    process: str
    count: int
    reason: str

    def text(self) -> str:
        times = "раз" if self.count % 10 not in {2, 3, 4} or 11 < self.count % 100 < 15 else "раза"
        return f"{self.process}: {self.count} {times}, {self.reason}"


def parse_crashes(log: str) -> dict[str, Crash]:
    found: dict[str, Crash] = {}

    def add(process: str, reason: str) -> None:
        known = found.get(process)
        found[process] = Crash(
            process, known.count + 1 if known else 1, known.reason if known else reason
        )

    lines = log.splitlines()
    for index, line in enumerate(lines):
        java = _JAVA.search(line)
        if java is not None or _SYSTEM in line:
            following = _REASON.search(lines[index + 1]) if index + 1 < len(lines) else None
            reason = following["text"].strip()[:_REASON_LIMIT] if following else "причины нет"
            add(java["name"] if java is not None else SYSTEM_SERVER, reason)
            continue
        native = _NATIVE.search(line)
        if native is not None:
            add(native["name"], "сбой машинного кода")
    return found


def read_crashes(shell: DeviceShell) -> dict[str, Crash] | None:
    """Падения с последней загрузки; None: журнал не прочитан."""
    try:
        return parse_crashes(run_checked(shell, *CRASH_LOG))
    except ActionError:
        return None


def new_crashes(before: Collection[str], after: dict[str, Crash]) -> list[Crash]:
    """Падения процессов, которые до записи не падали: чаще падающие первыми."""
    fresh = [crash for name, crash in after.items() if name not in before]
    return sorted(fresh, key=lambda crash: (-crash.count, crash.process))


def looping(crashes: Iterable[Crash], watched: Collection[str]) -> list[Crash]:
    """Важные процессы (интерфейс, служба машины, лаунчер), которые падают по кругу."""
    return [crash for crash in crashes if crash.process in watched and crash.count >= LOOP_COUNT]
