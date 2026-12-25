"""JSON Schema контрактов для Android-части (Kotlin) и внешних проверок.

Источник правды один: модели Pydantic. Файлы в schemas/ генерируются и проверяются
тестом на совпадение, поэтому расхождение между Python и Kotlin не пройдёт CI.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from bz3x_studio.contracts.rollback_manifest import RollbackManifest, WalRecord
from bz3x_studio.contracts.vehicle_profile import VehicleProfile
from bz3x_studio.contracts.voice_intent import VoiceTurn
from bz3x_studio.obd.profile import ObdProfile
from bz3x_studio.offline_repo import OfflineManifest

SCHEMAS: dict[str, type[BaseModel]] = {
    "vehicle_profile": VehicleProfile,
    "rollback_manifest": RollbackManifest,
    "wal_record": WalRecord,
    "voice_turn": VoiceTurn,
    "offline_manifest": OfflineManifest,
    "obd_profile": ObdProfile,
}


def render_schema(model: type[BaseModel]) -> str:
    schema = model.model_json_schema(mode="validation")
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def schema_path(directory: Path, name: str) -> Path:
    return directory / f"{name}.schema.json"


def export_schemas(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, model in SCHEMAS.items():
        path = schema_path(directory, name)
        path.write_text(render_schema(model), encoding="utf-8", newline="\n")
        written.append(path)
    return written


def stale_schemas(directory: Path) -> list[str]:
    stale = []
    for name, model in SCHEMAS.items():
        path = schema_path(directory, name)
        if not path.is_file() or path.read_text(encoding="utf-8") != render_schema(model):
            stale.append(name)
    return stale
