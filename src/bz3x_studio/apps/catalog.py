"""Каталог приложений оффлайн-репозитория: `offline_repo/apps/catalog.json`.

Файл в машину попадает, только если он записан в каталоге: пакет, версия,
SHA-256 и размер каждого файла набора. Команда `apps add` читает APK, проверяет,
что он встанет на машину (Android 11, arm64, без обязательных сервисов Google),
копирует файлы в `apps/<пакет>/<версия>/` под постоянными именами и пишет запись.
Перед записью в машину файлы сверяются с каталогом заново.

Разрешения выдаются только из короткого списка ниже и только те, что приложение
само запрашивает: так навигатор получает геопозицию, ассистент микрофон, а
лишнего доступа программа не раздаёт.
"""

from __future__ import annotations

import json
import shutil
import zipfile
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field, ValidationError, model_validator

from bz3x_studio.apps.apk import (
    FOREGROUND_MICROPHONE,
    ApkError,
    ApkInfo,
    ApkSet,
    compatibility,
    file_sha256,
    read_apk_set,
    select_for_device,
)
from bz3x_studio.contracts.common import Contract, PackageName, RelPath, Sha256Hex, utc_now
from bz3x_studio.contracts.rollback_manifest import ComponentName, PermissionName
from bz3x_studio.contracts.vehicle_profile import is_protected_package_name
from bz3x_studio.orchestrator.actions import ActionError

CATALOG_DIR = "apps"
CATALOG_FILE = "catalog.json"
# Целевая машина: Android 11 (PLAN.md). Без паспорта машины набор проверяется под API 30;
# с паспортом под API машины из него (apps add берёт последний паспорт, ключ --device-sdk).
TARGET_SDK = 30

ASSISTANT_PACKAGE = "ru.bz3x.assistant"
ASSISTANT_MAIN = ".MainActivity"
# Внутри APK Тоя: перевод экранов магнитолы и предупреждения приборки.
DICTIONARIES = ("assets/zh-ru.tsv", "assets/meter-ru.tsv")
ASSISTANT_LISTENER = ".cluster.NavListener"
ASSISTANT_CLUSTER = ".cluster.ClusterActivity"

RECORD_AUDIO = "android.permission.RECORD_AUDIO"
BIND_LISTENER = "android.permission.BIND_NOTIFICATION_LISTENER_SERVICE"
BOOT_COMPLETED = "android.intent.action.BOOT_COMPLETED"
LOCKED_BOOT_COMPLETED = "android.intent.action.LOCKED_BOOT_COMPLETED"
ASSISTANT_PERMISSIONS = (
    RECORD_AUDIO,
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.RECEIVE_BOOT_COMPLETED",
)

# Разрешения, которые программа выдаёт сама: API, с которого разрешение выдаётся
# командой pm grant, и API, после которого оно больше не runtime (None: действует).
GRANTABLE: dict[str, tuple[int, int | None]] = {
    RECORD_AUDIO: (23, None),
    "android.permission.READ_CONTACTS": (23, None),
    "android.permission.CALL_PHONE": (23, None),
    "android.permission.READ_PHONE_STATE": (23, None),
    "android.car.permission.CAR_SPEED": (28, None),
    "android.permission.ACCESS_FINE_LOCATION": (23, None),
    "android.permission.ACCESS_COARSE_LOCATION": (23, None),
    "android.permission.READ_EXTERNAL_STORAGE": (23, 32),
    "android.permission.WRITE_EXTERNAL_STORAGE": (23, 32),
    "android.permission.BLUETOOTH_CONNECT": (31, None),
    "android.permission.POST_NOTIFICATIONS": (33, None),
    "android.permission.READ_MEDIA_AUDIO": (33, None),
    "android.permission.READ_MEDIA_VIDEO": (33, None),
    "android.permission.READ_MEDIA_IMAGES": (33, None),
}

# Приложения, которые должны работать в фоне: навигатор ведёт по маршруту, музыка играет.
BACKGROUND_PACKAGES = frozenset({"ru.yandex.yandexnavi", "ru.yandex.music", ASSISTANT_PACKAGE})


class CatalogError(ValueError):
    """Каталог не читается или набор APK не принят: причина в тексте."""


class AppRole(StrEnum):
    ASSISTANT = "assistant"
    APP = "app"


class CatalogFile(Contract):
    path: RelPath
    sha256: Sha256Hex
    size_bytes: int = Field(ge=1)
    split: str | None = Field(default=None, max_length=120)


class CatalogApp(Contract):
    package: PackageName
    version_code: int = Field(ge=0)
    version_name: str | None = Field(default=None, max_length=120)
    role: AppRole
    min_sdk: int = Field(ge=1)
    abis: tuple[str, ...] = Field(default=(), max_length=16)
    files: tuple[CatalogFile, ...] = Field(min_length=1, max_length=64)
    permissions: tuple[str, ...] = Field(default=(), max_length=512)
    grants: tuple[PermissionName, ...] = Field(default=(), max_length=32)
    background: bool = False
    launch: ComponentName | None = None
    listener: ComponentName | None = None
    cluster_activity: ComponentName | None = None
    warnings: tuple[str, ...] = Field(default=(), max_length=32)
    added_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> CatalogApp:
        if self.files[0].split is not None or any(f.split is None for f in self.files[1:]):
            raise ValueError(f"{self.package}: первым идёт базовый APK, за ним разделы split")
        if (self.role is AppRole.ASSISTANT) != (self.package == ASSISTANT_PACKAGE):
            raise ValueError(f"{self.package}: роль ассистента только у {ASSISTANT_PACKAGE}")
        missing = set(self.grants) - set(self.permissions)
        if missing:
            raise ValueError(f"{self.package}: выдача незапрошенных разрешений {sorted(missing)}")
        for component in (self.launch, self.listener, self.cluster_activity):
            if component is not None and not component.startswith(self.package + "/"):
                raise ValueError(f"{self.package}: компонент {component} из другого пакета")
        return self

    @property
    def shas(self) -> tuple[str, ...]:
        return tuple(item.sha256 for item in self.files)

    @property
    def size_bytes(self) -> int:
        return sum(item.size_bytes for item in self.files)

    def grants_for(self, sdk: int) -> tuple[str, ...]:
        """Разрешения, которые на этой версии Android выдаются командой pm grant."""
        found: list[str] = []
        for permission in self.grants:
            low, high = GRANTABLE.get(permission, (10_000, None))
            if low <= sdk and (high is None or sdk <= high):
                found.append(permission)
        return tuple(found)


class AppCatalog(Contract):
    schema_version: Literal["1.0"] = "1.0"
    apps: tuple[CatalogApp, ...] = Field(default=(), max_length=256)

    @model_validator(mode="after")
    def _unique(self) -> AppCatalog:
        names = [app.package for app in self.apps]
        if names != sorted(names) or len(names) != len(set(names)):
            raise ValueError("пакеты в каталоге должны идти по алфавиту без повторов")
        paths = [item.path.lower() for app in self.apps for item in app.files]
        if len(paths) != len(set(paths)):
            raise ValueError("пути файлов в каталоге повторяются")
        return self

    def app(self, package: str) -> CatalogApp | None:
        return next((app for app in self.apps if app.package == package), None)

    @property
    def assistant(self) -> CatalogApp | None:
        return next((app for app in self.apps if app.role is AppRole.ASSISTANT), None)

    @property
    def regular(self) -> tuple[CatalogApp, ...]:
        return tuple(app for app in self.apps if app.role is AppRole.APP)

    def with_app(self, app: CatalogApp) -> AppCatalog:
        others = [item for item in self.apps if item.package != app.package]
        return AppCatalog(apps=tuple(sorted([*others, app], key=lambda item: item.package)))


def catalog_path(repo: Path) -> Path:
    return repo / CATALOG_DIR / CATALOG_FILE


def load_catalog(repo: Path) -> AppCatalog:
    """Пустой каталог, если файла нет; повреждённый файл останавливает работу."""
    path = catalog_path(repo)
    if not path.is_file():
        return AppCatalog()
    try:
        return AppCatalog.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        raise CatalogError(f"Каталог {path} повреждён: {exc.errors()[0]['msg']}") from exc


def save_catalog(repo: Path, catalog: AppCatalog) -> Path:
    path = catalog_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(catalog.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)
    return path


def verify_app_files(repo: Path, app: CatalogApp) -> list[str]:
    """Расхождения файлов приложения с каталогом; пустой список, если всё на месте."""
    problems: list[str] = []
    for item in app.files:
        path = repo / item.path
        if not path.is_file():
            problems.append(f"нет файла {item.path}")
            continue
        sha, size = file_sha256(path)
        if (sha, size) != (item.sha256, item.size_bytes):
            problems.append(f"файл {item.path} изменён или повреждён")
    return problems


def dictionary_sizes(repo: Path, app: CatalogApp) -> dict[str, int]:
    """Строк в словарях перевода внутри APK Тоя; словаря нет или он пуст: 0.

    Перевод экрана появился в Тое 1.0.11: с прежней версией визит пройдёт, а экран
    останется китайским.
    """
    sizes = dict.fromkeys(DICTIONARIES, 0)
    try:
        with zipfile.ZipFile(repo / app.files[0].path) as archive:
            for name in set(DICTIONARIES) & set(archive.namelist()):
                sizes[name] = len(archive.read(name).splitlines())
    except (OSError, zipfile.BadZipFile):
        pass  # целость файла сверяет verify_app_files
    return sizes


def file_index(repo: Path, apps: tuple[CatalogApp, ...]) -> dict[str, Path]:
    """SHA-256 -> путь на ноутбуке для заливки в машину."""
    return {item.sha256: repo / item.path for app in apps for item in app.files}


def asset_resolver(repo: Path, catalog: AppCatalog) -> Callable[[str], Path]:
    """Файл для заливки по SHA-256 из каталога; неизвестный SHA-256 останавливает шаг."""
    index = file_index(repo, catalog.apps)

    def resolve(sha256: str) -> Path:
        path = index.get(sha256)
        if path is None or not path.is_file():
            raise ActionError(
                f"файла с SHA-256 {sha256[:12]}… нет в каталоге оффлайн-репозитория {repo}"
            )
        return path

    return resolve


def _short(package: str, component: str) -> str:
    return f"{package}/{component}"


def assistant_check(info: ApkInfo) -> tuple[list[str], list[str], dict[str, str | None]]:
    """Требования MISSING_ASSETS.md, раздел 2: проблемы, предупреждения, компоненты."""
    problems: list[str] = []
    warnings: list[str] = []
    package = info.package
    if package != ASSISTANT_PACKAGE:
        problems.append(f"пакет ассистента должен называться {ASSISTANT_PACKAGE}, а не {package}")
    missing = [name for name in ASSISTANT_PERMISSIONS if name not in info.permissions]
    if missing:
        problems.append("не запрошены разрешения: " + ", ".join(missing))
    if not any(s.foreground_types & FOREGROUND_MICROPHONE for s in info.find("service")):
        problems.append('нет службы с foregroundServiceType="microphone"')
    receivers = info.find("receiver")
    if not any(BOOT_COMPLETED in item.actions for item in receivers):
        problems.append("нет приёмника BOOT_COMPLETED: после перезапуска ассистент не поднимется")
    if not any(LOCKED_BOOT_COMPLETED in item.actions for item in receivers):
        warnings.append("нет приёмника LOCKED_BOOT_COMPLETED: старт только после входа водителя")
    main = info.component(ASSISTANT_MAIN)
    if main is None or main.kind != "activity":
        problems.append(f"нет экрана запуска {package}/{ASSISTANT_MAIN}")
    listener = info.component(ASSISTANT_LISTENER)
    cluster = info.component(ASSISTANT_CLUSTER)
    bridge = (
        listener is not None
        and listener.kind == "service"
        and listener.permission == BIND_LISTENER
        and cluster is not None
        and cluster.kind == "activity"
    )
    if not bridge:
        warnings.append(
            "нет компонентов моста приборки (.cluster.NavListener со службой уведомлений и "
            ".cluster.ClusterActivity): модуль 2 будет пропущен"
        )
    components = {
        "launch": _short(package, ASSISTANT_MAIN) if main is not None else None,
        "listener": _short(package, ASSISTANT_LISTENER) if bridge else None,
        "cluster_activity": _short(package, ASSISTANT_CLUSTER) if bridge else None,
    }
    return problems, warnings, components


def _destination(apk_set: ApkSet) -> list[tuple[Path, str]]:
    folder = Path(CATALOG_DIR) / apk_set.info.package / str(apk_set.info.version_code)
    names = [(apk_set.base.path, (folder / "base.apk").as_posix())]
    names += [
        (item.path, (folder / f"split_{item.info.split}.apk").as_posix()) for item in apk_set.splits
    ]
    return names


def add_app(
    repo: Path,
    source: Path,
    *,
    assistant: bool = False,
    background: bool | None = None,
    now: datetime | None = None,
    device_sdk: int = TARGET_SDK,
) -> CatalogApp:
    """Принять набор APK в каталог; файлы копируются в apps/<пакет>/<версия>/.

    device_sdk: API машины, под которую проверяется набор (minSdk, ABI и т. п.).
    """
    try:
        full_set = read_apk_set(source)
    except ApkError as exc:
        raise CatalogError(str(exc)) from exc
    apk_set = select_for_device(full_set)
    info = apk_set.info
    if is_protected_package_name(info.package):
        raise CatalogError(f"{info.package}: пакеты производителя и Android ставить запрещено")
    if (info.package == ASSISTANT_PACKAGE) != assistant:
        raise CatalogError(
            f"Ассистент {ASSISTANT_PACKAGE} добавляется ключом --assistant, другие пакеты без него"
        )
    compat = compatibility(full_set, sdk=device_sdk)
    problems = list(compat.problems)
    warnings = list(compat.warnings)
    components: dict[str, str | None] = {"launch": None, "listener": None, "cluster_activity": None}
    if assistant:
        extra, notes, components = assistant_check(info)
        problems += extra
        warnings += notes
    if problems:
        raise CatalogError(f"{info.package} не встанет на машину: " + "; ".join(problems) + ".")
    files: list[CatalogFile] = []
    for (path, relpath), item in zip(_destination(apk_set), apk_set.files, strict=True):
        target = repo / relpath
        if path.resolve() != target.resolve():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        sha, size = file_sha256(target)
        if (sha, size) != (item.sha256, item.size_bytes):
            raise CatalogError(f"{relpath}: копия не совпала с исходным файлом, повторите")
        files.append(CatalogFile(path=relpath, sha256=sha, size_bytes=size, split=item.info.split))
    wants_background = info.package in BACKGROUND_PACKAGES if background is None else background
    app = CatalogApp(
        package=info.package,
        version_code=info.version_code,
        version_name=info.version_name,
        role=AppRole.ASSISTANT if assistant else AppRole.APP,
        min_sdk=info.min_sdk,
        abis=apk_set.abis,
        files=tuple(files),
        permissions=info.permissions,
        grants=tuple(name for name in info.permissions if name in GRANTABLE),
        background=wants_background,
        launch=components["launch"],
        listener=components["listener"],
        cluster_activity=components["cluster_activity"],
        warnings=tuple(warnings),
        added_at=now or utc_now(),
    )
    save_catalog(repo, load_catalog(repo).with_app(app))
    return app
