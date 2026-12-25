"""Оффлайн-репозиторий: APK, модели ONNX, голоса TTS, шрифты, утилиты Android.

Манифест (offline_repo/manifest.json) лежит в git и закрепляет каждую единицу по
SHA-256 и размеру. Сами файлы лежат вне git, в папке данных или на внешнем диске
(переменная BZ3X_OFFLINE_REPO). Проверка строгая: отсутствующий, изменённый или
лишний файл блокирует работу (раздел 1.3 ТЗ, правило Strict Pinning).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from bz3x_studio.contracts.common import Contract, Identifier, RelPath, Sha256Hex, utc_now

MANIFEST_NAME = "manifest.json"
CHUNK_SIZE = 1024 * 1024
# Папку apps/ сверяет свой каталог (apps/catalog.json): оператор добавляет APK на месте.
CATALOG_PREFIX = "apps/"


class AssetKind(StrEnum):
    ANDROID_TOOL = "android_tool"
    EMULATOR = "emulator"
    SYSTEM_IMAGE = "system_image"
    APK = "apk"
    ONNX_MODEL = "onnx_model"
    TTS_VOICE = "tts_voice"
    FONT = "font"
    MAP_DATA = "map_data"
    OTHER = "other"


class OfflineAsset(Contract):
    path: RelPath
    kind: AssetKind
    version: str = Field(min_length=1, max_length=64)
    sha256: Sha256Hex
    size_bytes: int = Field(ge=0)
    source: str = Field(min_length=1, max_length=300)
    upstream_sha1: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    license: str | None = Field(default=None, max_length=120)
    required_by: tuple[Identifier, ...] = Field(min_length=1, max_length=16)


class OfflineManifest(Contract):
    schema_version: Literal["1.0"] = "1.0"
    updated_at: AwareDatetime
    assets: tuple[OfflineAsset, ...] = Field(default=(), max_length=4096)

    @model_validator(mode="after")
    def _sorted_unique(self) -> OfflineManifest:
        paths = [asset.path for asset in self.assets]
        if paths != sorted(paths):
            raise ValueError("записи манифеста должны идти по алфавиту путей")
        lowered = [path.lower() for path in paths]
        if len(lowered) != len(set(lowered)):
            raise ValueError("пути повторяются (с учётом регистра Windows и macOS)")
        return self

    def with_asset(self, asset: OfflineAsset, *, now: datetime | None = None) -> OfflineManifest:
        others = [item for item in self.assets if item.path.lower() != asset.path.lower()]
        assets = tuple(sorted([*others, asset], key=lambda item: item.path))
        return OfflineManifest(updated_at=now or utc_now(), assets=assets)


def hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def load_manifest(path: Path) -> OfflineManifest:
    return OfflineManifest.model_validate_json(path.read_bytes())


def save_manifest(path: Path, manifest: OfflineManifest) -> None:
    text = json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)


def make_asset(
    repo_root: Path,
    relpath: str,
    *,
    kind: AssetKind,
    version: str,
    source: str,
    required_by: tuple[str, ...],
    upstream_sha1: str | None = None,
    license_name: str | None = None,
) -> OfflineAsset:
    file_path = repo_root / relpath
    sha256, size = hash_file(file_path)
    if upstream_sha1 is not None:
        sha1 = hashlib.sha1(usedforsecurity=False)
        with file_path.open("rb") as handle:
            while chunk := handle.read(CHUNK_SIZE):
                sha1.update(chunk)
        if sha1.hexdigest() != upstream_sha1:
            raise ValueError(f"{relpath}: SHA-1 не совпадает с контрольной суммой издателя")
    return OfflineAsset(
        path=relpath,
        kind=kind,
        version=version,
        sha256=sha256,
        size_bytes=size,
        source=source,
        upstream_sha1=upstream_sha1,
        license=license_name,
        required_by=required_by,
    )


@dataclass(frozen=True, slots=True)
class VerificationReport:
    missing: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()
    unexpected: tuple[str, ...] = ()
    checked: int = 0
    details: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not (self.missing or self.mismatched or self.unexpected)


# Служебные файлы, которые ОС кладёт сама: Finder (.DS_Store), macOS на флешках
# exFAT/FAT (._имя), Проводник (Thumbs.db, desktop.ini). Архивами они не являются.
_OS_LITTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def is_os_litter(name: str) -> bool:
    return name in _OS_LITTER or name.startswith("._")


def verify_repository(
    repo_root: Path, manifest: OfflineManifest, *, only_kinds: set[AssetKind] | None = None
) -> VerificationReport:
    missing: list[str] = []
    mismatched: list[str] = []
    details: dict[str, str] = {}
    checked = 0
    listed = {asset.path for asset in manifest.assets}
    for asset in manifest.assets:
        if only_kinds is not None and asset.kind not in only_kinds:
            continue
        file_path = repo_root / asset.path
        if not file_path.is_file():
            missing.append(asset.path)
            continue
        checked += 1
        sha256, size = hash_file(file_path)
        if size != asset.size_bytes or sha256 != asset.sha256:
            mismatched.append(asset.path)
            details[asset.path] = (
                f"ожидалось {asset.size_bytes} байт {asset.sha256[:12]}…, "
                f"найдено {size} байт {sha256[:12]}…"
            )
    unexpected = []
    if only_kinds is None and repo_root.is_dir():
        for file_path in sorted(repo_root.rglob("*")):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(repo_root).as_posix()
            if is_os_litter(file_path.name) or relative.startswith(CATALOG_PREFIX):
                continue
            if relative != MANIFEST_NAME and relative not in listed:
                unexpected.append(relative)
    return VerificationReport(
        missing=tuple(missing),
        mismatched=tuple(mismatched),
        unexpected=tuple(unexpected),
        checked=checked,
        details=details,
    )
