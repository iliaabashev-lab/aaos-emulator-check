"""Общие типы и базовая модель всех контрактов данных (раздел 8 ТЗ)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

SCHEMA_VERSION = "1.0"

FINGERPRINT_PATTERN = r"^[^/:\s]+/[^/:\s]+/[^/:\s]+:[^/:\s]+/[^/:\s]+/[^/:\s]+:[^/:\s]+/[^/:\s]+$"
_FINGERPRINT_PARTS = re.compile(
    r"^(?P<brand>[^/:\s]+)/(?P<product>[^/:\s]+)/(?P<device>[^/:\s]+):"
    r"(?P<release>[^/:\s]+)/(?P<id>[^/:\s]+)/(?P<incremental>[^/:\s]+):"
    r"(?P<type>[^/:\s]+)/(?P<tags>[^/:\s]+)$"
)


def canonical_json(data: Any) -> bytes:
    """Канонический JSON: один и тот же объект всегда даёт одни и те же байты и хэш."""
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_fingerprint(fingerprint: str) -> dict[str, str]:
    """Разбирает ro.build.fingerprint вида brand/product/device:release/id/incremental:type/tags."""
    match = _FINGERPRINT_PARTS.fullmatch(fingerprint)
    if match is None:
        raise ValueError(f"строка не похожа на ro.build.fingerprint: {fingerprint!r}")
    return match.groupdict()


def _reject_dot_segments(value: str) -> str:
    if any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("путь не может содержать сегменты '.' и '..'")
    return value


class Contract(BaseModel):
    """Базовая модель: неизменяемая, лишние поля запрещены, значения по умолчанию проверяются."""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)

    def canonical_json(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))

    def digest(self) -> str:
        return sha256_hex(self.canonical_json())


Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.\-]{0,63}$")]
PackageName = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", max_length=255),
]
# Пакет, который pm показывает на машине. Фреймворк Android называется android, без точки
# (двойник AAOS 11, 07.12.2026: из-за него паспорт не собирался). Пакеты, с которыми программа
# сама что-то делает (каталог, откат), остаются PackageName: у ставимого приложения есть точка.
INSTALLED_PACKAGE_PATTERN = r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*$"
InstalledPackage = Annotated[
    str, StringConstraints(pattern=INSTALLED_PACKAGE_PATTERN, max_length=255)
]
# UserHandle: uid = userId * 100000 + appId, uid помещается в int32, поэтому userId <= 21474.
AndroidUserId = Annotated[int, Field(ge=0, le=21474)]
VehicleKey = Annotated[str, StringConstraints(pattern=r"^v-[0-9a-f]{20}$")]
Vin = Annotated[str, StringConstraints(pattern=r"^[A-HJ-NPR-Z0-9]{17}$")]
DeviceSerial = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._\-]{1,64}$")]
BuildFingerprint = Annotated[str, StringConstraints(pattern=FINGERPRINT_PATTERN, max_length=256)]
RelPath = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9._\-]+(/[A-Za-z0-9._\-]+)*$", max_length=200),
    AfterValidator(_reject_dot_segments),
]
# Ссылки на источники факта: id пробы (команда adb) или id подтверждения оператора.
Evidence = Annotated[tuple[Identifier, ...], Field(min_length=1, max_length=32)]
