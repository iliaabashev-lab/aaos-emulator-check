"""Профиль водителя на экране, даже если войти в него с экрана машины нельзя.

Программа пишет в того пользователя Android, который сейчас на экране. Гостевой профиль
(флаги GUEST или EPHEMERAL) Android стирает при смене пользователя и при перезагрузке, а
системный пользователь 0 в безголовом режиме AAOS только показывает выбор профиля: записанное
туда не сохранится. Тогда программа сама переключает магнитолу на постоянный профиль водителя
командой `am switch-user` (у shell есть право MANAGE_USERS); если система машины её не
выполнила, второй попыткой идёт `cmd car_service switch-user` (переключение через службу
автомобиля). Экран входа в аккаунт машины этим не нужен. Пароль Android программа не подбирает
никогда: если у профиля водителя он есть (`dumpsys lock_settings`), переключение не делается,
иначе магнитола осталась бы на экране блокировки. При любой остановке сырой вывод
`pm list users` и `dumpsys user` сохраняется для разбора (save_diagnostics).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.orchestrator.actions import ActionError, DeviceLost, DeviceShell, run_checked
from bz3x_studio.twin.parity import ParsedUser, parse_user_list

FLAG_ADMIN = 0x2
FLAG_GUEST = 0x4
FLAG_RESTRICTED = 0x8
FLAG_INITIALIZED = 0x10
FLAG_MANAGED_PROFILE = 0x20
FLAG_DISABLED = 0x40
FLAG_EPHEMERAL = 0x100
FLAG_FULL = 0x400
FLAG_SYSTEM = 0x800
FLAG_PROFILE = 0x1000
_NOT_DRIVER = (
    FLAG_GUEST
    | FLAG_RESTRICTED
    | FLAG_MANAGED_PROFILE
    | FLAG_DISABLED
    | FLAG_EPHEMERAL
    | FLAG_PROFILE
)
HEADLESS_PROP = "ro.fw.mu.headless_system_user"

SWITCH_TIMEOUT_S = 60.0
# Сколько профиль водителя должен продержаться на экране: программа машины может вернуть гостя.
STABLE_S = 10.0
POLL_S = 2.0

_USER_BLOCK = re.compile(r"^\s*User (\d+)\s*$", re.MULTILINE)
_CREDENTIAL = re.compile(r"^\s*CredentialType:\s*(\S+)", re.MULTILINE)
_SID = re.compile(r"^\s*SID:\s*([0-9a-fA-F]+)", re.MULTILINE)
# Android 11 печатает число (-1: пароля нет), Android 12 и новее слово (None).
_NO_CREDENTIAL = {"-1", "none"}


class DriverProfileError(Exception):
    """Профиль водителя на экран не вывести: запись остановлена до связи с модулями.

    fixable=False: у машины это не исправить (нужен другой ключ --driver-user), повтор
    по Enter дал бы ту же ошибку.
    """

    def __init__(self, message: str, *, fixable: bool = True) -> None:
        super().__init__(message)
        self.fixable = fixable


DIAGNOSTICS_DIR = "driver-profile"
_DIAGNOSTIC_COMMANDS = {
    "pm_list_users.txt": ("pm", "list", "users"),
    "dumpsys_user.txt": ("dumpsys", "user"),
    "current_user.txt": ("am", "get-current-user"),
}


def save_diagnostics(shell: DeviceShell, directory: Path) -> Path:
    """Сырой вывод о пользователях магнитолы в directory/driver-profile; сбой связи не мешает."""
    target = directory / DIAGNOSTICS_DIR
    target.mkdir(parents=True, exist_ok=True)
    for name, command in _DIAGNOSTIC_COMMANDS.items():
        try:
            text = run_checked(shell, *command)
        except ActionError as exc:
            text = f"не прочитано: {exc}\n"
        (target / name).write_text(text, encoding="utf-8")
    return target


@dataclass(frozen=True, slots=True)
class DriverProfile:
    """Профиль, в который пойдёт запись, и что программа для этого сделала."""

    user_id: int
    switched_from: int | None = None
    lines: tuple[str, ...] = ()


def _flags(user: ParsedUser) -> int:
    return int(user.flags_hex, 16)


def is_persistent(user: ParsedUser, *, headless: bool) -> bool:
    """Постоянный профиль человека: не гость, не временный, не системный в безголовом режиме."""
    flags = _flags(user)
    if flags & _NOT_DRIVER:
        return False
    if headless and user.user_id == 0:
        return False
    # Android 11 и новее: SYSTEM без FULL — системный пользователь без человека (безголовый
    # режим AAOS). У сборок до Android 11 этих флагов нет вовсе, и пользователь 0 — человек.
    return not (flags & FLAG_SYSTEM and not flags & FLAG_FULL)


def describe(user: ParsedUser | None, user_id: int, *, headless: bool) -> str:
    if user is None:
        return f"пользователь {user_id}, которого нет в списке"
    flags = _flags(user)
    if flags & FLAG_GUEST:
        return f"гостевой профиль «{user.name}» ({user_id})"
    if flags & FLAG_EPHEMERAL:
        return f"временный профиль «{user.name}» ({user_id})"
    if headless and user_id == 0:
        return "системный пользователь 0 (экран выбора профиля)"
    return f"профиль «{user.name}» ({user_id})"


def lock_credential(shell: DeviceShell, user_id: int) -> bool | None:
    """True: у профиля пароль Android; False: пароля нет; None: по выводу не понять."""
    try:
        text = run_checked(shell, "dumpsys", "lock_settings")
    except ActionError:
        return None
    # Строки «User N» есть и в других разделах дампа: берётся только раздел User State.
    marker = text.find("User State:")
    if marker >= 0:
        text = text[marker:]
    starts = list(_USER_BLOCK.finditer(text))
    for index, match in enumerate(starts):
        if int(match.group(1)) != user_id:
            continue
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[match.end() : end]
        kind = _CREDENTIAL.search(block)
        if kind is not None:
            return kind.group(1).lower() not in _NO_CREDENTIAL
        sid = _SID.search(block)
        if sid is not None:
            return int(sid.group(1), 16) != 0
        return None
    return None


def _current(shell: DeviceShell) -> int:
    text = run_checked(shell, "am", "get-current-user").strip()
    if not re.fullmatch(r"\d+", text):
        raise ActionError(f"am get-current-user ответил {text[:60]!r}")
    return int(text)


def _state(shell: DeviceShell, user_id: int) -> str:
    try:
        return run_checked(shell, "am", "get-started-user-state", str(user_id)).strip()
    except ActionError as exc:
        return str(exc)


def _choose(users: list[ParsedUser], preferred: int | None, *, headless: bool) -> ParsedUser:
    candidates = [user for user in users if is_persistent(user, headless=headless)]
    if preferred is not None:
        chosen = next((user for user in candidates if user.user_id == preferred), None)
        if chosen is None:
            known = ", ".join(f"{u.user_id} «{u.name}»" for u in candidates) or "нет"
            raise DriverProfileError(
                f"Профиль {preferred} не постоянный профиль водителя или его нет "
                f"(постоянные: {known}). Запустите заново с верным ключом --driver-user.",
                fixable=False,
            )
        return chosen
    ready = [user for user in candidates if _flags(user) & FLAG_INITIALIZED] or candidates
    if not ready:
        raise DriverProfileError(
            "В магнитоле нет постоянного профиля водителя, только гость или системный "
            "пользователь: записанное не сохранится. Создайте профиль водителя в меню машины."
        )
    if len(ready) > 1:
        admins = [user for user in ready if _flags(user) & FLAG_ADMIN]
        if len(admins) == 1:
            return admins[0]
        names = ", ".join(f"{u.user_id} «{u.name}»" for u in ready)
        raise DriverProfileError(
            f"Постоянных профилей несколько ({names}): запустите заново с ключом "
            "--driver-user и номером профиля водителя.",
            fixable=False,
        )
    return ready[0]


def _wait_unlocked(
    shell: DeviceShell, user_id: int, timeout_s: float, sleep: Callable[[float], None]
) -> bool:
    for _attempt in range(int(timeout_s // POLL_S) + 1):
        try:
            if _current(shell) == user_id and "RUNNING_UNLOCKED" in _state(shell, user_id):
                return True
        except DeviceLost:
            raise
        except ActionError:
            pass  # во время смены пользователя служба отвечает не сразу: опрос продолжается
        sleep(POLL_S)
    return False


def _switch_back(
    shell: DeviceShell, previous: int, users: list[ParsedUser], notify: Callable[[str], None]
) -> None:
    """Профиль водителя под паролем: вернуть прежний экран, если тот профиль ещё есть."""
    alive = {user.user_id for user in parse_user_list(run_checked(shell, "pm", "list", "users"))}
    if previous not in alive or previous not in {user.user_id for user in users}:
        notify(
            f"Прежнего профиля {previous} больше нет (гость удаляется при переключении): на "
            "экране вход в профиль водителя, владелец может войти или выбрать гостя."
        )
        return
    try:
        run_checked(shell, "am", "switch-user", str(previous), write=True)
    except ActionError as exc:
        notify(f"Вернуть профиль {previous} не удалось: {exc}")


def _unlocked(shell: DeviceShell, user_id: int) -> DriverProfile:
    """Профиль уже на экране; на экране блокировки (пароль после перезагрузки) — стоп."""
    if "RUNNING_LOCKED" in _state(shell, user_id):
        raise DriverProfileError(
            f"Профиль водителя ({user_id}) на экране блокировки: хранилище Android закрыто до "
            "ввода пароля. Пусть владелец введёт пароль на экране, затем нажмите Enter."
        )
    return DriverProfile(user_id)


def ensure_driver_profile(
    shell: DeviceShell,
    *,
    preferred: int | None = None,
    switch: bool = True,
    sleep: Callable[[float], None],
    notify: Callable[[str], None],
    timeout_s: float = SWITCH_TIMEOUT_S,
) -> DriverProfile:
    """Постоянный профиль водителя на экране; при госте на экране переключение через adb.

    switch=False (сухой прогон): только сказать, что будет сделано.
    """
    current = _current(shell)
    if preferred is not None and current == preferred:
        return _unlocked(shell, current)
    users = parse_user_list(run_checked(shell, "pm", "list", "users"))
    system_user = run_checked(shell, "getprop", HEADLESS_PROP).strip()
    if preferred is None and current == 0 and system_user == "false":
        # Прошивка 16.08_R: безголового режима нет, на экране пользователь 0, это и есть человек.
        return _unlocked(shell, current)
    headless = system_user == "true"
    by_id = {user.user_id: user for user in users}
    on_screen = by_id.get(current)
    if preferred is None and on_screen is not None and is_persistent(on_screen, headless=headless):
        return _unlocked(shell, current)
    target = _choose(users, preferred, headless=headless)
    if target.user_id == current:
        return DriverProfile(current)
    was = describe(on_screen, current, headless=headless)
    name = f"«{target.name}» ({target.user_id})"
    credential = lock_credential(shell, target.user_id)
    if credential:
        raise DriverProfileError(
            f"На экране {was}, а у профиля водителя {name} стоит пароль Android. Подбирать его "
            "программа не будет, а записанное в гостевой профиль пропадёт. Войдите в профиль "
            "водителя на экране (пароль знает владелец) и нажмите кнопку ещё раз."
        )
    if credential is None:
        notify(
            f"Есть ли пароль у профиля водителя {name}, по dumpsys lock_settings не понять: "
            "если магнитола откроет экран блокировки, программа остановится до записи."
        )
    if not switch:
        return DriverProfile(
            current,
            lines=(
                f"На экране {was}: записанное туда не сохранится. При записи программа "
                f"переключит магнитолу на профиль водителя {name} через adb.",
            ),
        )
    notify(f"На экране {was}. Переключаю магнитолу на профиль водителя {name} ...")
    switched = False
    for command in (
        ("am", "switch-user", str(target.user_id)),
        ("cmd", "car_service", "switch-user", str(target.user_id)),
    ):
        try:
            run_checked(shell, *command, write=True)
        except DeviceLost:
            raise
        except ActionError as exc:
            notify(f"{' '.join(command)} не выполнена: {exc}")
            continue
        if _wait_unlocked(shell, target.user_id, timeout_s, sleep):
            switched = True
            break
        if "RUNNING_LOCKED" in _state(shell, target.user_id):
            _switch_back(shell, current, users, notify)
            raise DriverProfileError(
                f"Профиль водителя {name} открылся экраном блокировки: значит, у него есть "
                "пароль Android. Войдите в профиль на экране и нажмите кнопку ещё раз."
            )
    if not switched:
        state = _state(shell, target.user_id)
        raise DriverProfileError(
            f"Магнитола не переключилась на профиль водителя {name} ни через am, ни через "
            f"car_service за {timeout_s:.0f} с (на экране пользователь {_current(shell)}, "
            f"состояние профиля: {state[:80]}). Запись не начиналась."
        )
    for _attempt in range(int(STABLE_S // POLL_S)):
        sleep(POLL_S)
        try:
            now = _current(shell)
        except DeviceLost:
            raise
        except ActionError:
            continue  # служба ответила не числом: следующий опрос
        if now != target.user_id:
            raise DriverProfileError(
                f"Магнитола вернула на экран пользователя {now} через несколько секунд после "
                f"переключения на {name}: программа машины не пускает в профиль водителя без "
                "входа в аккаунт. В гостевой профиль писать бессмысленно, работа остановлена."
            )
    return DriverProfile(
        target.user_id,
        switched_from=current,
        lines=(
            f"На экране был {was}. Программа переключила магнитолу на профиль водителя {name} "
            "через adb: записанное сохранится в нём. Если после перезагрузки машина снова "
            "покажет гостя, программа переключит ещё раз.",
        ),
    )
