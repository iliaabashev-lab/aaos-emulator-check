"""Действия журнала отката как команды adb и их проверка на машине.

Каждое действие идемпотентно: повтор после обрыва даёт то же состояние. Проверка
читает состояние заново и возвращает расхождение словами, а не исключением: так
исполнитель пишет его в журнал и решает, откатывать или пропускать шаг.

Ошибки делятся на три вида. Пропажа связи (кабель выдернут, машина уснула,
команда не ответила за отведённое время) ставит запись на паузу. Отказ прав
(SecurityException на серийной сборке) у необязательного шага ведёт к пропуску,
если состояние в машине не изменилось. Остальное считается сбоем.

Разборщики вывода терпят лишние поля, другой порядок и пустой ответ: формат
`dumpsys` отличается между Android 11 и 14 и у прошивок производителей.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from bz3x_studio.contracts.rollback_manifest import (
    Action,
    AppConfigure,
    AppForceStop,
    AppLaunch,
    AppOpSet,
    DeviceIdleWhitelist,
    FilePush,
    FileRemove,
    InstallPackage,
    LocaleSet,
    NotificationListenerSet,
    OverlayFabricate,
    OverlayRemove,
    OverlaySetEnabled,
    PackageSetEnabled,
    PackageSetHidden,
    PermissionGrant,
    PermissionRevoke,
    RestorePackage,
    SettingNamespace,
    SettingPut,
    SettingRestore,
    TimeZoneSet,
    UninstallPackage,
    expand_component,
)
from bz3x_studio.redact import redact, register_secret
from bz3x_studio.twin.runner import CommandResult

DeviceShell = Callable[[Sequence[str]], CommandResult]


class Device(Protocol):
    """Машина для записи: обычная команда, долгая команда, заливка файла."""

    def __call__(self, args: Sequence[str]) -> CommandResult: ...

    def run_long(self, args: Sequence[str], timeout_s: float) -> CommandResult: ...

    def push(self, local: Path, remote: str, timeout_s: float) -> CommandResult: ...


# Временные файлы программы на машине. Папка удаляется целиком в конце сессии.
TMP_DIR = "/data/local/tmp/bz3x"
# Номера открытых сессий pm install-create (файл на ноутбуке рядом с арендой питания).
# Обрыв между install-create и commit оставляет сессию с копией APK в /data/app;
# следующая сессия записи закрывает её по этому журналу.
SESSION_LEDGER = "install-sessions.json"
# Заливка: худший случай USB 2.0 с плохим кабелем, 2 МБ/с, плюс запас на старт.
PUSH_BASE_TIMEOUT_S = 60.0
PUSH_BYTES_PER_S = 2 * 1024**2
INSTALL_COMMIT_TIMEOUT_S = 600.0
LAUNCH_TIMEOUT_S = 90.0

SUPPORTED_KINDS = frozenset(
    {
        "setting_put",
        "setting_restore",
        "package_set_hidden",
        "package_set_enabled",
        "permission_grant",
        "permission_revoke",
        "appop_set",
        "deviceidle_whitelist",
        "notification_listener",
        "app_launch",
        "app_configure",
        "app_force_stop",
        "install_package",
        "uninstall_package",
        "restore_package",
        "overlay_set_enabled",
        "overlay_remove",
        "locale_set",
        "timezone_set",
        "file_push",
        "file_remove",
    }
)
# Наложение из shell создаётся только с uid 0 (AOSP OverlayManagerShellCommand.runFabricate,
# Android 12+), в Android 11 команды fabricate нет: план с таким шагом отклоняется до записи.
FABRICATE_MIN_SDK = 31
DEFAULT_SDK = 30
SYSTEM_LOCALES_KEY = "system_locales"
TIMEZONE_PROP = "persist.sys.timezone"

ENABLED_CODES: dict[str, int] = {"default": 0, "enabled": 1, "disabled_user": 3}
_ENABLED_VERBS = {"default": "default-state", "enabled": "enable", "disabled_user": "disable-user"}

# Так adb сообщает, что устройства больше нет на связи: обрыв, а не сбой шага. Формы
# platform-tools 37 сняты с настоящего adb.exe без устройства (15.12.2026):
#   shell  «adb.exe: device 'X' not found», «adb.exe: no devices/emulators found»;
#   reboot «error: device 'X' not found»;
#   pull   «adb: error: failed to get feature set: device 'X' not found».
# На Windows программа подписывается adb.exe, а не adb: без этого обрыв у машины считался
# отказом шага, и исполнитель откатывал модуль по мёртвому каналу.
_LINK_LOST = re.compile(
    r"(?:error|adb(?:\.exe)?): (?:error: )?(?:failed to get feature set: )?"
    r"(?:device '[^']*' not found|device not found|device offline|"
    r"no devices/emulators found|closed|protocol fault)"
    r"|connection reset|device still authorizing|device unauthorized",
    re.IGNORECASE,
)
_PERMISSION = re.compile(
    r"SecurityException|Permission Denial|Neither user \d+ nor current process has|"
    r"not allowed to|requires .*permission|Operation not permitted|Permission denied|"
    r"is not a changeable permission type|not a runtime permission",
    re.IGNORECASE,
)
# Команды pm/cmd/am иногда завершаются с кодом 0, но пишут об отказе в вывод.
_FAILURE_MARK = re.compile(
    r"^\s*(Failure\b|Error:|Error type|Exception occurred|java\.lang\.\w*(Exception|Error)|"
    r"Security exception|Unknown command|Bad argument)",
    re.MULTILINE,
)
_USER_LINE = re.compile(r"^(\s*)User (\d+): (.*)$", re.MULTILINE)
_USER_FLAG = re.compile(r"\b(installed|hidden|stopped|enabled|notLaunched)=(\w+)")
_VERSION_CODE = re.compile(r"\bversionCode=(\d+)")
_PERMISSION_STATE = re.compile(r"([A-Za-z][\w.]*): granted=(true|false)")
_SESSION = re.compile(r"\[(\d+)\]")
_SHA256 = re.compile(r"\b([0-9a-f]{64})\b")
_DISPLAY_SECTION = re.compile(r"^\s*Display #(\d+)", re.MULTILINE)


class ActionError(RuntimeError):
    """Команда на машине завершилась ошибкой."""


class DeviceLost(ActionError):
    """Связь с машиной пропала: шаг продолжается после переподключения."""


class PermissionDenied(ActionError):
    """Серийная сборка не пускает shell к этой команде."""


class CorruptTransfer(ActionError):
    """Файл на машине не совпал по SHA-256 с оффлайн-репозиторием."""


class UnsupportedAction(ActionError):
    """Действие есть в контракте, но этот исполнитель его не выполняет."""


class ForbiddenCommand(ActionError):
    """Команда трогает разделы, форматирует или удаляет системные папки: не отправляется."""


# Команды разделов и файловых систем: программа их не отправляет никогда.
_FORBIDDEN_HEADS = frozenset(
    {
        "dd",
        "mkfs",
        "mke2fs",
        "make_ext4fs",
        "make_f2fs",
        "newfs_msdos",
        "fdisk",
        "sfdisk",
        "sgdisk",
        "parted",
        "blkdiscard",
        "flash_image",
        "erase_image",
        "mount",
        "umount",
        "vdc",
        "uncrypt",
        "wipe",
        "recovery",
        "fastboot",
        # Установка прошивки и смена слота загрузки (A/B): разделы загрузчика, QNX и модема
        # программа не трогает ни при каком уровне доступа (ТЗ 2.2, решение 50).
        "update_engine_client",
        "bootctl",
        "snapshotctl",
        "setenforce",
        "setprop",
        "su",
        "reboot",
    }
)
_FORBIDDEN_SUBCOMMANDS = {
    "sm": frozenset({"partition", "format", "forget", "mount", "unmount", "benchmark", "fstrim"}),
    "cmd": frozenset({"recovery"}),
}
_BLOCK_DEVICE = re.compile(r"^/dev/(block|mtd|mmcblk|sd[a-z]|nvme|dm-|loop)")
# rm -r/-R разрешён только во временной папке и в пользовательских файлах.
_RM_RECURSIVE_ALLOWED = re.compile(
    r"^/(data/local/tmp|sdcard|storage/emulated/[0-9]{1,5})/[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)*/?$"
)


def validate_command(args: Sequence[str]) -> None:
    """Защита от команд, которые портят разделы или системные папки (ForbiddenCommand)."""
    if not args:
        raise ForbiddenCommand("пустая команда")
    head = args[0].rsplit("/", 1)[-1]
    shown = " ".join(args)
    if head in _FORBIDDEN_HEADS or head.startswith("mkfs."):
        raise ForbiddenCommand(f"{shown}: команда {head} запрещена программой")
    subcommands = _FORBIDDEN_SUBCOMMANDS.get(head)
    if subcommands is not None and len(args) > 1 and args[1] in subcommands:
        raise ForbiddenCommand(f"{shown}: {head} {args[1]} запрещена программой")
    for arg in args[1:]:
        if _BLOCK_DEVICE.match(arg) or arg.startswith(("of=/dev/", "if=/dev/block")):
            raise ForbiddenCommand(f"{shown}: обращение к блочному устройству запрещено")
    if head == "rm":
        flags = "".join(arg[1:] for arg in args[1:] if arg.startswith("-") and arg != "--")
        if "r" in flags or "R" in flags or "--recursive" in args:
            targets = [arg for arg in args[1:] if not arg.startswith("-")]
            bad = [
                path
                for path in targets
                if not _RM_RECURSIVE_ALLOWED.match(path) or ".." in path.split("/")
            ]
            if not targets or bad:
                raise ForbiddenCommand(
                    f"{shown}: rm -r вне временной и пользовательской папки запрещён"
                )


def classify(message: str) -> ActionError:
    if _LINK_LOST.search(message):
        return DeviceLost(message)
    if _PERMISSION.search(message):
        return PermissionDenied(message)
    return ActionError(message)


def _check(result: CommandResult, args: Sequence[str], *, write: bool) -> str:
    output = (result.stderr + "\n" + result.stdout).strip()
    command = " ".join(args)
    if result.returncode != 0:
        raise classify(f"{command}: код {result.returncode}: {output or 'нет вывода'}")
    if write and _FAILURE_MARK.search(output):
        raise classify(f"{command}: {output}")
    return result.stdout


def run_checked(shell: DeviceShell, *args: str, write: bool = False) -> str:
    """Команда adb shell. write=True: вывод проверяется на отказ при коде 0."""
    validate_command(args)
    try:
        result = shell(args)
    except subprocess.TimeoutExpired as exc:
        raise DeviceLost(f"{' '.join(args)}: машина не ответила за {exc.timeout:.0f} с") from exc
    return _check(result, args, write=write)


def run_long_checked(device: Device, args: Sequence[str], timeout_s: float) -> str:
    validate_command(args)
    try:
        result = device.run_long(args, timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise DeviceLost(f"{' '.join(args)}: машина не ответила за {exc.timeout:.0f} с") from exc
    return _check(result, args, write=True)


def push_timeout(size_bytes: int) -> float:
    return PUSH_BASE_TIMEOUT_S + size_bytes / PUSH_BYTES_PER_S


def push_checked(device: Device, local: Path, remote: str) -> None:
    size = local.stat().st_size
    try:
        result = device.push(local, remote, push_timeout(size))
    except subprocess.TimeoutExpired as exc:
        raise DeviceLost(f"заливка {local.name}: нет ответа за {exc.timeout:.0f} с") from exc
    _check(result, ["push", local.name, remote], write=False)


# --- разбор вывода ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PackageUserState:
    installed: bool
    hidden: bool
    enabled: int | None = None
    stopped: bool | None = None


def _user_blocks(text: str) -> list[tuple[int, int, str]]:
    """(user_id, отступ, текст блока до следующей строки User или конца раздела)."""
    matches = list(_USER_LINE.finditer(text))
    blocks: list[tuple[int, int, str]] = []
    for index, match in enumerate(matches):
        indent = len(match.group(1))
        end = len(text)
        if index + 1 < len(matches):
            end = matches[index + 1].start()
        body = text[match.start() : end]
        lines = body.splitlines()
        kept = [lines[0]]
        for line in lines[1:]:
            stripped = line.lstrip()
            if stripped and len(line) - len(stripped) <= indent:
                break
            kept.append(line)
        blocks.append((int(match.group(2)), indent, "\n".join(kept)))
    return blocks


def parse_package_user_state(text: str, user_id: int) -> PackageUserState | None:
    """Строка `User N: ... installed=true hidden=false ...` из `dumpsys package <пакет>`.

    Первое вхождение: раздел обновлённого системного пакета идёт раньше раздела
    исходной версии из образа.
    """
    for match in _USER_LINE.finditer(text):
        if int(match.group(2)) != user_id:
            continue
        flags = dict(_USER_FLAG.findall(match.group(3)))
        if "installed" not in flags:
            continue
        enabled = flags.get("enabled")
        stopped = flags.get("stopped")
        return PackageUserState(
            installed=flags["installed"] == "true",
            hidden=flags.get("hidden") == "true",
            enabled=int(enabled) if enabled is not None and enabled.isdigit() else None,
            stopped=None if stopped is None else stopped == "true",
        )
    return None


def package_known(text: str, package: str) -> bool:
    return f"Package [{package}]" in text


def parse_version_code(text: str) -> int | None:
    match = _VERSION_CODE.search(text)
    return int(match.group(1)) if match else None


def parse_permissions(text: str, user_id: int) -> dict[str, bool]:
    """Разрешения пакета для пользователя: установочные (общие) и runtime этого пользователя."""
    first_user = _USER_LINE.search(text)
    head = text[: first_user.start()] if first_user else text
    result = {name: value == "true" for name, value in _PERMISSION_STATE.findall(head)}
    for block_user, _indent, body in _user_blocks(text):
        if block_user == user_id:
            for name, value in _PERMISSION_STATE.findall(body):
                result[name] = value == "true"
            break
    return result


def parse_appop_mode(text: str, op: str) -> str:
    """Режим операции пакета из `appops get`; нет строки: режим по умолчанию."""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Uid mode:"):
            continue
        match = re.match(rf"^{re.escape(op)}: (\w+)", stripped)
        if match:
            return match.group(1)
    return "default"


def parse_deviceidle(text: str) -> dict[str, set[str]]:
    """`cmd deviceidle whitelist`: пакет -> виды записей (system, system-excidle, user)."""
    found: dict[str, set[str]] = {}
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 2 and parts[0] in {"system", "system-excidle", "user"}:
            found.setdefault(parts[1], set()).add(parts[0])
    return found


def parse_session_id(text: str) -> int:
    match = _SESSION.search(text)
    if match is None:
        raise ActionError(f"pm install-create не вернул номер сессии: {text.strip()!r}")
    return int(match.group(1))


def parse_sha256(text: str) -> str | None:
    match = _SHA256.search(text.lower())
    return match.group(1) if match else None


def parse_pm_paths(text: str) -> list[str]:
    return [
        line.strip().removeprefix("package:")
        for line in text.splitlines()
        if line.strip().startswith("package:")
    ]


def parse_listeners(value: str | None) -> set[str]:
    if not value:
        return set()
    return {expand_component(item) for item in value.split(":") if "/" in item}


ENABLED_IMES_KEY = "enabled_input_methods"


def ime_ids(value: str | None) -> set[str]:
    """Службы ввода из enabled_input_methods: `id;подтип;подтип:id2` → {полные id}."""
    ids: set[str] = set()
    for item in (value or "").split(":"):
        ime = item.split(";", 1)[0].strip()
        if "/" in ime:
            ids.add(expand_component(ime))
    return ids


def _same_setting(key: str, expected: str | None, actual: str | None) -> bool:
    """Совпадает ли настройка. Список клавиатур Android сам дополняет подтипами раскладок
    (`id;хэш`), поэтому он сравнивается по набору служб ввода, а не по строке."""
    if actual == expected:
        return True
    if key == ENABLED_IMES_KEY and expected is not None and actual is not None:
        return ime_ids(actual) == ime_ids(expected)
    return False


def activity_displays(text: str, component: str) -> set[int]:
    """Номера дисплеев, в разделах которых `dumpsys activity activities` упоминает компонент."""
    full = expand_component(component)
    package, cls = full.split("/", 1)
    short = f"{package}/{cls.removeprefix(package)}"
    sections = list(_DISPLAY_SECTION.finditer(text))
    displays: set[int] = set()
    for index, match in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        body = text[match.end() : end]
        if full in body or short in body:
            displays.add(int(match.group(1)))
    return displays


# --- чтение состояния -------------------------------------------------------------------


def _settings(user_id: int | None, verb: str, namespace: SettingNamespace, key: str) -> list[str]:
    head = ["settings"] if user_id is None else ["settings", "--user", str(user_id)]
    return [*head, verb, namespace, key]


def read_setting(
    shell: DeviceShell, namespace: SettingNamespace, key: str, user_id: int | None
) -> str | None:
    """Значение настройки или None, если ключа нет (`settings get` печатает null)."""
    value = run_checked(shell, *_settings(user_id, "get", namespace, key)).rstrip("\r\n")
    return None if value == "null" else value


def read_package_dump(shell: DeviceShell, package: str) -> str:
    return run_checked(shell, "dumpsys", "package", package)


def read_package_user_state(
    shell: DeviceShell, package: str, user_id: int
) -> PackageUserState | None:
    return parse_package_user_state(read_package_dump(shell, package), user_id)


def read_appop(shell: DeviceShell, package: str, op: str, user_id: int) -> str:
    output = run_checked(shell, "appops", "get", "--user", str(user_id), package, op)
    return parse_appop_mode(output, op)


def read_deviceidle(shell: DeviceShell) -> dict[str, set[str]]:
    return parse_deviceidle(run_checked(shell, "cmd", "deviceidle", "whitelist"))


def read_listeners(shell: DeviceShell, user_id: int) -> set[str]:
    return parse_listeners(read_setting(shell, "secure", "enabled_notification_listeners", user_id))


def remote_sha256(shell: DeviceShell, path: str) -> str | None:
    return parse_sha256(run_checked(shell, "sha256sum", path))


_NO_FILE = re.compile(r"No such file|not found|does not exist", re.IGNORECASE)


def remote_sha256_or_none(shell: DeviceShell, path: str) -> str | None:
    """SHA-256 файла на машине или None, если файла нет. Пропажа связи и отказ прав: ошибка."""
    args = ("sha256sum", path)
    validate_command(args)
    try:
        result = shell(args)
    except subprocess.TimeoutExpired as exc:
        raise DeviceLost(f"sha256sum {path}: машина не ответила за {exc.timeout:.0f} с") from exc
    output = (result.stderr + "\n" + result.stdout).strip()
    if result.returncode != 0:
        if _NO_FILE.search(output) and not _LINK_LOST.search(output):
            return None
        raise classify(f"sha256sum {path}: код {result.returncode}: {output or 'нет вывода'}")
    return parse_sha256(result.stdout)


_OVERLAY_STATE = re.compile(r"\b(STATE_[A-Z_]+)\b")
_OVERLAY_LINE = re.compile(r"^\s*\[([ xX])\]\s+(\S+)\s*$", re.MULTILINE)


def parse_overlay_list(text: str) -> dict[str, bool]:
    """`cmd overlay list`: «[x] name» включено, «[ ] name» выключено."""
    return {match.group(2): match.group(1) in "xX" for match in _OVERLAY_LINE.finditer(text)}


def read_overlay_state(shell: DeviceShell, name: str, user_id: int) -> str | None:
    """STATE_ENABLED / STATE_DISABLED / другое состояние наложения или None, если его нет.

    Сначала `cmd overlay dump --user N state NAME`; если прошивка не печатает поле
    отдельно, состояние берётся из `cmd overlay list --user N`.
    """
    user = str(user_id)
    try:
        dump = run_checked(shell, "cmd", "overlay", "dump", "--user", user, "state", name)
    except DeviceLost:
        raise
    except ActionError:
        dump = ""
    match = _OVERLAY_STATE.search(dump)
    if match is not None:
        return match.group(1)
    listed = parse_overlay_list(run_checked(shell, "cmd", "overlay", "list", "--user", user))
    if name not in listed:
        return None
    return "STATE_ENABLED" if listed[name] else "STATE_DISABLED"


# --- выполнение ---------------------------------------------------------------------------

AssetResolver = Callable[[str], Path]
Heartbeat = Callable[[], None]
# Имя секрета -> значение из папки переноса или None, если файла нет.
SecretResolver = Callable[[str], str | None]


def _no_assets(sha256: str) -> Path:
    raise ActionError(f"файла с SHA-256 {sha256[:12]}… нет в оффлайн-репозитории")


def _no_secrets(name: str) -> str | None:
    return None


def _no_heartbeat() -> None:
    return None


def read_sessions(path: Path) -> list[int]:
    """Сессии установки, открытые и ещё не закрытые commit или abandon."""
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [int(item) for item in data.get("sessions", [])]


def _write_sessions(path: Path, sessions: Sequence[int]) -> None:
    if not sessions:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({"sessions": list(sessions)}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def remember_session(path: Path | None, session: int) -> None:
    if path is not None:
        _write_sessions(path, [*read_sessions(path), session])


def forget_session(path: Path | None, session: int) -> None:
    if path is not None:
        _write_sessions(path, [item for item in read_sessions(path) if item != session])


@dataclass(frozen=True, slots=True)
class ActionContext:
    """Машина, файлы оффлайн-репозитория по SHA-256 и проверка питания перед долгой операцией.

    sessions_file: журнал открытых сессий установки (SESSION_LEDGER) или None.
    """

    device: Device
    assets: AssetResolver = _no_assets
    heartbeat: Heartbeat = _no_heartbeat
    sessions_file: Path | None = None
    secrets: SecretResolver = _no_secrets
    sdk: int = DEFAULT_SDK


def unsupported(action: Action) -> UnsupportedAction:
    return UnsupportedAction(f"действие {action.kind} этим исполнителем не выполняется")


def apply_action(ctx: ActionContext, action: Action) -> None:
    shell = ctx.device
    match action:
        case SettingPut():
            args = _settings(action.user_id, "put", action.namespace, action.key)
            run_checked(shell, *args, action.value, write=True)
        case SettingRestore():
            if action.previous_value is None:
                args = _settings(action.user_id, "delete", action.namespace, action.key)
                run_checked(shell, *args, write=True)
            else:
                args = _settings(action.user_id, "put", action.namespace, action.key)
                run_checked(shell, *args, action.previous_value, write=True)
        case PackageSetHidden():
            verb = "hide" if action.hidden else "unhide"
            run_checked(
                shell, "pm", verb, "--user", str(action.user_id), action.package, write=True
            )
        case PackageSetEnabled():
            verb = _ENABLED_VERBS[action.state]
            run_checked(
                shell, "pm", verb, "--user", str(action.user_id), action.package, write=True
            )
        case PermissionGrant() | PermissionRevoke():
            verb = "grant" if isinstance(action, PermissionGrant) else "revoke"
            user = str(action.user_id)
            run_checked(
                shell, "pm", verb, "--user", user, action.package, action.permission, write=True
            )
        case AppOpSet():
            user = str(action.user_id)
            run_checked(
                shell,
                "appops",
                "set",
                "--user",
                user,
                action.package,
                action.op,
                action.mode,
                write=True,
            )
            _persist_appops(shell)
        case DeviceIdleWhitelist():
            sign = "+" if action.present else "-"
            run_checked(shell, "cmd", "deviceidle", "whitelist", sign + action.package, write=True)
        case NotificationListenerSet():
            verb = "allow_listener" if action.allowed else "disallow_listener"
            component = expand_component(action.component)
            run_checked(
                shell, "cmd", "notification", verb, component, str(action.user_id), write=True
            )
        case AppLaunch():
            args = ["am", "start", "-W", "--user", str(action.user_id)]
            if action.display_id is not None:
                args += ["--display", str(action.display_id)]
            ctx.heartbeat()
            run_long_checked(ctx.device, [*args, "-n", action.component], LAUNCH_TIMEOUT_S)
        case AppConfigure():
            _configure(ctx, action)
        case AppForceStop():
            user = str(action.user_id)
            run_checked(shell, "am", "force-stop", "--user", user, action.package, write=True)
        case InstallPackage():
            _install(ctx, action)
        case UninstallPackage():
            state = read_package_user_state(shell, action.package, action.user_id)
            if state is None or not state.installed:
                return
            run_checked(
                shell, "pm", "uninstall", "--user", str(action.user_id), action.package, write=True
            )
        case RestorePackage():
            _restore(ctx, action)
        case OverlaySetEnabled():
            verb = "enable" if action.enabled else "disable"
            user = str(action.user_id)
            run_checked(
                shell, "cmd", "overlay", verb, "--user", user, action.overlay_name, write=True
            )
        case OverlayRemove():
            _overlay_remove(ctx, action)
        case OverlayFabricate():
            if ctx.sdk < FABRICATE_MIN_SDK:
                raise UnsupportedAction(
                    f"наложение {action.overlay_name}: в Android с SDK {ctx.sdk} нет команды "
                    "cmd overlay fabricate (появилась в Android 12, SDK 31)"
                )
            raise UnsupportedAction(
                f"наложение {action.overlay_name}: Android 12 и новее принимает cmd overlay "
                "fabricate только от root, а программа работает без root"
            )
        case LocaleSet():
            args = _settings(action.user_id, "put", "system", SYSTEM_LOCALES_KEY)
            run_checked(shell, *args, ",".join(action.locales), write=True)
        case TimeZoneSet():
            run_checked(shell, "cmd", "alarm", "set-timezone", action.zone, write=True)
        case FilePush():
            _file_push(ctx, action)
        case FileRemove():
            _file_remove(ctx, action)
        case _:
            raise unsupported(action)


def _restore(ctx: ActionContext, action: RestorePackage) -> None:
    """Вернуть приложение пользователю: `pm install-existing --user` той же версии из машины."""
    dump = read_package_dump(ctx.device, action.package)
    if not package_known(dump, action.package):
        raise ActionError(
            f"{action.package} в машине больше нет: вернуть его можно только из заводского "
            f"архива ({action.archive_entry})"
        )
    version = parse_version_code(dump)
    if version != action.version_code:
        raise ActionError(
            f"в машине {action.package} версии {version}, а вернуть нужно {action.version_code}: "
            "shell не ставит старую версию поверх новой, нужен заводской архив "
            f"({action.archive_entry})"
        )
    state = parse_package_user_state(dump, action.user_id)
    if state is not None and state.installed:
        return
    ctx.heartbeat()
    run_long_checked(
        ctx.device, ["pm", "install-existing", "--user", str(action.user_id), action.package], 120
    )


def _overlay_remove(ctx: ActionContext, action: OverlayRemove) -> None:
    """Убрать действие наложения.

    Удалить созданное наложение из shell нельзя ни в одной версии Android (только
    IOverlayManager.commit с правами системы). Отсутствующее наложение: делать нечего,
    существующее выключается, и его ресурсы перестают действовать.
    """
    state = read_overlay_state(ctx.device, action.overlay_name, action.user_id)
    if state in (None, "STATE_DISABLED"):
        return
    run_checked(
        ctx.device,
        "cmd",
        "overlay",
        "disable",
        "--user",
        str(action.user_id),
        action.overlay_name,
        write=True,
    )


FILE_PART_SUFFIX = ".bz3x-part"


def _file_push(ctx: ActionContext, action: FilePush) -> None:
    """Файл из оффлайн-репозитория: через TMP_DIR, сверка SHA-256, атомарная замена, sync."""
    shell = ctx.device
    if remote_sha256_or_none(shell, action.remote_path) == action.sha256:
        return
    local = ctx.assets(action.sha256)
    size = local.stat().st_size
    if size != action.size_bytes:
        raise CorruptTransfer(
            f"{local.name}: {size} байт, а в плане {action.size_bytes}: "
            "файл в папке переноса изменён"
        )
    staging = f"{TMP_DIR}/{action.sha256[:16]}.file"
    part = action.remote_path + FILE_PART_SUFFIX
    run_checked(shell, "mkdir", "-p", TMP_DIR, write=True)
    try:
        ctx.heartbeat()
        push_checked(ctx.device, local, staging)
        on_car = remote_sha256(shell, staging)
        if on_car != action.sha256:
            raise CorruptTransfer(
                f"{local.name}: на машине SHA-256 {on_car or 'не прочитан'}, ожидался "
                f"{action.sha256}. Файл повреждён при передаче: проверьте кабель USB."
            )
        parent = action.remote_path.rsplit("/", 1)[0]
        run_checked(shell, "mkdir", "-p", parent, write=True)
        run_checked(shell, "cp", staging, part, write=True)
        copied = remote_sha256(shell, part)
        if copied != action.sha256:
            raise CorruptTransfer(f"{part}: копия на машине не совпала по SHA-256")
        # Переименование в той же папке атомарно: файл либо старый, либо новый целиком.
        run_checked(shell, "mv", "-f", part, action.remote_path, write=True)
        run_checked(shell, "sync")
    finally:
        for leftover in (staging, part):
            with contextlib.suppress(ActionError):
                run_checked(shell, "rm", "-f", leftover, write=True)


def _file_remove(ctx: ActionContext, action: FileRemove) -> None:
    shell = ctx.device
    actual = remote_sha256_or_none(shell, action.remote_path)
    if actual is None:
        return
    if action.expected_sha256 is not None and actual != action.expected_sha256:
        raise ActionError(
            f"{action.remote_path}: в машине другой файл (SHA-256 {actual[:12]}…), "
            "программа его не удаляет"
        )
    run_checked(shell, "rm", "-f", action.remote_path, write=True)
    run_checked(shell, "sync")


def _persist_appops(shell: DeviceShell) -> None:
    """Сохранить режимы appops на диск сразу.

    Android пишет appops на диск с задержкой до 30 минут: adb reboot и пропавшее питание
    такие изменения теряют (двойник AAOS 11, 08.12.2026: после перезагрузки режимы стали
    default). Если прошивка не знает write-settings, режим всё равно сверяется после
    перезагрузки и попадает в отчёт.
    """
    try:
        run_checked(shell, "appops", "write-settings")
    except DeviceLost:
        raise
    except ActionError:
        return


CONFIG_POLLS = 10
CONFIG_POLL_S = 0.5
_sleep = time.sleep


def config_marker(package: str, user_id: int) -> str:
    """Файл, в который приложение ассистента пишет SHA-256 полученного ключа облака."""
    return f"/storage/emulated/{user_id}/Android/data/{package}/files/token.sha256"


STATUS_RECEIVER = ".StatusReceiver"
_BROADCAST_DATA = re.compile(r'Broadcast completed: result=-?\d+, data="([^"]*)"')
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def read_app_status(shell: DeviceShell, package: str, user_id: int) -> dict[str, str]:
    """Ответ приложения на am broadcast: Той присылает «sha=…;mic=1;overlay=1;carui=1».

    Android 11 не даёт shell читать папку приложения у водителя (второй пользователь, двойник
    AAOS 11, 08.12.2026), и отметка ключа в папке недоступна. Приёмник открыт только отправителю
    с правом DUMP, как у adb shell. Флаг 32 (FLAG_INCLUDE_STOPPED_PACKAGES) будит остановленное
    приложение. Нет приёмника или приложения: пустой ответ, а не ошибка.
    """
    try:
        output = run_checked(
            shell,
            "am",
            "broadcast",
            "--user",
            str(user_id),
            "-f",
            "32",
            "-n",
            f"{package}/{STATUS_RECEIVER}",
        )
    except DeviceLost:
        raise
    except ActionError:
        return {}
    match = _BROADCAST_DATA.search(output)
    if match is None:
        return {}
    pairs = (part.split("=", 1) for part in match.group(1).split(";") if "=" in part)
    return {key.strip(): value.strip() for key, value in pairs}


def read_config_marker(shell: DeviceShell, package: str, user_id: int) -> str | None:
    """SHA-256 ключа, уже полученного приложением; None, если узнать нельзя.

    Сначала файл в папке приложения, потом ответ самого приложения (read_app_status).
    """
    try:
        value = run_checked(shell, "cat", config_marker(package, user_id)).strip().lower()
    except DeviceLost:
        raise
    except ActionError:
        value = ""
    if _SHA256_HEX.fullmatch(value):
        return value
    value = read_app_status(shell, package, user_id).get("sha", "").lower()
    return value if _SHA256_HEX.fullmatch(value) else None


CONFIG_RECEIVER = ".ConfigReceiver"
# am broadcast печатает данные приёмника в кавычках; внутри JSON свои кавычки, поэтому жадно.
_BROADCAST_RESULT = re.compile(
    r'Broadcast completed: result=(-?\d+)(?:, data="(.*)")?\s*$', re.MULTILINE
)
RESULT_OK = -1


@dataclass(frozen=True, slots=True)
class BroadcastReply:
    code: int | None
    data: str | None


def parse_broadcast(output: str) -> BroadcastReply:
    match = _BROADCAST_RESULT.search(output)
    if match is None:
        return BroadcastReply(None, None)
    return BroadcastReply(int(match.group(1)), match.group(2))


def _configure(ctx: ActionContext, action: AppConfigure) -> None:
    """Ключ облака приложению ассистента.

    Основной путь: явный приёмник ConfigReceiver (открыт только отправителю с правом DUMP,
    как у adb shell) отвечает result=-1 и JSON с SHA-256 принятого ключа. Приложение
    версии 8 приёмника не знает (result=0 без данных): тогда ключ уходит в экран через
    am start, и программа ждёт отметку ключа. Нет подтверждения: ActionError.
    """
    value = ctx.secrets(action.secret)
    if value is None:
        raise CorruptTransfer(f"в папке переноса нет секрета {action.secret}")
    if hashlib.sha256(value.encode()).hexdigest() != action.secret_sha256:
        raise CorruptTransfer(f"секрет {action.secret} в папке переноса изменился после плана")
    register_secret(value)
    user = str(action.user_id)
    receiver = f"{action.package}/{CONFIG_RECEIVER}"
    ctx.heartbeat()
    try:
        output = run_checked(
            ctx.device,
            "am",
            "broadcast",
            "--user",
            user,
            "-f",
            "32",
            "-n",
            receiver,
            "--es",
            "token",
            value,
        )
    except ActionError as exc:
        raise type(exc)(redact(str(exc))) from None
    reply = parse_broadcast(output)
    if reply.code == RESULT_OK and reply.data:
        try:
            answer = json.loads(reply.data.replace('\\"', '"'))
        except json.JSONDecodeError as exc:
            raise ActionError(f"{receiver}: ответ не JSON: {redact(reply.data)[:200]}") from exc
        got = str(answer.get("sha", "")).lower() if isinstance(answer, dict) else ""
        if got == action.secret_sha256:
            return
        raise ActionError(f"{receiver}: приложение приняло другой ключ (SHA-256 {got[:12]}…)")
    if reply.code not in (0, None) or reply.data:
        raise ActionError(f"{receiver}: неожиданный ответ {redact(output.strip())[:200]}")
    # Приложение версии 8: приёмника нет, ключ передаётся экрану.
    args = ["am", "start", "-W", "--user", user, "-n", action.component]
    try:
        run_long_checked(
            ctx.device, [*args, "--es", "token", value, "--ez", "quiet", "true"], LAUNCH_TIMEOUT_S
        )
    except ActionError as exc:
        raise type(exc)(redact(str(exc))) from None
    # Уже открытый экран получает ключ в onNewIntent чуть позже, чем am start -W вернётся.
    for _ in range(CONFIG_POLLS):
        marker = read_config_marker(ctx.device, action.package, action.user_id)
        if marker == action.secret_sha256:
            return
        _sleep(CONFIG_POLL_S)
    raise ActionError(
        f"{action.package} не подтвердил ключ облака за {CONFIG_POLLS * CONFIG_POLL_S:.0f} с: "
        "откройте приложение на экране водителя и нажмите кнопку ещё раз"
    )


def _install(ctx: ActionContext, action: InstallPackage) -> None:
    shell = ctx.device
    user = str(action.user_id)
    dump = read_package_dump(shell, action.package)
    if package_known(dump, action.package):
        version = parse_version_code(dump)
        if version != action.version_code:
            raise ActionError(
                f"в машине уже стоит {action.package} версии {version}, а план ставит "
                f"{action.version_code}: паспорт устарел, снимите его заново"
            )
        state = parse_package_user_state(dump, action.user_id)
        if state is not None and state.installed:
            return
        ctx.heartbeat()
        run_long_checked(
            ctx.device, ["pm", "install-existing", "--user", user, action.package], 120
        )
        return
    if action.method == "existing":
        raise ActionError(f"{action.package} нет в машине, а план берёт его из машины")
    files = [(sha, ctx.assets(sha)) for sha in action.apk_sha256]
    total = sum(path.stat().st_size for _sha, path in files)
    run_checked(shell, "mkdir", "-p", TMP_DIR, write=True)
    remotes: list[str] = []
    try:
        for sha, path in files:
            ctx.heartbeat()
            remote = f"{TMP_DIR}/{sha[:16]}.apk"
            remotes.append(remote)
            push_checked(ctx.device, path, remote)
            on_car = remote_sha256(shell, remote)
            if on_car != sha:
                raise CorruptTransfer(
                    f"{path.name}: на машине SHA-256 {on_car or 'не прочитан'}, ожидался {sha}. "
                    "Файл повреждён при передаче: проверьте кабель USB."
                )
        created = run_checked(
            shell, "pm", "install-create", "--user", user, "-S", str(total), write=True
        )
        session_id = parse_session_id(created)
        remember_session(ctx.sessions_file, session_id)
        session = str(session_id)
        try:
            for index, ((sha, path), remote) in enumerate(zip(files, remotes, strict=True)):
                ctx.heartbeat()
                size = str(path.stat().st_size)
                name = f"{index:02d}_{sha[:12]}.apk"
                args = ["pm", "install-write", "-S", size, session, name, remote]
                run_long_checked(ctx.device, args, push_timeout(int(size)))
            ctx.heartbeat()
            run_long_checked(
                ctx.device, ["pm", "install-commit", session], INSTALL_COMMIT_TIMEOUT_S
            )
        except ActionError:
            # Причина сбоя уже в исключении, которое уходит выше. Если abandon не
            # прошёл (связь пропала), номер остаётся в журнале сессий и сессию закроет
            # следующая сессия записи.
            with contextlib.suppress(ActionError):
                run_checked(shell, "pm", "install-abandon", session, write=True)
                forget_session(ctx.sessions_file, session_id)
            raise
        forget_session(ctx.sessions_file, session_id)
    finally:
        # Если связь пропала, папка TMP_DIR удаляется целиком в конце сессии.
        for remote in remotes:
            with contextlib.suppress(ActionError):
                run_checked(shell, "rm", "-f", remote, write=True)


def verify_action(ctx: ActionContext, action: Action) -> str | None:
    """None, если машина в ожидаемом состоянии, иначе расхождение для журнала."""
    shell = ctx.device
    match action:
        case SettingPut() | SettingRestore():
            expected = action.value if isinstance(action, SettingPut) else action.previous_value
            actual = read_setting(shell, action.namespace, action.key, action.user_id)
            if _same_setting(action.key, expected, actual):
                return None
            return (
                f"настройка {action.namespace}/{action.key}: ожидалось {expected!r}, "
                f"в машине {actual!r}"
            )
        case PackageSetHidden():
            state = read_package_user_state(shell, action.package, action.user_id)
            if state is None or not state.installed:
                return f"{action.package} не установлен у пользователя {action.user_id}"
            if state.hidden == action.hidden:
                return None
            wanted = "скрыт" if action.hidden else "виден"
            return f"{action.package} должен быть {wanted}, а hidden={str(state.hidden).lower()}"
        case PackageSetEnabled():
            state = read_package_user_state(shell, action.package, action.user_id)
            if state is None or not state.installed:
                return f"{action.package} не установлен у пользователя {action.user_id}"
            expected_code = ENABLED_CODES[action.state]
            if state.enabled == expected_code:
                return None
            return f"{action.package}: enabled={state.enabled}, ожидалось {expected_code}"
        case PermissionGrant() | PermissionRevoke():
            granted = parse_permissions(read_package_dump(shell, action.package), action.user_id)
            want = isinstance(action, PermissionGrant)
            if granted.get(action.permission, False) == want:
                return None
            word = "не выдано" if want else "не отозвано"
            return f"{action.package}: разрешение {action.permission} {word}"
        case AppOpSet():
            mode = read_appop(shell, action.package, action.op, action.user_id)
            if mode == action.mode:
                return None
            return f"{action.package}: {action.op}={mode}, ожидалось {action.mode}"
        case DeviceIdleWhitelist():
            kinds = read_deviceidle(shell).get(action.package, set())
            if ("user" in kinds) == action.present:
                return None
            return f"{action.package}: запись в белом списке энергосбережения не совпала"
        case NotificationListenerSet():
            listeners = read_listeners(shell, action.user_id)
            if (expand_component(action.component) in listeners) == action.allowed:
                return None
            return f"{action.component}: доступ к уведомлениям не совпал с планом"
        case AppLaunch():
            state = read_package_user_state(shell, action.package, action.user_id)
            if state is None or not state.installed:
                return f"{action.package} не установлен у пользователя {action.user_id}"
            if state.stopped is not False:
                return f"{action.package} не запустился (stopped={state.stopped})"
            if action.display_id is not None:
                dump = run_checked(shell, "dumpsys", "activity", "activities")
                if action.display_id not in activity_displays(dump, action.component):
                    return f"{action.component} не открылся на дисплее {action.display_id}"
            return None
        case AppConfigure():
            got = read_config_marker(shell, action.package, action.user_id)
            if got == action.secret_sha256:
                return None
            if got is None:
                return f"{action.package}: приложение не подтвердило ключ облака"
            return f"{action.package}: ключ облака не принят"
        case AppForceStop():
            return _verify_stopped(shell, action)
        case InstallPackage():
            return _verify_install(shell, action)
        case UninstallPackage():
            state = read_package_user_state(shell, action.package, action.user_id)
            if state is None or not state.installed:
                return None
            return f"{action.package} всё ещё установлен у пользователя {action.user_id}"
        case RestorePackage():
            dump = read_package_dump(shell, action.package)
            state = parse_package_user_state(dump, action.user_id)
            if state is None or not state.installed:
                return f"{action.package} не вернулся пользователю {action.user_id}"
            version = parse_version_code(dump)
            if version != action.version_code:
                return f"{action.package}: версия {version}, ожидалась {action.version_code}"
            return None
        case OverlaySetEnabled():
            overlay = read_overlay_state(shell, action.overlay_name, action.user_id)
            wanted = "STATE_ENABLED" if action.enabled else "STATE_DISABLED"
            if overlay == wanted:
                return None
            found = overlay or "не найдено"
            return f"наложение {action.overlay_name}: {found}, ожидалось {wanted}"
        case OverlayRemove():
            overlay = read_overlay_state(shell, action.overlay_name, action.user_id)
            if overlay in (None, "STATE_DISABLED"):
                return None
            return f"наложение {action.overlay_name} всё ещё действует ({overlay})"
        case OverlayFabricate():
            overlay = read_overlay_state(shell, action.overlay_name, action.user_id)
            if overlay == "STATE_ENABLED":
                return None
            return f"наложение {action.overlay_name}: {overlay or 'не создано'}"
        case LocaleSet():
            actual = read_setting(shell, "system", SYSTEM_LOCALES_KEY, action.user_id)
            expected = ",".join(action.locales)
            if actual == expected:
                return None
            return f"языки интерфейса: в машине {actual!r}, ожидалось {expected!r}"
        case TimeZoneSet():
            actual = run_checked(shell, "getprop", TIMEZONE_PROP).strip()
            if actual == action.zone:
                return None
            return f"часовой пояс: в машине {actual or 'не задан'}, ожидался {action.zone}"
        case FilePush():
            actual = remote_sha256_or_none(shell, action.remote_path)
            if actual == action.sha256:
                return None
            return f"{action.remote_path}: {'нет файла' if actual is None else 'другой SHA-256'}"
        case FileRemove():
            if remote_sha256_or_none(shell, action.remote_path) is None:
                return None
            return f"{action.remote_path} всё ещё на машине"
        case _:
            raise unsupported(action)


_PIDS = re.compile(r"\b(\d+)\b")


def _alive_for_user(shell: DeviceShell, package: str, user_id: int) -> bool | None:
    """Работает ли процесс приложения у пользователя; None, если узнать нельзя."""
    result_pids: str | None
    try:
        result_pids = run_checked(shell, "pidof", package)
    except DeviceLost:
        raise
    except ActionError as exc:
        # toybox pidof: код 1 и пустой вывод, когда процесса нет.
        result_pids = "" if "код 1:" in str(exc) and "not found" not in str(exc) else None
    if result_pids is not None and not _PIDS.search(result_pids):
        return False
    try:
        processes = run_checked(shell, "dumpsys", "activity", "processes", package)
    except DeviceLost:
        raise
    except ActionError:
        return None if result_pids is None else True
    # ProcessRecord{1a2b 1234:ru.bz3x.assistant/u10a55}: процесс пользователя 10.
    owner = re.compile(rf"\d+:{re.escape(package)}(:[\w.]+)?/u{user_id}a\d+")
    return bool(owner.search(processes))


def _verify_stopped(shell: DeviceShell, action: AppForceStop) -> str | None:
    alive = _alive_for_user(shell, action.package, action.user_id)
    if alive is False:
        return None
    if alive is None:
        return f"{action.package}: не удалось проверить остановку (нет pidof и dumpsys)"
    # Служба спецвозможностей и доступ к уведомлениям поднимают приложение сразу после
    # остановки (двойник AAOS 11, 08.12.2026): тогда живой процесс не расхождение.
    a11y = read_setting(shell, "secure", "enabled_accessibility_services", action.user_id) or ""
    listeners = read_listeners(shell, action.user_id)
    bound = [
        item for item in [*a11y.split(":"), *listeners] if item.startswith(action.package + "/")
    ]
    if bound:
        return None
    return f"{action.package}: процесс у пользователя {action.user_id} ещё работает"


def _verify_install(shell: DeviceShell, action: InstallPackage) -> str | None:
    dump = read_package_dump(shell, action.package)
    state = parse_package_user_state(dump, action.user_id)
    if state is None or not state.installed:
        return f"{action.package} не установлен у пользователя {action.user_id}"
    version = parse_version_code(dump)
    if version != action.version_code:
        return f"{action.package}: версия {version}, ожидалась {action.version_code}"
    output = run_checked(shell, "pm", "path", "--user", str(action.user_id), action.package)
    paths = parse_pm_paths(output)
    on_car = {remote_sha256(shell, path) for path in paths}
    if on_car != set(action.apk_sha256):
        return f"{action.package}: файлы приложения в машине не совпали с оффлайн-репозиторием"
    return None


def describe_action(action: Action) -> str:
    """Шаг словами для оператора."""
    match action:
        case SettingPut():
            return f"настройка {action.namespace}/{action.key} = {action.value!r}"
        case SettingRestore():
            if action.previous_value is None:
                return f"удалить настройку {action.namespace}/{action.key}"
            return f"вернуть настройку {action.namespace}/{action.key} = {action.previous_value!r}"
        case PackageSetHidden():
            return f"{'скрыть' if action.hidden else 'показать'} приложение {action.package}"
        case PackageSetEnabled():
            words = {
                "disabled_user": "отключить для водителя",
                "enabled": "включить",
                "default": "вернуть заводское состояние",
            }
            return f"{words[action.state]} приложение {action.package}"
        case PermissionGrant():
            return f"выдать {action.package} разрешение {action.permission}"
        case PermissionRevoke():
            return f"отозвать у {action.package} разрешение {action.permission}"
        case AppOpSet():
            return f"{action.package}: {action.op} = {action.mode}"
        case DeviceIdleWhitelist():
            if action.present:
                return f"добавить {action.package} в белый список энергосбережения"
            return f"убрать {action.package} из белого списка энергосбережения"
        case NotificationListenerSet():
            verb = "разрешить" if action.allowed else "запретить"
            return f"{verb} доступ к уведомлениям {action.component}"
        case AppLaunch():
            where = f" на дисплее {action.display_id}" if action.display_id is not None else ""
            return f"запустить {action.component}{where}"
        case AppConfigure():
            return f"передать ключ облака приложению {action.package}"
        case AppForceStop():
            return f"остановить {action.package}"
        case InstallPackage():
            how = (
                "из машины" if action.method == "existing" else f"файлов: {len(action.apk_sha256)}"
            )
            return f"установить {action.package} версии {action.version_code} ({how})"
        case UninstallPackage():
            return f"удалить {action.package} у пользователя {action.user_id}"
        case RestorePackage():
            who = f"пользователю {action.user_id}"
            return f"вернуть {action.package} версии {action.version_code} {who}"
        case OverlaySetEnabled():
            verb = "включить" if action.enabled else "выключить"
            return f"{verb} наложение {action.overlay_name}"
        case OverlayRemove():
            return f"убрать наложение {action.overlay_name}"
        case OverlayFabricate():
            return f"создать наложение {action.overlay_name} для {action.target_package}"
        case LocaleSet():
            return "языки интерфейса " + ",".join(action.locales)
        case TimeZoneSet():
            return f"часовой пояс {action.zone}"
        case FilePush():
            return f"записать файл {action.remote_path} ({action.size_bytes} байт)"
        case FileRemove():
            return f"удалить файл {action.remote_path}"
        case _:
            return action.kind
