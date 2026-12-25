"""Единые контракты данных (раздел 8 ТЗ)."""

from bz3x_studio.contracts.rollback_manifest import RollbackManifest, WalRecord, WalRecordBody
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.contracts.voice_intent import VoiceTurn

__all__ = ["RollbackManifest", "VehicleProfile", "VoiceTurn", "WalRecord", "WalRecordBody"]
