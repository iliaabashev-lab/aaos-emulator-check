"""Запуск внешних программ с жёстким пределом времени.

`subprocess.run(capture_output=True, timeout=...)` в Windows после тайм-аута убивает
процесс и затем ждёт конца вывода без всякого предела. Если трубу вывода держит
потомок (например, сервер adb, который запустила эта же команда), окно программы
висит навсегда. Здесь после тайм-аута остаток вывода ждётся не дольше
DRAIN_AFTER_KILL_S, затем поднимается TimeoutExpired, как у subprocess.run.

Ввод с клавиатуры программе не передаётся: `adb shell` иначе забирает Enter, который
оператор нажимает во время долгой команды.
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Sequence

DRAIN_AFTER_KILL_S = 5.0


def run_bounded(
    argv: Sequence[str], timeout_s: float, *, encoding: str = "utf-8"
) -> subprocess.CompletedProcess[str]:
    """Как subprocess.run(capture_output=True, text=True, check=False), но без зависаний."""
    process = subprocess.Popen(  # noqa: S603 (argv без оболочки, из своего кода)
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=encoding,
        errors="replace",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        # Если трубу держит потомок, остаток не дождаться: потоки чтения у subprocess
        # фоновые (daemon) и закончатся сами, когда потомок закроет трубу.
        with contextlib.suppress(subprocess.TimeoutExpired):
            out, err = process.communicate(timeout=DRAIN_AFTER_KILL_S)
            # Как у subprocess.run: остаток вывода в исключении (здесь уже строки).
            exc.output, exc.stderr = out, err  # type: ignore[assignment]
        raise
    except BaseException:
        process.kill()
        raise
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)
