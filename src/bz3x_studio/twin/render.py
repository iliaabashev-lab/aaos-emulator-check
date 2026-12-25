"""AVD двойника и командная строка эмулятора.

AVD пишется напрямую (NAME.ini + NAME.avd/config.ini), без avdmanager: так на
ноутбуке не нужна Java. Ключи hw.*, disk.* и fastboot.* сверены 06.12.2026 с
исходником эмулятора platform/external/qemu (emu-master-dev),
android/emu/avd/src/android/avd/hardware-properties.ini; флаги командной строки
сверены с android/emu/cmdline/include/android/cmdline-options.h.
"""

from __future__ import annotations

import os
from pathlib import Path

from bz3x_studio.contracts.vehicle_profile import DisplayRole
from bz3x_studio.twin.catalog import SdkPackage
from bz3x_studio.twin.profile import TwinProfile

VERIFIED_HARDWARE_KEYS = frozenset(
    {
        "hw.cpu.arch",
        "hw.cpu.ncore",
        "hw.ramSize",
        "hw.keyboard",
        "hw.gps",
        "hw.audioInput",
        "hw.lcd.width",
        "hw.lcd.height",
        "hw.lcd.density",
        "hw.initialOrientation",
        "hw.gpu.enabled",
        "hw.gpu.mode",
        "hw.sensors.light",
        "hw.sensors.temperature",
        "hw.display1.width",
        "hw.display1.height",
        "hw.display1.density",
        "hw.display1.xOffset",
        "hw.display1.yOffset",
        "hw.display1.flag",
        "disk.dataPartition.size",
        "fastboot.forceColdBoot",
    }
)
VERIFIED_EMULATOR_FLAGS = frozenset(
    {
        "-avd",
        "-no-snapshot",
        "-no-boot-anim",
        "-no-window",
        "-wipe-data",
        "-gpu",
        "-port",
        "-netdelay",
        "-netspeed",
        "-allow-host-audio",
        "-no-metrics",
        "-skip-adb-auth",
        "-no-audio",
    }
)
GPU_MODES = ("auto", "host", "swiftshader_indirect", "angle_indirect", "guest")


def avd_config(profile: TwinProfile, image: SdkPackage) -> dict[str, str]:
    if image.abi is None or image.tag is None or image.api_level is None:
        raise ValueError(f"{image.sdk_path} не является системным образом")
    center = profile.displays[0]
    config: dict[str, str] = {
        "AvdId": profile.avd_name,
        "avd.ini.displayname": profile.avd_name,
        "avd.ini.encoding": "UTF-8",
        "abi.type": image.abi,
        "hw.cpu.arch": "arm64" if image.abi == "arm64-v8a" else "x86_64",
        "image.sysdir.1": image.install_dir + "/",
        "tag.id": image.tag,
        "PlayStore.enabled": "true" if image.play_store else "false",
        "skin.dynamic": "yes",
        "showDeviceFrame": "no",
        "hw.lcd.width": str(center.width_px),
        "hw.lcd.height": str(center.height_px),
        "hw.lcd.density": str(center.density_dpi),
        "hw.initialOrientation": "landscape",
        "hw.ramSize": str(profile.ram_mb),
        "hw.cpu.ncore": str(profile.cpu_cores),
        "disk.dataPartition.size": f"{profile.data_partition_gb}G",
        "hw.keyboard": "yes",
        "hw.gps": "yes",
        "hw.audioInput": "yes",
        "hw.sensors.light": "yes",
        "hw.sensors.temperature": "yes",
        "hw.gpu.enabled": "yes",
        "hw.gpu.mode": "auto",
        # Холодный старт каждый раз: машина после глубокого сна тоже грузится с нуля.
        "fastboot.forceColdBoot": "yes",
    }
    cluster = next((d for d in profile.displays if d.role is DisplayRole.CLUSTER), None)
    if cluster is not None:
        config.update(
            {
                "hw.display1.width": str(cluster.width_px),
                "hw.display1.height": str(cluster.height_px),
                "hw.display1.density": str(cluster.density_dpi),
                "hw.display1.xOffset": "-1",
                "hw.display1.yOffset": "-1",
                "hw.display1.flag": "0",
            }
        )
    unknown = {
        key
        for key in config
        if key.startswith(("hw.", "disk.", "fastboot.")) and key not in VERIFIED_HARDWARE_KEYS
    }
    if unknown:
        raise ValueError(f"непроверенные ключи config.ini: {sorted(unknown)}")
    return config


def write_avd(profile: TwinProfile, image: SdkPackage, avd_home: Path) -> Path:
    avd_home.mkdir(parents=True, exist_ok=True)
    avd_dir = avd_home / f"{profile.avd_name}.avd"
    avd_dir.mkdir(exist_ok=True)
    config = avd_config(profile, image)
    config_text = "".join(f"{key}={config[key]}\n" for key in sorted(config))
    (avd_dir / "config.ini").write_text(config_text, encoding="utf-8", newline="\n")
    pointer = (
        "avd.ini.encoding=UTF-8\n"
        f"path={avd_dir.resolve()}\n"
        f"path.rel=avd/{profile.avd_name}.avd\n"
        f"target=android-{image.api_level}\n"
    )
    (avd_home / f"{profile.avd_name}.ini").write_text(pointer, encoding="utf-8", newline="\n")
    return avd_dir / "config.ini"


def emulator_binary(sdk_root: Path) -> Path:
    name = "emulator.exe" if os.name == "nt" else "emulator"
    return sdk_root / "emulator" / name


def adb_binary(sdk_root: Path) -> Path:
    name = "adb.exe" if os.name == "nt" else "adb"
    return sdk_root / "platform-tools" / name


def emulator_argv(
    sdk_root: Path,
    profile: TwinProfile,
    *,
    headless: bool,
    gpu: str = "auto",
    wipe_data: bool = False,
    skip_adb_auth: bool = False,
) -> list[str]:
    if gpu not in GPU_MODES:
        raise ValueError(f"режим GPU {gpu!r} не поддерживается: {GPU_MODES}")
    argv = [
        str(emulator_binary(sdk_root)),
        "-avd",
        profile.avd_name,
        "-port",
        str(profile.console_port),
        "-no-snapshot",
        "-no-boot-anim",
        "-no-metrics",
        "-gpu",
        gpu,
        "-netdelay",
        "none",
        "-netspeed",
        "full",
        # Микрофон хоста нужен для тестов голосового ассистента (этап 4).
        "-allow-host-audio",
    ]
    if headless:
        argv.append("-no-window")
    if wipe_data:
        argv.append("-wipe-data")
    if skip_adb_auth:
        argv.append("-skip-adb-auth")
    flags = {arg for arg in argv[1:] if arg.startswith("-")}
    if not flags <= VERIFIED_EMULATOR_FLAGS:
        raise ValueError(
            f"непроверенные флаги эмулятора: {sorted(flags - VERIFIED_EMULATOR_FLAGS)}"
        )
    return argv


def twin_environment(sdk_root: Path, avd_home: Path, adb_server_port: int) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "ANDROID_SDK_ROOT": str(sdk_root),
            "ANDROID_HOME": str(sdk_root),
            "ANDROID_AVD_HOME": str(avd_home),
            "ANDROID_ADB_SERVER_PORT": str(adb_server_port),
        }
    )
    return env
