"""Поиск машины по adb: кабель USB или Wi-Fi, ожидание разрешения отладки на экране.

У машины свой сервер adb (порт 5039): двойник работает на 5038, а Android Studio
и программы для телефонов на 5037, и чужой сервер не перехватит машину.
"""

from __future__ import annotations

import contextlib
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.twin.runner import AdbRunner, Executor, remote_command, subprocess_executor
from bz3x_studio.unit_serial import unit_serial

CAR_ADB_PORT = 5039
COMMON_ADB_PORT = 5037  # сервер adb программ для телефонов и Android Studio
# Контрольный отклик перед передачей машины дальше: та же команда и срок, что у двойника
# (AdbRunner.wait_for_boot).
BOOT_PROBE = ("getprop", "sys.boot_completed")
BOOT_PROBE_TIMEOUT_S = 15.0
_HOST_PORT = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:\d{1,5})?$")

# Что сказать оператору, пока машина не готова. Ключ: состояние из `adb devices`.
HINTS: dict[str, str] = {
    "none": (
        "Машина не видна. Проверьте: кабель USB вставлен в разъём, через который идут "
        "данные (не только зарядка); на экране машины включена «Отладка по USB» в "
        "параметрах разработчика. Если машина подключена по Wi-Fi, запустите кнопку "
        "ещё раз и введите её адрес."
    ),
    "unauthorized": (
        "Машина видна, но не разрешила отладку. На экране машины появилось окно "
        "«Разрешить отладку?»: отметьте «Всегда разрешать с этого компьютера» и "
        "нажмите «Разрешить»."
    ),
    "offline": (
        "Машина видна, но не отвечает. Выньте и снова вставьте кабель или выключите "
        "и включите «Отладку по USB»."
    ),
    "booting": (
        "Машина на связи, но Android ещё загружается. Подождите: программа продолжит сама, как "
        "только загрузка закончится."
    ),
    "locked": (
        "Подключённое устройство не разрешило отладку. Если это магнитола: на её экране в окне "
        "«Разрешить отладку?» отметьте «Всегда разрешать с этого компьютера» и нажмите "
        "«Разрешить». Если это телефон, отключите его от ноутбука."
    ),
    "no permissions": (
        "Linux не даёт доступа к USB-устройству. Добавьте правило udev для adb "
        "(пакет android-sdk-platform-tools-common) и переподключите кабель."
    ),
}


class CarConnectError(RuntimeError):
    """Машину не удалось найти или она не разрешила отладку."""


OTHER_WINDOW = "Программа уже работает с машиной в другом окне"


@contextlib.contextmanager
def only_one_window(path: Path) -> Iterator[None]:
    """Две копии программы не пишут в машину сразу. Замок снимает сама ОС, даже при сбое."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CarConnectError(f"{OTHER_WINDOW}: закройте его и повторите.") from exc
        try:
            yield
        finally:
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def foreign_adb(port: int = COMMON_ADB_PORT) -> str | None:
    """Чужой сервер adb на ноутбуке: Windows отдаёт USB-отладку только одному из серверов."""
    with socket.socket() as probe:
        probe.settimeout(0.5)
        if probe.connect_ex(("127.0.0.1", port)) != 0:
            return None
    return (
        "На ноутбуке работает adb другой программы, он мог забрать магнитолу себе. Закройте "
        "Android Studio и программы для телефонов, затем в Диспетчере задач завершите adb.exe: "
        "свой adb программа запустит снова."
    )


@dataclass(frozen=True, slots=True)
class AdbDevice:
    serial: str
    state: str

    @property
    def is_emulator(self) -> bool:
        return self.serial.startswith("emulator-")


def parse_devices(text: str) -> list[AdbDevice]:
    """Разбирает `adb devices -l`. Состояние «no permissions» состоит из двух слов."""
    devices: list[AdbDevice] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("List of devices", "*")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        state = "no permissions" if parts[1] == "no" else parts[1]
        devices.append(AdbDevice(parts[0], state))
    return devices


def validate_address(address: str) -> str:
    """Адрес машины в сети: хост или IP, порт по умолчанию 5555."""
    address = address.strip()
    if not _HOST_PORT.fullmatch(address):
        raise CarConnectError(f"адрес {address!r} не похож на IP или имя хоста")
    return address if ":" in address else f"{address}:5555"


class CarLink:
    """Свой сервер adb для машины: запуск, подключение по Wi-Fi, ожидание, остановка."""

    def __init__(
        self,
        adb: Path,
        *,
        port: int = CAR_ADB_PORT,
        executor: Executor = subprocess_executor,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        notify: Callable[[str], None] = print,
        diagnose: Callable[[], str | None] | None = None,
        diagnose_every_s: float = 15,
    ) -> None:
        self._adb = adb
        # Пока машина не видна, раз в diagnose_every_s секунд: почему (драйвер USB на Windows).
        self._diagnose = diagnose
        self._diagnose_every_s = diagnose_every_s
        self.port = port
        self._execute = executor
        self._sleep = sleep
        self._clock = clock
        self._notify = notify
        self.started_server = False

    def _adb_cmd(self, args: Sequence[str], timeout: float = 30) -> tuple[int, str]:
        try:
            result = self._execute([str(self._adb), "-P", str(self.port), *args], timeout)
        except subprocess.TimeoutExpired as exc:
            raise CarConnectError(f"adb {args[0]}: нет ответа {timeout:.0f} с") from exc
        except OSError as exc:
            raise CarConnectError(f"adb не запускается ({self._adb}): {exc}") from exc
        return result.returncode, (result.stdout + result.stderr).strip()

    def start(self) -> None:
        code, output = self._adb_cmd(["start-server"], timeout=60)
        if code != 0:
            raise CarConnectError(f"adb не запустился: {output}")
        # adb пишет «daemon started successfully», только если сервер запущен этим вызовом.
        self.started_server = "started successfully" in output

    def stop(self) -> None:
        if self.started_server:
            self.started_server = False
            # Зовётся из finally: сбой остановки не заслоняет причину, по которой вышли.
            with contextlib.suppress(CarConnectError):
                self._adb_cmd(["kill-server"])

    def connect(self, address: str) -> str:
        target = validate_address(address)
        code, output = self._adb_cmd(["connect", target], timeout=30)
        if code != 0 or not re.search(r"\b(already )?connected to\b", output):
            raise CarConnectError(
                f"Не удалось подключиться к {target}: {output or 'нет ответа'}. "
                "Ноутбук и машина должны быть в одной сети Wi-Fi, на машине включена "
                "отладка по сети."
            )
        return target

    def devices(self) -> list[AdbDevice]:
        code, output = self._adb_cmd(["devices", "-l"])
        if code != 0:
            raise CarConnectError(f"adb devices: {output}")
        return parse_devices(output)

    def _response(self, serial: str) -> str | None:
        """Контрольный отклик устройства в состоянии device; None: Android загружен и отвечает.

        Одного «device» мало: adbd на миг перезапускается после загрузки, а сразу после
        включения USB-отладки связь есть, но команды ещё не проходят.
        """
        runner = AdbRunner(self._adb, server_port=self.port, serial=serial, executor=self._execute)
        try:
            result = runner.execute(
                ["shell", remote_command(BOOT_PROBE)], timeout=BOOT_PROBE_TIMEOUT_S
            )
        except (subprocess.TimeoutExpired, OSError):
            return "offline"
        if result.returncode != 0:
            return "offline"
        return None if result.stdout.strip() == "1" else "booting"

    def unit_serial(self, device_serial: str) -> str | None:
        """Серийник из самого Android; None: не прочитан.

        Имя в `adb devices` задаёт USB-гаджет прошивки или адрес Wi-Fi, и с серийником,
        который записан в реестр, оно совпадать не обязано.
        """
        runner = AdbRunner(
            self._adb, server_port=self.port, serial=device_serial, executor=self._execute
        )

        def read(name: str) -> str:
            result = runner.execute(
                ["shell", remote_command(("getprop", name))], timeout=BOOT_PROBE_TIMEOUT_S
            )
            return result.stdout if result.returncode == 0 else ""

        try:
            return unit_serial(read)
        except (subprocess.TimeoutExpired, OSError):
            return None

    def wait_for_car(
        self,
        *,
        serial: str | None = None,
        allow_emulator: bool = False,
        timeout_s: float = 180,
        poll_s: float = 3,
    ) -> str:
        """Ждёт ровно одно устройство, которое отвечает на команды, и возвращает его serial.

        Заданный serial сверяется с именем в `adb devices`, а если такого нет, с серийником
        внутри Android: телефон оператора или чужая магнитола не подхватятся.
        """
        deadline = self._clock() + timeout_s
        last_state = ""
        told: list[str] = []
        diagnosis: str | None = None
        next_diagnose = self._clock() + self._diagnose_every_s
        while True:
            failure: str | None = None
            try:
                found = self.devices()
            except CarConnectError as exc:
                # Сервер adb перезапускается или завис: следующий опрос поднимет его снова.
                found, failure = [], str(exc)
            strangers: list[str] = []
            if serial is None:
                candidates = [d for d in found if allow_emulator or not d.is_emulator]
            else:
                candidates = [device for device in found if device.serial == serial]
                if not candidates:
                    online = [device for device in found if device.state == "device"]
                    units = {device.serial: self.unit_serial(device.serial) for device in online}
                    candidates = [
                        device
                        for device in online
                        if units[device.serial] == serial
                        and (allow_emulator or not device.is_emulator)
                    ]
                    if not candidates:
                        strangers = sorted(units)
            ready = [device for device in candidates if device.state == "device"]
            if strangers and strangers != told:
                told = strangers
                self._notify(
                    f"Видно другое устройство ({', '.join(strangers)}), а ждём ГУ этой машины "
                    f"({serial}). Отключите телефон и проверьте, что кабель идёт в эту машину."
                )
            if len(ready) > 1:
                names = ", ".join(device.serial for device in ready)
                raise CarConnectError(
                    f"Подключено несколько устройств: {names}. Оставьте только машину."
                )
            state = candidates[0].state if candidates else "none"
            if serial and not candidates and any(d.state == "unauthorized" for d in found):
                state = "locked"
            if ready:
                silent = self._response(ready[0].serial)
                if silent is None:
                    return ready[0].serial
                state = silent
            if failure is not None:
                state = "adb"
            if state == "no permissions":
                raise CarConnectError(HINTS[state])
            hint = failure or HINTS.get(state)
            if state != last_state:
                self._notify(hint or f"Состояние устройства: {state}. Ждём ...")
                last_state = state
            unseen = state in {"none", "locked"}
            if unseen and self._diagnose is not None and self._clock() >= next_diagnose:
                reason = self._diagnose()
                if reason and reason != diagnosis:
                    self._notify(reason)
                diagnosis = reason
                next_diagnose = self._clock() + self._diagnose_every_s
            if self._clock() >= deadline:
                why = diagnosis if state == "none" and diagnosis else None
                raise CarConnectError(
                    f"Машина не подключилась за {timeout_s:.0f} с. "
                    + (why or hint or f"Последнее состояние: {state}.")
                )
            self._sleep(poll_s)
