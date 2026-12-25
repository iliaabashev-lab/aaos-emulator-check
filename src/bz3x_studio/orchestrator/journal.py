"""Файл журнала предзаписи (WAL) одного манифеста.

Каждый переход шага дописывается строкой JSONL и сбрасывается на диск до того,
как исполнитель сделает следующее действие. Оборванную последнюю строку (ноутбук
выключился во время записи) журнал при открытии отрезает, иначе следующая запись
склеилась бы с ней в одну испорченную строку.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from bz3x_studio.contracts.common import utc_now
from bz3x_studio.contracts.rollback_manifest import (
    TRANSITIONS,
    RollbackManifest,
    StepState,
    WalIntegrityError,
    WalRecord,
    WalRecordBody,
    load_wal_jsonl,
)

DETAIL_MAX = 500


class WalJournal:
    def __init__(
        self,
        path: Path,
        manifest: RollbackManifest,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.path = path
        self._manifest = manifest
        self._clock = clock
        self._records: list[WalRecord] = []
        if path.exists():
            text = path.read_text(encoding="utf-8")
            loaded = load_wal_jsonl(text)
            self._records = list(loaded.records)
            if loaded.torn_tail or (text and not text.endswith("\n")):
                self._rewrite()
        self._states = manifest.replay(self._records)

    @property
    def records(self) -> tuple[WalRecord, ...]:
        return tuple(self._records)

    @property
    def states(self) -> dict[int, StepState]:
        return dict(self._states)

    def state(self, step_seq: int) -> StepState:
        return self._states[step_seq]

    def append(
        self,
        step_seq: int,
        state: StepState,
        *,
        detail: str | None = None,
        observed_sha256: str | None = None,
    ) -> WalRecord:
        current = self._states[step_seq]
        if state not in TRANSITIONS[current]:
            raise WalIntegrityError(f"шаг {step_seq}: недопустимый переход {current} -> {state}")
        previous = self._records[-1].record_sha256 if self._records else None
        record = WalRecord.seal(
            WalRecordBody(
                manifest_id=self._manifest.manifest_id,
                record_seq=len(self._records) + 1,
                step_seq=step_seq,
                state=state,
                at=self._clock(),
                observed_sha256=observed_sha256,
                detail=detail[:DETAIL_MAX] if detail else None,
                prev_record_sha256=previous,
            )
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(record.to_jsonl())
            handle.flush()
            os.fsync(handle.fileno())
        self._records.append(record)
        self._states[step_seq] = state
        return record

    def _rewrite(self) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(record.to_jsonl() for record in self._records)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)
