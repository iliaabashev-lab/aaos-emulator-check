"""Автопилот ELS27: одна кнопка от адаптера в разъёме OBD до закрытого визита.

Порядок:
1. ноутбук: заряд от 50 % или сеть, запрет сна на всё время; каталог и список скрытия;
   драйверы ELS27 и отладки USB из папки переноса, если их ещё нет в Windows (кнопка ДРАЙВЕРЫ);
2. ELS27: порт, скорость, STN, кабель 40 запросами, ATRV и зона, шина HS-CAN → MS-CAN;
3. ГУ: VIN (22F190), серийник MCU (22F18C), снимок кодов (1902FF);
4. adb: если ГУ уже видно по USB (серийник этой машины или устройство с признаком
   автомобиля), процедура не шлётся; иначе USB-отладка служебной процедурой ГУ
   (1003 → ATAT0 + ATSTFF → 3101FF01). Отказ доступа: без повторов, 1001, отчёт
   obd_probe_report.json; запасной путь только отладка по Wi-Fi (--adb-address);
5. ожидание adb до --wait секунд с подсказками по состоянию и драйверу, привязка к
   серийнику adb этой машины, тест кабеля 1 МБ: push → pull → SHA-256;
6. визит кнопки 3 (гость на экране → профиль водителя, Фаза 0, аудит, FACTORY_ORIGINAL,
   модули, перезагрузка, 5 проверок, автооткат), с ATRV вместо мультиметра и жёсткой
   остановкой при VIN CAN ≠ VIN Android;
7. коды «до/после», стирание 14FFFFFF только с --clear-dtc, по --hard-reset перезапуск ГУ.

Всё, что оператор может устранить у машины (адаптер не найден или занят, нет READY или P,
NRC 0x22, нет драйвера USB, не нажато «Разрешить», лишний телефон, плохой кабель, гость
без доступа к профилю водителя), не обрывает работу: программа пишет, что сделать, и ждёт
Enter для повтора. --non-interactive (тесты, CI) вместо ожидания завершает с кодом 2.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from bz3x_studio import cli as base
from bz3x_studio import cli_drivers, cli_obd, cli_visit
from bz3x_studio.apps.catalog import CatalogError, load_catalog
from bz3x_studio.bundle import Bundle, find_bundle
from bz3x_studio.car import usb_driver, windows_drivers
from bz3x_studio.car.connect import CAR_ADB_PORT, OTHER_WINDOW, CarConnectError, CarLink
from bz3x_studio.car.phase0 import Probe, capabilities
from bz3x_studio.identity import mask_vin, normalize_vin
from bz3x_studio.introspector.profile_builder import CYRILLIC_IME_PACKAGES
from bz3x_studio.localization.center import hide_protected
from bz3x_studio.obd import power
from bz3x_studio.obd.dtc import Dtc, diff
from bz3x_studio.obd.session import (
    ObdSession,
    ProcedureResult,
    clear_dtcs,
    probe_report,
    read_dtcs,
    remeasure_voltage,
    run_procedure,
    write_probe_report,
)
from bz3x_studio.obd.transport import NoSerialPorts, ObdError
from bz3x_studio.orchestrator.actions import (
    TMP_DIR,
    ActionError,
    Device,
    DeviceLost,
    push_checked,
    run_checked,
)
from bz3x_studio.orchestrator.executor import ExecutionError
from bz3x_studio.orchestrator.report import VisitReport
from bz3x_studio.orchestrator.visit import Rebootable, send_reboot, wait_for_link
from bz3x_studio.registry import Vehicle
from bz3x_studio.twin.runner import AdbRunner, CommandResult, TwinCommandError

DEFAULT_MODEL = "Toyota bZ3X"
CABLE_TEST_BYTES = 1024**2
CABLE_TEST_REMOTE = f"{TMP_DIR}/cable-test.bin"
# Сколько ждать магнитолу по кабелю после последней перезагрузки: adbd поднимается за 30-60 с.
USB_CLOSE_WAIT_S = 150.0
CLOSE_USB_QUESTION = (
    "Пока магнитола на связи, проверьте её экран (пункт 4 инструкции): язык русский, Той "
    "отвечает. Перезагрузить магнитолу последний раз, чтобы разъём USB снова работал для "
    "телефона?"
)
CLOSE_USB_AFTER_UNDO = (
    "Перезагрузить магнитолу последний раз, чтобы разъём USB снова работал для телефона?"
)
LID_WARNING = (
    "Не закрывайте крышку ноутбука до строки ИТОГ: закрытая крышка усыпляет Windows, "
    "даже когда программа запретила сон."
)
USB_STAYS_OPEN = (
    "Служебный режим USB магнитолы включён до её перезагрузки: телефон в этом разъёме может "
    "не заряжаться. Перезагрузите магнитолу (АВТОПИЛОТ-ELS27 ещё раз или заглушить машину)."
)
ASSISTANT_REPORT = "assistant-report.txt"
ASSISTANT_TIMEOUT_S = 180.0
_VOICE = (
    "voice|speech|asr|vui|assist|iflytek|aispeech|txz|cerence|nuance|bear|xiaoxiong|xiaobai|"
    "semantic|nlu"
)
# То же, что читает 4-АССИСТЕНТ.cmd: штатный ассистент машины, только чтение.
ASSISTANT_SNAPSHOT: tuple[tuple[str, str], ...] = (
    (
        "voice packages",
        f"pm list packages -f 2>&1 | grep -i -E '{_VOICE}|baidu|tencent'",
    ),
    (
        "assistant settings",
        "settings get secure voice_interaction_service; settings get secure assistant; "
        "settings get secure voice_recognition_service; "
        "cmd role get-role-holders android.app.role.ASSISTANT",
    ),
    (
        "packages in detail",
        f"for p in $(pm list packages 2>/dev/null | cut -d: -f2 | grep -i -E '{_VOICE}'); "
        'do echo "##### $p"; dumpsys package $p 2>&1 | head -n 600; done',
    ),
    (
        "running voice services",
        "dumpsys activity services 2>&1 | grep -i -E "
        "'ServiceRecord.*(voice|speech|asr|vui|assist|iflytek|aispeech|txz|bear)'",
    ),
)


@runtime_checkable
class Pullable(Protocol):
    def pull(self, remote: str, local: Path, timeout_s: float) -> CommandResult: ...


AUTOMOTIVE_FEATURE = "android.hardware.type.automotive"


def _adb_visible(args: argparse.Namespace, bound: str | None, vin: str) -> bool:
    """ГУ этой машины уже видно по adb (отладка включена раньше): процедура не нужна.

    Телефон оператора на зарядке от ноутбука тоже виден по adb; за ГУ он не принимается:
    нужен серийник этой машины из реестра или, при первом визите, признак автомобиля
    (android.hardware.type.automotive) либо VIN Android, равный VIN по CAN.
    """
    adb = base._bundle_adb()
    link = CarLink(adb, port=args.adb_port, notify=lambda _text: None)
    link.start()
    try:
        ready = [d.serial for d in link.devices() if d.state == "device" and not d.is_emulator]
        if bound is not None:
            return bound in ready or any(link.unit_serial(serial) == bound for serial in ready)
        for serial in ready:
            runner = AdbRunner(adb, server_port=args.adb_port, serial=serial)
            try:
                features = runner.shell("pm", "list", "features", timeout=20, check=False)
                prop_vin = runner.shell(
                    "getprop", "persist.sys.vehicle.vin", timeout=20, check=False
                )
            except (TwinCommandError, subprocess.TimeoutExpired):
                continue
            if AUTOMOTIVE_FEATURE in features or prop_vin.strip().upper() == vin:
                return True
        return False
    finally:
        link.stop()


ADB_VISIBLE: Callable[[argparse.Namespace, str | None, str], bool] = _adb_visible


def _adb_states(args: argparse.Namespace) -> dict[str, str]:
    """Серийник → состояние adb (device, unauthorized, offline) для всех USB-устройств."""
    link = CarLink(base._bundle_adb(), port=args.adb_port, notify=lambda _text: None)
    link.start()
    try:
        return {item.serial: item.state for item in link.devices() if not item.is_emulator}
    finally:
        link.stop()


ADB_STATES: Callable[[argparse.Namespace], dict[str, str]] = _adb_states
PROMPT: Callable[[str], str] = base.ask


def _stdin_tty() -> bool:
    return sys.stdin.isatty()


STDIN_TTY: Callable[[], bool] = _stdin_tty
DRIVER_INF = Path("runtime") / "windows-x86_64" / "usb_driver" / "android_winusb.inf"
DRIVERS_PENDING: Callable[[Path], list[windows_drivers.DriverState]] = windows_drivers.pending
DRIVERS_INSTALL: Callable[[Bundle], bool] = cli_drivers.ensure_installed
ADAPTER_HINT: Callable[[], str | None] = usb_driver.adapter_hint
ADVICE_ADAPTER = (
    "Проверьте ELS27: вставлен в разъём OBD до упора, кабель адаптера в USB ноутбука, "
    "READY включён. Если на адаптере есть тумблер HS/MS, поставьте HS. "
    "Закройте программы, которые держат COM-порт (Car Scanner, ELM-утилиты, "
    "другое окно автопилота). Если в Диспетчере устройств нет «USB Serial Port (COMn)», "
    "закройте окно, запустите ДРАЙВЕРЫ.cmd из папки переноса (интернет не нужен) и "
    "переподключите кабель ELS27. Если ELS27 так и не заработает, визит можно сделать без "
    "него: раздел «ЕСЛИ ELS27 НЕ ЗАРАБОТАЛ» инструкции."
)
ADVICE_READY = (
    "Включите READY: нога на тормозе, кнопка START, на приборке READY. Селектор в P, "
    "стояночный тормоз затянут, двери закрыты."
)
ADVICE_UNDO = (
    "Нажмите Enter: программа повторит шаг, который не вернулся. Если не выйдет и со второго "
    "раза, введите q и запустите ОТКАТ: он вернёт всё остальное, включая язык."
)
# Ответы ГУ, после которых служебная процедура больше не отправляется.
DENIED = frozenset({"refused", "unsupported"})
ADVICE_VIN = "Нажмите Enter и введите VIN: он в СТС и на табличке под лобовым стеклом."
ADVICE_MENU = (
    "Включите «Отладку по USB» в меню ГУ (Параметры разработчика), проверьте кабель USB и нажмите "
    "Enter: служебная процедура больше не отправляется, программа только поищет ГУ по кабелю."
)
ADVICE_SLOW = (
    "Подождите минуту: магнитола могла задуматься (обновляет приложения после включения). "
    "Проверьте, что экран магнитолы работает и кабель USB к ней на месте, и нажмите Enter: "
    "программа продолжит с того же места, записанное не пропадёт."
)


class _Retry(Exception):
    """Оператор устранил причину у машины и нажал Enter: шаг повторяется."""


def _interactive(args: argparse.Namespace) -> bool:
    return not getattr(args, "non_interactive", False) and STDIN_TTY()


def again(args: argparse.Namespace, problem: str, advice: str) -> bool:
    """Проблема и что сделать; True, если оператор нажал Enter для повтора."""
    base._print(f"СТОП: {problem}")
    base._print(f"Что сделать: {advice}")
    if not _interactive(args):
        return False
    try:
        answer = PROMPT("Исправьте и нажмите Enter для повтора (q и Enter: выход): ")
    except EOFError:
        return False
    return answer.strip().lower() not in {"q", "й", "выход", "exit"}


def adb_advice(problem: str) -> str:
    """Совет по сбою подключения adb: лишнее устройство, «Разрешить», драйвер, кабель."""
    if "ещё загружается" in problem:
        return ADVICE_SLOW
    if OTHER_WINDOW in problem:
        return "Закройте другое окно программы и нажмите Enter."
    if "adb не запус" in problem:
        return (
            "Если антивирус спрашивает про adb.exe, разрешите его. Потом нажмите Enter: "
            "программа запустит adb снова."
        )
    if "несколько устройств" in problem or "другое устройство" in problem:
        return (
            "Отключите от ноутбука телефон и другие устройства Android: остаётся только "
            "кабель USB к ГУ."
        )
    if "не разрешила отладку" in problem or "Разрешить" in problem:
        return (
            "На экране ГУ в окне «Разрешить отладку?» отметьте «Всегда разрешать с этого "
            "компьютера» и нажмите «Разрешить»."
        )
    if "драйвер" in problem.lower():
        driver = find_bundle().root / DRIVER_INF
        return (
            "Диспетчер устройств → устройство ГУ с жёлтым знаком → «Обновить драйвер» → «Найти "
            "драйверы на этом компьютере» → «Выбрать драйвер из списка» → «Показать все "
            f"устройства» → «Установить с диска» → файл {driver} → «Android ADB Interface» → "
            "«Да». Кабель не вынимайте."
        )
    return (
        "Проверьте кабель USB в разъёме ГУ: нужен кабель с передачей данных, не только для "
        "зарядки; попробуйте другой разъём USB ноутбука и другой разъём USB в машине (данные "
        "обычно идут только через один, у экрана или в центральной консоли); для разъёма "
        "USB-A в машине нужен кабель USB-A — USB-A. Пока программа ждёт ГУ, она сама "
        "проверяет драйвер отладки USB и пишет по шагам, что нажать."
    )


def drivers_before_car(args: argparse.Namespace) -> None:
    """Драйверы ELS27 и отладки USB из папки переноса, если Windows их ещё не знает."""
    if windows_drivers.windows_on_arm():
        base._print("ВНИМАНИЕ: " + windows_drivers.ARM_LAPTOP)
        return
    bundle = find_bundle()
    todo = DRIVERS_PENDING(bundle.root)
    if not todo:
        return
    names = ", ".join(state.package.title for state in todo)
    if not _interactive(args):
        base._print(
            f"ВНИМАНИЕ: в Windows не установлены драйверы ({names}): запустите ДРАЙВЕРЫ.cmd."
        )
        return
    base._print(f"В Windows нет драйверов ({names}): ставлю их из папки переноса.")
    if not DRIVERS_INSTALL(bundle):
        base._print("ВНИМАНИЕ: драйверы не встали. Если ELS27 не найдётся, запустите ДРАЙВЕРЫ.cmd.")


def preflight(args: argparse.Namespace) -> list[str]:
    """Предупреждения до работы: каталог (навигатор, музыка, клавиатура) и список скрытия.

    Кнопке ОТКАТ они не нужны: она не ставит и не скрывает, а возвращает записанное.
    """
    if getattr(args, "undo", False):
        return []
    warnings: list[str] = []
    repo = cli_visit._repo(args)
    try:
        catalog = load_catalog(repo)
    except CatalogError as exc:
        return [f"каталог приложений не читается: {exc}"]
    warnings += cli_visit.asset_check(repo, catalog)[0]
    if not any(app.package in CYRILLIC_IME_PACKAGES for app in catalog.apps):
        warnings.append(
            "В каталоге нет клавиатуры с кириллицей: если на машине её нет, ввод по-русски "
            "будет недоступен (аудит Фазы 0 покажет, что стоит на машине)."
        )
    names = find_bundle().hide_list()
    if not names:
        warnings.append(
            "config/hide-packages.txt пуст или его нет: модуль 1 ничего не скроет у водителя."
        )
    protected = [name for name in names if hide_protected(name)]
    if protected:
        warnings.append(
            "Из списка скрытия исключены системные пакеты (их скрытие ломает машину): "
            + ", ".join(protected)
        )
    return warnings


def _vehicle_for(vin: str) -> tuple[Vehicle, bool]:
    """Машина по VIN из CAN; новой записи реестра даётся модель профиля ELS27."""
    with base._open_registry() as registry:
        for vehicle in registry.list_vehicles():
            if vehicle.vin == vin:
                return vehicle, False
        return registry.register_vehicle(vin, model_name=DEFAULT_MODEL), True


def _vin_from_papers(args: argparse.Namespace) -> str | None:
    """ГУ ответило, но VIN не отдало: единственная машина реестра или номер с документов."""
    with base._open_registry() as registry:
        vehicles = registry.list_vehicles()
    if len(vehicles) == 1:
        base._print(f"VIN по CAN не прочитан, машина из реестра: {mask_vin(vehicles[0].vin)}.")
        return vehicles[0].vin
    if not _interactive(args):
        return None
    answer = PROMPT("ГУ не отдало VIN. Введите VIN из документов (17 знаков) и нажмите Enter: ")
    try:
        return normalize_vin(answer)
    except ValueError as exc:
        base._print(str(exc))
        return None


def cable_test(device: Device) -> str:
    """1 МБ случайных байт: push → pull → SHA-256. Временный файл убирается в finally."""
    if not isinstance(device, Pullable):
        raise ActionError("канал не умеет забирать файлы (pull): тест кабеля невозможен")
    data = os.urandom(CABLE_TEST_BYTES)
    expected = hashlib.sha256(data).hexdigest()
    with tempfile.TemporaryDirectory(prefix="bz3x-cable-") as folder:
        local = Path(folder) / "cable-test.bin"
        local.write_bytes(data)
        back = Path(folder) / "back"
        back.mkdir()
        failed = True
        try:
            run_checked(device, "mkdir", "-p", TMP_DIR)
            push_checked(device, local, CABLE_TEST_REMOTE)
            try:
                result = device.pull(CABLE_TEST_REMOTE, back, 120.0)
            except subprocess.TimeoutExpired as exc:
                raise ActionError(f"тест кабеля: pull не ответил за {exc.timeout:.0f} с") from exc
            if result.returncode != 0:
                raise ActionError(f"тест кабеля: pull: {result.stderr.strip() or result.stdout}")
            got = back / "cable-test.bin"
            actual = hashlib.sha256(got.read_bytes()).hexdigest() if got.is_file() else "нет файла"
            failed = False
        finally:
            try:
                run_checked(device, "rm", "-f", CABLE_TEST_REMOTE)
            except ActionError:
                # Сбой уборки виден, если тест прошёл; при сбое теста главная причина та.
                if not failed:
                    raise
    if actual != expected:
        raise ActionError(
            "тест кабеля: 1 МБ вернулся с другой суммой SHA-256. Замените кабель USB или "
            "порт ноутбука: при записи такой кабель портит файлы."
        )
    return "Кабель USB: 1 МБ туда и обратно, SHA-256 совпала."


@dataclass
class AutopilotHooks:
    args: argparse.Namespace
    session: ObdSession
    vin: str
    mcu_serial: str | None
    dtc_before: tuple[Dtc, ...] | None
    warnings: list[str]
    usb_procedure: ProcedureResult | None
    bound_serial: str | None
    lines: list[str] = field(default_factory=list)
    report: VisitReport | None = None
    # Отказ ГУ в служебной процедуре (NRC 0x33/35/36/37): больше её в этом запуске не слать.
    refused: str | None = None
    # Служебный режим USB включила эта программа: в конце его закрывает перезагрузка.
    opened_usb: bool = False
    # Серийник ГУ, которое в этом запуске уже подтвердило свой VIN (первый визит).
    seen_serial: str | None = None
    _base_warnings: list[str] | None = None

    def reset(self) -> None:
        """Новая попытка визита после Enter: строки и предупреждения прошлой не тянутся."""
        if self._base_warnings is None:
            self._base_warnings = list(self.warnings)
        self.warnings = list(self._base_warnings)
        self.lines = []
        self.report = None

    def on_connected(self, context: cli_visit._Context) -> str | None:
        self.report = context.report
        if self.bound_serial:
            self.seen_serial = context.serial
            self.lines.append(f"adb: ГУ {context.serial}, серийник из реестра этой машины.")
        else:
            self.lines.append(
                f"adb: ГУ {context.serial}; серийник впервые запишется за машиной после Фазы 0."
            )
        try:
            self.lines.append(cable_test(context.device))
        except ActionError as exc:
            context.report.retry = (
                "Замените кабель USB к ГУ (короткий, с передачей данных) или порт ноутбука: "
                "лучше порт на корпусе, без разветвителя."
            )
            return str(exc)
        return None

    def _vin_source(self) -> str:
        return "по CAN" if self.session.vin else "из документов"

    def check_vin(self, probes: dict[str, Probe], context: cli_visit._Context) -> str | None:
        props = capabilities(probes).props
        android = {
            "VHAL": base._vhal_vin(probes),
            "persist.sys.vehicle.vin": props.get("persist.sys.vehicle.vin", "").strip().upper()
            or None,
        }
        known = {source: value for source, value in android.items() if value}
        for source, value in known.items():
            if value != self.vin:
                return (
                    f"VIN {self._vin_source()} ({mask_vin(self.vin)}) не совпал с VIN Android "
                    f"из {source} "
                    f"({mask_vin(value) if len(value) == 17 else value}). Адаптер и кабель USB "
                    "подключены к разным машинам или ГУ переставлено: работа остановлена."
                )
        if known:
            self.seen_serial = context.serial
            self.lines.append(
                f"VIN {self._vin_source()} совпал с "
                f"Android ({', '.join(known)}): {mask_vin(self.vin)}."
            )
        else:
            context.report.warnings.append(
                f"Android не сообщил VIN: сверка с VIN {self._vin_source()} не выполнена."
            )
        return None

    def restore_link(self, context: cli_visit._Context) -> str | None:
        problem = self.reenable_usb(context.serial)
        if problem is None:
            self.lines.append("После перезагрузки USB-отладка включена снова через ELS27.")
        return problem

    def reenable_usb(self, serial: str | None) -> str | None:
        """adb ГУ пропал: снова включить служебный режим USB через ELS27; текст: неудача.

        Режим USB от процедуры не постоянный: его закрывает перезагрузка ГУ, в том числе
        когда процедуру отправило прошлое нажатие кнопки. Процедура не шлётся, если ГУ уже
        видно (ждёт «Разрешить» или уже подключено), если adb идёт по Wi-Fi и если ГУ
        в этом запуске уже отказало в доступе: повтор только продлил бы блокировку ЭБУ.
        """
        if self.args.adb_address:
            return "adb идёт по Wi-Fi (--adb-address): служебный режим USB его не вернёт"
        if self.refused is not None:
            return f"ГУ уже отказало в служебной процедуре: {self.refused}"
        if serial is not None:
            state = ADB_STATES(self.args).get(serial)
            if state == "device":
                return None
            if state == "unauthorized":
                return (
                    "ГУ видно по USB, но отладка не разрешена: на экране ГУ отметьте «Всегда "
                    "разрешать» и нажмите «Разрешить»"
                )
        try:
            voltage = remeasure_voltage(self.session)
        except ObdError as exc:
            return f"ATRV не прочитан, служебная процедура не отправлена: {exc}"
        if not voltage.write_allowed:
            return voltage.text()
        procedure = run_procedure(
            self.session, "prepare_usb_service", dry_run=False, sleep=base.SLEEP, notify=base._print
        )
        if procedure.outcome == "refused":
            self.refused = procedure.message
        if procedure.outcome == "ok":
            self.opened_usb = True
            return None
        return procedure.message

    def after_visit(self, context: cli_visit._Context) -> None:
        report = context.report
        self.report = report
        session = self.session
        after: tuple[Dtc, ...] | None = None
        cleared = False
        reset: ProcedureResult | None = None
        try:
            after = read_dtcs(session)
        except ObdError as exc:
            self.warnings.append(f"коды после визита не прочитаны: {exc}")
        if after and self.args.clear_dtc and not self.args.dry_run:
            try:
                clear_dtcs(session)
                after = read_dtcs(session)
                cleared = True
            except ObdError as exc:
                self.warnings.append(f"коды не стёрты: {exc}")
        if self.args.hard_reset and not self.args.dry_run:
            reset = run_procedure(
                session, "ecu_hard_reset", dry_run=False, sleep=base.SLEEP, notify=base._print
            )
        directory = report.directory or context.directory
        data = probe_report(
            session,
            mcu_serial=self.mcu_serial,
            dtc_before=self.dtc_before or (),
            procedure=self.usb_procedure,
        )
        data["dtc_after"] = [item.description for item in after or ()]
        data["dtc_cleared"] = cleared
        data["hard_reset"] = reset.to_json() if reset else None
        path = write_probe_report(directory, data)
        info = session.info
        lines = [
            f"Адаптер {info.identity}"
            + (f" ({info.stn_identity})" if info.is_stn else "")
            + f", {info.port}, {info.baud} бод.",
            session.voltage.text(),
            f"Шина: {session.loaded.profile.buses[session.bus].title}.",
            *self.lines,
        ]
        if self.mcu_serial:
            lines.append(f"Серийник MCU ГУ: {self.mcu_serial}.")
        if self.usb_procedure is not None:
            lines.append(f"USB-отладка: {self.usb_procedure.message}.")
        if self.dtc_before is not None and after is not None:
            lines += [f"Коды ГУ: {line}" for line in diff(self.dtc_before, after).lines()]
        if cleared:
            lines.append("Коды ГУ стёрты (14FFFFFF) по ключу --clear-dtc.")
        elif after:
            lines.append("Коды не стирались: стирание только с ключом --clear-dtc.")
        if reset is not None:
            lines.append(f"Перезапуск ГУ по CAN: {reset.message}.")
        lines.append(f"Файл: {path.name} в папке отчёта.")
        if reset is None:
            try:
                lines += self.close_usb(context, directory)
            # Визит уже закончен и записан: любой сбой здесь только предупреждение.
            except Exception as exc:
                self.warnings.append(f"последний шаг (закрыть режим USB) не выполнен: {exc}")
        report.sections.insert(0, ("Диагностика ELS27", lines))
        report.warnings += self.warnings

    def close_usb(self, context: cli_visit._Context, directory: Path) -> list[str]:
        """Последняя перезагрузка закрывает служебный режим USB, открытый этой программой.

        Пока режим открыт, разъём магнитолы работает как разъём телефона: телефон владельца
        в нём не заряжается, флешка не читается. Перед перезагрузкой снимается отчёт
        о штатном ассистенте (то же, что кнопка 4): после закрытия режима ей не связаться
        с магнитолой. Остановка, после которой оператор нажмёт Enter, режим не закрывает.
        Визит, откаченный целиком, закончен: режим закрывается и тогда.
        """
        undone = context.report.undone
        paused = context.report.stop is not None and not undone
        if not self.opened_usb or self.args.dry_run or paused:
            return []
        undo = undone or bool(getattr(self.args, "undo", False))
        lines = [] if undo else [self.assistant_snapshot(context, directory)]
        device = context.device
        asked = self.args.yes or _interactive(self.args)
        if self.args.no_reboot or not isinstance(device, Rebootable) or not asked:
            self.warnings.append(USB_STAYS_OPEN)
            return lines
        base._print()
        question = CLOSE_USB_AFTER_UNDO if undo else CLOSE_USB_QUESTION
        if not base._confirm(question, assume_yes=self.args.yes):
            self.warnings.append(USB_STAYS_OPEN)
            return lines
        base._print("Перезагружаю магнитолу последний раз: закрываю служебный режим USB ...")
        try:
            send_reboot(device)
            back = wait_for_link(device, USB_CLOSE_WAIT_S)
        except ActionError as exc:
            self.warnings.append(f"последняя перезагрузка магнитолы не прошла: {exc}")
            return lines
        if back.returncode == 0:
            self.warnings.append(
                "После последней перезагрузки магнитола снова видна по кабелю: отладка USB "
                "у неё включена постоянно. Если телефон в этом разъёме не заряжается, "
                "выключите «Отладку по USB» в Параметрах разработчика магнитолы."
            )
        else:
            lines.append(
                f"Магнитола перезагружена последний раз и за {USB_CLOSE_WAIT_S:.0f} с не "
                "появилась по кабелю: служебный режим USB закрыт, разъём снова для телефона."
            )
        lines.append(
            "После загрузки магнитола открывает тот профиль, что и после каждого включения "
            "машины. Если на экране гость, войдите в профиль водителя: русский язык и Той там."
        )
        return lines

    def assistant_snapshot(self, context: cli_visit._Context, directory: Path) -> str:
        """Отчёт о штатном ассистенте (как кнопка 4): в папку отчёта и в папку переноса."""
        parts = [f"== bZ3X assistant report, read-only, device {context.serial} =="]
        for title, script in ASSISTANT_SNAPSHOT:
            parts.append(f"== {title} ==")
            try:
                result = context.device.run_long(["sh", "-c", script], ASSISTANT_TIMEOUT_S)
            except (ActionError, subprocess.TimeoutExpired) as exc:
                parts.append(f"не прочитано: {exc}")
                continue
            parts.append((result.stdout + result.stderr).rstrip())
        text = "\n".join(parts) + "\n"
        (directory / ASSISTANT_REPORT).write_text(text, encoding="utf-8")
        try:
            (find_bundle().root / ASSISTANT_REPORT).write_text(text, encoding="utf-8")
        except OSError as exc:
            return f"{ASSISTANT_REPORT} только в папке отчёта ({exc}); кнопка 4 не нужна."
        return f"{ASSISTANT_REPORT} сохранён в папке отчёта и в папке программы; кнопка 4 не нужна."


def _stop(session: ObdSession, parent: Path, text: str, *, code: int = 2, **extra: object) -> int:
    data = probe_report(session)
    data.update(extra)
    path = write_probe_report(cli_obd.stamp_dir(parent), data)
    base._print(text)
    base._print(f"Отчёт: {path}")
    return code


def cmd_autopilot(args: argparse.Namespace) -> int:
    while True:
        laptop = cli_obd.LAPTOP()
        base._print(laptop.text().capitalize() + ".")
        if args.dry_run or laptop.write_allowed:
            break
        problem = f"Заряд ноутбука ниже {power.MIN_LAPTOP_PERCENT} % без сети"
        if not again(args, problem, "Подключите зарядку и нажмите Enter."):
            raise base.CliError(
                f"{problem}: подключите зарядку. Разряд посреди записи оставит машину на полпути."
            )
    warnings = preflight(args)
    for line in warnings:
        base._print(f"ВНИМАНИЕ: {line}")
    base._print(LID_WARNING)
    drivers_before_car(args)
    with power.keep_awake():
        while True:
            session = _open_adapter(args)
            try:
                return _autopilot(args, session, list(warnings))
            except _Retry:
                base._print("Повторяю с адаптера ELS27 ...")
                continue
            finally:
                session.close()


def _usb_anyway(
    args: argparse.Namespace,
    session: ObdSession,
    procedure: ProcedureResult,
    bound: str | None,
    vin: str,
) -> bool:
    """Процедура не удалась, но ГУ всё равно видно по adb: ответ потерялся или отладку включили
    в меню. True: можно работать дальше; False: оператор вышел.

    Молчание, обрыв и условия (NRC 0x22) устранимы: Enter начинает с адаптера и шлёт процедуру
    ещё раз. После отказа ГУ (0x33/35/36/37, нет такой процедуры) она больше не шлётся: повтор
    только продлил бы блокировку ЭБУ, Enter лишь снова ищет ГУ по кабелю.
    """
    fixable = procedure.outcome not in DENIED
    if procedure.outcome == "no_response":
        # Ответ мог потеряться, а отладка включиться: ГУ нужно время показаться по USB.
        base.SLEEP(session.loaded.profile.procedures["prepare_usb_service"].pause_after_s)
    while True:
        with contextlib.suppress(CarConnectError):
            if ADB_VISIBLE(args, bound, vin):
                base._print("ГУ видно по кабелю USB: работаю дальше.")
                return True
        if not again(args, procedure.message, ADVICE_READY if fixable else ADVICE_MENU):
            return False
        if fixable:
            raise _Retry


def _open_adapter(args: argparse.Namespace) -> ObdSession:
    """ELS27: порт, скорость, чип, аттестация; не найден или занят — совет и Enter."""
    while True:
        try:
            return cli_obd.open_obd(args.obd_port, args.voltage_offset, base._layout())
        except ObdError as exc:
            seen = ADAPTER_HINT() if isinstance(exc, NoSerialPorts) else None
            if not again(args, str(exc), f"{seen} {ADVICE_ADAPTER}" if seen else ADVICE_ADAPTER):
                raise


def _autopilot(args: argparse.Namespace, session: ObdSession, warnings: list[str]) -> int:
    layout = base._layout()
    cli_obd.print_session(session)
    if session.voltage.zone == "red":
        if again(args, session.voltage.text(), ADVICE_READY):
            raise _Retry
        return _stop(session, layout.root / "obd", session.voltage.text())
    vin = session.vin or _vin_from_papers(args)
    if vin is None:
        text = "ГУ не сообщило VIN по CAN, а в реестре машины нет: нужен VIN из документов."
        if again(args, text, ADVICE_VIN):
            raise _Retry
        return _stop(session, layout.root / "obd", text)
    serial, codes, problems = cli_obd.read_snapshot(session)
    warnings += session.warnings + problems
    vehicle, added = _vehicle_for(vin)
    if added:
        base._print(f"Машина {mask_vin(vin)} добавлена в реестр как {DEFAULT_MODEL}.")
    vehicle_obd = layout.vehicle_dir(vehicle.vehicle_key) / "obd"
    procedure: ProcedureResult | None = None
    args.address = args.adb_address
    bound = vehicle.device_serial
    try:
        need_usb = not args.adb_address and not ADB_VISIBLE(args, bound, vin)
    except CarConnectError as exc:
        # Сервер adb не запустился: без него не узнать, нужна ли служебная процедура.
        if again(args, str(exc), adb_advice(str(exc))):
            raise _Retry from exc
        raise
    if need_usb:
        if args.dry_run:
            dry = run_procedure(session, "prepare_usb_service", dry_run=True)
            return _stop(
                session,
                vehicle_obd,
                f"Сухой прогон: USB-отладка не включалась ({dry.message}). Машина не видна по "
                "adb, дальше без записи в ГУ не пройти.",
                code=0,
            )
        if not session.voltage.write_allowed:
            if again(args, session.voltage.text(), ADVICE_READY):
                raise _Retry
            return _stop(session, vehicle_obd, session.voltage.text())
        procedure = run_procedure(
            session, "prepare_usb_service", dry_run=False, sleep=base.SLEEP, notify=base._print
        )
        cli_obd.print_procedure(procedure)
        if procedure.outcome != "ok" and not _usb_anyway(args, session, procedure, bound, vin):
            return _stop(
                session,
                vehicle_obd,
                "USB-отладка не включилась, служебная процедура не повторяется. Запасной "
                "путь: включите «Отладку по USB» в меню ГУ (Параметры разработчика) и "
                "запустите автопилот ещё раз: увидев ГУ по кабелю, он процедуру не "
                "отправит. Или отладка по Wi-Fi: autopilot --adb-address IP-машины:5039.",
                procedure=procedure.to_json(),
            )
    if bound and not args.adb_address:
        # Ждать только ГУ этой машины: телефон оператора или чужое ГУ не подхватятся.
        args.serial = bound
    args.atrv_voltage = session.voltage.volts
    hooks = AutopilotHooks(
        args=args,
        session=session,
        vin=vin,
        mcu_serial=serial,
        dtc_before=codes,
        warnings=[],
        usb_procedure=procedure,
        bound_serial=bound,
        opened_usb=procedure is not None and procedure.outcome not in DENIED,
        refused=procedure.message if procedure and procedure.outcome in DENIED else None,
    )
    hooks.warnings += warnings
    return _visit_until_done(args, vehicle, hooks)


def _visit_until_done(args: argparse.Namespace, vehicle: Vehicle, hooks: AutopilotHooks) -> int:
    """Визит; остановка до записи, устранимая у машины, — совет и Enter для повтора."""
    while True:
        hooks.reset()
        try:
            code = cli_visit.run_visit(args, vehicle, hooks)
        except (CarConnectError, DeviceLost, ExecutionError) as exc:
            if isinstance(exc, DeviceLost):
                problem, advice = f"магнитола не ответила вовремя: {exc}", ADVICE_SLOW
            elif isinstance(exc, ExecutionError):
                problem, advice = str(exc), ADVICE_UNDO
            else:
                problem, advice = str(exc), adb_advice(str(exc))
            if not again(args, problem, advice):
                raise
            _usb_back(args, hooks)
            continue
        report = hooks.report
        if code != 2 or report is None or report.retry is None:
            return code
        if not again(args, report.stop or "запись остановлена", report.retry):
            return code
        try:
            args.atrv_voltage = remeasure_voltage(hooks.session).volts
        except ObdError as exc:
            base._print(f"ATRV не прочитан повторно ({exc}): напряжение прежнее.")
        base._print(hooks.session.voltage.text())
        _usb_back(args, hooks)


def _usb_back(args: argparse.Namespace, hooks: AutopilotHooks) -> None:
    """Пока оператор менял кабель или ставил драйвер, ГУ могло закрыть служебный режим USB:
    без новой процедуры повтор ждал бы adb впустую."""
    serial = hooks.seen_serial or hooks.bound_serial
    try:
        if args.adb_address or ADB_VISIBLE(args, serial, hooks.vin):
            return
        failed = hooks.reenable_usb(serial)
    except CarConnectError as lost:
        failed = str(lost)
    if failed is not None:
        base._print(f"USB-отладка через ELS27 не включена снова: {failed}")


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    auto = sub.add_parser("autopilot", help="визит в одну кнопку через ELS27 (АВТОПИЛОТ-ELS27)")
    auto.add_argument("--dry-run", action="store_true", help="только чтение и планы")
    auto.add_argument("--adb-address", help="IP:порт машины для отладки по Wi-Fi вместо USB")
    auto.add_argument("--wait", type=float, default=120, help="сколько секунд ждать adb")
    auto.add_argument("--only", help="модули через запятую: " + ",".join(cli_visit.MODULES))
    auto.add_argument("--no-reboot", action="store_true", help="без перезагрузки для проверки")
    auto.add_argument(
        "--hard-reset",
        action="store_true",
        help="в конце перезапустить ГУ по CAN (1003 → 1101), это закрывает служебный режим USB",
    )
    auto.add_argument(
        "--clear-dtc", action="store_true", help="стереть коды ГУ (14FFFFFF) после визита"
    )
    auto.add_argument("--yes", action="store_true", help="без вопросов перед записью")
    auto.add_argument(
        "--non-interactive",
        action="store_true",
        help="не ждать Enter для повтора у машины: сразу код 2 (тесты, CI)",
    )
    auto.add_argument("--answers", help="ответы оператора из JSON вместо вопросов")
    auto.add_argument("--no-questions", action="store_true", help="не задавать вопросов")
    auto.add_argument("--operator", default="оператор", help="имя оператора для реестра")
    auto.add_argument("--repo", help="папка offline_repo (по умолчанию из папки переноса)")
    cli_visit.add_visit_options(auto)
    auto.set_defaults(
        handler=cmd_autopilot,
        vin=None,
        serial=None,
        address=None,
        adb_port=CAR_ADB_PORT,
        allow_emulator=False,
        ask_address=False,
        obd_port="auto",
    )
