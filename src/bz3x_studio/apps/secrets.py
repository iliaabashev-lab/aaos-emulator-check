"""Ключ облака ассистента в папке переноса.

Файл config/toy-token.txt оператор кладёт сам, в репозиторий он не попадает (папка config вне
git). План хранит только имя секрета и SHA-256 значения, исполнитель берёт значение отсюда в
момент записи.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

from bz3x_studio.bundle import find_bundle

TOKEN_NAME = "toy_token"  # noqa: S105 - имя секрета, не значение
TOKEN_FILE = "toy-token.txt"  # noqa: S105 - имя файла, не значение


def token_path(config_dir: Path | None = None) -> Path:
    return (config_dir if config_dir is not None else find_bundle().config_dir) / TOKEN_FILE


def read_token(config_dir: Path | None = None) -> str | None:
    """Значение ключа или None, если файла нет или он пустой."""
    path = token_path(config_dir)
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8-sig").strip()
    return value or None


def token_sha256(config_dir: Path | None = None) -> str | None:
    value = read_token(config_dir)
    return hashlib.sha256(value.encode()).hexdigest() if value is not None else None


def secret_resolver(config_dir: Path | None = None) -> Callable[[str], str | None]:
    def lookup(name: str) -> str | None:
        return read_token(config_dir) if name == TOKEN_NAME else None

    return lookup
