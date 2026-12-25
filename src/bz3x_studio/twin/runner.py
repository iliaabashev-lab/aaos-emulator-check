"""Запуск команд на двойнике: свой сервер adb, ожидание загрузки, подготовка, сбор фактов.

adb двойника работает на отдельном порту (5038), чтобы не конфликтовать с adb
Android Studio, программ для телефонов и других сервисов на порту 5037.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.proc import run_bounded
from bz3x_studio.twin.parity import (
    PARITY_PROBES,
    ParityFacts,
    parse_created_user,
    parse_displays,
    parse_int,
    parse_packages,
    parse_user_list,
    parse_wm_density,
    parse_wm_size,
)
from bz3x_studio.twin.profile import TwinProfile

# Команды, которые меняют права adbd или системные разделы. Канал программы
# их не выполняет никогда: так двойник не перестаёт быть похожим на серийную машину.
FORBIDDEN_ADB_COMMANDS = frozenset(
    {
        "root",
        "unroot",
        "remount",
        "disable-verity",
        "enable-verity",
        "reboot-bootloader",
        "sideload",
    }
)
FORBIDDEN_SHELL_HEADS = frozenset({"su", "setenforce", "setprop", "mount", "dd", "reboot"})


class TwinCommandError(RuntimeError):
    """Команда на двойнике завершилась ошибкой."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


Executor = Callable[[Sequence[str], float], CommandResult]


def remote_command(args: Sequence[str]) -> str:
    """Одна строка для оболочки устройства.

    adb shell склеивает аргументы через пробел и теряет кавычки: без экранирования
    `sh -c "dd if=… count=N"` превращается на устройстве в `sh -c dd if=…`.
    """
    return " ".join(shlex.quote(arg) for arg in args)


def _remote_head(command: str) -> str:
    words = command.split(maxsplit=1)
    return words[0].strip("'\"") if words else ""


def subprocess_executor(argv: Sequence[str], timeout: float) -> CommandResult:
    completed = run_bounded(argv, timeout)
    return CommandResult(tuple(argv), completed.returncode, completed.stdout, completed.stderr)


class AdbRunner:
    def __init__(
        self,
        adb: Path,
        *,
        server_port: int,
        serial: str,
        executor: Executor = subprocess_executor,
        harness: bool = False,
    ) -> None:
        self._adb = adb
        self._port = server_port
        self._serial = serial
        self._execute = executor
        self._harness = harness

    def _guard(self, args: Sequence[str]) -> None:
        if not args:
            raise TwinCommandError("пустая команда adb")
        if args[0] in FORBIDDEN_ADB_COMMANDS:
            raise TwinCommandError(f"adb {args[0]} запрещён: он ломает режим Production-Parity")
        if args[0] == "shell" and len(args) > 1 and not self._harness:
            head = _remote_head(args[1])
            if head in FORBIDDEN_SHELL_HEADS:
                raise TwinCommandError(f"команда {head} запрещена для канала программы")

    def execute(self, args: Sequence[str], *, timeout: float = 60) -> CommandResult:
        """Команда adb с кодом возврата и stderr. Запреты канала проверяются всегда."""
        self._guard(args)
        argv = [str(self._adb), "-P", str(self._port), "-s", self._serial, *args]
        return self._execute(argv, timeout)

    def run(self, args: Sequence[str], *, timeout: float = 60, check: bool = True) -> str:
        result = self.execute(args, timeout=timeout)
        if check and result.returncode != 0:
            output = (result.stderr or result.stdout).strip()
            raise TwinCommandError(f"{' '.join(args)}: код {result.returncode}: {output}")
        return result.stdout

    def shell(self, *args: str, timeout: float = 60, check: bool = True) -> str:
        return self.run(["shell", remote_command(args)], timeout=timeout, check=check)

    def start_server(self) -> None:
        """Запускает сервер adb до эмулятора.

        Первый запуск сервера создаёт ключ ~/.android/adbkey, а эмулятор вшивает
        adbkey.pub в user-образ в момент старта. Если ключа ещё нет, user-сборка
        до перезапуска отвечает unauthorized (так завис прогон в CI 06.12.2026).
        """
        argv = [str(self._adb), "-P", str(self._port), "start-server"]
        result = self._execute(argv, 60)
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip()
            raise TwinCommandError(f"сервер adb не запустился: {output}")

    def emu(self, *args: str) -> str:
        return self.run(["emu", *args])

    def wait_for_boot(
        self,
        timeout_s: float = 900,
        poll_s: float = 5,
        *,
        stable: int = 3,
        alive: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Ждёт sys.boot_completed=1 короткими опросами.

        Без `adb wait-for-device`: он висит до конца тайм-аута, даже если эмулятор
        уже упал. alive() сообщает, жив ли процесс эмулятора. AAOS 11 сразу после
        загрузки перезапускает adbd (device offline на пару секунд), поэтому загрузка
        засчитывается после stable ответов «1» подряд.
        """
        deadline = clock() + timeout_s
        last_error = ""
        streak = 0
        while True:
            if alive is not None and not alive():
                raise TwinCommandError("эмулятор завершился, не загрузившись")
            try:
                result = self.execute(
                    ["shell", remote_command(("getprop", "sys.boot_completed"))], timeout=15
                )
            except subprocess.TimeoutExpired:
                result = None
            booted = result is not None and result.returncode == 0 and result.stdout.strip() == "1"
            streak = streak + 1 if booted else 0
            if streak >= stable:
                return
            if result is not None and result.returncode != 0:
                last_error = (result.stderr or result.stdout).strip()
            if clock() >= deadline:
                message = f"двойник не загрузился за {timeout_s:.0f} с"
                if last_error:
                    message += f" (adb: {last_error.splitlines()[0]})"
                if "unauthorized" in last_error:
                    message += ". Двойник не принял ключ adb: twin down, затем снова twin up"
                raise TwinCommandError(message)
            sleep(poll_s)


def provision(runner: AdbRunner, profile: TwinProfile, state_file: Path) -> int:
    """Готовит двойник как серийную машину. Повторный запуск не плодит пользователей."""
    if state_file.is_file():
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        driver_id = int(saved["driver_user_id"])
        users = parse_user_list(runner.shell("pm", "list", "users"))
        if any(user.user_id == driver_id for user in users):
            return driver_id
    for index in range(profile.spare_users_before_driver):
        parse_created_user(runner.shell("pm", "create-user", f"bz3xSpare{index + 1}"))
    driver_id = parse_created_user(runner.shell("pm", "create-user", profile.driver_user_name))
    runner.shell("am", "switch-user", str(driver_id))
    deadline = time.monotonic() + 120
    while parse_int(runner.shell("am", "get-current-user")) != driver_id:
        if time.monotonic() > deadline:
            raise TwinCommandError(f"не удалось переключиться на пользователя {driver_id}")
        time.sleep(3)
    if profile.remove_gms_for_driver:
        installed = parse_packages(runner.shell("pm", "list", "packages", "--user", str(driver_id)))
        for package in profile.gms_packages:
            if package not in installed:
                continue
            # AAOS 11 запрещает удалять GMS у нового пользователя (DELETE_FAILED_USER_RESTRICTED):
            # тогда пакет выключается, а если и это нельзя, остаётся, и это покажет проверка Parity.
            out = runner.shell(
                "pm", "uninstall", "-k", "--user", str(driver_id), package, check=False
            )
            if "Success" not in out:
                runner.shell("pm", "disable-user", "--user", str(driver_id), package, check=False)
    runner.emu("geo", "fix", str(profile.gps_fix_lon), str(profile.gps_fix_lat))
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"driver_user_id": driver_id}) + "\n", encoding="utf-8")
    return driver_id


def collect_parity_facts(runner: AdbRunner) -> ParityFacts:
    def probe(name: str, **subst: str) -> str:
        args = [part.format(**subst) for part in PARITY_PROBES[name]]
        return runner.shell(*args, check=False)

    current_user = parse_int(probe("current_user"))
    return ParityFacts(
        build_type=probe("build_type").strip(),
        debuggable=probe("debuggable").strip(),
        selinux=probe("selinux").strip(),
        shell_uid=parse_int(probe("shell_uid")),
        su_present=bool(probe("su").strip()),
        headless_system_user=probe("headless").strip() == "true",
        current_user=current_user,
        users=tuple(parse_user_list(probe("users"))),
        driver_packages=frozenset(
            parse_packages(probe("driver_packages", driver=str(current_user)))
        ),
        center_size=parse_wm_size(probe("wm_size")),
        center_density=parse_wm_density(probe("wm_density")),
        displays=parse_displays(probe("displays")),
    )
