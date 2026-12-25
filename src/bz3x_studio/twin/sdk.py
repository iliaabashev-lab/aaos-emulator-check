"""Установка закреплённых пакетов SDK: загрузка с докачкой, сверка SHA-1, распаковка.

Пакет ставится в отдельную папку SDK двойника и не трогает Android Studio и другие
SDK на ноутбуке. Повторный запуск ничего не делает, если стоит та же ревизия.
Прежняя версия пакета не удаляется, а переименовывается рядом.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from bz3x_studio.twin.catalog import HostArch, HostOs, SdkArchive, SdkPackage

PIN_FILE = ".bz3x-pin.json"
CHUNK = 1024 * 1024


class SdkInstallError(RuntimeError):
    """Пакет SDK не установлен."""


def _sha1_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha1(usedforsecurity=False)
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def archive_matches(path: Path, archive: SdkArchive) -> bool:
    if not path.is_file() or path.stat().st_size != archive.size:
        return False
    return _sha1_and_size(path)[0] == archive.sha1


def download(
    archive: SdkArchive, destination: Path, progress: Callable[[int, int], None] | None = None
) -> Path:
    """Скачивает архив с докачкой после обрыва и проверяет SHA-1 и размер."""
    if archive_matches(destination, archive):
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset > archive.size:
        partial.replace(destination.with_name(destination.name + f".bad-{uuid.uuid4().hex[:8]}"))
        offset = 0
    if offset < archive.size:
        if not archive.url.startswith("https://dl.google.com/"):
            raise SdkInstallError(f"{archive.url}: загрузка разрешена только с dl.google.com")
        # Схема и хост проверены выше и в модели SdkArchive: file: и прочие схемы невозможны.
        request = urllib.request.Request(archive.url)  # noqa: S310
        if offset:
            request.add_header("Range", f"bytes={offset}-")
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            if offset and getattr(response, "status", 200) != 206:
                offset = 0
            with partial.open("ab" if offset else "wb") as handle:
                written = offset
                while chunk := response.read(CHUNK):
                    handle.write(chunk)
                    written += len(chunk)
                    if progress is not None:
                        progress(written, archive.size)
    sha1, size = _sha1_and_size(partial)
    if size != archive.size or sha1 != archive.sha1:
        partial.replace(destination.with_name(destination.name + f".bad-{uuid.uuid4().hex[:8]}"))
        raise SdkInstallError(
            f"{archive.filename}: контрольная сумма не совпала (размер {size}, SHA-1 {sha1}). "
            "Файл отложен с суффиксом .bad, повторите загрузку."
        )
    partial.replace(destination)
    return destination


def _safe_member(name: str) -> PurePosixPath:
    member = PurePosixPath(name)
    if member.is_absolute() or ".." in member.parts or (member.parts and ":" in member.parts[0]):
        raise SdkInstallError(f"небезопасный путь в архиве: {name!r}")
    return member


def extract_archive(zip_path: Path, staging: Path) -> Path:
    """Распаковывает архив с сохранением прав запуска и ссылок (нужно на macOS и Linux)."""
    staging.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(zip_path) as bundle:
        for info in bundle.infolist():
            member = _safe_member(info.filename)
            target = staging.joinpath(*member.parts)
            mode = (info.external_attr >> 16) & 0xFFFF
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode) and sys.platform != "win32":
                os.symlink(bundle.read(info).decode("utf-8"), target)
                continue
            with bundle.open(info) as source, target.open("wb") as sink:
                shutil.copyfileobj(source, sink, CHUNK)
            if mode & 0o111 and sys.platform != "win32":
                target.chmod(mode & 0o777)
    roots = list(staging.iterdir())
    if len(roots) != 1 or not roots[0].is_dir():
        raise SdkInstallError(f"{zip_path.name}: ожидалась одна корневая папка в архиве")
    return roots[0]


def installed_pin(sdk_root: Path, package: SdkPackage) -> dict[str, str] | None:
    pin = sdk_root / package.install_dir / PIN_FILE
    if not pin.is_file():
        return None
    data: dict[str, str] = json.loads(pin.read_text(encoding="utf-8"))
    return data


def is_installed(sdk_root: Path, package: SdkPackage) -> bool:
    pin = installed_pin(sdk_root, package)
    return pin is not None and pin.get("revision") == package.revision


def ensure_sdk_layout(sdk_root: Path) -> None:
    # Эмулятор считает корень SDK верным, только если в нём есть папка platforms.
    (sdk_root / "platforms").mkdir(parents=True, exist_ok=True)


def install_package(
    package: SdkPackage,
    sdk_root: Path,
    cache_dir: Path,
    host: tuple[HostOs, HostArch],
    *,
    archives_dir: Path | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> Path:
    ensure_sdk_layout(sdk_root)
    target = sdk_root / package.install_dir
    if is_installed(sdk_root, package):
        return target
    archive = package.archive_for(*host)
    local = archives_dir / archive.filename if archives_dir else None
    if local is not None and local.is_file():
        if not archive_matches(local, archive):
            raise SdkInstallError(f"{local}: архив не совпадает с закреплённым SHA-1")
        zip_path = local
    else:
        zip_path = download(archive, cache_dir / archive.filename, progress)
    staging = sdk_root / ".staging" / uuid.uuid4().hex
    root = extract_archive(zip_path, staging)
    if target.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        target.replace(target.with_name(f"{target.name}.old-{stamp}"))
    target.parent.mkdir(parents=True, exist_ok=True)
    root.replace(target)
    staging.rmdir()
    pin = {
        "sdk_path": package.sdk_path,
        "revision": package.revision,
        "sha1": archive.sha1,
        "archive": archive.filename,
    }
    (target / PIN_FILE).write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
    return target
