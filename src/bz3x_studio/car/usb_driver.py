"""Проверка драйвера отладки USB на Windows (ТЗ 3.1 и экран 1: «проверка USB-драйверов»).

Windows сам ставит драйвер WinUSB интерфейсу отладки, только если машина об этом попросит
(дескрипторы Microsoft OS у adbd и гаджета USB). Если не попросит, интерфейс висит в
диспетчере устройств с жёлтым знаком, adb его не видит, и оператор получает только
«Машина не видна». Интерфейс adb узнаётся по классу USB ff/42/01: так его объявляет
adbd любой машины на Android, независимо от производителя и кодов VID/PID.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.twin.runner import Executor, subprocess_executor

ADB_CLASS = "USB\\Class_ff&SubClass_42&Prot_01"
DRIVER_INF = "android_winusb.inf"
USB_PREFIX = "USB\\"
_QUERY = (
    "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$found=@(Get-CimInstance Win32_PnPEntity | Where-Object { $_.CompatibleID -contains '"
    + ADB_CLASS
    + "' } | Select-Object Name,PNPDeviceID,ConfigManagerErrorCode);"
    "ConvertTo-Json -Compress -InputObject $found"
)


# USB-устройства, которые Windows видит, но запустить не может: чаще всего нет драйвера.
_BROKEN_QUERY = (
    "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$found=@(Get-CimInstance Win32_PnPEntity -Filter 'ConfigManagerErrorCode <> 0' | "
    "Where-Object { $_.PNPDeviceID -like 'USB\\VID_*' -and -not ($_.CompatibleID -contains '"
    + ADB_CLASS
    + "') } | Select-Object Name,PNPDeviceID,ConfigManagerErrorCode);"
    "ConvertTo-Json -Compress -InputObject $found"
)


@dataclass(frozen=True, slots=True)
class AdbInterface:
    name: str
    device_id: str
    error_code: int  # ConfigManagerErrorCode: 0 работает, 28 драйвер не установлен

    @property
    def working(self) -> bool:
        return self.error_code == 0


def _powershell() -> str:
    root = os.environ.get("SYSTEMROOT", "C:\\Windows")
    path = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(path) if path.is_file() else "powershell"


def parse_interfaces(text: str) -> list[AdbInterface]:
    """JSON от Get-CimInstance: массив, один объект (старый PowerShell) или пусто."""
    text = text.strip()
    if not text:
        return []
    data = json.loads(text)
    items = data if isinstance(data, list) else [data]
    found: list[AdbInterface] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = item.get("ConfigManagerErrorCode")
        found.append(
            AdbInterface(
                name=str(item.get("Name") or "ADB Interface"),
                device_id=str(item.get("PNPDeviceID") or ""),
                error_code=code if isinstance(code, int) else -1,
            )
        )
    return found


def _ask_windows(query: str, executor: Executor) -> list[AdbInterface] | None:
    if sys.platform != "win32":
        return None
    argv = [_powershell(), "-NoProfile", "-NonInteractive", "-Command", query]
    try:
        result = executor(argv, 60)
        if result.returncode != 0:
            return None
        return parse_interfaces(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def adb_interfaces(executor: Executor = subprocess_executor) -> list[AdbInterface] | None:
    """Интерфейсы отладки USB, которые видит Windows. None: не Windows или запрос не удался."""
    return _ask_windows(_QUERY, executor)


def adapter_hint(executor: Executor = subprocess_executor) -> str | None:
    """COM-портов нет: видит ли Windows адаптер вообще. None: не Windows или запрос не удался."""
    broken = _ask_windows(_BROKEN_QUERY, executor)
    if broken is None:
        return None
    if not broken:
        return (
            "Windows не видит на USB ни одного устройства без драйвера, то есть адаптера она не "
            "видит совсем: переткните кабель ELS27, возьмите другой порт USB или другой кабель."
        )
    shown = "; ".join(
        f"{item.device_id.removeprefix(USB_PREFIX)[:17]}, код {item.error_code}"
        for item in broken[:3]
    )
    return (
        f"Windows видит USB-устройство, которое не работает ({shown}): похоже, это ELS27 без "
        "драйвера. Запустите ДРАЙВЕРЫ.cmd и переподключите кабель ELS27. Не помогло: раздайте "
        "ноутбуку интернет с телефона по Wi-Fi, откройте Параметры Windows → Центр обновления → "
        "«Проверить наличие обновлений», подождите 5 минут и переподключите кабель."
    )


def driver_hint(interfaces: list[AdbInterface] | None, driver_dir: Path) -> str | None:
    """Подсказка оператору, если Windows видит машину, а драйвера отладки нет."""
    if not interfaces:
        return None
    broken = [item for item in interfaces if not item.working]
    if not broken:
        return None
    name = broken[0].name
    head = (
        f"Windows видит машину («{name}», код {broken[0].error_code}), но драйвер отладки "
        "USB не установлен, поэтому adb её не видит. "
    )
    if (driver_dir / DRIVER_INF).is_file():
        return head + (
            "Поставьте драйвер Google из папки переноса, это минута:\n"
            "  1. Правой кнопкой по «Пуск» → «Диспетчер устройств».\n"
            f"  2. «Другие устройства» → «{name}» с жёлтым знаком: правой кнопкой → "
            "«Обновить драйвер».\n"
            "  3. «Найти драйверы на этом компьютере» → «Выбрать драйвер из списка доступных "
            "драйверов на компьютере» → «Показать все устройства» → «Далее» → «Установить с "
            "диска…» → «Обзор».\n"
            f"  4. Папка {driver_dir}, файл {DRIVER_INF} → «Открыть» → «ОК».\n"
            "  5. «Android ADB Interface» → «Далее» → на предупреждение «Да».\n"
            "Программа ждёт машину и продолжит сама, кабель не вынимайте."
        )
    return head + (
        f"Драйвера Google в папке переноса нет ({driver_dir}). Подключите ноутбук к интернету: "
        f"в «Диспетчере устройств» правой кнопкой по «{name}» → «Обновить драйвер» → "
        "«Автоматический поиск драйверов». Если Windows не найдёт, нужен Google USB Driver "
        "(developer.android.com/studio/run/win-usb)."
    )


def windows_driver_check(driver_dir: Path, executor: Executor = subprocess_executor) -> str | None:
    """Для CarLink: подсказка про драйвер или None, если драйвер ни при чём."""
    return driver_hint(adb_interfaces(executor), driver_dir)
