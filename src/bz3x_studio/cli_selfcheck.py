"""Кнопка САМОПРОВЕРКА: дома перед выездом, без машины и без интернета, за несколько секунд.

Проверяет то, без чего визит у машины не начнётся: файлы программы, adb, профиль ELS27,
приложения и словари перевода, драйверы, место для журналов, реестр, зарядку. В машину и в
порты ничего не отправляет. Код 0: можно ехать; 2: есть СТОП, что делать, написано рядом.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from bz3x_studio import cli as base
from bz3x_studio import cli_obd
from bz3x_studio.apps.catalog import (
    CatalogError,
    dictionary_sizes,
    load_catalog,
    verify_app_files,
)
from bz3x_studio.apps.secrets import read_token
from bz3x_studio.bundle import Bundle, find_bundle, verify_code
from bz3x_studio.car import windows_drivers
from bz3x_studio.car.connect import (
    CAR_ADB_PORT,
    CarConnectError,
    CarLink,
    foreign_adb,
    only_one_window,
)
from bz3x_studio.car.survey import Verdict
from bz3x_studio.cli_autopilot import LID_WARNING
from bz3x_studio.cli_visit import NO_TRANSLATION
from bz3x_studio.identity import mask_vin
from bz3x_studio.localization.center import hide_protected
from bz3x_studio.obd.profile import ObdProfileError, load_profile
from bz3x_studio.obd.transport import ObdError
from bz3x_studio.paths import UnsafePathError

OK, WARN, STOP = "OK", "ВНИМАНИЕ", "СТОП"
# Документ проекта → его копия в корне папки переноса (scripts/make-transfer.ps1).
PAPERS = {
    "docs/VISIT.txt": "ИНСТРУКЦИЯ-НА-ВИЗИТ.txt",
    "docs/TRANSFER.md": "ПРОЧТИ.txt",
    "CHECKLIST_OPERATOR.md": "ПАМЯТКА-ОПЕРАТОРА.txt",
}

Check = Callable[[Bundle], Iterable[Verdict]]


def _code(bundle: Bundle) -> Iterable[Verdict]:
    if not bundle.code_manifest.is_file():
        yield Verdict(WARN, "Печати папки переноса нет: это папка разработчика.")
        return
    problems = verify_code(bundle)
    if problems:
        yield Verdict(STOP, "Файлы программы не совпадают с печатью: " + "; ".join(problems[:3]))
    else:
        yield Verdict(OK, "Файлы программы целы, печать папки переноса совпала.")


def _papers(bundle: Bundle) -> Iterable[Verdict]:
    """Инструкции и кнопки в корне папки: старая копия повела бы оператора прежним путём."""
    pairs = [(bundle.project / source, bundle.root / name) for source, name in PAPERS.items()]
    launchers = bundle.project / "scripts" / "launchers"
    pairs += [(path, bundle.root / path.name) for path in sorted(launchers.glob("*.c*m*d"))]
    pairs = [(source, copy) for source, copy in pairs if source.is_file()]
    if not pairs:
        return
    stale = [copy.name for source, copy in pairs if _lines(source) != _lines(copy)]
    if stale:
        yield Verdict(
            STOP,
            f"В корне папки старые или пропали: {', '.join(stale)}. Свежие лежат в "
            "bz3x-ru-studio (docs и scripts/launchers): скопируйте папку переноса заново.",
        )
    else:
        yield Verdict(OK, f"Инструкции и кнопки в корне папки свежие ({len(pairs)}).")


def _lines(path: Path) -> list[bytes] | None:
    """Строки без оглядки на CRLF и BOM: копии для Блокнота отличаются только ими."""
    try:
        return path.read_bytes().removeprefix(b"\xef\xbb\xbf").splitlines()
    except OSError:
        return None


def _adb(bundle: Bundle) -> Iterable[Verdict]:
    if not bundle.adb.is_file():
        yield Verdict(STOP, f"Нет adb ({bundle.adb}): скопируйте папку переноса заново.")
        return
    link = CarLink(bundle.adb, port=CAR_ADB_PORT, notify=lambda _text: None)
    try:
        with only_one_window(base._layout().root / "car.lock"):
            link.start()
            try:
                seen = [item.serial for item in link.devices()]
            finally:
                link.stop()
    except CarConnectError as exc:
        yield Verdict(STOP, f"{exc} Если антивирус спрашивает про adb.exe, разрешите его.")
        return
    text = f"adb запускается и отвечает на своём порту {CAR_ADB_PORT}."
    if seen:
        text += f" Сейчас по USB видно: {', '.join(seen)}. У машины телефон отключите."
    yield Verdict(OK, text)
    foreign = foreign_adb()
    if foreign:
        yield Verdict(WARN, foreign)


def _obd(_: Bundle) -> Iterable[Verdict]:
    try:
        loaded = load_profile()
    except ObdProfileError as exc:
        yield Verdict(STOP, f"Профиль ELS27: {exc}")
        return
    steps = loaded.profile.procedures["prepare_usb_service"].steps
    sent = " → ".join(loaded.profile.operation(step).request for step in steps)
    yield Verdict(OK, f"Профиль ELS27 читается, включение USB-отладки: {sent}.")
    try:
        ports = cli_obd.PORTS()
    except (ObdError, OSError) as exc:
        yield Verdict(STOP, f"Последовательные порты не читаются: {exc}")
        return
    if ports:
        yield Verdict(OK, f"Последовательные порты: {', '.join(ports)}.")
    else:
        yield Verdict(
            WARN,
            "Последовательных портов нет: ELS27 сейчас не подключён. Если он будет только у "
            "машины, это нормально. Если он воткнут, ноутбук его не видит: нажмите ДРАЙВЕРЫ.cmd "
            "и смените порт USB.",
        )


def _drivers(bundle: Bundle) -> Iterable[Verdict]:
    if sys.platform != "win32":
        yield Verdict(OK, "Драйверы ELS27 и отладки USB встроены в систему.")
        return
    absent = windows_drivers.absent(bundle.root)
    if absent:
        names = ", ".join(f"{s.package.title} ({', '.join(s.missing_files)})" for s in absent)
        yield Verdict(STOP, f"В папке нет нужных драйверов: {names}. Скопируйте папку заново.")
    waiting = [state.package.title for state in windows_drivers.pending(bundle.root)]
    if waiting:
        yield Verdict(
            WARN,
            f"В Windows не установлено: {', '.join(waiting)}. Нажмите ДРАЙВЕРЫ.cmd сейчас, "
            "интернет не нужен.",
        )
    elif not absent:
        yield Verdict(OK, "Драйверы ELS27 и отладки USB стоят в Windows.")


def _apps(bundle: Bundle) -> Iterable[Verdict]:
    repo = bundle.offline_repo
    try:
        catalog = load_catalog(repo)
    except CatalogError as exc:
        yield Verdict(STOP, f"Каталог приложений: {exc}")
        return
    if not catalog.apps:
        yield Verdict(STOP, f"В каталоге {repo} нет приложений.")
        return
    for app in catalog.apps:
        problems = verify_app_files(repo, app)
        name = f"{app.package} {app.version_name or app.version_code}"
        if problems:
            yield Verdict(STOP, f"{name}: {'; '.join(problems)}")
        else:
            yield Verdict(OK, f"{name}: файл цел, SHA-256 совпала.")
    assistant = catalog.assistant
    if assistant is None:
        yield Verdict(STOP, "В каталоге нет Тоя: перевод экранов и голос не поставятся.")
        return
    screen, meter = dictionary_sizes(repo, assistant).values()
    if screen and meter:
        yield Verdict(OK, f"Словари в APK Тоя: экран {screen} строк, приборка {meter}.")
    else:
        version = assistant.version_name or assistant.version_code
        yield Verdict(STOP, NO_TRANSLATION.format(version=version))


def _config(bundle: Bundle) -> Iterable[Verdict]:
    names = bundle.hide_list()
    protected = [name for name in names if hide_protected(name)]
    text = f"Список скрытия: {len(names)}."
    if not names:
        text = "Список скрытия пуст: программа ничего не скроет, это нормально."
    if protected:
        text += f" Системные из него не трогаются: {', '.join(protected)}."
    yield Verdict(OK, text)
    if read_token() is None:
        yield Verdict(WARN, "Нет config/toy-token.txt: ответы Тоя через интернет не заработают.")
    else:
        yield Verdict(OK, "Ключ облака для Тоя на месте.")


def _laptop(_: Bundle) -> Iterable[Verdict]:
    try:
        layout = base._layout()
        layout.ensure()
        free = shutil.disk_usage(layout.root).free / 1024**3
        with base._open_registry() as registry:
            vehicles = registry.list_vehicles()
    except (OSError, UnsafePathError, sqlite3.Error, ValueError) as exc:
        yield Verdict(STOP, f"Папка данных или реестр не открываются: {exc}")
        return
    yield Verdict(OK, f"Папка данных {layout.root}, свободно {free:.0f} ГиБ.")
    if vehicles:
        masked = ", ".join(mask_vin(vehicle.vin) for vehicle in vehicles)
        yield Verdict(OK, f"Машин в реестре: {len(vehicles)} ({masked}).")
    else:
        yield Verdict(OK, "Реестр пуст: АВТОПИЛОТ сам запишет машину по VIN из ГУ.")
    power = cli_obd.LAPTOP()
    yield Verdict(OK if power.write_allowed else WARN, power.text().capitalize() + ".")
    yield Verdict(OK, LID_WARNING)


CHECKS: tuple[Check, ...] = (_code, _papers, _adb, _obd, _drivers, _apps, _config, _laptop)


def cmd_selfcheck(_: argparse.Namespace) -> int:
    started = time.monotonic()
    bundle = find_bundle()
    base._print(f"Самопроверка без машины. Папка: {bundle.root}")
    counts = {OK: 0, WARN: 0, STOP: 0}
    for check in CHECKS:
        for item in check(bundle):
            counts[item.level] += 1
            base._print(f"  {item.level}: {item.text}")
    base._print()
    spent = time.monotonic() - started
    if counts[STOP]:
        base._print(f"ИТОГ: НЕ ГОТОВО, строк СТОП: {counts[STOP]}. Проверка шла {spent:.0f} с.")
        return 2
    tail = f", замечаний: {counts[WARN]}" if counts[WARN] else ""
    base._print(f"ИТОГ: ноутбук готов к выезду{tail}. Проверка шла {spent:.0f} с.")
    return 0


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    check = sub.add_parser(
        "selfcheck", help="быстрая проверка ноутбука и папки переноса без машины (САМОПРОВЕРКА)"
    )
    check.set_defaults(handler=cmd_selfcheck)
