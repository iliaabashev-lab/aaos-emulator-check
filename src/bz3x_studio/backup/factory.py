"""Снимок состояния машины: заводской архив FACTORY_ORIGINAL и снимок перед визитом.

Снимок читает машину без записи: все настройки (global, а system и secure для
каждого пользователя), списки пакетов по пользователям (с версиями, скрытые,
отключённые), белый список энергосбережения, держателей роли ассистента,
языки, и `dumpsys package` пакетов, которые программа может менять. Этого хватает,
чтобы сверить машину с заводом и вернуть всё, что меняют модули 1–4.

Снимок пишется в папку `<имя>.partial`: каждый файл атомарно, со строкой в
progress.jsonl после записи. Обрыв связи оставляет частичный снимок, повторный
запуск дочитывает только недостающее. Готовый снимок получает index.json и
переименовывается; SHA-256 индекса записывается в реестр. FACTORY_ORIGINAL
снимается один раз за жизнь машины и больше не перезаписывается.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from bz3x_studio.contracts.common import sha256_hex, utc_now
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.orchestrator.actions import DeviceLost, DeviceShell, classify
from bz3x_studio.registry import Backup, VehicleRegistry
from bz3x_studio.registry.store import BackupKind

SNAPSHOT_FORMAT = 1
INDEX_FILE = "index.json"
PROGRESS_FILE = "progress.jsonl"
ITEMS_DIR = "items"
PARTIAL_SUFFIX = ".partial"


class BackupError(RuntimeError):
    """Снимок не снят: причина для оператора."""


class BackupLinkLost(BackupError, DeviceLost):
    """Связь пропала посреди снимка: снятое цело, повтор продолжит с того же места."""


@dataclass(frozen=True, slots=True)
class SnapshotItem:
    name: str
    argv: tuple[str, ...]
    required: bool


def snapshot_items(
    users: Sequence[int], driver_user_id: int, packages: Sequence[str]
) -> list[SnapshotItem]:
    items = [
        SnapshotItem("getprop", ("getprop",), True),
        SnapshotItem("settings_global", ("settings", "list", "global"), True),
        SnapshotItem("deviceidle", ("cmd", "deviceidle", "whitelist"), False),
        SnapshotItem("config", ("am", "get-config"), False),
        SnapshotItem("overlays", ("cmd", "overlay", "list"), False),
    ]
    for user in sorted(set(users)):
        required = user == driver_user_id
        text = str(user)
        items += [
            SnapshotItem(
                f"settings_system_u{user}", ("settings", "--user", text, "list", "system"), required
            ),
            SnapshotItem(
                f"settings_secure_u{user}", ("settings", "--user", text, "list", "secure"), required
            ),
            SnapshotItem(
                f"packages_u{user}",
                ("pm", "list", "packages", "-U", "--show-versioncode", "--user", text),
                required,
            ),
            SnapshotItem(
                f"packages_all_u{user}", ("pm", "list", "packages", "-u", "--user", text), required
            ),
            SnapshotItem(
                f"packages_disabled_u{user}",
                ("pm", "list", "packages", "-d", "--user", text),
                False,
            ),
            SnapshotItem(
                f"assistant_role_u{user}",
                ("cmd", "role", "get-role-holders", "--user", text, "android.app.role.ASSISTANT"),
                False,
            ),
        ]
    for package in sorted(set(packages)):
        items.append(SnapshotItem(f"package_{package}", ("dumpsys", "package", package), False))
    return items


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    path: Path
    index_sha256: str
    size_bytes: int
    failed_optional: tuple[str, ...]


def _write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def _set_aside(path: Path, word: str) -> Path:
    """Папка снимка, которой нельзя пользоваться, остаётся рядом под другим именем."""
    number = 1
    while (target := path.with_name(f"{path.name}.{word}-{number}")).exists():
        number += 1
    path.replace(target)
    return target


def _done_items(partial: Path) -> dict[str, dict[str, object]]:
    """Уже снятые файлы частичного снимка, у которых совпал SHA-256."""
    progress = partial / PROGRESS_FILE
    done: dict[str, dict[str, object]] = {}
    if not progress.is_file():
        return done
    for line in progress.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        path = partial / ITEMS_DIR / f"{record['name']}.txt"
        if path.is_file() and sha256_hex(path.read_bytes()) == record.get("sha256"):
            done[str(record["name"])] = record
    return done


def _partial_header(meta: Path) -> object:
    try:
        return json.loads(meta.read_text(encoding="utf-8")).get("header")
    except (OSError, ValueError, AttributeError):
        return None


def take_snapshot(
    shell: DeviceShell,
    destination: Path,
    *,
    kind: BackupKind,
    header: dict[str, object],
    items: Sequence[SnapshotItem],
    notify: Callable[[str], None] = print,
    clock: Callable[[], datetime] = utc_now,
) -> SnapshotResult:
    """Снимает снимок в destination (папки ещё нет).

    Обрыв связи: BackupError, частичный снимок остаётся для докачки.
    """
    if destination.exists():
        raise BackupError(f"Папка снимка {destination} уже есть: снимок не перезаписывается.")
    partial = destination.with_name(destination.name + PARTIAL_SUFFIX)
    meta = partial / "meta.json"
    if partial.exists() and _partial_header(meta) != header:
        # Другая машина, сборка или профиль водителя: части разных снимков не смешиваются.
        kept = _set_aside(partial, "other")
        notify(
            f"Начатый раньше снимок не от этой машины, сборки или профиля: отложен в {kept.name}."
        )
    (partial / ITEMS_DIR).mkdir(parents=True, exist_ok=True)
    if not meta.is_file():
        _write_atomic(meta, json.dumps({"header": header}, ensure_ascii=False).encode("utf-8"))
    done = _done_items(partial)
    if done:
        notify(f"Продолжаю снимок: уже снято {len(done)} из {len(items)}.")
    progress = (partial / PROGRESS_FILE).open("a", encoding="utf-8")
    try:
        for number, item in enumerate(items, start=1):
            if item.name in done:
                continue
            notify(f"Снимок {number}/{len(items)}: {' '.join(item.argv)}")
            try:
                result = shell(item.argv)
            except subprocess.TimeoutExpired as exc:
                raise BackupLinkLost(
                    f"Машина не ответила за {exc.timeout:.0f} с на «{' '.join(item.argv)}». "
                    "Снимок продолжится с этого места при повторном запуске."
                ) from exc
            output = (result.stderr + "\n" + result.stdout).strip()
            if result.returncode != 0 and isinstance(classify(output), DeviceLost):
                raise BackupLinkLost(
                    f"Связь с машиной пропала: {output}. Снимок продолжится при повторном запуске."
                )
            if result.returncode != 0 and item.required:
                raise BackupError(
                    f"Обязательная часть снимка не прочитана: {' '.join(item.argv)}: "
                    f"код {result.returncode}: {output or 'нет вывода'}"
                )
            if item.required and not result.stdout.strip():
                raise BackupError(
                    f"Обязательная часть снимка пустая: {' '.join(item.argv)}. В машине ничего не "
                    "менялось."
                )
            data = result.stdout.encode("utf-8")
            _write_atomic(partial / ITEMS_DIR / f"{item.name}.txt", data)
            record: dict[str, object] = {
                "name": item.name,
                "argv": list(item.argv),
                "returncode": result.returncode,
                "stderr": result.stderr.strip()[:500],
                "sha256": sha256_hex(data),
                "bytes": len(data),
            }
            progress.write(json.dumps(record, ensure_ascii=False) + "\n")
            progress.flush()
            os.fsync(progress.fileno())
            done[item.name] = record
    finally:
        progress.close()
    records = [done[item.name] for item in items]
    index = {
        "format": SNAPSHOT_FORMAT,
        "kind": kind,
        "header": header,
        "created_at": clock().isoformat(),
        "items": records,
    }
    index_bytes = (json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    _write_atomic(partial / INDEX_FILE, index_bytes)
    (partial / PROGRESS_FILE).unlink()
    meta.unlink()
    partial.replace(destination)
    digest = sha256_hex(index_bytes)
    # Снимок перечитывается с диска: без подтверждения запись в машину не начинается.
    problems = verify_snapshot(destination, digest)
    if problems:
        kept = _set_aside(destination, "broken")
        raise BackupError(
            f"Снимок не подтвердился при чтении с диска ({'; '.join(problems)}), отложен в "
            f"{kept.name}. Проверьте диск ноутбука. В машине ничего не менялось."
        )
    return _result(destination, index, digest, len(index_bytes))


def _result(path: Path, index: dict[str, Any], digest: str, index_bytes: int) -> SnapshotResult:
    records = index["items"]
    failed = tuple(str(item["name"]) for item in records if item["returncode"] != 0)
    size = sum(int(str(item["bytes"])) for item in records) + index_bytes
    return SnapshotResult(path, digest, size, failed)


def _adopt(path: Path, header: dict[str, object]) -> SnapshotResult | None:
    """Целый снимок этой же машины без записи в реестре (сбой ноутбука сразу после снимка)."""
    try:
        data = (path / INDEX_FILE).read_bytes()
        index = json.loads(data.decode("utf-8"))
        digest = sha256_hex(data)
        if index["header"] != header or verify_snapshot(path, digest):
            return None
        return _result(path, index, digest, len(data))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def verify_snapshot(path: Path, index_sha256: str) -> list[str]:
    """Расхождения снимка с индексом и реестром; пустой список, если снимок цел."""
    index_path = path / INDEX_FILE
    if not index_path.is_file():
        return [f"нет файла {INDEX_FILE}"]
    data = index_path.read_bytes()
    problems: list[str] = []
    if sha256_hex(data) != index_sha256:
        problems.append(f"{INDEX_FILE} изменён после записи в реестр")
    index = json.loads(data.decode("utf-8"))
    for record in index.get("items", []):
        item = path / ITEMS_DIR / f"{record['name']}.txt"
        if not item.is_file():
            problems.append(f"нет файла {item.name}")
        elif sha256_hex(item.read_bytes()) != record["sha256"]:
            problems.append(f"файл {item.name} изменён")
    return problems


def snapshot_header(profile: VehicleProfile) -> dict[str, object]:
    return {
        "vehicle_key": profile.vehicle_key,
        "device_serial": profile.identity.device_serial,
        "fingerprint": profile.build.fingerprint,
        "driver_user_id": profile.users.driver_user_id,
    }


def backups_dir(vehicle_dir: Path) -> Path:
    return vehicle_dir / "backups"


@dataclass(frozen=True, slots=True)
class BackupOutcome:
    backup: Backup
    created: bool
    failed_optional: tuple[str, ...]


def ensure_snapshot(
    shell: DeviceShell,
    registry: VehicleRegistry,
    *,
    data_root: Path,
    vehicle_dir: Path,
    profile: VehicleProfile,
    visit_id: str,
    kind: BackupKind,
    packages: Sequence[str],
    notify: Callable[[str], None] = print,
    clock: Callable[[], datetime] = utc_now,
) -> BackupOutcome:
    """Заводской архив: уже есть, значит проверяется и возвращается; нет, значит снимается.

    PRE_VISIT снимается на каждом визите заново.
    """
    if kind == "FACTORY_ORIGINAL":
        existing = registry.factory_original(profile.vehicle_key)
        if existing is not None:
            problems = verify_snapshot(data_root / existing.archive_relpath, existing.index_sha256)
            if problems:
                raise BackupError(
                    "Заводской архив повреждён: " + "; ".join(problems) + ". Запись запрещена: "
                    "восстановите папку архива из резервной копии ноутбука."
                )
            notify("Заводской архив FACTORY_ORIGINAL уже есть и цел: новый не снимается.")
            return BackupOutcome(existing, False, ())
        name = "FACTORY_ORIGINAL"
    else:
        name = f"{kind}-{clock().strftime('%Y%m%dT%H%M%SZ')}"
        stale = sorted(backups_dir(vehicle_dir).glob(f"{kind}-*{PARTIAL_SUFFIX}"))
        if stale:
            name = stale[-1].name.removesuffix(PARTIAL_SUFFIX)
    destination = backups_dir(vehicle_dir) / name
    items = snapshot_items(
        [user.user_id for user in profile.users.users], profile.users.driver_user_id, packages
    )
    header = snapshot_header(profile)
    result = _adopt(destination, header) if destination.exists() else None
    if result is not None:
        notify("Снимок этой машины уже лежит на диске и цел: вношу его в реестр.")
    else:
        if destination.exists():
            _set_aside(destination, "unregistered")
        result = take_snapshot(
            shell,
            destination,
            kind=kind,
            header=header,
            items=items,
            notify=notify,
            clock=clock,
        )
    relpath = destination.relative_to(data_root).as_posix()
    try:
        backup = registry.register_backup(
            visit_id=visit_id,
            kind=kind,
            content="state_snapshot",
            archive_relpath=relpath,
            index_sha256=result.index_sha256,
            size_bytes=result.size_bytes,
        )
    except Exception:
        # Без записи в реестре снимок не учитывается: папка уходит в *.unregistered
        # (для разбора), и повторный запуск снимает архив заново.
        if destination.exists():
            _set_aside(destination, "unregistered")
        raise
    return BackupOutcome(backup, True, result.failed_optional)
