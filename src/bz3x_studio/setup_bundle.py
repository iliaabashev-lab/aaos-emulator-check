"""Кнопка 1: подготовка ноутбука из папки переноса одной командой.

Порядок: сверка окружения и кода с манифестами SHA-256, сверка архивов, приём
реестра, adb для машины в папку переноса, затем двойник, если ноутбуку хватает
памяти и места. Интернет не нужен. Каждый шаг можно повторять: уже сделанное
пропускается.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bz3x_studio.bundle import Bundle, platform_tag, verify_code, verify_runtime
from bz3x_studio.contracts.vehicle_profile import LAPTOP_MIN_FREE_BYTES
from bz3x_studio.identity import mask_vin
from bz3x_studio.offline_repo import load_manifest, verify_repository
from bz3x_studio.paths import DataLayout
from bz3x_studio.registry import RegistryError, VehicleRegistry
from bz3x_studio.twin.catalog import host_platform, image_abi_for_host, load_catalog
from bz3x_studio.twin.host import HOST_RESERVE_BYTES, run_doctor, total_memory_bytes
from bz3x_studio.twin.profile import load_twin_profile
from bz3x_studio.twin.render import write_avd
from bz3x_studio.twin.sdk import SdkInstallError, install_package

TWIN_PROFILES = ("parity-user", "parity-vhal")
# Эмулятор, два распакованных образа и данные двух AVD (на этом ПК 8,7 ГБ SDK).
TWIN_DISK_BYTES = 14 * 1024**3


@dataclass(frozen=True, slots=True)
class SetupStep:
    level: str  # OK, ВНИМАНИЕ, ПРОПУЩЕНО, ОШИБКА
    text: str


def bundle_registry(bundle: Path) -> Path | None:
    """Самая свежая выгрузка реестра: имя registry-ГГГГММДД-ЧЧММ сортируется по времени."""
    files = sorted(bundle.glob("registry-*.sqlite3"))
    return files[-1] if files else None


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _gib(value: int) -> str:
    return f"{value / 1024**3:.1f} ГБ"


def twin_fits(twin_home: Path) -> tuple[bool, str]:
    """Хватит ли ноутбуку памяти и места на двойника (по самому тяжёлому профилю)."""
    need_ram = max(load_twin_profile(name).ram_mb for name in TWIN_PROFILES) * 1024**2
    need_ram += HOST_RESERVE_BYTES
    total = total_memory_bytes()
    if total is not None and total < need_ram:
        return False, f"памяти {_gib(total)}, а двойнику нужно {_gib(need_ram)}"
    # После установки проверка ноутбука требует ещё LAPTOP_MIN_FREE_BYTES свободными.
    need_disk = TWIN_DISK_BYTES + LAPTOP_MIN_FREE_BYTES
    free = _free_bytes(twin_home)
    if free < need_disk:
        return False, f"свободно {_gib(free)}, а двойнику нужно {_gib(need_disk)}"
    return True, ""


def _take_registry(layout: DataLayout, source: Path | None) -> list[SetupStep]:
    """Первый раз реестр копируется целиком, потом из выгрузки дописываются новые машины."""
    if not layout.registry_db.exists():
        if source is None:
            return [SetupStep("ПРОПУЩЕНО", "В папке нет выгрузки реестра registry-*.sqlite3.")]
        with VehicleRegistry.import_copy(source, layout.registry_db) as registry:
            count = len(registry.list_vehicles())
        return [SetupStep("OK", f"Реестр принят из {source.name}, автомобилей: {count}.")]
    with VehicleRegistry.open(layout.registry_db) as registry:
        merged = registry.merge_from(source) if source is not None else None
        count = len(registry.list_vehicles())
    if merged is None or source is None:
        return [SetupStep("OK", f"Реестр уже на ноутбуке, автомобилей: {count}.")]
    news = []
    if merged.added:
        news.append(f"новых машин {len(merged.added)}")
    if merged.filled:
        news.append(f"дополнены данные у {len(merged.filled)}")
    if news:
        text = f"Реестр на ноутбуке дополнен из {source.name}: {', '.join(news)}; всего {count}."
    else:
        text = f"Реестр уже на ноутбуке, новых машин в {source.name} нет; всего {count}."
    steps = [SetupStep("OK", text)]
    if merged.conflicts:
        masks = ", ".join(mask_vin(vin) for vin in merged.conflicts)
        steps.append(
            SetupStep(
                "ВНИМАНИЕ",
                f"У машин {masks} данные в выгрузке и на ноутбуке расходятся. "
                "Оставлены данные ноутбука, разработчик сверит.",
            )
        )
    return steps


def run_setup(
    bundle: Path,
    *,
    layout: DataLayout,
    twin_home: Path,
    manifest_path: Path,
    twin: bool | None = None,
    notify: Callable[[str], None] = print,
) -> list[SetupStep]:
    """twin: None решает по памяти и месту, True ставит всегда, False не ставит."""
    steps: list[SetupStep] = []
    layout_bundle = Bundle(bundle, platform_tag())
    if layout_bundle.python_dir.is_dir():
        notify("Сверяю Python, библиотеки и код с манифестами SHA-256 ...")
        problems = verify_runtime(layout_bundle) + verify_code(layout_bundle)
        if problems:
            more = f" и ещё {len(problems) - 5}" if len(problems) > 5 else ""
            steps.append(
                SetupStep(
                    "ОШИБКА",
                    "Файлы программы не совпадают с манифестом: "
                    + "; ".join(problems[:5])
                    + more
                    + ". Скопируйте папку переноса заново (антивирус мог изменить файлы).",
                )
            )
            return steps
        steps.append(SetupStep("OK", "Python, библиотеки и код совпали с манифестами."))
    else:
        steps.append(
            SetupStep("ВНИМАНИЕ", "Запуск не из папки переноса: окружение runtime/ не проверено.")
        )
    repo = bundle / "offline_repo"
    archives = repo / "android"
    if not archives.is_dir():
        steps.append(
            SetupStep("ОШИБКА", f"Нет папки {archives}. Скопируйте папку переноса целиком.")
        )
        return steps

    notify("Сверяю архивы с манифестом (7 ГБ, на медленном диске до 5 минут) ...")
    manifest = load_manifest(manifest_path)
    report = verify_repository(repo, manifest)
    if not report.ok:
        problems = (
            [f"нет {path}" for path in report.missing]
            + [f"повреждён {path}" for path in report.mismatched]
            + [f"лишний {path}" for path in report.unexpected]
        )
        steps.append(
            SetupStep(
                "ОШИБКА",
                "Архивы не сходятся с манифестом: "
                + "; ".join(problems)
                + ". Скопируйте папку offline_repo заново и нажмите кнопку ещё раз.",
            )
        )
        return steps
    steps.append(SetupStep("OK", f"Архивы целы: {report.checked} файлов совпали с манифестом."))

    source = bundle_registry(bundle)
    try:
        steps.extend(_take_registry(layout, source))
    except RegistryError as exc:
        steps.append(SetupStep("ОШИБКА", f"Реестр машин не принят: {exc}"))

    host = host_platform()
    catalog = load_catalog()
    sdk_root, cache = twin_home / "sdk", twin_home / "cache"

    def install(sdk_path: str, root: Path = sdk_root) -> None:
        package = catalog.package(sdk_path)
        notify(f"Ставлю {sdk_path} r{package.revision} ...")
        install_package(package, root, cache, host, archives_dir=archives)

    try:
        install("platform-tools", layout_bundle.sdk_root)
    except SdkInstallError as exc:
        steps.append(SetupStep("ОШИБКА", f"adb не установлен: {exc}"))
        return steps
    steps.append(SetupStep("OK", f"adb для связи с машиной: {layout_bundle.adb}."))

    fits, reason = twin_fits(twin_home)
    if twin is False or (twin is None and not fits):
        why = reason if twin is None else "отключён ключом --twin no"
        steps.append(
            SetupStep(
                "ПРОПУЩЕНО",
                f"Двойник не ставится: {why}. Для работы с машиной он не нужен.",
            )
        )
        return steps

    abi = image_abi_for_host(host[1])
    try:
        install("emulator")
        install("platform-tools")
        for name in TWIN_PROFILES:
            profile = load_twin_profile(name)
            image = catalog.system_image(profile.image, abi)
            install(image.sdk_path)
            write_avd(profile, image, twin_home / "avd")
    except SdkInstallError as exc:
        steps.append(SetupStep("ОШИБКА", f"Двойник не установлен: {exc}"))
        return steps
    steps.append(SetupStep("OK", "Двойник установлен: профили parity-user и parity-vhal."))

    profile = load_twin_profile(TWIN_PROFILES[0])
    image = catalog.system_image(profile.image, abi)
    failed = [c for c in run_doctor(profile, image, sdk_root, twin_home) if not c.ok]
    if failed:
        details = "; ".join(f"{c.check_id}: {c.detail}" for c in failed)
        steps.append(SetupStep("ПРОПУЩЕНО", f"Двойник здесь не запустится: {details}."))
    else:
        steps.append(SetupStep("OK", "Проверка ноутбука для двойника пройдена."))
    return steps
