"""Локальный реестр обслуживаемых автомобилей (раздел 3.2 ТЗ).

Один файл SQLite на ноутбуке оператора. Все данные, логи и бэкапы привязаны к ключу
автомобиля (производное от VIN) и к отпечатку прошивки. Бэкап одного автомобиля
нельзя выдать для отката другого: это проверяет backup_for_restore().
"""

from __future__ import annotations

import sqlite3
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal

from bz3x_studio.contracts.common import utc_now
from bz3x_studio.contracts.vehicle_profile import BuildInfo, LocalizationLevel, VehicleProfile
from bz3x_studio.identity import normalize_vin, vehicle_key_for_vin, vin_check_digit_ok
from bz3x_studio.registry.migrations import MIGRATIONS
from bz3x_studio.unit_serial import NOT_READ

MIN_SQLITE_VERSION = (3, 37, 0)  # таблицы STRICT

BackupKind = Literal["FACTORY_ORIGINAL", "BUILD_BASELINE", "PRE_VISIT"]
BackupContent = Literal["state_snapshot", "state_snapshot_and_partitions"]
VisitStatus = Literal["completed", "rolled_back", "aborted"]
PdiStatus = Literal["not_started", "passed", "failed"]


class RegistryError(RuntimeError):
    """Ошибка реестра автомобилей."""


class VehicleIdentityMismatch(RegistryError):
    """VIN и серийный номер головного устройства указывают на разные автомобили."""


class FirmwareDowngradeDetected(RegistryError):
    """Прошивка старше той, что была на прошлом визите."""


class FactoryOriginalExists(RegistryError):
    """Заводской архив этого автомобиля уже есть и перезаписи не подлежит."""


class BackupVehicleMismatch(RegistryError):
    """Бэкап принадлежит другому автомобилю."""


class BackupBuildMismatch(RegistryError):
    """Бэкап снят с другой сборки ПО."""


class VisitStateError(RegistryError):
    """Визит в недопустимом состоянии."""


@dataclass(frozen=True, slots=True)
class Vehicle:
    vehicle_key: str
    vin: str
    device_serial: str | None
    model_name: str
    model_year: int | None
    color: str | None
    owner_name: str | None
    created_at: str
    updated_at: str

    @property
    def vin_check_digit_ok(self) -> bool:
        return vin_check_digit_ok(self.vin)


@dataclass(frozen=True, slots=True)
class FirmwareBuild:
    build_row_id: int
    vehicle_key: str
    fingerprint: str
    build_date_utc: int
    display_id: str
    oem_branch: str | None
    sdk_int: int
    first_seen_at: str


@dataclass(frozen=True, slots=True)
class Visit:
    visit_id: str
    vehicle_key: str
    build_row_id: int
    started_at: str
    finished_at: str | None
    operator: str
    profile_sha256: str
    localization_level: str | None
    localization_package: str | None
    assistant_version: str | None
    rollback_manifest_id: str | None
    pdi_status: str
    status: str


@dataclass(frozen=True, slots=True)
class Backup:
    backup_id: str
    vehicle_key: str
    visit_id: str
    build_row_id: int
    kind: str
    content: str
    archive_relpath: str
    index_sha256: str
    size_bytes: int
    created_at: str


@dataclass(frozen=True, slots=True)
class MergeReport:
    """Итог слияния выгрузки с реестром этого ноутбука: списки VIN."""

    added: tuple[str, ...]
    filled: tuple[str, ...]
    conflicts: tuple[str, ...]
    builds_added: int


def _now() -> str:
    return utc_now().isoformat(timespec="milliseconds")


def _open_snapshot(source: Path) -> sqlite3.Connection:
    """Выгрузка реестра только на чтение, после проверки целостности."""
    if not source.is_file():
        raise RegistryError(f"Файл {source} не найден.")
    # Путь в URI экранируется: на флешке он может содержать пробелы, # или %.
    # immutable=1: только чтение без блокировок и без служебных -wal/-shm рядом с файлом.
    quoted = urllib.parse.quote(source.resolve().as_posix(), safe="/:")
    connection = sqlite3.connect(f"file:{quoted}?mode=ro&immutable=1", uri=True)
    try:
        check = connection.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        connection.close()
        raise RegistryError(f"Файл {source.name} не читается как реестр: {exc}") from exc
    if check != "ok":
        connection.close()
        raise RegistryError(f"Файл реестра повреждён: {check}")
    return connection


class VehicleRegistry:
    def __init__(self, connection: sqlite3.Connection, path: Path) -> None:
        self._conn = connection
        self.path = path

    @classmethod
    def open(cls, path: Path) -> VehicleRegistry:
        if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
            raise RegistryError(
                f"Нужен SQLite {'.'.join(map(str, MIN_SQLITE_VERSION))}+, "
                f"установлен {sqlite3.sqlite_version}"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 5000")
        registry = cls(connection, path)
        registry._migrate()
        return registry

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> VehicleRegistry:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _migrate(self) -> None:
        current = self.schema_version()
        for version, sql in MIGRATIONS:
            if version <= current:
                continue
            try:
                self._conn.executescript(
                    f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;"
                )
            except sqlite3.Error:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    # --- автомобили -------------------------------------------------------------

    def register_vehicle(
        self,
        vin: str,
        *,
        model_name: str,
        model_year: int | None = None,
        color: str | None = None,
        owner_name: str | None = None,
        device_serial: str | None = None,
    ) -> Vehicle:
        """Регистрирует автомобиль. Повторная регистрация с теми же данными возвращает запись."""
        normalized = normalize_vin(vin)
        key = vehicle_key_for_vin(normalized)
        with self._tx() as conn:
            existing = self._vehicle_row(conn, key)
            if existing is None:
                if device_serial is not None:
                    self._assert_serial_free(conn, device_serial, key)
                now = _now()
                conn.execute(
                    "INSERT INTO vehicles (vehicle_key, vin, device_serial, model_name, model_year,"
                    " color, owner_name, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        normalized,
                        device_serial,
                        model_name,
                        model_year,
                        color,
                        owner_name,
                        now,
                        now,
                    ),
                )
            else:
                incoming = {
                    "model_name": model_name,
                    "model_year": model_year,
                    "color": color,
                    "owner_name": owner_name,
                }
                conflicts = [
                    name
                    for name, value in incoming.items()
                    if value is not None and getattr(existing, name) not in (None, value)
                ]
                if conflicts:
                    raise RegistryError(
                        f"Автомобиль уже в реестре с другими данными ({', '.join(conflicts)}). "
                        "Измените их через update_vehicle_details."
                    )
                if device_serial is not None:
                    self._bind_serial(conn, existing, device_serial)
            vehicle = self._require_vehicle(conn, key)
        return vehicle

    def update_vehicle_details(
        self,
        vehicle_key: str,
        *,
        owner_name: str | None = None,
        color: str | None = None,
        model_year: int | None = None,
    ) -> Vehicle:
        with self._tx() as conn:
            vehicle = self._require_vehicle(conn, vehicle_key)
            conn.execute(
                "UPDATE vehicles SET owner_name = ?, color = ?, model_year = ?, updated_at = ?"
                " WHERE vehicle_key = ?",
                (
                    owner_name if owner_name is not None else vehicle.owner_name,
                    color if color is not None else vehicle.color,
                    model_year if model_year is not None else vehicle.model_year,
                    _now(),
                    vehicle_key,
                ),
            )
            updated = self._require_vehicle(conn, vehicle_key)
        return updated

    def bind_device_serial(self, vehicle_key: str, serial: str) -> Vehicle:
        """Первая привязка головного устройства к машине. Уже привязанное не меняется."""
        with self._tx() as conn:
            vehicle = self._require_vehicle(conn, vehicle_key)
            self._bind_serial(conn, vehicle, serial)
            updated = self._require_vehicle(conn, vehicle_key)
        return updated

    def rebind_device_serial(self, vehicle_key: str, new_serial: str, reason: str) -> Vehicle:
        """Замена головного устройства по гарантии: серийный номер меняется с записью причины."""
        with self._tx() as conn:
            vehicle = self._require_vehicle(conn, vehicle_key)
            if vehicle.device_serial is None:
                raise RegistryError("Серийный номер ещё не привязан, перепривязка не нужна.")
            self._assert_serial_free(conn, new_serial, vehicle_key)
            conn.execute(
                "INSERT INTO serial_rebinds (vehicle_key, old_serial, new_serial, reason,"
                " created_at) VALUES (?,?,?,?,?)",
                (vehicle_key, vehicle.device_serial, new_serial, reason, _now()),
            )
            conn.execute(
                "UPDATE vehicles SET device_serial = ?, updated_at = ? WHERE vehicle_key = ?",
                (new_serial, _now(), vehicle_key),
            )
            updated = self._require_vehicle(conn, vehicle_key)
        return updated

    def identify(self, vin: str, device_serial: str) -> Vehicle | None:
        """Находит автомобиль и проверяет, что VIN и головное устройство из одной машины."""
        key = vehicle_key_for_vin(vin)
        vehicle = self._vehicle_row(self._conn, key)
        owner = self._conn.execute(
            "SELECT vehicle_key FROM vehicles WHERE device_serial = ?", (device_serial,)
        ).fetchone()
        if owner is not None and owner["vehicle_key"] != key:
            raise VehicleIdentityMismatch(
                "Головное устройство уже записано за другим автомобилем. Проверьте VIN."
            )
        if vehicle is None:
            return None
        if vehicle.device_serial is not None and vehicle.device_serial != device_serial:
            raise VehicleIdentityMismatch(
                "VIN записан с другим головным устройством. Если блок меняли по гарантии, "
                "выполните перепривязку с указанием причины."
            )
        return vehicle

    def get_vehicle(self, vehicle_key: str) -> Vehicle | None:
        return self._vehicle_row(self._conn, vehicle_key)

    def list_vehicles(self) -> list[Vehicle]:
        rows = self._conn.execute("SELECT * FROM vehicles ORDER BY created_at").fetchall()
        return [Vehicle(**dict(row)) for row in rows]

    # --- прошивки и визиты -------------------------------------------------------

    def newer_build(self, vehicle_key: str, build: BuildInfo) -> str | None:
        """Отпечаток более новой сборки с прошлых визитов, если в машине сейчас сборка старше."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT fingerprint, build_date_utc FROM firmware_builds WHERE vehicle_key = ?"
                " ORDER BY build_date_utc DESC LIMIT 1",
                (vehicle_key,),
            ).fetchone()
        if row is None or build.build_date_utc >= row["build_date_utc"]:
            return None
        return str(row["fingerprint"])

    def record_build(self, vehicle_key: str, build: BuildInfo) -> FirmwareBuild:
        with self._tx() as conn:
            result = self._record_build(conn, vehicle_key, build)
        return result

    def start_visit(self, profile: VehicleProfile, operator: str) -> Visit:
        identity = profile.identity
        vehicle = self.identify(identity.vin, identity.device_serial)
        if vehicle is None:
            raise RegistryError("Автомобиль не зарегистрирован. Сначала добавьте его в реестр.")
        visit_id = str(uuid.uuid4())
        with self._tx() as conn:
            if vehicle.device_serial is None and identity.device_serial != NOT_READ:
                self._bind_serial(conn, vehicle, identity.device_serial)
            build = self._record_build(conn, vehicle.vehicle_key, profile.build)
            try:
                conn.execute(
                    "INSERT INTO visits (visit_id, vehicle_key, build_row_id, started_at, operator,"
                    " profile_sha256, localization_level) VALUES (?,?,?,?,?,?,?)",
                    (
                        visit_id,
                        vehicle.vehicle_key,
                        build.build_row_id,
                        _now(),
                        operator,
                        profile.digest(),
                        profile.localization_level.value,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise VisitStateError(
                    "У автомобиля уже есть незакрытый визит. Закройте его перед новым."
                ) from exc
            visit = self._visit_row(conn, visit_id)
        return visit

    def finish_visit(
        self,
        visit_id: str,
        *,
        status: VisitStatus,
        pdi_status: PdiStatus,
        localization_level: LocalizationLevel | None = None,
        localization_package: str | None = None,
        assistant_version: str | None = None,
        rollback_manifest_id: str | None = None,
    ) -> Visit:
        with self._tx() as conn:
            visit = self._visit_row(conn, visit_id)
            if visit.status != "open":
                raise VisitStateError(f"Визит уже закрыт со статусом {visit.status}.")
            if status == "completed" and pdi_status != "passed":
                raise VisitStateError(
                    "Визит завершается успешно только после пройденной приёмки PDI."
                )
            conn.execute(
                "UPDATE visits SET status = ?, pdi_status = ?, finished_at = ?,"
                " localization_level = COALESCE(?, localization_level),"
                " localization_package = ?, assistant_version = ?, rollback_manifest_id = ?"
                " WHERE visit_id = ?",
                (
                    status,
                    pdi_status,
                    _now(),
                    localization_level.value if localization_level else None,
                    localization_package,
                    assistant_version,
                    rollback_manifest_id,
                    visit_id,
                ),
            )
            closed = self._visit_row(conn, visit_id)
        return closed

    def history(self, vehicle_key: str) -> list[Visit]:
        rows = self._conn.execute(
            "SELECT * FROM visits WHERE vehicle_key = ? ORDER BY started_at", (vehicle_key,)
        ).fetchall()
        return [Visit(**dict(row)) for row in rows]

    def build(self, build_row_id: int) -> FirmwareBuild:
        return self._build_row(self._conn, build_row_id)

    # --- бэкапы -------------------------------------------------------------------

    def register_backup(
        self,
        *,
        visit_id: str,
        kind: BackupKind,
        content: BackupContent,
        archive_relpath: str,
        index_sha256: str,
        size_bytes: int,
    ) -> Backup:
        backup_id = str(uuid.uuid4())
        with self._tx() as conn:
            visit = self._visit_row(conn, visit_id)
            if visit.status != "open":
                raise VisitStateError("Бэкап привязывается только к открытому визиту.")
            try:
                conn.execute(
                    "INSERT INTO backups (backup_id, vehicle_key, visit_id, build_row_id, kind,"
                    " content, archive_relpath, index_sha256, size_bytes, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        backup_id,
                        visit.vehicle_key,
                        visit_id,
                        visit.build_row_id,
                        kind,
                        content,
                        archive_relpath,
                        index_sha256,
                        size_bytes,
                        _now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if kind == "FACTORY_ORIGINAL":
                    raise FactoryOriginalExists(
                        "Заводской архив FACTORY_ORIGINAL этого автомобиля уже создан на первом "
                        "визите и не перезаписывается."
                    ) from exc
                raise RegistryError(f"Бэкап не записан: {exc}") from exc
            backup = self._backup_row(conn, backup_id)
        return backup

    def factory_original(self, vehicle_key: str) -> Backup | None:
        row = self._conn.execute(
            "SELECT * FROM backups WHERE vehicle_key = ? AND kind = 'FACTORY_ORIGINAL'",
            (vehicle_key,),
        ).fetchone()
        return Backup(**dict(row)) if row else None

    def backup_for_restore(self, backup_id: str, *, vehicle_key: str, fingerprint: str) -> Backup:
        """Выдаёт бэкап для отката только той машине и той сборке, с которых он снят."""
        backup = self._backup_row(self._conn, backup_id)
        if backup.vehicle_key != vehicle_key:
            raise BackupVehicleMismatch("Этот бэкап снят с другого автомобиля. Откат запрещён.")
        build = self.build(backup.build_row_id)
        if build.fingerprint != fingerprint:
            raise BackupBuildMismatch(
                f"Бэкап снят со сборки {build.fingerprint}, в машине {fingerprint}. Откат запрещён."
            )
        return backup

    # --- перенос между компьютерами ----------------------------------------------

    def export_copy(self, destination: Path) -> Path:
        """Согласованная копия реестра одним файлом (для переноса на другой ноутбук)."""
        if destination.exists():
            raise RegistryError(f"Файл {destination} уже существует, перезапись запрещена.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(destination)
        try:
            self._conn.backup(target)
            # Копия без режима WAL: иначе любое чтение кладёт рядом -wal и -shm.
            target.execute("PRAGMA journal_mode = DELETE")
        finally:
            target.close()
        return destination

    @classmethod
    def import_copy(cls, source: Path, destination: Path) -> VehicleRegistry:
        """Принимает перенесённый реестр, только если на этом ноутбуке реестра ещё нет."""
        if destination.exists():
            raise RegistryError(
                f"Реестр {destination} уже существует. Импорт поверх запрещён, чтобы не потерять "
                "историю визитов."
            )
        source_conn = _open_snapshot(source)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            target = sqlite3.connect(destination)
            try:
                source_conn.backup(target)
            finally:
                target.close()
        finally:
            source_conn.close()
        return cls.open(destination)

    def merge_from(self, source: Path) -> MergeReport:
        """Дописывает из выгрузки другого компьютера то, чего на этом ноутбуке нет.

        Новые машины добавляются, у известных заполняются пустые поля, история прошивок
        дописывается. Здешние данные не перезаписываются: если поле заполнено по-разному,
        VIN попадает в conflicts. Визиты и бэкапы не переносятся: их архивы лежат на том
        компьютере, где они сделаны. Повторное слияние той же выгрузки ничего не меняет.
        """
        snapshot = _open_snapshot(source)
        try:
            snapshot.row_factory = sqlite3.Row
            version = int(snapshot.execute("PRAGMA user_version").fetchone()[0])
            if version != self.schema_version():
                raise RegistryError(
                    f"Выгрузка {source.name} сделана другой версией программы (схема {version}, "
                    f"здесь {self.schema_version()}). Обновите программу на обоих компьютерах."
                )
            incoming = [
                Vehicle(**dict(row))
                for row in snapshot.execute("SELECT * FROM vehicles ORDER BY created_at")
            ]
            builds = [
                FirmwareBuild(**dict(row))
                for row in snapshot.execute("SELECT * FROM firmware_builds ORDER BY build_row_id")
            ]
        finally:
            snapshot.close()

        added: list[str] = []
        filled: list[str] = []
        conflicts: list[str] = []
        builds_added = 0
        with self._tx() as conn:
            for theirs in incoming:
                ours = self._vehicle_row(conn, theirs.vehicle_key)
                if ours is None:
                    serial = theirs.device_serial
                    if serial is not None and self._serial_taken(conn, serial, theirs.vehicle_key):
                        serial = None
                        conflicts.append(theirs.vin)
                    conn.execute(
                        "INSERT INTO vehicles (vehicle_key, vin, device_serial, model_name,"
                        " model_year, color, owner_name, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            theirs.vehicle_key,
                            theirs.vin,
                            serial,
                            theirs.model_name,
                            theirs.model_year,
                            theirs.color,
                            theirs.owner_name,
                            theirs.created_at,
                            theirs.updated_at,
                        ),
                    )
                    added.append(theirs.vin)
                    continue
                fill: dict[str, str | int] = {}
                differs = False
                for name in ("model_name", "model_year", "color", "owner_name", "device_serial"):
                    value, current = getattr(theirs, name), getattr(ours, name)
                    if value is None or value == current:
                        continue
                    if current is None:
                        fill[name] = value
                    else:
                        differs = True
                new_serial = fill.get("device_serial")
                if isinstance(new_serial, str) and self._serial_taken(
                    conn, new_serial, ours.vehicle_key
                ):
                    del fill["device_serial"]
                    differs = True
                if fill:
                    conn.execute(
                        "UPDATE vehicles SET model_year = COALESCE(model_year, ?),"
                        " color = COALESCE(color, ?), owner_name = COALESCE(owner_name, ?),"
                        " device_serial = COALESCE(device_serial, ?), updated_at = ?"
                        " WHERE vehicle_key = ?",
                        (
                            fill.get("model_year"),
                            fill.get("color"),
                            fill.get("owner_name"),
                            fill.get("device_serial"),
                            _now(),
                            ours.vehicle_key,
                        ),
                    )
                    filled.append(ours.vin)
                if differs:
                    conflicts.append(ours.vin)
            for build in builds:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO firmware_builds (vehicle_key, fingerprint,"
                    " build_date_utc, display_id, oem_branch, sdk_int, first_seen_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (
                        build.vehicle_key,
                        build.fingerprint,
                        build.build_date_utc,
                        build.display_id,
                        build.oem_branch,
                        build.sdk_int,
                        build.first_seen_at,
                    ),
                )
                builds_added += cursor.rowcount
        return MergeReport(tuple(added), tuple(filled), tuple(conflicts), builds_added)

    # --- внутреннее ----------------------------------------------------------------

    def _record_build(
        self, conn: sqlite3.Connection, vehicle_key: str, build: BuildInfo
    ) -> FirmwareBuild:
        self._require_vehicle(conn, vehicle_key)
        row = conn.execute(
            "SELECT * FROM firmware_builds WHERE vehicle_key = ? AND fingerprint = ?",
            (vehicle_key, build.fingerprint),
        ).fetchone()
        if row is not None:
            return FirmwareBuild(**dict(row))
        # Сборка старше прошлого визита — это перепрошивка (например, на русскую 16.08_R),
        # а не повод отказать машине: сборка записывается, отчёт кнопки 2 предупреждает.
        cursor = conn.execute(
            "INSERT INTO firmware_builds (vehicle_key, fingerprint, build_date_utc, display_id,"
            " oem_branch, sdk_int, first_seen_at) VALUES (?,?,?,?,?,?,?)",
            (
                vehicle_key,
                build.fingerprint,
                build.build_date_utc,
                build.display_id,
                build.oem_branch,
                build.sdk_int,
                _now(),
            ),
        )
        if cursor.lastrowid is None:
            raise RegistryError("SQLite не вернул id записи прошивки.")
        return self._build_row(conn, cursor.lastrowid)

    @staticmethod
    def _build_row(conn: sqlite3.Connection, build_row_id: int) -> FirmwareBuild:
        row = conn.execute(
            "SELECT * FROM firmware_builds WHERE build_row_id = ?", (build_row_id,)
        ).fetchone()
        if row is None:
            raise RegistryError(f"Нет записи прошивки {build_row_id}.")
        return FirmwareBuild(**dict(row))

    @staticmethod
    def _vehicle_row(conn: sqlite3.Connection, vehicle_key: str) -> Vehicle | None:
        row = conn.execute(
            "SELECT * FROM vehicles WHERE vehicle_key = ?", (vehicle_key,)
        ).fetchone()
        return Vehicle(**dict(row)) if row else None

    def _require_vehicle(self, conn: sqlite3.Connection, vehicle_key: str) -> Vehicle:
        vehicle = self._vehicle_row(conn, vehicle_key)
        if vehicle is None:
            raise RegistryError(f"Автомобиль {vehicle_key} не найден в реестре.")
        return vehicle

    @staticmethod
    def _serial_taken(conn: sqlite3.Connection, serial: str, vehicle_key: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM vehicles WHERE device_serial = ? AND vehicle_key <> ?",
            (serial, vehicle_key),
        ).fetchone()
        return row is not None

    @classmethod
    def _assert_serial_free(cls, conn: sqlite3.Connection, serial: str, vehicle_key: str) -> None:
        if cls._serial_taken(conn, serial, vehicle_key):
            raise VehicleIdentityMismatch(
                "Головное устройство уже записано за другим автомобилем. Проверьте VIN."
            )

    def _bind_serial(self, conn: sqlite3.Connection, vehicle: Vehicle, serial: str) -> None:
        if vehicle.device_serial == serial:
            return
        if vehicle.device_serial is not None:
            raise VehicleIdentityMismatch(
                "VIN записан с другим головным устройством. Если блок меняли по гарантии, "
                "выполните перепривязку с указанием причины."
            )
        self._assert_serial_free(conn, serial, vehicle.vehicle_key)
        conn.execute(
            "UPDATE vehicles SET device_serial = ?, updated_at = ? WHERE vehicle_key = ?",
            (serial, _now(), vehicle.vehicle_key),
        )

    @staticmethod
    def _visit_row(conn: sqlite3.Connection, visit_id: str) -> Visit:
        row = conn.execute("SELECT * FROM visits WHERE visit_id = ?", (visit_id,)).fetchone()
        if row is None:
            raise VisitStateError(f"Визит {visit_id} не найден.")
        return Visit(**dict(row))

    @staticmethod
    def _backup_row(conn: sqlite3.Connection, backup_id: str) -> Backup:
        row = conn.execute("SELECT * FROM backups WHERE backup_id = ?", (backup_id,)).fetchone()
        if row is None:
            raise RegistryError(f"Бэкап {backup_id} не найден.")
        return Backup(**dict(row))
