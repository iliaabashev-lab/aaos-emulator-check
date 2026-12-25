"""Закреплённые пакеты Android SDK для цифрового двойника.

sdk_catalog.json снят с индексов dl.google.com 06.12.2026: путь пакета, ревизия,
URL архива, SHA-1 и размер для каждой ОС. Установщик ставит ровно эти архивы, а
не «последнюю версию» sdkmanager, поэтому стенд на ноутбуке и в CI одинаковый.
"""

from __future__ import annotations

import platform
import sys
from datetime import date
from importlib import resources
from typing import Literal

from pydantic import Field

from bz3x_studio.contracts.common import Contract, RelPath

HostOs = Literal["windows", "macosx", "linux"]
HostArch = Literal["x64", "aarch64"]
ImageAbi = Literal["x86_64", "arm64-v8a"]


class SdkArchive(Contract):
    host_os: HostOs | None
    host_arch: HostArch | None
    url: str = Field(pattern=r"^https://dl\.google\.com/android/repository/[A-Za-z0-9._/\-]+\.zip$")
    sha1: str = Field(pattern=r"^[0-9a-f]{40}$")
    size: int = Field(gt=0)

    @property
    def filename(self) -> str:
        return self.url.rsplit("/", 1)[-1]


class SdkPackage(Contract):
    sdk_path: str = Field(pattern=r"^[a-z0-9\-;_.]+$")
    revision: str = Field(pattern=r"^[0-9]+(\.[0-9]+)*$")
    install_dir: RelPath
    archives: tuple[SdkArchive, ...] = Field(min_length=1)
    api_level: int | None = None
    tag: str | None = None
    abi: ImageAbi | None = None
    play_store: bool = False

    def archive_for(self, host_os: HostOs, host_arch: HostArch) -> SdkArchive:
        for archive in self.archives:
            if archive.host_os in (None, host_os) and archive.host_arch in (None, host_arch):
                return archive
        raise LookupError(f"{self.sdk_path}: нет архива для {host_os}/{host_arch}")


class SdkCatalog(Contract):
    captured_at: date
    source: str
    packages: tuple[SdkPackage, ...]

    def package(self, sdk_path: str) -> SdkPackage:
        for package in self.packages:
            if package.sdk_path == sdk_path:
                return package
        raise LookupError(f"пакет {sdk_path} не закреплён в каталоге")

    def system_image(self, image: str, abi: ImageAbi) -> SdkPackage:
        return self.package(f"{image};{abi}")


def load_catalog() -> SdkCatalog:
    text = resources.files("bz3x_studio.twin").joinpath("sdk_catalog.json").read_text("utf-8")
    return SdkCatalog.model_validate_json(text)


def host_platform() -> tuple[HostOs, HostArch]:
    host_os: HostOs = (
        "windows" if sys.platform == "win32" else "macosx" if sys.platform == "darwin" else "linux"
    )
    machine = platform.machine().lower()
    host_arch: HostArch = "aarch64" if machine in ("arm64", "aarch64") else "x64"
    return host_os, host_arch


def image_abi_for_host(host_arch: HostArch) -> ImageAbi:
    """Образ x86_64 не работает на Apple Silicon, arm64 не работает на Intel/AMD."""
    return "arm64-v8a" if host_arch == "aarch64" else "x86_64"
