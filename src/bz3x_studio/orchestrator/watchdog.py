"""Сторожевой таймер записи: машина бодрствует, водитель на экране, система не падает.

Перед каждым шагом сторож читает состояние машины:
* экран (`dumpsys power`, mWakefulness=Awake): иначе пауза, машина засыпает;
* активный пользователь (`am get-current-user`): иначе пауза;
* питание CarService (CarPowerManagementService не уходит в сон, если читается);
* селектор и скорость по VHAL, если свойства читаются: не P или едет, значит пауза;
* процессы system_server, SystemUI, SurfaceFlinger, CarService и лаунчер: номер
  процесса сменился, значит процесс перезапустился. Два перезапуска за сессию
  системного процесса означают, что запись ломает систему: сторож требует отката
  (RollbackRequired). Лаунчер под другим приложением Android вправе выгрузить сам, о нём
  только сообщение; его устойчивость проверяет приёмка после перезагрузки.

Пробные шаги (canary) после записи выдерживаются 10 секунд, затем процессы
проверяются ещё раз. Один перезапуск даёт ещё 10 секунд: процесс, который поднялся и
держится, работе не мешает.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from bz3x_studio.car.parsers import (
    parse_cpms_state,
    parse_pids,
    parse_vhal_value,
    parse_wakefulness,
)
from bz3x_studio.contracts.rollback_manifest import WalStep
from bz3x_studio.contracts.vhal import StandardProperty, VehicleGear
from bz3x_studio.orchestrator.actions import ActionError, DeviceLost, DeviceShell, run_checked
from bz3x_studio.orchestrator.executor import RollbackRequired

CRITICAL_PROCESSES = ("system_server", "com.android.systemui", "surfaceflinger", "com.android.car")
RESTART_LIMIT = 2
# WAIT_FOR_VHAL: CarService ещё не получил от машины команду питания, это не сон.
AWAKE_CPMS = frozenset({"ON", "WAIT_FOR_VHAL"})
CANARY_SETTLE_S = 10.0
MAX_SPEED_MPS = 0.5
_COMPONENT = re.compile(r"^([A-Za-z][\w.]*)/[\w.$]+$", re.MULTILINE)


def launcher_package(resolve_output: str) -> str | None:
    """Пакет домашнего экрана из `cmd package resolve-activity --brief`."""
    matches = _COMPONENT.findall(resolve_output)
    return matches[-1] if matches else None


@dataclass
class Watchdog:
    shell: DeviceShell
    driver_user_id: int
    launcher: str | None = None
    sleep: Callable[[float], None] = time.sleep
    notify: Callable[[str], None] = print
    settle_s: float = CANARY_SETTLE_S
    restarts: dict[str, int] = field(default_factory=dict)
    _pids: dict[str, tuple[int, ...]] = field(default_factory=dict)
    _down: set[str] = field(default_factory=set)

    @property
    def processes(self) -> tuple[str, ...]:
        names = list(CRITICAL_PROCESSES)
        if self.launcher and self.launcher not in names:
            names.append(self.launcher)
        return tuple(names)

    def _read(self, *args: str) -> str | None:
        try:
            return run_checked(self.shell, *args)
        except DeviceLost:
            raise
        except ActionError:
            return None

    def baseline(self) -> None:
        """Запоминает процессы до первой записи."""
        for name in self.processes:
            output = self._read("pidof", name)
            pids = parse_pids(output or "")
            if pids:
                self._pids[name] = pids

    def check_processes(self) -> None:
        """Считает перезапуски; при пределе бросает RollbackRequired."""
        for name in self.processes:
            output = self._read("pidof", name)
            pids = parse_pids(output or "")
            known = self._pids.get(name)
            if known is None:
                if pids:
                    self._pids[name] = pids
                continue
            if not pids:
                if name not in self._down:
                    self._down.add(name)
                    self._count(name, "остановился")
                continue
            if set(pids).isdisjoint(known):
                if name in self._down:
                    self._down.discard(name)
                else:
                    self._count(name, "перезапустился")
                self._pids[name] = pids
            elif name in self._down:
                # Номер прежний: процесс не падал, не удалось одно чтение pidof.
                self._down.discard(name)
                self.restarts[name] -= 1

    def _count(self, name: str, what: str) -> None:
        self.restarts[name] = self.restarts.get(name, 0) + 1
        count = self.restarts[name]
        self.notify(f"Сторож: процесс {name} {what} (раз {count}).")
        if count >= RESTART_LIMIT and name in CRITICAL_PROCESSES:
            raise RollbackRequired(f"процесс {name} перезапускался {count} раза за время записи")

    def _vhal(self, prop: StandardProperty) -> str | None:
        output = self._read("cmd", "car_service", "get-property-value", str(prop.value))
        return parse_vhal_value(output) if output is not None else None

    def guard(self) -> str | None:
        """Причина паузы перед следующим шагом или None. Пропажа связи тоже пауза."""
        try:
            return self._guard()
        except DeviceLost as exc:
            return f"Связь с машиной пропала: {exc}. Подключите машину и повторите."

    def _guard(self) -> str | None:
        wakefulness = parse_wakefulness(self._read("dumpsys", "power") or "")
        if wakefulness is not None and wakefulness != "Awake":
            return (
                f"Магнитола в состоянии {wakefulness}: машина засыпает. Разбудите её и повторите."
            )
        current = (self._read("am", "get-current-user") or "").strip()
        if current and current != str(self.driver_user_id):
            return (
                f"На экране пользователь {current}, а запись идёт для водителя "
                f"{self.driver_user_id}: войдите в профиль водителя."
            )
        cpms = parse_cpms_state(
            self._read("dumpsys", "car_service", "--services", "CarPowerManagementService") or ""
        )
        if cpms is not None and cpms not in AWAKE_CPMS:
            return f"Питание CarService в состоянии {cpms}: машина уходит в сон."
        gear = self._vhal(StandardProperty.GEAR_SELECTION)
        if gear is not None and gear.isdigit() and int(gear) != VehicleGear.PARK:
            return "Селектор не в положении P: переведите в P и повторите."
        speed = self._vhal(StandardProperty.PERF_VEHICLE_SPEED)
        if speed is not None:
            try:
                moving = abs(float(speed)) > MAX_SPEED_MPS
            except ValueError:
                moving = False
            if moving:
                return "Машина движется: запись только на стоянке."
        self.check_processes()
        return None

    def canary_ok(self, steps: tuple[WalStep, ...]) -> bool:
        """После пробных шагов: выдержка и проверка процессов."""
        self.notify(
            f"Пробные шаги ({len(steps)}) записаны. "
            f"Жду {self.settle_s:.0f} с и проверяю систему ..."
        )
        self.sleep(self.settle_s)
        self.check_processes()
        if any(self.restarts.get(name) for name in CRITICAL_PROCESSES):
            self.notify(f"Был перезапуск: жду ещё {self.settle_s:.0f} с, держится ли система ...")
            self.sleep(self.settle_s)
            self.check_processes()
            down = sorted(self._down & set(CRITICAL_PROCESSES))
            if down:
                raise RollbackRequired("после пробных шагов не поднялся " + ", ".join(down))
        return True
