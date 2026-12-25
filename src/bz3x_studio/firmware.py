"""Кнопка 0: флешка с прошивкой магнитолы и приборки.

Русскую прошивку GTMC ставит сама машина штатным обновлением с флешки, а не программа
через adb: так legacyref переводил на русский и магнитолу, и приборку. На флешке:

    svautoupdate.flag                флаг автообновления
    <модель>/manifest.txt            список блоков (soc, vr, mcu) и SHA-256 каждого файла
    <модель>/manifest.zip            подпись производителя, её проверяет машина
    <модель>/soc.zip, vr.zip, mcu.zip

Программа сверяет каждый файл с manifest.txt до записи, пишет флешку и сверяет каждую
копию на флешке. Битая копия soc.zip — главный риск перепрошивки, поэтому запись без
совпавшей суммы не заканчивается. Источник: папка `firmware` в папке переноса, в ней
архив прошивки (или распакованные файлы) и svautoupdate.flag.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import functools
import hashlib
import io
import json
import os
import shutil
import sys
import zipfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

FLAG = "svautoupdate.flag"
MANIFEST = "manifest.txt"
SIGNATURE = "manifest.zip"
# Архив русской прошивки GTMC для bZ3X; если в папке несколько zip, берётся он.
ARCHIVE_PATTERN = "GTMC_AY5T_AVNT_*.zip"
MAX_FLAG_BYTES = 64 * 1024
CHUNK = 4 * 1024 * 1024
FAT32_MAX = 4 * 1024**3 - 1
SPARE_BYTES = 64 * 1024**2


class FirmwareError(RuntimeError):
    """Прошивку нельзя записать: причина понятна оператору."""


@dataclass(frozen=True, slots=True)
class Block:
    ecu: str
    file: str
    sha256: str
    target_version: str


@dataclass(slots=True)
class Package:
    """Прошивка из папки или архива: имена файлов → как их открыть и размер."""

    source: Path
    model: str
    blocks: tuple[Block, ...]
    _open: dict[str, Callable[[], IO[bytes]]] = field(default_factory=dict)
    _size: dict[str, int] = field(default_factory=dict)
    archive: Path | None = None
    # Папка модели рядом с архивом (firmware/IC2065): её манифесты обязаны совпасть с архивом.
    side_folder: Path | None = None

    def files(self) -> tuple[str, ...]:
        """Что ложится в папку модели: манифест, подпись и файлы блоков."""
        return (MANIFEST, SIGNATURE, *(block.file for block in self.blocks))

    def size(self, name: str) -> int:
        return self._size[name]

    @contextmanager
    def open(self, name: str) -> Iterator[IO[bytes]]:
        with self._open[name]() as stream:
            yield stream


def _parse_manifest(text: str) -> tuple[str, tuple[Block, ...]]:
    try:
        data = json.loads(text)
        models = data["model"]
        blocks = tuple(
            Block(
                ecu=str(item["ecuName"]),
                file=str(item["upgradeFile"]),
                sha256=str(item["hash"]).lower(),
                target_version=str(item.get("targetVersion", "")).strip(),
            )
            for item in data["ecus"]
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise FirmwareError(f"{MANIFEST} не читается: {exc}") from exc
    if not isinstance(models, list) or not models or not blocks:
        raise FirmwareError(f"В {MANIFEST} нет модели или блоков прошивки.")
    model = str(models[0])
    for name in (model, *(block.file for block in blocks)):
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise FirmwareError(f"В {MANIFEST} недопустимое имя: {name!r}.")
    for block in blocks:
        if len(block.sha256) != 64:
            raise FirmwareError(f"В {MANIFEST} у {block.file} нет суммы SHA-256.")
    return model, blocks


def _from_zip(archive: Path) -> tuple[str, dict[str, Callable[[], IO[bytes]]], dict[str, int]]:
    with zipfile.ZipFile(archive) as zf:
        members = {
            Path(info.filename).name: info
            for info in zf.infolist()
            if not info.is_dir() and not info.filename.startswith("__MACOSX")
        }
        if MANIFEST not in members:
            raise FirmwareError(f"В архиве {archive.name} нет {MANIFEST}.")
        text = zf.read(members[MANIFEST]).decode("utf-8-sig")

    def opener(info: zipfile.ZipInfo) -> Callable[[], IO[bytes]]:
        def run() -> IO[bytes]:
            zf = zipfile.ZipFile(archive)
            stream = zf.open(info)
            close = stream.close

            def closing() -> None:
                close()
                zf.close()

            stream.close = closing  # type: ignore[method-assign]
            return stream

        return run

    opens = {name: opener(info) for name, info in members.items()}
    sizes = {name: info.file_size for name, info in members.items()}
    return text, opens, sizes


def _from_folder(folder: Path) -> tuple[str, dict[str, Callable[[], IO[bytes]]], dict[str, int]]:
    found = [folder / MANIFEST, *sorted(folder.glob(f"*/{MANIFEST}"))]
    manifest = next((path for path in found if path.is_file()), None)
    if manifest is None:
        raise FirmwareError(f"В {folder} нет {MANIFEST}.")
    base = manifest.parent

    def opener(path: Path) -> Callable[[], IO[bytes]]:
        return lambda: path.open("rb")

    files = [path for path in base.iterdir() if path.is_file()]
    opens = {path.name: opener(path) for path in files}
    sizes = {path.name: path.stat().st_size for path in files}
    return manifest.read_text(encoding="utf-8-sig"), opens, sizes


def pick_archive(folder: Path) -> Path | None:
    """Архив прошивки в папке: единственный zip или единственный GTMC_AY5T_AVNT_*.zip."""
    archives = sorted(path for path in folder.glob("*.zip") if path.name != SIGNATURE)
    if len(archives) <= 1:
        return archives[0] if archives else None
    gtmc = [path for path in archives if fnmatch.fnmatch(path.name, ARCHIVE_PATTERN)]
    if len(gtmc) == 1:
        return gtmc[0]
    names = ", ".join(path.name for path in (gtmc or archives))
    raise FirmwareError(
        f"В {folder} несколько архивов ({names}): оставьте один или укажите --archive."
    )


def check_flag(path: Path) -> None:
    """svautoupdate.flag: JSON с номером и подписью производителя, иначе машина его не примет."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise FirmwareError(f"{FLAG} не читается: {exc}") from exc
    if len(data) > MAX_FLAG_BYTES:
        raise FirmwareError(f"{FLAG} больше {MAX_FLAG_BYTES // 1024} КБ: это не тот файл.")
    try:
        flag = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FirmwareError(f"{FLAG} не JSON: {exc}") from exc
    if not isinstance(flag, dict) or not isinstance(flag.get("number"), int):
        raise FirmwareError(f"В {FLAG} нет поля number: это не флаг автообновления.")
    sign = flag.get("sign")
    if not isinstance(sign, str) or not sign.strip():
        raise FirmwareError(f"В {FLAG} нет подписи sign: машина такой флаг не примет.")
    try:
        base64.b64decode(sign, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FirmwareError(f"Подпись sign в {FLAG} повреждена (не base64).") from exc


def load_package(source: Path) -> tuple[Package, Path]:
    """Прошивка и флаг автообновления. source: папка firmware или сам архив прошивки.

    В папке берётся архив GTMC_AY5T_AVNT_*.zip; если ни архива, ни папки модели нет,
    архив ищется уровнем выше (корень папки переноса).
    """
    if not source.exists():
        raise FirmwareError(
            f"Нет папки с прошивкой: {source}. Положите туда архив прошивки и {FLAG}."
        )
    folder = source if source.is_dir() else source.parent
    archive = source if source.is_file() else pick_archive(folder)
    has_folder = (folder / MANIFEST).is_file() or any(folder.glob(f"*/{MANIFEST}"))
    if archive is None and not has_folder and source.is_dir():
        archive = pick_archive(folder.parent)
    # Архив прошивки главнее: рядом может лежать папка модели с одними манифестами.
    if archive is not None:
        text, opens, sizes = _from_zip(archive)
    else:
        text, opens, sizes = _from_folder(folder)
    model, blocks = _parse_manifest(text)
    side = folder / model
    package = Package(
        source=source,
        model=model,
        blocks=blocks,
        _open=opens,
        _size=sizes,
        archive=archive,
        side_folder=side if archive is not None and side.is_dir() else None,
    )
    missing = [name for name in package.files() if name not in opens]
    if missing:
        raise FirmwareError("В прошивке нет файлов: " + ", ".join(missing) + ".")
    places = [folder / FLAG, folder.parent / FLAG]
    if archive is not None:
        places.append(archive.parent / FLAG)
    flag = next((path for path in places if path.is_file()), None)
    if flag is None:
        raise FirmwareError(f"Нет файла {FLAG} рядом с прошивкой ({folder}).")
    check_flag(flag)
    return package, flag


def notes(package: Package) -> list[str]:
    """Расхождения, которые не портят флешку, но оператору их надо видеть."""
    found: list[str] = []
    soc = next((block for block in package.blocks if block.ecu == "soc"), None)
    if (
        package.archive is not None
        and soc is not None
        and soc.target_version
        and not package.archive.name.startswith(soc.target_version)
    ):
        found.append(
            f"Архив называется {package.archive.name}, а в {MANIFEST} сборка "
            f"{soc.target_version}: проверьте, тот ли это архив."
        )
    return found


Progress = Callable[[str], None]


def _hash_stream(stream: IO[bytes], size: int, name: str, notify: Progress) -> str:
    digest = hashlib.sha256()
    done, step = 0, 10
    while chunk := stream.read(CHUNK):
        digest.update(chunk)
        done += len(chunk)
        if size > 256 * CHUNK and done * 100 >= step * size:
            notify(f"  {name}: {step}%")
            step += 10
    return digest.hexdigest()


def verify(package: Package, notify: Progress = print) -> list[str]:
    """Сверка файлов с manifest.txt. Пустой список: всё совпало."""
    problems: list[str] = []
    for block in package.blocks:
        size = package.size(block.file)
        notify(f"Проверяю {block.file} ({size / 1024**3:.2f} ГБ) ...")
        with package.open(block.file) as stream:
            got = _hash_stream(stream, size, block.file, notify)
        if got != block.sha256:
            problems.append(
                f"{block.file}: сумма не совпала с {MANIFEST} (файл повреждён или не тот)"
            )
    with package.open(MANIFEST) as stream:
        outer = stream.read()
    with package.open(SIGNATURE) as stream:
        signature = stream.read()
    try:
        with zipfile.ZipFile(io.BytesIO(signature)) as signed:
            inner = signed.read(MANIFEST)
    except (zipfile.BadZipFile, KeyError):
        inner = b""
    if inner != outer:
        problems.append(f"{MANIFEST} не совпадает с подписанным в {SIGNATURE}")
    if package.side_folder is not None:
        for name, data in ((MANIFEST, outer), (SIGNATURE, signature)):
            loose = package.side_folder / name
            if loose.is_file() and loose.read_bytes() != data:
                problems.append(
                    f"{package.side_folder.name}/{name} рядом с архивом не совпадает с {name} "
                    "в архиве: это манифест другой прошивки, уберите или замените папку"
                )
    return problems


@dataclass(frozen=True, slots=True)
class Volume:
    root: Path
    kind: str  # removable, fixed, other
    filesystem: str
    free_bytes: int


def _volume(root: Path) -> Volume:
    free = shutil.disk_usage(root).free
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        code = kernel32.GetDriveTypeW(ctypes.c_wchar_p(str(root)))
        name = ctypes.create_unicode_buffer(64)
        ok = kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(str(root)), None, 0, None, None, None, name, 64
        )
        kind = {2: "removable", 3: "fixed"}.get(code, "other")
        return Volume(root, kind, name.value if ok else "", free)
    return Volume(root, "removable", "", free)


def drive_root(text: str) -> Path:
    """«E», «E:», «E:\\» → E:\\ на Windows; на macOS и Linux — путь точки монтирования."""
    text = text.strip().strip('"')
    if sys.platform == "win32" and len(text.rstrip(":\\/")) == 1:
        return Path(text.rstrip(":\\/").upper() + ":\\")
    return Path(text)


def check_drive(package: Package, volume: Volume, *, forbidden: tuple[Path, ...]) -> list[str]:
    problems: list[str] = []
    root = str(volume.root.resolve()).rstrip("\\/").lower()
    if any(root == str(path.resolve()).rstrip("\\/").lower() for path in forbidden):
        problems.append(f"{volume.root} — диск компьютера или папки переноса, а не флешка")
    if volume.kind == "other":
        problems.append(f"{volume.root} — не флешка и не диск (сетевой или CD)")
    fs = volume.filesystem.upper()
    biggest = max(package.files(), key=package.size)
    if fs.startswith("FAT") and package.size(biggest) > FAT32_MAX:
        problems.append(
            f"флешка в {volume.filesystem}: {biggest} ({package.size(biggest) / 1024**3:.1f} ГБ) "
            "больше 4 ГБ не поместится. Отформатируйте флешку в exFAT"
        )
    need = sum(package.size(name) for name in package.files()) + SPARE_BYTES
    target = volume.root / package.model
    have = sum(
        (target / name).stat().st_size for name in package.files() if (target / name).is_file()
    )
    if volume.free_bytes + have < need:
        problems.append(
            f"на флешке свободно {volume.free_bytes / 1024**3:.1f} ГБ, "
            f"нужно {need / 1024**3:.1f} ГБ"
        )
    return problems


def _sha_file(path: Path, notify: Progress) -> str:
    with path.open("rb") as stream:
        return _hash_stream(stream, path.stat().st_size, path.name, notify)


def _copy(
    read: Callable[[], AbstractContextManager[IO[bytes]]], size: int, target: Path, notify: Progress
) -> str:
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    done, step = 0, 10
    with read() as source, partial.open("wb") as out:
        while chunk := source.read(CHUNK):
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if size > 256 * CHUNK and done * 100 >= step * size:
                notify(f"  {target.name}: записано {step}%")
                step += 10
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, target)
    return digest.hexdigest()


def write_usb(package: Package, flag: Path, volume: Volume, notify: Progress = print) -> list[Path]:
    """Пишет прошивку на флешку и сверяет каждую копию. Возвращает записанные файлы."""
    target = volume.root / package.model
    target.mkdir(parents=True, exist_ok=True)
    expected = {block.file: block.sha256 for block in package.blocks}
    written: list[Path] = []
    for name in package.files():
        size = package.size(name)
        notify(f"Пишу {package.model}/{name} ({size / 1024**2:.0f} МБ) ...")
        copied = _copy(functools.partial(package.open, name), size, target / name, notify)
        want = expected.get(name, copied)
        if copied != want:
            raise FirmwareError(f"{name}: при чтении прошивки сумма не совпала. Повторите.")
        notify(f"Сверяю {package.model}/{name} на флешке ...")
        if _sha_file(target / name, notify) != want:
            raise FirmwareError(
                f"{name} на флешке не совпал с прошивкой: флешка неисправна, возьмите другую."
            )
        written.append(target / name)
    flag_target = volume.root / FLAG
    flag_sum = _copy(lambda: flag.open("rb"), flag.stat().st_size, flag_target, notify)
    if _sha_file(flag_target, notify) != flag_sum:
        raise FirmwareError(f"{FLAG} на флешке не совпал: флешка неисправна, возьмите другую.")
    written.append(flag_target)
    return written


def prepare_usb(
    source: Path, drive: Path, *, forbidden: tuple[Path, ...], notify: Progress = print
) -> tuple[Package, list[Path]]:
    """Вся кнопка 0: прошивка цела → флешка подходит → запись → сверка копий."""
    package, flag = load_package(source)
    versions = ", ".join(f"{b.ecu} {b.target_version}" for b in package.blocks)
    notify(f"Прошивка для модели {package.model}: {versions}.")
    for note in notes(package):
        notify(f"ВНИМАНИЕ: {note}")
    volume = _volume(drive)
    problems = check_drive(package, volume, forbidden=forbidden)
    if problems:
        raise FirmwareError("Флешка не подходит: " + "; ".join(problems) + ".")
    problems = verify(package, notify)
    if problems:
        raise FirmwareError("Прошивка не прошла проверку: " + "; ".join(problems) + ".")
    notify("Прошивка цела: все суммы совпали с manifest.txt.")
    return package, write_usb(package, flag, volume, notify)
