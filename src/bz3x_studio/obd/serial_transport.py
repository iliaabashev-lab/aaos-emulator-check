"""COM-порт через pyserial 3.5 и поиск ELS27 среди USB-портов.

Единственный модуль программы, который импортирует serial. Bluetooth-порты
(BTHENUM в Windows, rfcomm в Linux) не используются: потери пакетов и задержки
делают служебные процедуры ГУ небезопасными.
"""

from __future__ import annotations

import contextlib
import sys
import time
from dataclasses import dataclass

import serial
from serial.tools import list_ports

from bz3x_studio.obd.transport import ObdError

# FTDI по умолчанию держит байты 16 мс: ответ ISO-TP приходит рывками.
LATENCY_NORMAL_MS = (1, 2)
LATENCY_WARN_ABOVE_MS = 4
# Запись в адаптер: сколько ждать, пока байты уйдут из буфера порта.
WRITE_TIMEOUT_S = 2.0
# Чем порт отвечает на выдернутый кабель: SerialException — это OSError, но в Linux и macOS
# pyserial 3.5 пропускает наружу и голый OSError (in_waiting), и termios.error (скорость, буфер).
_PORT_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError)
if sys.platform != "win32":
    import termios

    _PORT_ERRORS = (*_PORT_ERRORS, termios.error)


@dataclass(frozen=True, slots=True)
class UsbPort:
    device: str
    description: str
    vid: int | None
    pid: int | None
    serial_number: str | None
    manufacturer: str | None


def _is_bluetooth(hwid: str, description: str, device: str) -> bool:
    text = f"{hwid} {description} {device}".upper()
    return "BTHENUM" in text or "BLUETOOTH" in text or "RFCOMM" in text


def usb_ports() -> list[UsbPort]:
    """Физические USB-COM порты (у порта есть VID), без Bluetooth, по имени."""
    found: list[UsbPort] = []
    for port in list_ports.comports():
        hwid = str(port.hwid or "")
        description = str(port.description or "")
        if port.vid is None or _is_bluetooth(hwid, description, str(port.device)):
            continue
        found.append(
            UsbPort(
                device=str(port.device),
                description=description,
                vid=port.vid,
                pid=port.pid,
                serial_number=port.serial_number,
                manufacturer=port.manufacturer,
            )
        )
    return sorted(found, key=lambda item: item.device)


class SerialTransport:
    """Transport поверх serial.Serial: 8N1, без управления потоком."""

    def __init__(self, device: str, baud: int = 115200) -> None:
        try:
            self._port = serial.Serial(
                device, baudrate=baud, timeout=0.1, write_timeout=WRITE_TIMEOUT_S
            )
        except _PORT_ERRORS as exc:
            raise ObdError(f"порт {device} не открылся: {exc}") from exc
        self._device = device

    @property
    def name(self) -> str:
        return self._device

    def set_baudrate(self, baud: int) -> None:
        try:
            self._port.baudrate = baud
        except _PORT_ERRORS as exc:
            raise ObdError(f"{self._device}: скорость {baud} не поставлена: {exc}") from exc

    def write(self, data: bytes) -> None:
        try:
            self._port.write(data)
        except _PORT_ERRORS as exc:
            raise ObdError(f"{self._device}: запись не прошла: {exc}") from exc
        self._drain()

    def _drain(self) -> None:
        """Ждёт, пока байты уйдут в адаптер, не дольше WRITE_TIMEOUT_S.

        serial.flush() ждёт без предела (цикл по out_waiting в Windows, tcdrain в Linux и
        macOS): зависший адаптер остановил бы программу навсегда.
        """
        deadline = time.monotonic() + WRITE_TIMEOUT_S
        while True:
            try:
                waiting = int(self._port.out_waiting)
            except _PORT_ERRORS:
                return  # драйвер не сообщает очередь: запись уже прошла с write_timeout
            if waiting <= 0:
                return
            if time.monotonic() >= deadline:
                raise ObdError(
                    f"{self._device}: адаптер не принимает данные {WRITE_TIMEOUT_S:.0f} с "
                    "(кабель выдернут или адаптер завис)"
                )
            time.sleep(0.005)

    def read(self, size: int, timeout_s: float) -> bytes:
        try:
            self._port.timeout = max(timeout_s, 0.0)
            first = bytes(self._port.read(1))
            if not first:
                return b""
            waiting = min(int(self._port.in_waiting), max(size - 1, 0))
            return first + (bytes(self._port.read(waiting)) if waiting else b"")
        except _PORT_ERRORS as exc:
            raise ObdError(f"{self._device}: чтение не прошло (кабель выдернут?): {exc}") from exc

    def reset_input(self) -> None:
        try:
            self._port.reset_input_buffer()
        except _PORT_ERRORS as exc:
            raise ObdError(f"{self._device}: буфер не очищен: {exc}") from exc

    def close(self) -> None:
        # Кабель могли уже выдернуть: сбой закрытия не заслоняет причину, по которой закрываем.
        with contextlib.suppress(*_PORT_ERRORS):
            self._port.close()


def ftdi_latency_ms(device: str) -> int | None:
    """LatencyTimer драйвера FTDI для порта из реестра Windows; None: не FTDI или не Windows."""
    if sys.platform != "win32":
        return None
    import winreg

    root = r"SYSTEM\CurrentControlSet\Enum\FTDIBUS"
    try:
        bus = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root)
    except OSError:
        return None
    with bus:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(bus, index)
            except OSError:
                return None
            index += 1
            params = f"{root}\\{name}\\0000\\Device Parameters"
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, params) as key:
                    port_name, _ = winreg.QueryValueEx(key, "PortName")
                    if str(port_name).upper() != device.upper():
                        continue
                    latency, _ = winreg.QueryValueEx(key, "LatencyTimer")
                    return int(latency)
            except OSError:
                continue
