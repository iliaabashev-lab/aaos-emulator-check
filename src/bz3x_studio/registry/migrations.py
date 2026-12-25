"""Схема реестра. Миграции применяются по PRAGMA user_version и только вперёд.

SQL хранится в коде, а не в отдельных файлах: так он без настроек попадает в сборку
PyInstaller. Правила целостности (неизменяемые бэкапы, однократная привязка
головного устройства, закрытые визиты) заданы триггерами базы, поэтому их нельзя
обойти ошибкой в коде программы.
"""

from __future__ import annotations

MIGRATION_0001 = """
CREATE TABLE vehicles (
    vehicle_key   TEXT PRIMARY KEY
                  CHECK (vehicle_key GLOB 'v-[0-9a-f]*' AND length(vehicle_key) = 22),
    vin           TEXT NOT NULL UNIQUE CHECK (length(vin) = 17),
    device_serial TEXT UNIQUE,
    model_name    TEXT NOT NULL CHECK (length(model_name) BETWEEN 1 AND 80),
    model_year    INTEGER CHECK (model_year BETWEEN 2015 AND 2100),
    color         TEXT CHECK (length(color) <= 40),
    owner_name    TEXT CHECK (length(owner_name) <= 120),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
) STRICT;

CREATE TABLE serial_rebinds (
    rebind_id    INTEGER PRIMARY KEY,
    vehicle_key  TEXT NOT NULL REFERENCES vehicles(vehicle_key),
    old_serial   TEXT NOT NULL,
    new_serial   TEXT NOT NULL,
    reason       TEXT NOT NULL CHECK (length(reason) BETWEEN 5 AND 300),
    created_at   TEXT NOT NULL
) STRICT;

CREATE TABLE firmware_builds (
    build_row_id   INTEGER PRIMARY KEY,
    vehicle_key    TEXT NOT NULL REFERENCES vehicles(vehicle_key),
    fingerprint    TEXT NOT NULL,
    build_date_utc INTEGER NOT NULL CHECK (build_date_utc >= 0),
    display_id     TEXT NOT NULL,
    oem_branch     TEXT,
    sdk_int        INTEGER NOT NULL,
    first_seen_at  TEXT NOT NULL,
    UNIQUE (vehicle_key, fingerprint)
) STRICT;

CREATE TABLE visits (
    visit_id             TEXT PRIMARY KEY,
    vehicle_key          TEXT NOT NULL REFERENCES vehicles(vehicle_key),
    build_row_id         INTEGER NOT NULL REFERENCES firmware_builds(build_row_id),
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    operator             TEXT NOT NULL CHECK (length(operator) BETWEEN 1 AND 80),
    profile_sha256       TEXT NOT NULL CHECK (length(profile_sha256) = 64),
    localization_level   TEXT CHECK (localization_level IN ('1A', '1B', '2', '3')),
    localization_package TEXT,
    assistant_version    TEXT,
    rollback_manifest_id TEXT,
    pdi_status           TEXT NOT NULL DEFAULT 'not_started'
                         CHECK (pdi_status IN ('not_started', 'passed', 'failed')),
    status               TEXT NOT NULL DEFAULT 'open'
                         CHECK (status IN ('open', 'completed', 'rolled_back', 'aborted')),
    CHECK ((status = 'open') = (finished_at IS NULL))
) STRICT;
CREATE UNIQUE INDEX visits_one_open_per_vehicle ON visits(vehicle_key) WHERE status = 'open';
CREATE INDEX visits_by_vehicle ON visits(vehicle_key, started_at);

CREATE TABLE backups (
    backup_id       TEXT PRIMARY KEY,
    vehicle_key     TEXT NOT NULL REFERENCES vehicles(vehicle_key),
    visit_id        TEXT NOT NULL REFERENCES visits(visit_id),
    build_row_id    INTEGER NOT NULL REFERENCES firmware_builds(build_row_id),
    kind            TEXT NOT NULL
                    CHECK (kind IN ('FACTORY_ORIGINAL', 'BUILD_BASELINE', 'PRE_VISIT')),
    content         TEXT NOT NULL
                    CHECK (content IN ('state_snapshot', 'state_snapshot_and_partitions')),
    archive_relpath TEXT NOT NULL UNIQUE,
    index_sha256    TEXT NOT NULL CHECK (length(index_sha256) = 64),
    size_bytes      INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at      TEXT NOT NULL
) STRICT;
CREATE UNIQUE INDEX backups_one_factory_original ON backups(vehicle_key)
    WHERE kind = 'FACTORY_ORIGINAL';
CREATE UNIQUE INDEX backups_one_baseline_per_build ON backups(build_row_id)
    WHERE kind = 'BUILD_BASELINE';

CREATE TRIGGER vehicles_identity_immutable BEFORE UPDATE OF vehicle_key, vin ON vehicles
BEGIN SELECT RAISE(ABORT, 'VIN and vehicle_key are immutable'); END;

CREATE TRIGGER vehicles_serial_bound_once BEFORE UPDATE OF device_serial ON vehicles
WHEN OLD.device_serial IS NOT NULL
 AND NEW.device_serial IS NOT OLD.device_serial
 AND NOT EXISTS (
     SELECT 1 FROM serial_rebinds
      WHERE vehicle_key = OLD.vehicle_key
        AND old_serial = OLD.device_serial
        AND new_serial = NEW.device_serial)
BEGIN SELECT RAISE(ABORT, 'device serial already bound; register a rebind first'); END;

CREATE TRIGGER firmware_builds_immutable BEFORE UPDATE ON firmware_builds
BEGIN SELECT RAISE(ABORT, 'firmware builds are append-only'); END;
CREATE TRIGGER firmware_builds_no_delete BEFORE DELETE ON firmware_builds
BEGIN SELECT RAISE(ABORT, 'firmware builds are append-only'); END;

CREATE TRIGGER visits_closed_immutable BEFORE UPDATE ON visits WHEN OLD.status <> 'open'
BEGIN SELECT RAISE(ABORT, 'visit is closed'); END;
CREATE TRIGGER visits_no_delete BEFORE DELETE ON visits
BEGIN SELECT RAISE(ABORT, 'visits are append-only'); END;

CREATE TRIGGER backups_immutable BEFORE UPDATE ON backups
BEGIN SELECT RAISE(ABORT, 'backups are immutable'); END;
CREATE TRIGGER backups_no_delete BEFORE DELETE ON backups
BEGIN SELECT RAISE(ABORT, 'backups are immutable'); END;
"""

MIGRATIONS: tuple[tuple[int, str], ...] = ((1, MIGRATION_0001),)
