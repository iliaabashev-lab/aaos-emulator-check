"""Сессия записи: удержание экрана включённым и чистка временной папки на машине.

Удержание питания. `svc power stayon true` не даёт экрану погаснуть, пока идёт
запись (штатный тайм-аут экрана иначе переводит магнитолу в сон). Прежнее
значение `stay_on_while_plugged_in` сначала пишется в файл аренды на ноутбуке и
только потом меняется в машине. Возврат в `finally`; если связь пропала до
возврата, файл аренды остаётся, и следующая сессия возвращает исходное значение
из него, а не своё промежуточное.

Временная папка /data/local/tmp/bz3x чистится в начале (после оборванной
прошлой сессии) и в `finally`. Там же закрываются сессии `pm install-create`,
которые оборванная установка оставила в журнале сессий (SESSION_LEDGER).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.contracts.common import utc_now
from bz3x_studio.orchestrator.actions import (
    SESSION_LEDGER,
    TMP_DIR,
    ActionError,
    DeviceLost,
    DeviceShell,
    forget_session,
    read_sessions,
    read_setting,
    run_checked,
)

STAY_ON_KEY = "stay_on_while_plugged_in"
# BatteryManager.BATTERY_PLUGGED_AC | USB | WIRELESS: так пишет `svc power stayon true`.
STAY_ON_ALL = "7"
LEASE_FILE = "power-lease.json"


@dataclass(frozen=True, slots=True)
class PowerLease:
    previous: str | None
    taken_at: str


def _write_lease(path: Path, lease: PowerLease) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    data = {"previous": lease.previous, "taken_at": lease.taken_at}
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def read_lease(path: Path) -> PowerLease | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    previous = data.get("previous")
    return PowerLease(None if previous is None else str(previous), str(data.get("taken_at", "")))


class PowerHold:
    def __init__(self, shell: DeviceShell, lease_path: Path, notify: Callable[[str], None]) -> None:
        self._shell = shell
        self._lease_path = lease_path
        self._notify = notify
        self.held = False

    def acquire(self) -> str | None:
        """Включает удержание. Возвращает предупреждение, если машина не дала его включить."""
        lease = read_lease(self._lease_path)
        if lease is None:
            lease = PowerLease(
                read_setting(self._shell, "global", STAY_ON_KEY, None), utc_now().isoformat()
            )
            _write_lease(self._lease_path, lease)
        else:
            self._notify("Найдена аренда питания прошлой сессии: исходное значение берётся из неё.")
        try:
            run_checked(self._shell, "svc", "power", "stayon", "true", write=True)
        except ActionError as first:
            try:
                run_checked(
                    self._shell, "settings", "put", "global", STAY_ON_KEY, STAY_ON_ALL, write=True
                )
            except ActionError as second:
                self.held = read_setting(self._shell, "global", STAY_ON_KEY, None) not in (
                    None,
                    "0",
                )
                if not self.held:
                    return (
                        f"Экран машины не удержан включённым ({first}; {second}). "
                        "Следите, чтобы магнитола не уснула."
                    )
        self.held = True
        return None

    def release(self) -> None:
        """Возвращает исходное значение и удаляет аренду. Ошибка связи: аренда остаётся."""
        lease = read_lease(self._lease_path)
        if lease is None:
            return
        if lease.previous is None:
            run_checked(self._shell, "settings", "delete", "global", STAY_ON_KEY, write=True)
        elif lease.previous == "0":
            run_checked(self._shell, "svc", "power", "stayon", "false", write=True)
        else:
            run_checked(
                self._shell, "settings", "put", "global", STAY_ON_KEY, lease.previous, write=True
            )
        live = read_setting(self._shell, "global", STAY_ON_KEY, None)
        expected = lease.previous
        if expected == "0" and live is None:
            live = "0"
        if live != expected:
            raise ActionError(
                f"{STAY_ON_KEY}: в машине {live!r}, исходное {expected!r}: удержание не снято."
            )
        self._lease_path.unlink()
        self.held = False


def clean_tmp(shell: DeviceShell) -> None:
    run_checked(shell, "rm", "-rf", TMP_DIR)


def abandon_sessions(shell: DeviceShell, ledger: Path, notify: Callable[[str], None]) -> None:
    """Закрывает сессии установки, которые оборванная запись не довела до commit."""
    for session in read_sessions(ledger):
        try:
            run_checked(shell, "pm", "install-abandon", str(session), write=True)
            notify(f"Закрыта незавершённая сессия установки {session} прошлой записи.")
        except DeviceLost:
            raise
        except ActionError as exc:
            # Сессии уже нет: её довёл commit до обрыва связи или убрала система.
            notify(f"Сессия установки {session} уже закрыта: {exc}")
        forget_session(ledger, session)


@dataclass
class SessionReport:
    warnings: list[str]


@contextmanager
def write_session(
    shell: DeviceShell, lease_path: Path, notify: Callable[[str], None]
) -> Iterator[SessionReport]:
    """Удержание экрана и чистая временная папка на время записи.

    Ошибки уборки в `finally` не подменяют исходную ошибку прогона: они
    печатаются оператору и попадают в отчёт сессии.
    """
    report = SessionReport([])
    ledger = lease_path.with_name(SESSION_LEDGER)
    hold = PowerHold(shell, lease_path, notify)
    # Подготовка внутри try: если связь пропала на уборке или удержании экрана, finally
    # всё равно вернёт экран (аренда уже на диске) и закроет сессии установки.
    try:
        clean_tmp(shell)
        abandon_sessions(shell, ledger, notify)
        warning = hold.acquire()
        if warning:
            notify(warning)
            report.warnings.append(warning)
        yield report
    finally:
        report.warnings += _clean_up(shell, hold, ledger, notify)


def _clean_up(
    shell: DeviceShell, hold: PowerHold, ledger: Path, notify: Callable[[str], None]
) -> list[str]:
    """Каждый шаг уборки сам по себе: сбой одного не отменяет остальные."""
    steps: tuple[tuple[Callable[[], None], str], ...] = (
        (lambda: abandon_sessions(shell, ledger, notify), "Сессии установки не закрыты"),
        (lambda: clean_tmp(shell), f"Временная папка {TMP_DIR} не удалена"),
        (hold.release, "Удержание экрана не снято"),
    )
    problems: list[str] = []
    for step, title in steps:
        try:
            step()
        except ActionError as exc:
            message = f"{title}: {exc}. Это доделает следующее нажатие кнопки."
            notify(message)
            problems.append(message)
    return problems


def settle_session(
    shell: DeviceShell, lease_path: Path, notify: Callable[[str], None]
) -> list[str]:
    """Уборка за прошлой записью, у которой кабель выпал в самом конце.

    Записывать или откатывать уже нечего, новой сессии не будет, а удержание экрана осталось
    в машине. Без аренды и незакрытых установок в машину ничего не пишется.
    """
    ledger = lease_path.with_name(SESSION_LEDGER)
    if read_lease(lease_path) is None and not read_sessions(ledger):
        return []
    notify("Прошлая запись не успела убрать за собой: возвращаю настройку экрана ...")
    return _clean_up(shell, PowerHold(shell, lease_path, notify), ledger, notify)
