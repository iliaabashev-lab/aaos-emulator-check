"""Папка данных программы на ноутбуке оператора.

Корень данных выбирается так, чтобы путь был латинским, без пробелов и не длиннее
100 символов. Причины: Windows ограничивает путь 260 символами (MAX_PATH), а пакеты
Python и архивы бэкапа добавляют к корню до 150 символов вложенности; кириллица и
пробелы ломают часть утилит и передачу файлов через adb. Если у пользователя
Windows кириллическое имя, программа уходит в C:\\bz3x-studio.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from bz3x_studio.identity import VEHICLE_KEY_RE

APP_DIR_NAME = "bz3x-ru-studio"
ENV_DATA_ROOT = "BZ3X_STUDIO_HOME"
ENV_OFFLINE_REPO = "BZ3X_OFFLINE_REPO"
MAX_ROOT_LENGTH = 100
# «~» встречается в коротких именах Windows (C:\Users\RUNNER~1): это ASCII без пробелов.
_SAFE_PATH = re.compile(r"^[A-Za-z0-9._~\-\\/:]+$")


class UnsafePathError(RuntimeError):
    """Не найдено безопасной папки для данных программы."""


def is_transport_safe(path: PurePath | str, *, max_length: int = MAX_ROOT_LENGTH) -> bool:
    text = str(path)
    return 0 < len(text) <= max_length and _SAFE_PATH.fullmatch(text) is not None


def _pure_path_type(platform: str) -> type[PurePath]:
    return PureWindowsPath if platform == "win32" else PurePosixPath


def candidate_roots(env: Mapping[str, str], platform: str) -> list[PurePath]:
    pure = _pure_path_type(platform)
    override = env.get(ENV_DATA_ROOT)
    if override:
        return [pure(override)]
    roots: list[PurePath] = []
    if platform == "win32":
        local = env.get("LOCALAPPDATA")
        if local:
            roots.append(pure(local) / APP_DIR_NAME)
        drive = env.get("SystemDrive", "C:")
        roots.append(pure(drive + "\\") / "bz3x-studio")
    else:
        home = env.get("HOME")
        if home:
            roots.append(pure(home) / f".{APP_DIR_NAME}")
        # Общая папка macOS на случай домашней папки с кириллицей или пробелом. На Linux
        # общих папок без root нет (/tmp и /var/tmp открыты всем): там остаётся
        # переменная BZ3X_STUDIO_HOME.
        if platform == "darwin":
            roots.append(pure("/Users/Shared") / APP_DIR_NAME)
    return roots


def resolve_data_root(env: Mapping[str, str] | None = None, platform: str | None = None) -> Path:
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    rejected: list[str] = []
    for candidate in candidate_roots(env, platform):
        if not is_transport_safe(candidate):
            rejected.append(
                f"{candidate}: не латиница, есть пробел или длиннее {MAX_ROOT_LENGTH} символов"
            )
            continue
        root = Path(str(candidate))
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / f".write-probe-{uuid.uuid4().hex}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            rejected.append(f"{candidate}: запись запрещена ({exc.strerror or exc})")
            continue
        return root
    raise UnsafePathError(
        f"Нет безопасной папки для данных. Задайте переменную {ENV_DATA_ROOT} с коротким "
        "латинским путём без пробелов, например C:\\bz3x-studio. Проверено: " + "; ".join(rejected)
    )


@dataclass(frozen=True, slots=True)
class DataLayout:
    root: Path
    offline_repo_override: Path | None = None

    @classmethod
    def discover(cls, env: Mapping[str, str] | None = None) -> DataLayout:
        env = os.environ if env is None else env
        repo = env.get(ENV_OFFLINE_REPO)
        return cls(root=resolve_data_root(env), offline_repo_override=Path(repo) if repo else None)

    @property
    def registry_db(self) -> Path:
        return self.root / "registry.sqlite3"

    @property
    def offline_repo(self) -> Path:
        return self.offline_repo_override or self.root / "offline_repo"

    @property
    def tmp(self) -> Path:
        return self.root / "tmp"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def twin(self) -> Path:
        return self.root / "twin"

    def vehicle_dir(self, vehicle_key: str) -> Path:
        if not VEHICLE_KEY_RE.fullmatch(vehicle_key):
            raise ValueError(f"неверный ключ автомобиля: {vehicle_key!r}")
        return self.root / "vehicles" / vehicle_key

    def ensure(self) -> None:
        for directory in (self.root, self.tmp, self.logs, self.root / "vehicles"):
            directory.mkdir(parents=True, exist_ok=True)
