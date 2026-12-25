"""Журнал транзакций и идемпотентного отката (rollback_manifest + WAL), раздел 8.2 ТЗ.

Манифест описывает план: шаги, у каждого прямое действие и компенсирующее действие
над той же целью. Журнал предзаписи (WAL) хранится на ноутбуке построчно в JSONL:
каждая запись содержит SHA-256 предыдущей, поэтому подмена, пропуск или порча
записи обнаруживаются при чтении. Оборванная последняя строка (ноутбук выключился
во время записи) отбрасывается без ошибки. Состояние шагов восстанавливается
проигрыванием журнала, план отката строится из этого состояния и при повторном
запуске после обрыва даёт тот же результат.
"""

from __future__ import annotations

import json
from abc import abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError, model_validator

from bz3x_studio.contracts.common import (
    AndroidUserId,
    BuildFingerprint,
    Contract,
    Identifier,
    PackageName,
    RelPath,
    Sha256Hex,
    VehicleKey,
    canonical_json,
    sha256_hex,
)
from bz3x_studio.contracts.vehicle_profile import (
    HidePolicy,
    VehicleProfile,
    is_protected_package_name,
)

SettingNamespace = Literal["global", "secure", "system"]
SettingKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.\-]{1,128}$")]
PermissionName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_.]*$", max_length=200)
]
AppOpName = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")]
AppOpMode = Literal["allow", "ignore", "deny", "default", "foreground"]
# Пакет наложения (com.android.theme.x) или созданное наложение (com.android.shell:name).
OverlayName = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*(:[a-z][a-z0-9_]{2,63})?$", max_length=200
    ),
]
LocaleTag = Annotated[
    str, StringConstraints(pattern=r"^[a-z]{2,3}(-[A-Z][a-z]{3})?(-([A-Z]{2}|[0-9]{3}))?$")
]
ComponentName = Annotated[
    str,
    StringConstraints(
        pattern=r"^[a-zA-Z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+/\.?[A-Za-z_][A-Za-z0-9_.$]*$",
        max_length=300,
    ),
]
EnabledState = Literal["default", "enabled", "disabled_user"]
# Имя зоны базы IANA: Europe/Moscow, Asia/Yekaterinburg, America/Argentina/Buenos_Aires, UTC.
TimeZoneName = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$", max_length=64),
]
InstallMethod = Literal["session", "existing"]


def component_package(component: str) -> str:
    return component.split("/", 1)[0]


def expand_component(component: str) -> str:
    """pkg/.Cls -> pkg/pkg.Cls: так компонент хранится в настройках Android."""
    package, cls = component.split("/", 1)
    return f"{package}/{package}{cls}" if cls.startswith(".") else component


# Запись файлов разрешена только в пользовательские области: защита системных разделов.
RemotePath = Annotated[
    str,
    StringConstraints(
        pattern=r"^/(sdcard|data/local/tmp|storage/emulated/[0-9]{1,5})(/[A-Za-z0-9_\-][A-Za-z0-9._\-]*)+$",
        max_length=240,
    ),
]


class _UserScoped(Contract):
    """Действие над одной целью; компенсация обязана указывать на ту же цель."""

    @abstractmethod
    def target(self) -> tuple[object, ...]: ...


class InstallPackage(_UserScoped):
    """session: файлы из оффлайн-репозитория сессией pm; existing: та же версия уже в машине."""

    kind: Literal["install_package"] = "install_package"
    package: PackageName
    user_id: AndroidUserId
    version_code: int = Field(ge=0)
    apk_sha256: tuple[Sha256Hex, ...] = Field(min_length=1, max_length=64)
    method: InstallMethod = "session"

    def target(self) -> tuple[object, ...]:
        return ("package", self.package, self.user_id)


class UninstallPackage(_UserScoped):
    kind: Literal["uninstall_package"] = "uninstall_package"
    package: PackageName
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("package", self.package, self.user_id)


class RestorePackage(_UserScoped):
    """Возврат исходной версии приложения из заводского архива после обновления."""

    kind: Literal["restore_package"] = "restore_package"
    package: PackageName
    user_id: AndroidUserId
    version_code: int = Field(ge=0)
    apk_sha256: tuple[Sha256Hex, ...] = Field(min_length=1, max_length=64)
    archive_entry: RelPath

    def target(self) -> tuple[object, ...]:
        return ("package", self.package, self.user_id)


class _SettingBase(_UserScoped):
    namespace: SettingNamespace
    key: SettingKey
    user_id: AndroidUserId | None

    @model_validator(mode="after")
    def _user_scope(self) -> _SettingBase:
        if (self.namespace == "global") != (self.user_id is None):
            raise ValueError("global-настройки без пользователя, secure и system строго с ним")
        return self

    def target(self) -> tuple[object, ...]:
        return ("setting", self.namespace, self.key, self.user_id)


class SettingPut(_SettingBase):
    kind: Literal["setting_put"] = "setting_put"
    value: str = Field(max_length=4096)


class SettingRestore(_SettingBase):
    """previous_value=None означает, что ключа не было и его нужно удалить."""

    kind: Literal["setting_restore"] = "setting_restore"
    previous_value: str | None = Field(max_length=4096)


class _PermissionBase(_UserScoped):
    package: PackageName
    permission: PermissionName
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("permission", self.package, self.permission, self.user_id)


class PermissionGrant(_PermissionBase):
    kind: Literal["permission_grant"] = "permission_grant"


class PermissionRevoke(_PermissionBase):
    kind: Literal["permission_revoke"] = "permission_revoke"


class AppOpSet(_UserScoped):
    kind: Literal["appop_set"] = "appop_set"
    package: PackageName
    op: AppOpName
    mode: AppOpMode
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("appop", self.package, self.op, self.user_id)


class OverlayFabricate(_UserScoped):
    kind: Literal["overlay_fabricate"] = "overlay_fabricate"
    overlay_name: OverlayName
    target_package: PackageName
    user_id: AndroidUserId
    resources_sha256: Sha256Hex

    def target(self) -> tuple[object, ...]:
        return ("overlay", self.overlay_name, self.user_id)


class OverlayRemove(_UserScoped):
    kind: Literal["overlay_remove"] = "overlay_remove"
    overlay_name: OverlayName
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("overlay", self.overlay_name, self.user_id)


class OverlaySetEnabled(_UserScoped):
    kind: Literal["overlay_set_enabled"] = "overlay_set_enabled"
    overlay_name: OverlayName
    enabled: bool
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("overlay_state", self.overlay_name, self.user_id)


class LocaleSet(_UserScoped):
    """Языки интерфейса (`settings put system system_locales`); user_id None: текущий."""

    kind: Literal["locale_set"] = "locale_set"
    locales: tuple[LocaleTag, ...] = Field(min_length=1, max_length=8)
    user_id: AndroidUserId | None = None

    def target(self) -> tuple[object, ...]:
        return ("system_locale",)


class TimeZoneSet(_UserScoped):
    """Часовой пояс системы (`cmd alarm set-timezone`, право SET_TIME_ZONE у shell)."""

    kind: Literal["timezone_set"] = "timezone_set"
    zone: TimeZoneName

    def target(self) -> tuple[object, ...]:
        return ("timezone",)


class PackageSetHidden(_UserScoped):
    kind: Literal["package_set_hidden"] = "package_set_hidden"
    package: PackageName
    user_id: AndroidUserId
    hidden: bool

    def target(self) -> tuple[object, ...]:
        return ("package_hidden", self.package, self.user_id)


class PackageSetEnabled(_UserScoped):
    """pm enable / disable-user / default-state для одного пользователя."""

    kind: Literal["package_set_enabled"] = "package_set_enabled"
    package: PackageName
    user_id: AndroidUserId
    state: EnabledState

    def target(self) -> tuple[object, ...]:
        return ("package_enabled", self.package, self.user_id)


class DeviceIdleWhitelist(_UserScoped):
    """Белый список энергосбережения (cmd deviceidle whitelist). Он общий для всех пользователей."""

    kind: Literal["deviceidle_whitelist"] = "deviceidle_whitelist"
    package: PackageName
    present: bool

    def target(self) -> tuple[object, ...]:
        return ("deviceidle", self.package)


class NotificationListenerSet(_UserScoped):
    kind: Literal["notification_listener"] = "notification_listener"
    component: ComponentName
    user_id: AndroidUserId
    allowed: bool

    @property
    def package(self) -> str:
        return component_package(self.component)

    def target(self) -> tuple[object, ...]:
        return ("notification_listener", expand_component(self.component), self.user_id)


class AppLaunch(_UserScoped):
    """Первый запуск: приложение выходит из состояния stopped и получает событие загрузки."""

    kind: Literal["app_launch"] = "app_launch"
    component: ComponentName
    user_id: AndroidUserId
    display_id: int | None = Field(default=None, ge=0, le=1_000_000)

    @property
    def package(self) -> str:
        return component_package(self.component)

    def target(self) -> tuple[object, ...]:
        return ("app_process", self.package, self.user_id)


class AppConfigure(_UserScoped):
    """Ключ облака приложению ассистента.

    В журнал пишутся только имя ключа и его SHA-256: значение исполнитель берёт из папки переноса
    в момент выполнения и в журналах заменяет звёздочками.
    """

    kind: Literal["app_configure"] = "app_configure"
    component: ComponentName
    user_id: AndroidUserId
    secret: Literal["toy_token"]
    secret_sha256: Sha256Hex

    @property
    def package(self) -> str:
        return component_package(self.component)

    def target(self) -> tuple[object, ...]:
        return ("app_process", self.package, self.user_id)


class AppForceStop(_UserScoped):
    kind: Literal["app_force_stop"] = "app_force_stop"
    package: PackageName
    user_id: AndroidUserId

    def target(self) -> tuple[object, ...]:
        return ("app_process", self.package, self.user_id)


class FilePush(_UserScoped):
    kind: Literal["file_push"] = "file_push"
    remote_path: RemotePath
    sha256: Sha256Hex
    size_bytes: int = Field(ge=0)

    def target(self) -> tuple[object, ...]:
        return ("file", self.remote_path)


class FileRemove(_UserScoped):
    kind: Literal["file_remove"] = "file_remove"
    remote_path: RemotePath
    expected_sha256: Sha256Hex | None = None

    def target(self) -> tuple[object, ...]:
        return ("file", self.remote_path)


Action = Annotated[
    InstallPackage
    | UninstallPackage
    | RestorePackage
    | SettingPut
    | SettingRestore
    | PermissionGrant
    | PermissionRevoke
    | AppOpSet
    | OverlayFabricate
    | OverlayRemove
    | OverlaySetEnabled
    | LocaleSet
    | TimeZoneSet
    | PackageSetHidden
    | PackageSetEnabled
    | DeviceIdleWhitelist
    | NotificationListenerSet
    | AppLaunch
    | AppConfigure
    | AppForceStop
    | FilePush
    | FileRemove,
    Field(discriminator="kind"),
]

# Прямое действие -> допустимые компенсации. Действия вне ключей прямыми быть не могут.
COMPENSATIONS: dict[str, frozenset[str]] = {
    "install_package": frozenset({"uninstall_package", "restore_package"}),
    "setting_put": frozenset({"setting_restore"}),
    "permission_grant": frozenset({"permission_revoke"}),
    "appop_set": frozenset({"appop_set"}),
    "overlay_fabricate": frozenset({"overlay_remove"}),
    "overlay_set_enabled": frozenset({"overlay_set_enabled"}),
    "locale_set": frozenset({"locale_set"}),
    "timezone_set": frozenset({"timezone_set"}),
    "package_set_hidden": frozenset({"package_set_hidden"}),
    "package_set_enabled": frozenset({"package_set_enabled"}),
    "deviceidle_whitelist": frozenset({"deviceidle_whitelist"}),
    "notification_listener": frozenset({"notification_listener"}),
    "app_launch": frozenset({"app_force_stop"}),
    # Ключ облака остаётся в приложении до удаления пакета; откат останавливает приложение.
    "app_configure": frozenset({"app_force_stop"}),
    "file_push": frozenset({"file_remove"}),
}


class StepState(StrEnum):
    PLANNED = "planned"
    INTENT_LOGGED = "intent_logged"
    APPLYING = "applying"
    APPLIED = "applied"
    VERIFIED = "verified"
    FAILED = "failed"
    COMPENSATING = "compensating"
    COMPENSATED = "compensated"
    # Необязательный шаг не принят машиной и состояние не изменилось, или запасной
    # шаг не понадобился. Откатывать нечего.
    SKIPPED = "skipped"


# COMPENSATING -> COMPENSATING: повторный запуск отката после обрыва посреди отката.
TRANSITIONS: dict[StepState, frozenset[StepState]] = {
    StepState.PLANNED: frozenset({StepState.INTENT_LOGGED, StepState.SKIPPED}),
    StepState.INTENT_LOGGED: frozenset(
        {StepState.APPLYING, StepState.COMPENSATING, StepState.SKIPPED}
    ),
    StepState.APPLYING: frozenset(
        {StepState.APPLIED, StepState.FAILED, StepState.COMPENSATING, StepState.SKIPPED}
    ),
    StepState.APPLIED: frozenset(
        {StepState.VERIFIED, StepState.FAILED, StepState.COMPENSATING, StepState.SKIPPED}
    ),
    StepState.VERIFIED: frozenset({StepState.COMPENSATING}),
    StepState.FAILED: frozenset({StepState.COMPENSATING}),
    StepState.COMPENSATING: frozenset({StepState.COMPENSATING, StepState.COMPENSATED}),
    StepState.COMPENSATED: frozenset(),
    StepState.SKIPPED: frozenset(),
}
_NOTHING_TO_UNDO = frozenset({StepState.PLANNED, StepState.COMPENSATED, StepState.SKIPPED})


class WalIntegrityError(ValueError):
    """Журнал предзаписи повреждён или не относится к этому манифесту."""


class WalStep(Contract):
    seq: int = Field(ge=1)
    step_id: Identifier
    module: Identifier
    action: Action
    compensation: Action
    canary: bool = False
    # Отказ машины не валит прогон: шаг пропускается, если состояние не изменилось.
    optional: bool = False
    # Запасной шаг: выполняется, только если шаг с этим номером пропущен.
    fallback_of: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _compensation_pairs(self) -> WalStep:
        allowed = COMPENSATIONS.get(self.action.kind)
        if allowed is None:
            raise ValueError(f"{self.step_id}: {self.action.kind} не может быть прямым действием")
        if self.compensation.kind not in allowed:
            raise ValueError(
                f"{self.step_id}: {self.action.kind} компенсируется только {sorted(allowed)}"
            )
        if self.action.target() != self.compensation.target():
            raise ValueError(f"{self.step_id}: компенсация направлена на другую цель")
        return self

    def user_ids(self) -> set[int]:
        found: set[int] = set()
        for item in (self.action, self.compensation):
            user_id = getattr(item, "user_id", None)
            if user_id is not None:
                found.add(user_id)
        return found


class FactoryOriginalRef(Contract):
    backup_id: UUID
    content: Literal["state_snapshot", "state_snapshot_and_partitions"]
    archive_relpath: RelPath
    index_sha256: Sha256Hex
    created_at: AwareDatetime


class WalRecordBody(Contract):
    """Запись журнала до запечатывания хэшем."""

    manifest_id: UUID
    record_seq: int = Field(ge=1)
    step_seq: int = Field(ge=1)
    state: StepState
    at: AwareDatetime
    observed_sha256: Sha256Hex | None = None
    detail: str | None = Field(default=None, max_length=500)
    prev_record_sha256: Sha256Hex | None

    @model_validator(mode="after")
    def _chain_start(self) -> WalRecordBody:
        if (self.record_seq == 1) != (self.prev_record_sha256 is None):
            raise ValueError("ссылка на предыдущую запись есть у всех записей, кроме первой")
        return self


class WalRecord(WalRecordBody):
    record_sha256: Sha256Hex

    @model_validator(mode="after")
    def _sealed(self) -> WalRecord:
        body = self.model_dump(mode="json", exclude={"record_sha256"})
        if self.record_sha256 != sha256_hex(canonical_json(body)):
            raise ValueError(f"запись {self.record_seq}: SHA-256 не совпадает, запись изменена")
        return self

    @classmethod
    def seal(cls, body: WalRecordBody) -> WalRecord:
        dumped = body.model_dump(mode="json")
        return cls.model_validate({**dumped, "record_sha256": sha256_hex(canonical_json(dumped))})

    def to_jsonl(self) -> str:
        return canonical_json(self.model_dump(mode="json")).decode("utf-8") + "\n"


@dataclass(frozen=True, slots=True)
class WalLoadResult:
    records: tuple[WalRecord, ...]
    torn_tail: bool


def load_wal_jsonl(text: str) -> WalLoadResult:
    """Читает журнал. Повреждённой может быть только последняя строка без перевода строки."""
    lines = text.split("\n")
    complete, tail = lines[:-1], lines[-1]
    records: list[WalRecord] = []
    for number, line in enumerate(complete, start=1):
        if not line.strip():
            raise WalIntegrityError(f"строка {number}: пустая строка внутри журнала")
        try:
            records.append(WalRecord.model_validate(json.loads(line)))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise WalIntegrityError(f"строка {number}: запись повреждена ({exc})") from exc
    torn = False
    if tail.strip():
        try:
            records.append(WalRecord.model_validate(json.loads(tail)))
        except (json.JSONDecodeError, ValidationError):
            torn = True
    return WalLoadResult(records=tuple(records), torn_tail=torn)


class RollbackManifest(Contract):
    schema_version: Literal["1.0"] = "1.0"
    manifest_id: UUID
    vehicle_key: VehicleKey
    build_fingerprint: BuildFingerprint
    profile_sha256: Sha256Hex
    driver_user_id: AndroidUserId
    factory_original: FactoryOriginalRef
    created_at: AwareDatetime
    steps: tuple[WalStep, ...] = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def _plan_consistent(self) -> RollbackManifest:
        seqs = [step.seq for step in self.steps]
        if seqs != list(range(1, len(self.steps) + 1)):
            raise ValueError("номера шагов должны идти подряд с 1")
        step_ids = [step.step_id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("id шагов повторяются")
        for step in self.steps:
            if step.fallback_of is None:
                continue
            if step.fallback_of >= step.seq:
                raise ValueError(f"{step.step_id}: запасной шаг идёт после основного")
            primary = self.steps[step.fallback_of - 1]
            if not (primary.optional and step.optional):
                raise ValueError(
                    f"{step.step_id}: основной и запасной шаги должны быть необязательными"
                )
            if primary.fallback_of is not None:
                raise ValueError(f"{step.step_id}: запасной шаг к запасному шагу не допускается")
        canary_flags = [step.canary for step in self.steps]
        if canary_flags != sorted(canary_flags, reverse=True):
            raise ValueError("пробные шаги (canary) должны идти до основного блока")
        for step in self.steps:
            foreign = step.user_ids() - {self.driver_user_id}
            if foreign:
                raise ValueError(
                    f"{step.step_id}: действие для пользователя {sorted(foreign)}, "
                    f"а профиль водителя id={self.driver_user_id}"
                )
        return self

    def step(self, seq: int) -> WalStep:
        return self.steps[seq - 1]

    def check_against_profile(self, profile: VehicleProfile) -> None:
        """Манифест строится только под ту машину и ту сборку, где снят паспорт."""
        if self.vehicle_key != profile.vehicle_key:
            raise ValueError("манифест относится к другому автомобилю")
        if self.build_fingerprint != profile.build.fingerprint:
            raise ValueError("манифест собран под другой отпечаток сборки")
        if self.profile_sha256 != profile.digest():
            raise ValueError("паспорт изменился после сборки манифеста")
        if self.driver_user_id != profile.users.driver_user_id:
            raise ValueError("id профиля водителя в манифесте не совпадает с паспортом")
        for step in self.steps:
            for action in (step.action, step.compensation):
                _check_package_rules(step.step_id, action, profile)

    def replay(self, records: Sequence[WalRecord]) -> dict[int, StepState]:
        states = {step.seq: StepState.PLANNED for step in self.steps}
        previous_hash: str | None = None
        for expected_seq, record in enumerate(records, start=1):
            if record.manifest_id != self.manifest_id:
                raise WalIntegrityError(f"запись {record.record_seq} из другого манифеста")
            if record.record_seq != expected_seq:
                raise WalIntegrityError(
                    f"ожидалась запись {expected_seq}, найдена {record.record_seq}"
                )
            if record.prev_record_sha256 != previous_hash:
                raise WalIntegrityError(f"запись {record.record_seq}: разорвана цепочка хэшей")
            if record.step_seq not in states:
                raise WalIntegrityError(f"запись {record.record_seq}: нет шага {record.step_seq}")
            current = states[record.step_seq]
            if record.state not in TRANSITIONS[current]:
                raise WalIntegrityError(
                    f"шаг {record.step_seq}: недопустимый переход {current} -> {record.state}"
                )
            states[record.step_seq] = record.state
            previous_hash = record.record_sha256
        return states

    def rollback_plan(self, states: dict[int, StepState]) -> tuple[WalStep, ...]:
        """Шаги к компенсации в обратном порядке. После обрыва отката план тот же, минус готовое."""
        return tuple(
            step for step in reversed(self.steps) if states[step.seq] not in _NOTHING_TO_UNDO
        )


def _check_package_rules(step_id: str, action: Action, profile: VehicleProfile) -> None:
    """Раздел 2.3 ТЗ: пакеты производителя и Android программа не трогает никогда."""
    package_name = getattr(action, "package", None)
    if not isinstance(package_name, str):
        return
    if is_protected_package_name(package_name):
        raise ValueError(f"{step_id}: пакет {package_name} принадлежит производителю или Android")
    record = profile.package(package_name)
    hides = (isinstance(action, PackageSetHidden) and action.hidden) or (
        isinstance(action, PackageSetEnabled) and action.state == "disabled_user"
    )
    if hides:
        if record is None or record.hide_policy is not HidePolicy.HIDEABLE_CONFIRMED:
            raise ValueError(f"{step_id}: пакет {package_name} скрывать запрещено")
        return
    if isinstance(action, PackageSetHidden | PackageSetEnabled):
        return
    if record is not None and record.system:
        raise ValueError(f"{step_id}: системный пакет {package_name} менять запрещено")
