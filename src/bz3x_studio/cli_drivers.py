"""Кнопка ДРАЙВЕРЫ: драйверы ELS27 и отладки USB ставятся в Windows заранее.

Кабели и интернет не нужны: пакеты лежат в папке переноса (drivers/ и
runtime/windows-x86_64/usb_driver/), pnputil кладёт их в хранилище драйверов Windows.
Без прав администратора программа перезапускает себя через окно Windows «Разрешить
этому приложению вносить изменения?» и ждёт. Итог проверяется по хранилищу драйверов.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from bz3x_studio import cli as base
from bz3x_studio.bundle import Bundle, find_bundle
from bz3x_studio.car import windows_drivers as drivers

# Запас на все пакеты, в том числе на ответ оператора в окне про издателя без WHQL.
ELEVATED_TIMEOUT_S = 1200


def _child_argv(bundle: Bundle, log: Path) -> list[str]:
    boot = bundle.project / "scripts" / "bz3x_boot.py"
    head = [sys.executable, "-I", "-X", "utf8", str(boot)]
    if not bundle.site_dir.is_dir():
        # Окружение разработчика: пакет установлен в venv, папки runtime нет.
        head = [sys.executable, "-X", "utf8", "-m", "bz3x_studio"]
    return [*head, "drivers", "install", "--elevated", "--log", str(log)]


def _print_status(root: Path) -> list[drivers.DriverState]:
    states = drivers.check(root, drivers.store_listing())
    for line in drivers.status_lines(states, root):
        base._print(line)
    return states


def ensure_installed(bundle: Bundle) -> bool:
    """Ставит недостающие драйверы; True, если в папке переноса не осталось неустановленных."""
    root = bundle.root
    if not drivers.pending(root):
        return True
    if drivers.is_admin():
        for line in drivers.install(root, notify=base._print):
            base._print(line)
    else:
        base._print(
            "Windows спросит: «Разрешить этому приложению вносить изменения?». Нажмите «Да»: "
            "драйверы ставятся один раз, кабели и интернет не нужны. Если затем Windows "
            "спросит про программное обеспечение Google LLC, нажмите «Установить»."
        )
        with tempfile.TemporaryDirectory(prefix="bz3x-drivers-") as folder:
            log = Path(folder) / "drivers.log"
            code = drivers.run_elevated(_child_argv(bundle, log), root, ELEVATED_TIMEOUT_S)
            if code is None:
                base._print(
                    "Установка драйверов отменена: в окне Windows нужно нажать «Да». "
                    "Запустите ДРАЙВЕРЫ.cmd ещё раз."
                )
                return False
            if log.is_file():
                for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                    base._print(line)
    left = drivers.pending(root)
    for line in drivers.status_lines(drivers.check(root, drivers.store_listing()), root):
        base._print(line)
    return not left


def cmd_drivers(args: argparse.Namespace) -> int:
    bundle = find_bundle()
    root = bundle.root
    if args.action == "fetch":
        dest = Path(args.dest) if args.dest else root
        try:
            lines = drivers.fetch(dest)
        except (OSError, ValueError) as exc:
            raise base.CliError(f"Драйверы не скачаны: {exc}") from exc
        for line in lines:
            base._print(line)
        return 0
    if sys.platform != "win32":
        base._print(
            "На macOS и Linux драйверы адаптера ELS27 и отладки USB встроены в систему: "
            "ставить нечего."
        )
        return 0
    if drivers.windows_on_arm():
        base._print("СТОП: " + drivers.ARM_LAPTOP)
        return 1
    if args.action == "status":
        states = _print_status(root)
        return 1 if any(state.needs_install for state in states) else 0
    if args.elevated:
        lines = drivers.install(root, notify=base._print)
        if args.log:
            Path(args.log).write_text("\n".join(lines) + "\n", encoding="utf-8")
        for line in lines:
            base._print(line)
        return 1 if drivers.pending(root) else 0
    if not drivers.pending(root):
        base._print("Драйверы из папки переноса уже стоят в Windows:")
        _print_status(root)
        return 0
    base._print("Ставлю драйверы адаптера ELS27 и отладки USB в Windows ...")
    if ensure_installed(bundle):
        base._print(
            "Готово. Когда подключите ELS27 и кабель к ГУ, Windows возьмёт драйверы сама, "
            "интернет не нужен."
        )
        return 0
    base._print("Не все драйверы встали: строки «НЕТ» выше. Запустите ДРАЙВЕРЫ.cmd ещё раз.")
    return 1


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser(
        "drivers", help="драйверы ELS27 и отладки USB в Windows заранее (кнопка ДРАЙВЕРЫ)"
    )
    parser.add_argument("action", choices=["install", "status", "fetch"])
    parser.add_argument("--dest", help="fetch: корень папки переноса (по умолчанию текущая)")
    parser.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--log", help=argparse.SUPPRESS)
    parser.set_defaults(handler=cmd_drivers)
