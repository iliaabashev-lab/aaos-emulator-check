"""Локальный реестр обслуживаемых автомобилей."""

from bz3x_studio.registry.store import (
    Backup,
    BackupBuildMismatch,
    BackupVehicleMismatch,
    FactoryOriginalExists,
    FirmwareBuild,
    FirmwareDowngradeDetected,
    MergeReport,
    RegistryError,
    Vehicle,
    VehicleIdentityMismatch,
    VehicleRegistry,
    Visit,
    VisitStateError,
)

__all__ = [
    "Backup",
    "BackupBuildMismatch",
    "BackupVehicleMismatch",
    "FactoryOriginalExists",
    "FirmwareBuild",
    "FirmwareDowngradeDetected",
    "MergeReport",
    "RegistryError",
    "Vehicle",
    "VehicleIdentityMismatch",
    "VehicleRegistry",
    "Visit",
    "VisitStateError",
]
