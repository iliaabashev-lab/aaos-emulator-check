"""Консоль: выделение мышью (QuickEdit) не останавливает программу, лишний Enter не отвечает.

В окне cmd щелчок мышью начинает выделение текста, и пока оно не снято, любой вывод
программы ждёт: визит замирает посреди работы с машиной до нажатия клавиши. Режим
снимается только для окна этой программы и только на время её работы; ввод с
клавиатуры (Enter для повтора) работает как прежде.

Нажатое, пока шла долгая команда, лежит в очереди консоли и ответило бы на следующий вопрос
(«нет» на запись, «прошёл все экраны»). Перед вопросом очередь очищается.
"""

from __future__ import annotations

import contextlib
import ctypes
import sys

ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080
STD_INPUT_HANDLE = -10


def without_quick_edit(mode: int) -> int:
    """Режим ввода консоли без QuickEdit; ENABLE_EXTENDED_FLAGS нужен, чтобы снятие сработало."""
    return (mode | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE & 0xFFFFFFFF


def flush_input() -> None:
    """Забыть клавиши, нажатые до вопроса. Ввод не из окна: ничего не делать."""
    if not sys.stdin.isatty():
        return
    if sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
        return
    import termios

    with contextlib.suppress(termios.error, OSError, ValueError):
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


def disable_quick_edit() -> bool:
    """True: QuickEdit был включён и снят. Ввод не из консоли или не Windows: False."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.SetConsoleMode.restype = wintypes.BOOL
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    handle = kernel32.GetStdHandle(STD_INPUT_HANDLE & 0xFFFFFFFF)
    mode = wintypes.DWORD()
    if not handle or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    if not mode.value & ENABLE_QUICK_EDIT_MODE:
        return False
    return bool(kernel32.SetConsoleMode(handle, without_quick_edit(mode.value)))
