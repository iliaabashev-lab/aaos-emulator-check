"""Сборка манифеста из шагов модулей и папка прогона на ноутбуке.

Прогон: `<данные>/vehicles/<ключ>/runs/<manifest_id>/` с файлами manifest.json
(план, не меняется), wal.jsonl (журнал) и run.json (визит и уровень). По этой
папке откат выполняется и через неделю, и с другого ноутбука после переноса.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from bz3x_studio.contracts.common import utc_now
from bz3x_studio.contracts.rollback_manifest import (
    Action,
    FactoryOriginalRef,
    RollbackManifest,
)
from bz3x_studio.contracts.vehicle_profile import VehicleProfile

MANIFEST_FILE = "manifest.json"
WAL_FILE = "wal.jsonl"
RUN_FILE = "run.json"


@dataclass(frozen=True, slots=True)
class PlannedStep:
    step_id: str
    module: str
    action: Action
    compensation: Action
    canary: bool = False
    optional: bool = False
    # step_id основного шага: этот шаг выполняется, только если основной пропущен.
    fallback_for: str | None = None


def build_manifest(
    profile: VehicleProfile,
    steps: Sequence[PlannedStep],
    factory_original: FactoryOriginalRef,
    *,
    manifest_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> RollbackManifest:
    """Манифест под этот паспорт: другой машине или сборке он не подойдёт."""
    if not steps:
        raise ValueError("план пуст: в машине менять нечего")
    seq_of = {step.step_id: seq for seq, step in enumerate(steps, start=1)}
    missing = [s.fallback_for for s in steps if s.fallback_for and s.fallback_for not in seq_of]
    if missing:
        raise ValueError(f"запасной шаг ссылается на неизвестные шаги: {missing}")
    manifest = RollbackManifest.model_validate(
        {
            "manifest_id": str(manifest_id or uuid.uuid4()),
            "vehicle_key": profile.vehicle_key,
            "build_fingerprint": profile.build.fingerprint,
            "profile_sha256": profile.digest(),
            "driver_user_id": profile.users.driver_user_id,
            "factory_original": factory_original.model_dump(mode="json"),
            "created_at": (created_at or utc_now()).isoformat(),
            "steps": [
                {
                    "seq": seq,
                    "step_id": step.step_id,
                    "module": step.module,
                    "action": step.action.model_dump(mode="json"),
                    "compensation": step.compensation.model_dump(mode="json"),
                    "canary": step.canary,
                    "optional": step.optional,
                    "fallback_of": seq_of[step.fallback_for] if step.fallback_for else None,
                }
                for seq, step in enumerate(steps, start=1)
            ],
        }
    )
    manifest.check_against_profile(profile)
    return manifest


@dataclass(frozen=True, slots=True)
class RunInfo:
    visit_id: str
    module: str
    localization_level: str | None


def runs_dir(vehicle_dir: Path) -> Path:
    return vehicle_dir / "runs"


def save_run(directory: Path, manifest: RollbackManifest, info: RunInfo) -> None:
    directory.mkdir(parents=True, exist_ok=False)
    (directory / MANIFEST_FILE).write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    payload = {
        "visit_id": info.visit_id,
        "module": info.module,
        "localization_level": info.localization_level,
    }
    (directory / RUN_FILE).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_run(directory: Path) -> tuple[RollbackManifest, RunInfo]:
    manifest = RollbackManifest.model_validate_json(
        (directory / MANIFEST_FILE).read_text(encoding="utf-8")
    )
    if directory.name != str(manifest.manifest_id):
        raise ValueError(f"папка {directory.name} не совпадает с id манифеста")
    raw = json.loads((directory / RUN_FILE).read_text(encoding="utf-8"))
    info = RunInfo(
        visit_id=str(raw["visit_id"]),
        module=str(raw["module"]),
        localization_level=raw.get("localization_level"),
    )
    return manifest, info


def list_runs(vehicle_dir: Path) -> list[Path]:
    """Папки прогонов по времени создания из самого манифеста, старые первыми.

    Время файла не годится: копия папки данных меняет его, а с ним и порядок отката.
    """
    root = runs_dir(vehicle_dir)
    if not root.is_dir():
        return []
    found = [path for path in root.iterdir() if (path / MANIFEST_FILE).is_file()]
    return sorted(found, key=lambda path: load_run(path)[0].created_at)
