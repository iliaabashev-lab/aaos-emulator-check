"""Папка переноса: откуда берутся Python, библиотеки, adb и оффлайн-файлы.

Всё, что программе нужно для работы у машины, лежит в самой папке переноса:

    bz3x-perenos/
      bz3x-ru-studio/src/            код
      runtime/<платформа>/python/    Python 3.12 (переносимая сборка)
      runtime/<платформа>/site/      библиотеки по requirements.lock
      runtime/<платформа>/sdk/platform-tools/adb(.exe)
      runtime/<платформа>/manifest.json   SHA-256 каждого файла python/ и site/
      runtime/code-manifest.json     SHA-256 каждого файла кода
      offline_repo/                  APK и архивы SDK по манифесту
      config/                        списки оператора (hide-packages.txt)

Кнопки запускают `runtime/<платформа>/python` с ключом -I: переменные окружения,
пользовательские site-packages и чужие окружения не подмешиваются.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

ENV_BUNDLE = "BZ3X_BUNDLE"
SOURCE_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_MANIFEST = "manifest.json"
CODE_MANIFEST = "code-manifest.json"
HIDE_LIST = "hide-packages.txt"
OVERLAY_LIST = "overlays-enable.txt"
_SKIP_NAMES = frozenset({"__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"})
_SKIP_SUFFIXES = (".pyc", ".pyo")


def platform_tag(system: str | None = None, machine: str | None = None) -> str:
    system = (system or sys.platform).lower()
    machine = (machine or platform.machine()).lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "x86_64"
    if system.startswith("win"):
        return f"windows-{arch}"
    if system == "darwin":
        return f"macos-{arch}"
    return f"linux-{arch}"


@dataclass(frozen=True, slots=True)
class Bundle:
    root: Path
    tag: str

    @property
    def runtime(self) -> Path:
        return self.root / "runtime" / self.tag

    @property
    def python_dir(self) -> Path:
        return self.runtime / "python"

    @property
    def site_dir(self) -> Path:
        return self.runtime / "site"

    @property
    def sdk_root(self) -> Path:
        return self.runtime / "sdk"

    @property
    def adb(self) -> Path:
        name = "adb.exe" if self.tag.startswith("windows") else "adb"
        return self.sdk_root / "platform-tools" / name

    @property
    def project(self) -> Path:
        return self.root / "bz3x-ru-studio"

    @property
    def offline_repo(self) -> Path:
        return self.root / "offline_repo"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def runtime_manifest(self) -> Path:
        return self.runtime / RUNTIME_MANIFEST

    @property
    def code_manifest(self) -> Path:
        return self.root / "runtime" / CODE_MANIFEST

    def hide_list(self) -> tuple[str, ...]:
        """Пакеты, скрытие которых оператор подтвердил: по одному в строке, # комментарий."""
        return _name_list(self.config_dir / HIDE_LIST)

    def overlay_list(self) -> tuple[str, ...]:
        """Наложения прошивки, которые уровень 1А включает: по одному в строке."""
        return _name_list(self.config_dir / OVERLAY_LIST)


def _name_list(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        return ()
    names: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name = line.split("#", 1)[0].strip()
        if name:
            names.append(name)
    return tuple(dict.fromkeys(names))


def find_bundle(env: dict[str, str] | None = None) -> Bundle:
    """Папка переноса: из BZ3X_BUNDLE или папка, в которой лежит проект."""
    env = dict(os.environ) if env is None else env
    explicit = env.get(ENV_BUNDLE)
    root = Path(explicit) if explicit else SOURCE_ROOT.parent
    return Bundle(root.resolve(), platform_tag())


def _walk(base: Path, roots: Iterable[str]) -> list[Path]:
    files: list[Path] = []
    for name in roots:
        top = base / name
        if top.is_file():
            files.append(top)
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_NAMES)
            for filename in sorted(filenames):
                if not filename.endswith(_SKIP_SUFFIXES):
                    files.append(Path(dirpath) / filename)
    return files


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seal_tree(base: Path, roots: Iterable[str]) -> dict[str, str]:
    """SHA-256 каждого файла под base/<root>; ключ: путь от base через /."""
    return {path.relative_to(base).as_posix(): _sha256(path) for path in _walk(base, roots)}


def write_seal(manifest: Path, base: Path, roots: Iterable[str]) -> int:
    files = seal_tree(base, roots)
    payload = {"roots": sorted(roots), "files": files}
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return len(files)


def verify_seal(
    manifest: Path, base: Path, *, progress: Callable[[int], None] | None = None
) -> list[str]:
    """Расхождения с манифестом словами: нет файла, изменён, лишний."""
    if not manifest.is_file():
        return [f"нет манифеста {manifest}"]
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    expected: dict[str, str] = payload["files"]
    problems: list[str] = []
    actual_paths = {p.relative_to(base).as_posix() for p in _walk(base, payload["roots"])}
    for number, (relpath, digest) in enumerate(sorted(expected.items()), start=1):
        path = base / relpath
        if not path.is_file():
            problems.append(f"нет файла {relpath}")
        elif _sha256(path) != digest:
            problems.append(f"изменён {relpath}")
        if progress is not None and number % 500 == 0:
            progress(number)
    problems.extend(f"лишний файл {relpath}" for relpath in sorted(actual_paths - set(expected)))
    return problems


def seal_code(bundle: Bundle) -> int:
    return write_seal(bundle.code_manifest, bundle.project, ["src", "pyproject.toml"])


def verify_code(bundle: Bundle) -> list[str]:
    return verify_seal(bundle.code_manifest, bundle.project)


def seal_runtime(bundle: Bundle) -> int:
    return write_seal(bundle.runtime_manifest, bundle.runtime, ["python", "site"])


def verify_runtime(bundle: Bundle, *, progress: Callable[[int], None] | None = None) -> list[str]:
    return verify_seal(bundle.runtime_manifest, bundle.runtime, progress=progress)
