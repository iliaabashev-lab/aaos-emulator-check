"""Драйверы Windows из папки переноса: адаптер ELS27, его клоны и отладка USB головного устройства.

Драйверы ставятся в хранилище драйверов Windows заранее, без подключённых кабелей
(`pnputil /add-driver … /install`). Когда ELS27 или ГУ подключат, Windows возьмёт драйвер
из хранилища сама, интернет не нужен.

Пакеты:
- FTDI 2.12.36.20 (ftdibus.inf и ftdiport.inf): чип ELS27, без него нет «USB Serial Port (COMn)»;
- WCH CH341SER 3.9 (CH341SER.INF): клоны адаптеров на CH340;
- Silicon Labs CP210x 11.0.0.509 (silabser.inf): клоны адаптеров на CP2102;
- Google USB Driver r13 (android_winusb.inf): отладка USB для ГУ с кодом производителя Google.

FTDI, WCH и Silicon Labs скачаны из каталога Центра обновления Microsoft, пакеты подписаны
Microsoft (WHQL); Google USB Driver из dl.google.com. SHA-256 архивов закреплены ниже. pnputil
сам проверяет подпись пакета перед установкой: изменённый файл не встанет. Установлен ли
пакет, видно по папке `DriverStore\\FileRepository\\<имя inf>_<архитектура>_<хэш>`.

Имени inf мало: в каталоге Microsoft под тем же именем ftdibus.inf лежат и узкие пакеты для
одного чужого изделия (0403:7001). Обычный FT232R (0403:6001) Windows с таким пакетом не
узнаёт, поэтому и в папке переноса, и в хранилище Windows проверяются коды USB внутри inf.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.proc import run_bounded

DRIVERS_DIR = "drivers"
_CATALOG = "https://catalog.s.download.windowsupdate.com"
# Коды pnputil: 0 готово, 259 нечего обновлять (устройства нет), 3010 и 1641 нужна перезагрузка.
PNPUTIL_OK = frozenset({0, 259, 1641, 3010})
ERROR_CANCELLED = 1223  # оператор нажал «Нет» в окне Windows
PNPUTIL_TIMEOUT_S = 180
# Пакет без подписи WHQL: Windows спрашивает «Установить программное обеспечение …?»,
# pnputil ждёт ответа оператора.
PROMPT_TIMEOUT_S = 600
IMAGE_FILE_MACHINE_ARM64 = 0xAA64
ARM_LAPTOP = (
    "Ноутбук на процессоре ARM (например, Snapdragon): драйверы адаптера ELS27 (FTDI) и "
    "отладки USB магнитолы в папке переноса сделаны для процессоров Intel и AMD, в этой "
    "Windows они не встанут. Возьмите к машине ноутбук с процессором Intel или AMD."
)


@dataclass(frozen=True, slots=True)
class DriverPackage:
    key: str
    title: str
    folder: tuple[str, ...]  # путь от корня папки переноса
    infs: tuple[str, ...]
    cab_url: str | None = None
    cab_sha256: str | None = None
    zip_prefix: str | None = None  # архив zip вместо CAB: папка внутри архива
    publisher: str | None = None  # не WHQL: Windows спросит про этого издателя
    hardware_ids: tuple[str, ...] = ()  # коды USB, которые обязан знать каждый inf пакета

    def path(self, root: Path) -> Path:
        return root.joinpath(*self.folder)


PACKAGES: tuple[DriverPackage, ...] = (
    DriverPackage(
        "ftdi",
        "адаптер ELS27 (чип FTDI)",
        (DRIVERS_DIR, "ftdi"),
        ("ftdibus.inf", "ftdiport.inf"),
        f"{_CATALOG}/d/msdownload/update/driver/drvs/2025/10/"
        "3c6ba1b9-6ca5-4e0a-903e-d60cfcf0c09c_04780a77d96c6214457450540118639a2b542f31.cab",
        "b9d9e8d3a0de3a0d29886141db3ee87856e0a8edbbeeadaaf52c37d5a2ec51f8",
        hardware_ids=("VID_0403&PID_6001", "VID_0403&PID_6015"),  # FT232R, FT230X и FT231X
    ),
    DriverPackage(
        "ch341",
        "клоны адаптера на чипе CH340",
        (DRIVERS_DIR, "ch341"),
        ("CH341SER.INF",),
        f"{_CATALOG}/c/msdownload/update/driver/drvs/2024/12/"
        "d148221c-a849-4521-adab-75fe4eeaae9f_a88ef9d328c06688d2addaac6e1a501465c88326.cab",
        "e0ad5d1fbca18e20b3a7a6befacabdc7238c95a6adbffa53e1b24614f2674929",
        hardware_ids=("VID_1A86&PID_7523",),
    ),
    DriverPackage(
        "cp210x",
        "клоны адаптера на чипе CP210x",
        (DRIVERS_DIR, "cp210x"),
        ("silabser.inf",),
        f"{_CATALOG}/d/msdownload/update/driver/drvs/2022/03/"
        "faa375bd-985a-45af-82d5-8c5ac6f1d142_eb854c90e557f3a5286c22a84035d0acd4224aaf.cab",
        "c295137c774e097911c69ba1163bc65701cddf7af016bcf1ad63ca0736c262e5",
        hardware_ids=("VID_10C4&PID_EA60",),
    ),
    DriverPackage(
        "android",
        "отладка USB головного устройства (Google)",
        ("runtime", "windows-x86_64", "usb_driver"),
        ("android_winusb.inf",),
        "https://dl.google.com/android/repository/usb_driver_r13-windows.zip",
        "360b01d3dfb6c41621a3a64ae570dfac2c9a40cca1b5a1f136ae90d02f5e9e0b",
        "usb_driver/",
        "Google LLC",
    ),
)


@dataclass(frozen=True, slots=True)
class DriverState:
    package: DriverPackage
    missing_files: tuple[str, ...]  # inf, которых нет в папке переноса или они не те
    staged: bool  # все inf пакета уже в хранилище драйверов Windows

    @property
    def needs_install(self) -> bool:
        return not self.staged and not self.missing_files


def driver_store() -> Path:
    root = os.environ.get("SYSTEMROOT", "C:\\Windows")
    return Path(root) / "System32" / "DriverStore" / "FileRepository"


def store_listing(store: Path | None = None) -> frozenset[str] | None:
    """Имена папок хранилища драйверов в нижнем регистре; None, если его не прочитать."""
    try:
        return frozenset(name.lower() for name in os.listdir(store or driver_store()))
    except OSError:
        return None


def _knows(path: Path, hardware_ids: Sequence[str]) -> bool | None:
    """Есть ли в inf все коды USB; None, если файл не прочитать."""
    try:
        # inf бывает и в UTF-16: нулевые байты убираются, коды USB всегда латиницей.
        text = path.read_bytes().replace(b"\0", b"").upper()
    except OSError:
        return None
    return all(item.upper().encode("ascii") in text for item in hardware_ids)


def is_staged(
    inf: str,
    listing: frozenset[str],
    hardware_ids: Sequence[str] = (),
    store: Path | None = None,
) -> bool:
    prefix = inf.lower() + "_"
    # Новые Windows кладут рядом с папкой пакета файл «<папка>.ini»: это не пакет.
    names = [name for name in listing if name.startswith(prefix) and not name.endswith(".ini")]
    if not hardware_ids:
        return bool(names)
    folder = store or driver_store()
    # Файл в хранилище не читается: верим имени папки, визит из-за этого не держим.
    return any(_knows(folder / name / inf, hardware_ids) is not False for name in names)


def check(root: Path, listing: frozenset[str] | None) -> list[DriverState]:
    states: list[DriverState] = []
    for package in PACKAGES:
        folder = package.path(root)
        missing = tuple(i for i in package.infs if not _knows(folder / i, package.hardware_ids))
        staged = listing is not None and all(
            is_staged(inf, listing, package.hardware_ids) for inf in package.infs
        )
        states.append(DriverState(package, missing, staged))
    return states


def _native_machine() -> int | None:
    """Процессор самой Windows (IsWow64Process2); None, если узнать нельзя.

    Программа x64 на ноутбуке с ARM идёт в эмуляции и по platform.machine() видит AMD64.
    """
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.IsWow64Process2.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ushort),
            ctypes.POINTER(ctypes.c_ushort),
        ]
        process, native = ctypes.c_ushort(0), ctypes.c_ushort(0)
        if kernel32.IsWow64Process2(
            kernel32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)
        ):
            return native.value
    except (AttributeError, OSError):
        pass
    return None


NATIVE_MACHINE: Callable[[], int | None] = _native_machine


def windows_on_arm() -> bool:
    """Windows на процессоре ARM64: драйверы из папки переноса (amd64) в ней не встают."""
    if sys.platform != "win32":
        return False
    machine = NATIVE_MACHINE()
    if machine is not None:
        return machine == IMAGE_FILE_MACHINE_ARM64
    arch = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE", "")
    return arch.upper() == "ARM64"


def pending(root: Path) -> list[DriverState]:
    """Пакеты, которые лежат в папке переноса, но ещё не стоят в Windows (только Windows)."""
    if sys.platform != "win32":
        return []
    listing = store_listing()
    if listing is None:
        return []
    return [state for state in check(root, listing) if state.needs_install]


def absent(root: Path) -> list[DriverState]:
    """Пакеты, которых нет ни в Windows, ни в папке переноса: ставить у машины нечего."""
    if sys.platform != "win32":
        return []
    states = check(root, store_listing())
    return [state for state in states if state.missing_files and not state.staged]


def status_lines(states: Sequence[DriverState], root: Path) -> list[str]:
    lines: list[str] = []
    for state in states:
        title = state.package.title
        if state.staged:
            lines.append(f"  ДА   {title}: стоит в Windows")
        elif state.missing_files:
            where = state.package.path(root)
            lines.append(
                f"  НЕТ  {title}: в {where} нет нужного {', '.join(state.missing_files)}, "
                "скопируйте папку переноса заново"
            )
        else:
            lines.append(f"  НЕТ  {title}: лежит в папке переноса, в Windows не установлен")
    return lines


def is_admin() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.WinDLL("shell32").IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def pnputil() -> str:
    root = os.environ.get("SYSTEMROOT", "C:\\Windows")
    path = Path(root) / "System32" / "pnputil.exe"
    return str(path) if path.is_file() else "pnputil"


Runner = Callable[[Sequence[str], float], tuple[int, str]]


def _run(argv: Sequence[str], timeout_s: float) -> tuple[int, str]:
    # pnputil пишет в кодировке консоли (cp866 в русской Windows).
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    try:
        done = run_bounded(argv, timeout_s, encoding=encoding)
    except subprocess.TimeoutExpired:
        return -1, f"pnputil не ответил за {timeout_s:.0f} с"
    except OSError as exc:
        return -1, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def install(
    root: Path, runner: Runner = _run, notify: Callable[[str], None] | None = None
) -> list[str]:
    """Ставит пакеты, которых нет в Windows (нужны права администратора). Строки для журнала.

    `notify` получает подсказку сразу, до окна Windows про издателя без WHQL.
    """
    lines: list[str] = []
    for state in check(root, store_listing()):
        if state.staged or state.missing_files:
            continue
        publisher = state.package.publisher
        if publisher and notify is not None:
            notify(
                f"Сейчас Windows спросит, устанавливать ли программное обеспечение {publisher}: "
                "нажмите «Установить»."
            )
        timeout_s = PROMPT_TIMEOUT_S if publisher else PNPUTIL_TIMEOUT_S
        for inf in state.package.infs:
            path = state.package.path(root) / inf
            code, text = runner([pnputil(), "/add-driver", str(path), "/install"], timeout_s)
            verdict = "готово" if code in PNPUTIL_OK else f"ошибка, код {code}"
            lines.append(f"{state.package.title}, {inf}: {verdict}")
            if code not in PNPUTIL_OK:
                lines += ["    " + line for line in text.strip().splitlines()[-6:]]
            if code == -1 and publisher:
                lines.append(
                    f"    Windows ждала ответа в окне про программное обеспечение {publisher} "
                    "(оно могло открыться за другими окнами): запустите ДРАЙВЕРЫ.cmd ещё раз "
                    "и нажмите «Установить»."
                )
    return lines


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [  # раскладка SHELLEXECUTEINFOW из Windows SDK
        ("cbSize", ctypes.c_uint32),
        ("fMask", ctypes.c_uint32),  # ULONG в Windows всегда 32 бита
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_uint32),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def run_elevated(argv: Sequence[str], cwd: Path, timeout_s: float) -> int | None:
    """Запуск с правами администратора (окно Windows «Разрешить изменения?») и ожидание.

    Код выхода процесса; None, если оператор нажал «Нет» или окно не открылось.
    """
    if sys.platform != "win32":
        return None
    see_mask_nocloseprocess = 0x40
    sw_shownormal = 1
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = see_mask_nocloseprocess
    info.lpVerb = "runas"
    info.lpFile = argv[0]
    info.lpParameters = subprocess.list2cmdline(list(argv[1:]))
    info.lpDirectory = str(cwd)
    info.nShow = sw_shownormal
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = ctypes.c_int
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return None
    try:
        kernel32.WaitForSingleObject(info.hProcess, int(timeout_s * 1000))
        code = ctypes.c_uint32(0)
        if not kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code)):
            return None
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def _download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "bz3x-ru-studio"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=120) as response, target.open("wb") as out:  # noqa: S310
        shutil.copyfileobj(response, out)


def _expand(cab: Path, target: Path) -> None:
    root = os.environ.get("SYSTEMROOT", "C:\\Windows")
    tool = Path(root) / "System32" / "expand.exe"
    subprocess.run(  # noqa: S603 (expand.exe из SystemRoot, пути свои)
        [str(tool), "-F:*", str(cab), str(target)], capture_output=True, check=True, timeout=300
    )


def _unzip(archive: Path, target: Path, prefix: str) -> None:
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            name = member.filename
            if member.is_dir() or not name.startswith(prefix):
                continue
            relative = Path(name[len(prefix) :])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"в архиве путь вне папки: {name}")
            out = target / relative
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(bundle.read(member))


def fetch(
    root: Path,
    *,
    download: Callable[[str, Path], None] = _download,
    expand: Callable[[Path, Path], None] = _expand,
) -> list[str]:
    """Скачивает пакеты, сверяет SHA-256 и раскладывает по местам; готовые не трогает.

    CAB распаковывает expand.exe, поэтому FTDI и WCH скачиваются только в Windows.
    """
    lines: list[str] = []
    for package in PACKAGES:
        if package.cab_url is None or package.cab_sha256 is None:
            continue
        target = package.path(root)
        if all(_knows(target / inf, package.hardware_ids) for inf in package.infs):
            lines.append(f"{package.title}: уже в {target}")
            continue
        with tempfile.TemporaryDirectory(prefix="bz3x-driver-") as folder:
            cab = Path(folder) / f"{package.key}.archive"
            download(package.cab_url, cab)
            digest = hashlib.sha256(cab.read_bytes()).hexdigest()
            if digest != package.cab_sha256:
                raise ValueError(
                    f"{package.title}: SHA-256 архива {digest}, ожидался {package.cab_sha256}"
                )
            unpacked = Path(folder) / "files"
            unpacked.mkdir()
            if package.zip_prefix is not None:
                _unzip(cab, unpacked, package.zip_prefix)
            else:
                expand(cab, unpacked)
            missing = [i for i in package.infs if not _knows(unpacked / i, package.hardware_ids)]
            if missing:
                raise ValueError(f"{package.title}: в архиве нет нужного {', '.join(missing)}")
            if target.exists():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(unpacked, target)
        lines.append(f"{package.title}: разложен в {target}")
    return lines
