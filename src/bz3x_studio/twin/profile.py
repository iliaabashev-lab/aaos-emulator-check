"""Профиль цифрового двойника AAOS в режиме Production-Parity (раздел 1.3 ТЗ).

Два профиля, потому что один образ не закрывает всё:
- parity-user: образ с Google Play. Это сборка user: adb без root, ro.debuggable=0,
  SELinux enforcing. На нём проверяется всё, что зависит от прав.
- parity-vhal: образ Google APIs (userdebug). Команда car_service inject-vhal-event,
  которой двойник имитирует скорость и селектор, в AOSP закрыта на user-сборках
  (CarShellCommand: «requires non-user build»). Канал программы при этом остаётся
  непривилегированным: parity-проверка требует uid 2000 и запрещает adb root.
В обоих профилях водитель получает id не 10, а GMS удаляется для профиля водителя.
"""

from __future__ import annotations

import tomllib
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from bz3x_studio.contracts.common import Contract, Identifier, PackageName
from bz3x_studio.contracts.vehicle_profile import ClusterDomain, DisplayRole, VehicleProfile


class ParityMode(StrEnum):
    USER_BUILD = "user_build"
    GUARDED_USERDEBUG = "guarded_userdebug"


class TwinDisplay(Contract):
    role: DisplayRole
    width_px: int = Field(ge=320, le=4096)
    height_px: int = Field(ge=240, le=4096)
    density_dpi: int = Field(ge=80, le=640)
    source: Literal["synthetic", "vehicle_profile"]


class TwinProfile(Contract):
    name: Identifier
    description: str = Field(max_length=300)
    image: str = Field(
        pattern=r"^system-images;android-[0-9]+(-ext[0-9]+)?;android-automotive(-playstore)?$"
    )
    parity_mode: ParityMode
    ram_mb: int = Field(ge=2048, le=16384)
    cpu_cores: int = Field(ge=2, le=16)
    data_partition_gb: int = Field(ge=6, le=128)
    displays: tuple[TwinDisplay, ...] = Field(min_length=1, max_length=3)
    spare_users_before_driver: int = Field(ge=1, le=5)
    driver_user_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_\-]{1,30}$")
    remove_gms_for_driver: bool
    gms_packages: tuple[PackageName, ...] = ()
    vhal_injection: bool
    gps_fix_lon: float = Field(ge=-180, le=180)
    gps_fix_lat: float = Field(ge=-90, le=90)
    adb_server_port: int = Field(ge=1024, le=65535)
    console_port: int = Field(ge=5554, le=5682, multiple_of=2)

    @model_validator(mode="after")
    def _consistent(self) -> TwinProfile:
        roles = [display.role for display in self.displays]
        if not set(roles) <= {DisplayRole.CENTER, DisplayRole.CLUSTER}:
            raise ValueError('эмулятор двойника поддерживает только экран 14,6" и приборку')
        if roles.count(DisplayRole.CENTER) != 1 or roles[0] is not DisplayRole.CENTER:
            raise ValueError('первым и единственным центральным должен быть экран 14,6"')
        play_image = self.image.endswith("-playstore")
        if play_image != (self.parity_mode is ParityMode.USER_BUILD):
            raise ValueError("образ с Google Play это user-сборка, образ Google APIs это userdebug")
        if self.vhal_injection and self.parity_mode is ParityMode.USER_BUILD:
            raise ValueError("inject-vhal-event закрыт на user-сборках AAOS")
        if self.adb_server_port == 5037:
            raise ValueError("порт 5037 занят adb других программ; двойнику нужен свой сервер")
        if self.remove_gms_for_driver and not self.gms_packages:
            raise ValueError("не указан список пакетов GMS для удаления у водителя")
        return self

    @property
    def avd_name(self) -> str:
        return f"bz3x-{self.name}"

    @property
    def serial(self) -> str:
        return f"emulator-{self.console_port}"

    @property
    def uses_synthetic_displays(self) -> bool:
        return any(display.source == "synthetic" for display in self.displays)

    def with_vehicle_displays(self, vehicle: VehicleProfile) -> TwinProfile:
        """Подставляет реальную геометрию экранов из паспорта машины вместо синтетической."""
        topology = vehicle.displays
        displays = [
            TwinDisplay(
                role=DisplayRole.CENTER,
                width_px=topology.center.width_px,
                height_px=topology.center.height_px,
                density_dpi=topology.center.density_dpi,
                source="vehicle_profile",
            )
        ]
        if topology.cluster_domain is ClusterDomain.ANDROID:
            cluster = next(d for d in topology.android_displays if d.role is DisplayRole.CLUSTER)
            displays.append(
                TwinDisplay(
                    role=DisplayRole.CLUSTER,
                    width_px=cluster.width_px,
                    height_px=cluster.height_px,
                    density_dpi=cluster.density_dpi,
                    source="vehicle_profile",
                )
            )
        return self.model_copy(update={"displays": tuple(displays)})


def builtin_profile_names() -> list[str]:
    folder = resources.files("bz3x_studio.twin").joinpath("profiles")
    return sorted(
        item.name.removesuffix(".toml") for item in folder.iterdir() if item.name.endswith(".toml")
    )


def load_twin_profile(name_or_path: str) -> TwinProfile:
    path = Path(name_or_path)
    if path.suffix == ".toml" and path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    else:
        resource = resources.files("bz3x_studio.twin").joinpath("profiles", f"{name_or_path}.toml")
        if not resource.is_file():
            raise LookupError(
                f"Профиль двойника {name_or_path!r} не найден. Есть: {builtin_profile_names()}"
            )
        data = tomllib.loads(resource.read_text("utf-8"))
    return TwinProfile.model_validate(data)
