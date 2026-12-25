"""Фаза 0 и проба возможностей: только чтение, до любых изменений в машине.

Пробы снимают всё, что нужно паспорту, плану модулей и сторожевому таймеру:
сборку, права shell (`id`, `getenforce`, разрешения пакета com.android.shell,
`cmd -l`, `pm help`), активного пользователя, экраны и зоны водителя, место на
`/data`, питание, VHAL, аудио. Сырой вывод каждой пробы сохраняется на ноутбук
вместе с SHA-256: из этих файлов паспорт можно собрать заново.

Пробы с `{driver}` выполняются после того, как известен активный пользователь:
номер водителя не зашит, он берётся из `am get-current-user`.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from bz3x_studio.car.parsers import (
    parse_cmd_services,
    parse_cpms_state,
    parse_df,
    parse_granted_permissions,
    parse_pm_commands,
    parse_uid,
    parse_wakefulness,
)
from bz3x_studio.car.survey import ProbeOutput, parse_getprop
from bz3x_studio.contracts.common import sha256_hex, utc_now
from bz3x_studio.contracts.vhal import StandardProperty
from bz3x_studio.introspector.fonts import MAX_FONT_BYTES, pick_font
from bz3x_studio.twin.parity import ParsedUser, parse_int, parse_user_list
from bz3x_studio.twin.runner import CommandResult

Shell = Callable[[Sequence[str]], CommandResult]

FONTS_DIR = "/system/fonts"
# Штатное приложение настроек bZ3X: в прошивке 16.08_R в нём есть меню «Язык» с русским.
STOCK_SETTINGS = "com.gxatek.cockpit.car.settings"
RUSSIAN_FIRMWARE = "S273_260828_16.08_R"


def _octal(text: str) -> str:
    """Строка для printf в shell машины: только ASCII, кодовая страница Windows ни при чём."""
    return "".join(f"\\{byte:03o}" for byte in text.encode("utf-8"))


def _count(text: str) -> str:
    return (
        "unzip -p \"$p\" resources.arsc | tr '\\000' '\\n' | "
        f"grep -a -F -c \"$(printf '{_octal(text)}')\""
    )


# Два числа: строк со словом «настройки» по-китайски (таблица прочитана) и с русским «Текущий язык».
STOCK_RUSSIAN_SCRIPT = (
    f'p=$(pm path {STOCK_SETTINGS} | head -n 1 | cut -d: -f2-); [ -n "$p" ] || exit 3; '
    f"{_count('设置')}; {_count('Текущий язык')}"
)
PROBES: dict[str, tuple[str, ...]] = {
    "getprop": ("getprop",),
    "id": ("id",),
    "selinux": ("getenforce",),
    "current_user": ("am", "get-current-user"),
    "users": ("pm", "list", "users"),
    "features": ("pm", "list", "features"),
    "packages_all": ("pm", "list", "packages", "--show-versioncode"),
    "packages_third_party": ("pm", "list", "packages", "-3", "--show-versioncode"),
    "packages_system": ("pm", "list", "packages", "-s"),
    "displays": ("dumpsys", "display"),
    "wm_density": ("wm", "density"),
    "data_free": ("df", "-k", "/data"),
    "services": ("service", "list"),
    "settings_global": ("settings", "list", "global"),
    "overlays": ("cmd", "overlay", "list"),
    "overlay_help": ("cmd", "overlay", "help"),
    "shell_package": ("dumpsys", "package", "com.android.shell"),
    "cmd_services": ("cmd", "-l"),
    "pm_help": ("pm", "help"),
    "sha256sum": ("sha256sum", "/system/bin/sh"),
    "su": ("which", "su"),
    "power": ("dumpsys", "power"),
    "car_power": ("dumpsys", "car_service", "--services", "CarPowerManagementService"),
    "occupant_zones": ("dumpsys", "car_service", "--services", "CarOccupantZoneService"),
    "cluster_service": ("dumpsys", "car_service", "--services", "InstrumentClusterService"),
    "car_audio": ("dumpsys", "car_service", "--services", "CarAudioService"),
    "audio": ("dumpsys", "audio"),
    "deviceidle": ("cmd", "deviceidle", "whitelist"),
    "fonts": ("ls", FONTS_DIR),
    "clock": ("date", "+%s"),
    "config": ("am", "get-config"),
    "wifi": ("cmd", "wifi", "status"),
    "stock_russian": ("sh", "-c", STOCK_RUSSIAN_SCRIPT),
    "stay_on": ("settings", "get", "global", "stay_on_while_plugged_in"),
    # Номер загрузки: меняется при каждой перезагрузке (проверка, что машина перезагрузилась).
    "boot_id": ("cat", "/proc/sys/kernel/random/boot_id"),
    # Есть ли у shell команда смены часового пояса (AlarmManagerService, право SET_TIME_ZONE).
    "alarm_help": ("cmd", "alarm", "help"),
    "vhal_vin": ("cmd", "car_service", "get-property-value", str(StandardProperty.INFO_VIN.value)),
}
VHAL_PROBES: dict[str, StandardProperty] = {
    "vhal_gear": StandardProperty.GEAR_SELECTION,
    "vhal_parking_brake": StandardProperty.PARKING_BRAKE_ON,
    "vhal_ignition": StandardProperty.IGNITION_STATE,
    "vhal_speed": StandardProperty.PERF_VEHICLE_SPEED,
}
DRIVER_PROBES: dict[str, tuple[str, ...]] = {
    "packages_driver": ("pm", "list", "packages", "--show-versioncode", "--user", "{driver}"),
    "packages_driver_disabled": ("pm", "list", "packages", "-d", "--user", "{driver}"),
    # С -u видны и скрытые (pm hide) пакеты: без него скрытый пакет похож на удалённый.
    "packages_driver_all": ("pm", "list", "packages", "-u", "--user", "{driver}"),
    "packages_driver_installer": ("pm", "list", "packages", "-i", "--user", "{driver}"),
    "settings_driver_system": ("settings", "--user", "{driver}", "list", "system"),
    "settings_driver_secure": ("settings", "--user", "{driver}", "list", "secure"),
    "ime_driver": ("ime", "list", "-s", "--user", "{driver}"),
    "assistant_role": (
        "cmd",
        "role",
        "get-role-holders",
        "--user",
        "{driver}",
        "android.app.role.ASSISTANT",
    ),
    "launcher": (
        "cmd",
        "package",
        "resolve-activity",
        "--brief",
        "--user",
        "{driver}",
        "-a",
        "android.intent.action.MAIN",
        "-c",
        "android.intent.category.HOME",
    ),
}
PROBE_TIMEOUT_NOTE = "нет ответа"


@dataclass(frozen=True, slots=True)
class Probe:
    name: str
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    captured_at: datetime
    duration_ms: int

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def stdout_sha256(self) -> str:
        return sha256_hex(self.stdout.encode("utf-8"))

    def as_output(self) -> ProbeOutput:
        return ProbeOutput(
            self.name, " ".join(self.argv), self.returncode, self.stdout, self.stderr
        )


def _run(
    shell: Shell,
    name: str,
    argv: tuple[str, ...],
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
) -> Probe:
    started = clock()
    begin = monotonic()
    try:
        result = shell(argv)
        code, out, err = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as exc:
        code, out, err = -1, "", f"{PROBE_TIMEOUT_NOTE} за {exc.timeout:.0f} с"
    duration = max(0, int((monotonic() - begin) * 1000))
    return Probe(name, argv, code, out, err, started, duration)


def run_phase0(
    shell: Shell,
    *,
    clock: Callable[[], datetime] = utc_now,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Probe]:
    """Все пробы Фазы 0. Ни одна не пишет в машину."""
    probes = {name: _run(shell, name, argv, clock, monotonic) for name, argv in PROBES.items()}
    for name, prop in VHAL_PROBES.items():
        vhal_argv = ("cmd", "car_service", "get-property-value", str(prop.value))
        probes[name] = _run(shell, name, vhal_argv, clock, monotonic)
    font = pick_font(out(probes, "fonts"))
    if font is not None:
        path = f"{FONTS_DIR}/{font}"
        probes["font_size"] = _run(shell, "font_size", ("stat", "-c", "%s", path), clock, monotonic)
        size = out(probes, "font_size").strip()
        if size.isdigit() and 0 < int(size) <= MAX_FONT_BYTES:
            probes["font_data"] = _run(shell, "font_data", ("base64", path), clock, monotonic)
    try:
        driver = parse_int(probes["current_user"].stdout)
    except ValueError:
        return probes
    for name, template in DRIVER_PROBES.items():
        driver_argv = tuple(part.replace("{driver}", str(driver)) for part in template)
        probes[name] = _run(shell, name, driver_argv, clock, monotonic)
    return probes


def outputs(probes: dict[str, Probe]) -> dict[str, ProbeOutput]:
    return {name: probe.as_output() for name, probe in probes.items()}


def out(probes: dict[str, Probe], name: str) -> str:
    probe = probes.get(name)
    return probe.stdout if probe is not None and probe.ok else ""


def save_phase0(probes: dict[str, Probe], directory: Path) -> Path:
    """Сырой вывод проб и индекс с SHA-256 и временем: raw/<проба>.txt, probes.json."""
    raw = directory / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    index = []
    for name, probe in probes.items():
        text = f"$ {' '.join(probe.argv)}\n# код {probe.returncode}\n{probe.stdout}"
        if probe.stderr.strip():
            text += f"\n# stderr\n{probe.stderr}"
        (raw / f"{name}.txt").write_text(text, encoding="utf-8")
        index.append(
            {
                "name": name,
                "argv": list(probe.argv),
                "returncode": probe.returncode,
                "stdout_sha256": probe.stdout_sha256,
                "captured_at": probe.captured_at.isoformat(),
                "duration_ms": probe.duration_ms,
            }
        )
    path = directory / "probes.json"
    path.write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


# Разрешения пакета com.android.shell, без которых команда не пройдёт.
PERM_WRITE_SECURE_SETTINGS = "android.permission.WRITE_SECURE_SETTINGS"
PERM_MANAGE_USERS = "android.permission.MANAGE_USERS"
PERM_CHANGE_COMPONENT = "android.permission.CHANGE_COMPONENT_ENABLED_STATE"
PERM_INSTALL = "android.permission.INSTALL_PACKAGES"
PERM_GRANT = "android.permission.GRANT_RUNTIME_PERMISSIONS"
PERM_APPOPS = "android.permission.MANAGE_APP_OPS_MODES"
PERM_DEVICE_POWER = "android.permission.DEVICE_POWER"


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Что машина разрешает shell. None: проба не дала ответа, решает запасной путь."""

    uid: int | None
    selinux: str
    props: dict[str, str]
    driver_user_id: int | None
    users: tuple[ParsedUser, ...]
    shell_permissions: frozenset[str] | None
    cmd_services: frozenset[str] | None
    pm_commands: frozenset[str]
    has_sha256sum: bool
    data_total_bytes: int | None
    data_free_bytes: int | None
    wakefulness: str | None
    cpms_state: str | None
    # Есть ли русский в самой прошивке магнитолы. None: не прочитано.
    stock_russian: bool | None = None
    # Штатное приложение настроек bZ3X установлено: это сама машина, а не эмулятор.
    stock_settings: bool = False

    @property
    def keep_chinese(self) -> bool:
        """Второй язык оставить китайским: русского в прошивке нет или прочитать не удалось.

        Русский при этом всё равно первый, а китайский текст переведёт Той. С английским
        вторым языком ошибка чтения сделала бы штатные экраны английскими.
        """
        return self.stock_russian is False or (self.stock_russian is None and self.stock_settings)

    @property
    def sdk(self) -> int | None:
        value = self.props.get("ro.build.version.sdk", "")
        return int(value) if value.isdigit() else None

    @property
    def release(self) -> str:
        return self.props.get("ro.build.version.release", "")

    @property
    def build_type(self) -> str:
        return self.props.get("ro.build.type", "")

    def permission(self, name: str) -> bool | None:
        if self.shell_permissions is None:
            return None
        return name in self.shell_permissions

    def _command(self, *names: str) -> bool | None:
        if not self.pm_commands:
            return None
        return all(name in self.pm_commands for name in names)

    def _service(self, name: str) -> bool | None:
        return None if self.cmd_services is None else name in self.cmd_services

    @staticmethod
    def _both(first: bool | None, second: bool | None) -> bool | None:
        if first is False or second is False:
            return False
        if first is None or second is None:
            return None
        return True

    @property
    def can_write_settings(self) -> bool | None:
        return self.permission(PERM_WRITE_SECURE_SETTINGS)

    @property
    def can_hide(self) -> bool | None:
        return self._both(self._command("hide"), self.permission(PERM_MANAGE_USERS))

    @property
    def can_disable_user(self) -> bool | None:
        return self._both(self._command("disable-user"), self.permission(PERM_CHANGE_COMPONENT))

    @property
    def can_install(self) -> bool | None:
        commands = self._command("install-create", "install-write", "install-commit")
        return self._both(commands, self.permission(PERM_INSTALL))

    @property
    def can_grant(self) -> bool | None:
        return self.permission(PERM_GRANT)

    @property
    def can_appops(self) -> bool | None:
        return self.permission(PERM_APPOPS)

    @property
    def can_deviceidle(self) -> bool | None:
        return self._both(self._service("deviceidle"), self.permission(PERM_DEVICE_POWER))

    @property
    def can_notification_listener(self) -> bool | None:
        return self._service("notification")

    def problems(self) -> list[str]:
        """Причины не писать в машину вообще (Fail-Closed)."""
        found: list[str] = []
        if not self.props:
            found.append("Машина не отдала свойства сборки (getprop): связи нет или adb закрыт.")
        if self.uid is None:
            found.append("Команда id не ответила: права adb не определены.")
        if self.driver_user_id is None:
            found.append("Не удалось узнать активного пользователя (am get-current-user).")
        elif self.users and self.driver_user_id not in {user.user_id for user in self.users}:
            found.append(
                f"Активный пользователь {self.driver_user_id} не найден в списке пользователей."
            )
        if self.data_free_bytes is None:
            found.append("Свободное место на /data не прочитано (df -k /data).")
        return found

    def warnings(self) -> list[str]:
        found: list[str] = []
        if self.selinux != "Enforcing":
            found.append(f"SELinux: {self.selinux or 'не прочитан'} (у серийной машины Enforcing).")
        if self.uid == 0:
            found.append(
                "adb работает от root (uid 0): программа всё равно пишет только как shell."
            )
        if self.build_type and self.build_type != "user":
            found.append(f"Сборка {self.build_type}, а не серийная user.")
        if self.shell_permissions is None:
            found.append("Разрешения shell не прочитаны: команды пойдут с запасными путями.")
        if not self.has_sha256sum:
            found.append("На машине нет sha256sum: файлы не проверить, установка APK закрыта.")
        if self.wakefulness not in (None, "Awake"):
            found.append(f"Экран машины в состоянии {self.wakefulness}: машина засыпает.")
        if self.cpms_state not in (None, "ON"):
            found.append(f"Питание CarService в состоянии {self.cpms_state}, нужно ON.")
        return found


def stock_russian(probes: dict[str, Probe], props: dict[str, str]) -> bool | None:
    """Русский в штатных экранах: по строкам настроек машины, запасной путь по версии."""
    probe = probes.get("stock_russian")
    # grep -c при нуле совпадений выходит с кодом 1, поэтому код возврата не проверяется.
    counts = probe.stdout.split() if probe is not None else []
    if len(counts) == 2 and all(item.isdigit() for item in counts) and int(counts[0]) > 0:
        return int(counts[1]) > 0
    if any(RUSSIAN_FIRMWARE in value for value in props.values()):
        return True
    return None


def capabilities(probes: dict[str, Probe]) -> Capabilities:
    try:
        driver: int | None = parse_int(out(probes, "current_user"))
    except ValueError:
        driver = None
    df = parse_df(out(probes, "data_free"))
    has_sha = re.match(r"^[0-9a-f]{64}\b", out(probes, "sha256sum").strip()) is not None
    props = parse_getprop(out(probes, "getprop"))
    return Capabilities(
        uid=parse_uid(out(probes, "id")),
        selinux=out(probes, "selinux").strip(),
        props=props,
        driver_user_id=driver,
        users=tuple(parse_user_list(out(probes, "users"))),
        shell_permissions=parse_granted_permissions(out(probes, "shell_package")),
        cmd_services=parse_cmd_services(out(probes, "cmd_services")),
        pm_commands=parse_pm_commands(out(probes, "pm_help") + _stderr(probes, "pm_help")),
        has_sha256sum=has_sha,
        data_total_bytes=df[0] if df else None,
        data_free_bytes=df[1] if df else None,
        wakefulness=parse_wakefulness(out(probes, "power")),
        cpms_state=parse_cpms_state(out(probes, "car_power")),
        stock_russian=stock_russian(probes, props),
        stock_settings=re.search(
            rf"^package:{re.escape(STOCK_SETTINGS)}(?:\s|$)",
            out(probes, "packages_all"),
            re.MULTILINE,
        )
        is not None,
    )


def _stderr(probes: dict[str, Probe], name: str) -> str:
    probe = probes.get(name)
    return probe.stderr if probe is not None else ""


RUSSIAN_LINES: dict[bool | None, tuple[str, str]] = {
    True: ("OK", "Русский в прошивке магнитолы есть: программа включит его для штатных экранов."),
    False: (
        "ВНИМАНИЕ",
        "В прошивке магнитолы нет русского: надписи штатных экранов переведёт Той, русский текст "
        "появится поверх китайского.",
    ),
    None: (
        "ВНИМАНИЕ",
        "Есть ли русский в прошивке магнитолы, прочитать не удалось. Если его нет, надписи "
        "штатных экранов переведёт Той, русский текст появится поверх китайского.",
    ),
}

_CAPABILITY_LABELS = (
    ("can_write_settings", "запись настроек (язык и разрешения)"),
    ("can_hide", "скрытие приложений (pm hide)"),
    ("can_disable_user", "отключение приложений для водителя (pm disable-user)"),
    ("can_install", "установка APK по сессии (pm install-create)"),
    ("can_grant", "выдача разрешений (pm grant)"),
    ("can_appops", "режимы appops (окна поверх, фон)"),
    ("can_deviceidle", "белый список энергосбережения"),
    ("can_notification_listener", "доступ к уведомлениям (мост навигации)"),
)


def capability_lines(caps: Capabilities) -> list[tuple[str, str]]:
    """Проба возможностей словами: (уровень, текст) для отчёта кнопки 2."""
    lines: list[tuple[str, str]] = [("СТОП", problem) for problem in caps.problems()]
    uid = "не прочитан" if caps.uid is None else str(caps.uid)
    lines.append(
        (
            "OK",
            f"Права adb: uid {uid}, SELinux {caps.selinux or 'не прочитан'}, "
            f"Android {caps.release or '?'} (API {caps.sdk or '?'}), "
            f"сборка {caps.build_type or '?'}, "
            f"водитель: пользователь {caps.driver_user_id}.",
        )
    )
    lines.append(RUSSIAN_LINES[caps.stock_russian])
    for attribute, label in _CAPABILITY_LABELS:
        value: bool | None = getattr(caps, attribute)
        if value is True:
            lines.append(("OK", f"Можно: {label}."))
        elif value is False:
            lines.append(
                (
                    "ВНИМАНИЕ",
                    f"Машина не даёт: {label}. Шаг пойдёт запасным путём или будет пропущен.",
                )
            )
        else:
            lines.append(
                ("ВНИМАНИЕ", f"Не проверено: {label}. Первая попытка покажет, пускает ли машина.")
            )
    lines += [("ВНИМАНИЕ", warning) for warning in caps.warnings()]
    return lines
