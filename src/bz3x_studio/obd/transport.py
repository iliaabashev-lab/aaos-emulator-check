"""Канал к адаптеру ELM327/STN: протокол транспорта и обмен командами до приглашения «>».

Прямые вызовы pyserial живут только в serial_transport.py; здесь и выше код работает
с любым Transport, поэтому имитатор FakeELS27 подставляется без COM-порта.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from bz3x_studio.contracts.common import utc_now

PROMPT = b">"
DEFAULT_TIMEOUT_S = 2.0
# Команды, которые пишут в энергонезависимую память адаптера: программа их не шлёт.
_NVM_WRITES = re.compile(r"^(ATPP|STSBR|STSATI|STSDI|STSAVE|STUIL|STUFC|STWBR)", re.IGNORECASE)


class ObdError(RuntimeError):
    """Сбой обмена с адаптером или машиной."""


class NoSerialPorts(ObdError):
    """В системе нет ни одного USB-COM порта: адаптер не подключён или без драйвера."""


class ObdTimeout(ObdError):
    """Адаптер не ответил приглашением «>» за отведённое время; partial: что успело прийти."""

    partial: str = ""


class NvmWriteRefused(ObdError):
    """Команда записала бы настройки в память адаптера."""


@dataclass(frozen=True, slots=True)
class WireRecord:
    """Одна команда адаптеру (TX) и ответ (RX). at: время отправки (UTC), ms: сколько ждали.

    Пустой tx: строки, которые адаптер печатает сам (мониторинг шины и его остановка).
    """

    at: str
    tx: str
    rx: str
    ms: int
    error: str | None = None


class Transport(Protocol):
    """Последовательный порт: запись, чтение с таймаутом, смена скорости."""

    @property
    def name(self) -> str: ...

    def set_baudrate(self, baud: int) -> None: ...

    def write(self, data: bytes) -> None: ...

    def read(self, size: int, timeout_s: float) -> bytes: ...

    def reset_input(self) -> None: ...

    def close(self) -> None: ...


class ElmLink:
    """Команда адаптеру и ответ до «>». Эхо и пустые строки убираются."""

    def __init__(
        self,
        transport: Transport,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        on_exchange: Callable[[WireRecord], None] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.transport = transport
        self._monotonic = monotonic
        self._on_exchange = on_exchange
        self._clock = clock
        # Прошлая команда не уложилась в срок: её ответ может прийти позже.
        self._late = False

    def _record(
        self, sent: tuple[str, float], tx: str, rx: str, error: ObdError | None = None
    ) -> None:
        if self._on_exchange is None:
            return
        at, begin = sent
        ms = int((self._monotonic() - begin) * 1000)
        self._on_exchange(WireRecord(at, tx, rx, ms, str(error) if error else None))

    def _now(self) -> tuple[str, float]:
        return self._clock().isoformat(timespec="milliseconds"), self._monotonic()

    def _read_until_prompt(self, timeout_s: float, shown: str) -> str:
        deadline = self._monotonic() + timeout_s
        buffer = bytearray()
        while PROMPT not in buffer:
            left = deadline - self._monotonic()
            if left <= 0:
                error = ObdTimeout(f"{shown}: адаптер не ответил за {timeout_s:.1f} с")
                error.partial = buffer.decode("ascii", errors="replace")
                raise error
            buffer += self.transport.read(256, min(left, 0.2))
        text = buffer[: buffer.index(PROMPT)].decode("ascii", errors="replace")
        return text

    def command(self, command: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
        """Ответ адаптера без эха и приглашения; строки через \\n."""
        if _NVM_WRITES.match(command.replace(" ", "")):
            raise NvmWriteRefused(f"{command}: запись в память адаптера запрещена программой")
        sent = self._now()
        try:
            if self._late:
                # Поздний ответ на прошлую команду нельзя принять за ответ на эту.
                self.transport.reset_input()
                self._late = False
            self.transport.write(command.encode("ascii") + b"\r")
            raw = self._read_until_prompt(timeout_s, command)
        except ObdError as exc:
            self._late = True
            self._record(sent, command, getattr(exc, "partial", ""), exc)
            raise
        lines = [line.strip() for line in re.split(r"[\r\n]+", raw)]
        compact = command.replace(" ", "").upper()
        lines = [line for line in lines if line and line.replace(" ", "").upper() != compact]
        answer = "\n".join(lines)
        self._record(sent, command, answer)
        return answer

    def start_raw(self, command: str) -> None:
        """Команда без ожидания «>»: мониторинг шины (ATMA, STM) печатает строки до остановки."""
        sent = self._now()
        try:
            self.transport.write(command.encode("ascii") + b"\r")
        except ObdError as exc:
            self._record(sent, command, "", exc)
            raise
        self._record(sent, command, "(мониторинг)")

    def read_lines(self, timeout_s: float) -> list[str]:
        """Строки, пришедшие за timeout_s, без ожидания приглашения."""
        sent = self._now()
        try:
            data = self.transport.read(4096, timeout_s)
        except ObdError as exc:
            self._record(sent, "", "", exc)
            raise
        text = data.decode("ascii", errors="replace")
        lines = [line.strip() for line in re.split(r"[\r\n>]+", text) if line.strip()]
        if lines:
            self._record(sent, "", "\n".join(lines))
        return lines

    def stop_raw(self, timeout_s: float = DEFAULT_TIMEOUT_S) -> str:
        """Любой символ останавливает мониторинг; адаптер печатает STOPPED и «>»."""
        sent = self._now()
        try:
            self.transport.write(b"\r")
            text = self._read_until_prompt(timeout_s, "остановка мониторинга")
        except ObdError as exc:
            self._late = True
            self._record(sent, "", getattr(exc, "partial", ""), exc)
            raise
        self._record(sent, "", text.strip())
        self.transport.reset_input()
        return text
