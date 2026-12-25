"""Паспорт автомобиля (vehicle_profile), раздел 8.1 ТЗ.

Паспорт собирает Фаза 0 в режиме только чтения. Каждый аппаратно-зависимый факт
ссылается на источник: пробу (команда adb и SHA-256 её вывода) или подтверждение
оператора. Факт без источника, неизвестная ссылка или уровень локализации, который
не допускают права доступа, не проходят валидацию.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, HttpUrl, model_validator

from bz3x_studio.contracts.common import (
    AndroidUserId,
    BuildFingerprint,
    Contract,
    DeviceSerial,
    Evidence,
    Identifier,
    InstalledPackage,
    PackageName,
    Sha256Hex,
    Vin,
    canonical_json,
    parse_fingerprint,
)
from bz3x_studio.contracts.vhal import (
    IgnitionState,
    VehicleGear,
    VhalGroup,
    VhalValueType,
    decode_prop_id,
)
from bz3x_studio.identity import vehicle_key_for_vin, vin_check_digit_ok

RESERVE_AFTER_INSTALL_BYTES = 5 * 1024**3  # 5 ГиБ: большее из толкований «5 ГБ»
LAPTOP_MIN_FREE_BYTES = 30 * 1024**3
# Зоны бортсети 12 В (ATRV ELS27 или мультиметр оператора). Зелёная: запись разрешена.
# Жёлтая (12,0–12,59 В и 15,01–15,2 В): только чтение, оператору подсказка включить READY.
# Красная (ниже 12,0 В или выше 15,2 В): работа с машиной блокируется.
GREEN_MIN_VOLTAGE_V = 12.6
GREEN_MAX_VOLTAGE_V = 15.0
RED_BELOW_VOLTAGE_V = 12.0
RED_ABOVE_VOLTAGE_V = 15.2
# READY включён: DC-DC держит 13,5–14,5 В. Ниже 13,0 В при READY: предупреждение.
READY_EXPECTED_VOLTAGE_V = 13.0
PREFLIGHT_MIN_VOLTAGE_V = GREEN_MIN_VOLTAGE_V
WRITE_PAUSE_BELOW_VOLTAGE_V = GREEN_MIN_VOLTAGE_V


VoltageZone = Literal["green", "yellow", "red"]


def voltage_zone(volts: float) -> VoltageZone:
    if volts < RED_BELOW_VOLTAGE_V or volts > RED_ABOVE_VOLTAGE_V:
        return "red"
    if GREEN_MIN_VOLTAGE_V <= volts <= GREEN_MAX_VOLTAGE_V:
        return "green"
    return "yellow"


POWER_POLL_INTERVAL_S = 5


class ProbeRecord(Contract):
    probe_id: Identifier
    argv: tuple[str, ...] = Field(min_length=1, max_length=64)
    exit_code: int
    stdout_sha256: Sha256Hex
    captured_at: AwareDatetime
    duration_ms: int = Field(ge=0)


class AttestationResult(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"
    # Оператор не смог проверить (данные владельца без входа в его профиль): только предупреждение.
    UNCHECKED = "unchecked"


class Attestation(Contract):
    attestation_id: Identifier
    statement: str = Field(min_length=3, max_length=300)
    result: AttestationResult
    operator: str = Field(min_length=1, max_length=80)
    at: AwareDatetime


class Section(Contract):
    evidence: Evidence


class VinSource(StrEnum):
    VHAL_INFO_VIN = "vhal_info_vin"
    OPERATOR_DOCUMENT = "operator_document"
    OPERATOR_PLATE = "operator_plate"


class VehicleIdentity(Section):
    vin: Vin
    vin_source: VinSource
    device_serial: DeviceSerial  # серийник головного устройства (unit_serial)
    model_designation: str | None = Field(default=None, max_length=40)

    @property
    def vehicle_key(self) -> str:
        return vehicle_key_for_vin(self.vin)

    @property
    def vin_check_digit_ok(self) -> bool:
        return vin_check_digit_ok(self.vin)


class BuildType(StrEnum):
    USER = "user"
    USERDEBUG = "userdebug"
    ENG = "eng"


class BuildInfo(Section):
    fingerprint: BuildFingerprint
    build_id: str = Field(pattern=r"^[A-Za-z0-9._\-]{1,64}$")
    incremental: str = Field(pattern=r"^[A-Za-z0-9._\-]{1,128}$")
    display_id: str = Field(min_length=1, max_length=128)
    release: str = Field(pattern=r"^[0-9A-Za-z.]{1,16}$")
    sdk_int: int = Field(ge=21, le=60)
    security_patch: date | None = None
    build_date_utc: int = Field(ge=0)
    build_type: BuildType
    build_tags: str = Field(pattern=r"^[a-z\-,]{1,64}$")
    oem_branch: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._\-]{1,32}$")

    @model_validator(mode="after")
    def _fingerprint_matches_fields(self) -> BuildInfo:
        parts = parse_fingerprint(self.fingerprint)
        expected = {
            "id": self.build_id,
            "incremental": self.incremental,
            "type": self.build_type.value,
            "tags": self.build_tags,
        }
        mismatched = [name for name, value in expected.items() if parts[name] != value]
        if mismatched:
            raise ValueError("отпечаток сборки не совпадает с полями: " + ", ".join(mismatched))
        return self


class OtaState(StrEnum):
    NONE = "none"
    DOWNLOADING = "downloading"
    PENDING_REBOOT = "pending_reboot"
    UNKNOWN = "unknown"


class SlotStatus(Section):
    ab_update: bool
    current_slot: Literal["_a", "_b"] | None
    ota_state: OtaState
    ota_auto_update_disabled: bool | None
    inactive_slot_clean: bool | None

    @model_validator(mode="after")
    def _slots_consistent(self) -> SlotStatus:
        if self.ab_update and self.current_slot is None:
            raise ValueError("при A/B-обновлениях должен быть известен активный слот")
        if not self.ab_update and (self.current_slot or self.inactive_slot_clean is not None):
            raise ValueError("без A/B-обновлений у сборки нет второго слота")
        return self


class AndroidUser(Contract):
    user_id: AndroidUserId
    serial_number: int = Field(ge=0)
    name: str = Field(max_length=64)
    flags: tuple[str, ...] = Field(default=(), max_length=16)
    created_epoch_ms: int | None = Field(default=None, ge=0)
    running: bool


class UserTopology(Section):
    headless_system_user_mode: bool
    system_user_id: AndroidUserId
    driver_user_id: AndroidUserId
    foreground_user_id: AndroidUserId
    users: tuple[AndroidUser, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _ids_resolve(self) -> UserTopology:
        ids = [user.user_id for user in self.users]
        if len(ids) != len(set(ids)):
            raise ValueError("id пользователей Android повторяются")
        for label, user_id in (
            ("системный", self.system_user_id),
            ("водитель", self.driver_user_id),
            ("активный", self.foreground_user_id),
        ):
            if user_id not in ids:
                raise ValueError(f"пользователь «{label}» id={user_id} не найден в списке")
        if self.headless_system_user_mode and self.driver_user_id == self.system_user_id:
            raise ValueError("в режиме headless профиль водителя не может быть системным")
        return self

    @property
    def driver(self) -> AndroidUser:
        return next(user for user in self.users if user.user_id == self.driver_user_id)


class OwnerDataGuard(Contract):
    """Подтверждения оператора о данных владельца до начала работ (раздел 2.2 ТЗ)."""

    seat_memory_attestation: Identifier
    face_id_attestation: Identifier
    key_binding_attestation: Identifier


class StorageStatus(Section):
    data_total_bytes: int = Field(gt=0)
    data_free_bytes: int = Field(ge=0)
    planned_install_bytes: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _free_within_total(self) -> StorageStatus:
        if self.data_free_bytes > self.data_total_bytes:
            raise ValueError("свободного места больше, чем объём раздела")
        return self

    @property
    def free_after_install_bytes(self) -> int:
        return self.data_free_bytes - self.planned_install_bytes

    @property
    def meets_reserve(self) -> bool:
        return self.free_after_install_bytes >= RESERVE_AFTER_INSTALL_BYTES


class VerifiedBootState(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    ORANGE = "orange"
    RED = "red"
    UNKNOWN = "unknown"


class SelinuxMode(StrEnum):
    ENFORCING = "Enforcing"
    PERMISSIVE = "Permissive"
    DISABLED = "Disabled"


class SecurityStatus(Section):
    verified_boot_state: VerifiedBootState
    bootloader_locked: bool | None
    verity_enabled: bool | None
    selinux: SelinuxMode
    debuggable: bool
    adb_shell_uid: int = Field(ge=0)
    root_available: bool

    @model_validator(mode="after")
    def _boot_state_consistent(self) -> SecurityStatus:
        # Android Verified Boot: orange = загрузчик разблокирован, green/yellow = заблокирован.
        state = self.verified_boot_state
        if state is VerifiedBootState.ORANGE and self.bootloader_locked is True:
            raise ValueError("verifiedbootstate=orange означает разблокированный загрузчик")
        if state in (VerifiedBootState.GREEN, VerifiedBootState.YELLOW) and (
            self.bootloader_locked is False
        ):
            raise ValueError(f"verifiedbootstate={state.value} означает заблокированный загрузчик")
        if self.adb_shell_uid == 0 and not self.root_available:
            raise ValueError("adb shell работает от uid 0, значит root доступен")
        return self


class CapabilityState(StrEnum):
    AVAILABLE = "available"
    BLOCKED = "blocked"
    ABSENT = "absent"
    UNKNOWN = "unknown"


class OverlayCapabilities(Section):
    overlay_manager_cmd: CapabilityState
    fabricated_overlays: CapabilityState
    fabricated_string_values: CapabilityState

    @model_validator(mode="after")
    def _strings_need_fabrication(self) -> OverlayCapabilities:
        if (
            self.fabricated_string_values is CapabilityState.AVAILABLE
            and self.fabricated_overlays is not CapabilityState.AVAILABLE
        ):
            raise ValueError("строковые значения оверлеев невозможны без динамических оверлеев")
        return self


class InstallerPolicy(StrEnum):
    OPEN = "open"
    WHITELIST_ENFORCED = "whitelist_enforced"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class InstallerStatus(Section):
    policy: InstallerPolicy
    session_install: CapabilityState
    split_apk: CapabilityState
    install_to_driver_user: CapabilityState
    whitelisted_installers: tuple[PackageName, ...] = Field(default=(), max_length=64)


class DisplayRole(StrEnum):
    CENTER = "center"
    CLUSTER = "cluster"
    PASSENGER = "passenger"
    OTHER = "other"


class ClusterDomain(StrEnum):
    ANDROID = "android"
    QNX = "qnx"


class ClusterScenario(StrEnum):
    A_ANDROID_DISPLAY = "A"
    B_QNX_ISOLATED = "B"
    UNKNOWN = "unknown"


class DisplayInfo(Contract):
    display_id: int = Field(ge=0)
    role: DisplayRole
    width_px: int = Field(gt=0, le=8192)
    height_px: int = Field(gt=0, le=8192)
    density_dpi: int = Field(ge=80, le=800)
    physical_diagonal_in: float | None = Field(default=None, gt=0, le=60)


class DisplayTopology(Section):
    android_displays: tuple[DisplayInfo, ...] = Field(min_length=1, max_length=8)
    cluster_domain: ClusterDomain | None

    @model_validator(mode="after")
    def _roles_consistent(self) -> DisplayTopology:
        ids = [display.display_id for display in self.android_displays]
        if len(ids) != len(set(ids)):
            raise ValueError("id дисплеев повторяются")
        roles = [display.role for display in self.android_displays]
        if roles.count(DisplayRole.CENTER) != 1:
            raise ValueError("должен быть ровно один центральный дисплей")
        has_cluster = DisplayRole.CLUSTER in roles
        if self.cluster_domain is ClusterDomain.ANDROID and not has_cluster:
            raise ValueError("приборка в домене Android, но дисплей приборки не найден")
        if self.cluster_domain is ClusterDomain.QNX and has_cluster:
            raise ValueError("приборка в домене QNX не может быть дисплеем Android")
        return self

    @property
    def scenario(self) -> ClusterScenario:
        if self.cluster_domain is ClusterDomain.ANDROID:
            return ClusterScenario.A_ANDROID_DISPLAY
        if self.cluster_domain is ClusterDomain.QNX:
            return ClusterScenario.B_QNX_ISOLATED
        return ClusterScenario.UNKNOWN

    @property
    def center(self) -> DisplayInfo:
        return next(d for d in self.android_displays if d.role is DisplayRole.CENTER)


class PackageCategory(StrEnum):
    MEDIA = "media"
    NAVIGATION = "navigation"
    VEHICLE = "vehicle"
    SYSTEM = "system"
    OTHER = "other"
    UNKNOWN = "unknown"


class HidePolicy(StrEnum):
    PROTECTED = "protected"
    HIDEABLE_CONFIRMED = "hideable_confirmed"


# Раздел 2.3 ТЗ: пакеты производителя, QNX, телематики и каркаса Android скрывать нельзя.
OEM_NAME_MARKERS = ("gac", "toyota", "gtmc", "qnx", "tbox", "t_box", "telematic")


def is_protected_package_name(name: str) -> bool:
    lowered = name.lower()
    if lowered == "android" or lowered.startswith(("android.", "com.android.")):
        return True
    segments = lowered.split(".")
    return any(marker in segment for segment in segments for marker in OEM_NAME_MARKERS)


class PackageRecord(Contract):
    name: InstalledPackage
    version_code: int = Field(ge=0)
    version_name: str | None = Field(default=None, max_length=128)
    system: bool
    enabled_for_driver: bool
    installer: InstalledPackage | None = None
    category: PackageCategory = PackageCategory.UNKNOWN
    hide_policy: HidePolicy = HidePolicy.PROTECTED
    hide_confirmation: Identifier | None = None

    @model_validator(mode="after")
    def _hide_rules(self) -> PackageRecord:
        if self.hide_policy is HidePolicy.HIDEABLE_CONFIRMED:
            if self.hide_confirmation is None:
                raise ValueError(f"{self.name}: скрытие требует подтверждения оператора")
            if self.category is not PackageCategory.MEDIA:
                raise ValueError(f"{self.name}: скрывать можно только медиаприложения")
            if is_protected_package_name(self.name):
                raise ValueError(f"{self.name}: пакет производителя или Android скрывать нельзя")
        elif self.hide_confirmation is not None:
            raise ValueError(f"{self.name}: подтверждение скрытия у защищённого пакета")
        return self


class CyrillicCoverage(StrEnum):
    FULL = "full"
    PARTIAL = "partial"
    NONE = "none"
    UNKNOWN = "unknown"


class FontStatus(Section):
    cyrillic_coverage: CyrillicCoverage
    font_files_checked: int = Field(ge=0)
    missing_codepoints_sample: tuple[str, ...] = Field(default=(), max_length=32)


class NetworkStatus(Section):
    wifi_hardware: bool
    wifi_connected: bool
    captive_portal_mode: int | None = Field(default=None, ge=0, le=2)
    captive_portal_https_url: HttpUrl | None = None
    ntp_server: str | None = Field(default=None, max_length=253)
    clock_offset_ms: int | None = None


class GeodeticDatum(StrEnum):
    WGS84 = "wgs84"
    GCJ02 = "gcj02"
    UNKNOWN = "unknown"


class GpsStatus(Section):
    """Координаты в паспорт не пишутся: хранится только смещение от опорной точки бокса."""

    gnss_present: bool
    has_fix: bool
    reported_datum: GeodeticDatum
    offset_from_reference_m: float | None = Field(default=None, ge=0)


class PowerSource(StrEnum):
    VHAL_VENDOR = "vhal_vendor"
    ELM327_ATRV = "elm327_atrv"
    OPERATOR_MULTIMETER = "operator_multimeter"
    NONE = "none"


class HeadUnitFacts(Section):
    """Факты Фазы 0 для сверки машины и слоя автономности; неизвестное: None."""

    vin_prop_matches: bool | None = None
    gac_serial: str | None = Field(default=None, max_length=64)
    tbox_sw_version: str | None = Field(default=None, max_length=128)
    display_id: str | None = Field(default=None, max_length=256)
    serialno: str | None = Field(default=None, max_length=64)
    slot_suffix: str | None = Field(default=None, max_length=8)
    boot_id: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    auto_time_zone: str | None = Field(default=None, max_length=8)
    ntp_server: str | None = Field(default=None, max_length=253)
    input_methods: tuple[str, ...] = Field(default=(), max_length=64)
    default_input_method: str | None = Field(default=None, max_length=300)
    cyrillic_ime: bool | None = None
    timezone_command: bool | None = None


class PowerStatus(Section):
    voltage_source: PowerSource
    voltage_12v: float | None = Field(default=None, ge=0, le=20)
    ignition: IgnitionState | None = None
    gear: VehicleGear | None = None
    parking_brake_on: bool | None = None
    ready_attestation: Identifier

    @model_validator(mode="after")
    def _source_and_value(self) -> PowerStatus:
        if (self.voltage_source is PowerSource.NONE) != (self.voltage_12v is None):
            raise ValueError("напряжение известно тогда и только тогда, когда есть источник")
        return self


class VhalAccess(StrEnum):
    READ = "read"
    WRITE = "write"
    READ_WRITE = "read_write"
    NONE = "none"


class VhalChangeMode(StrEnum):
    STATIC = "static"
    ON_CHANGE = "on_change"
    CONTINUOUS = "continuous"


class VhalProperty(Contract):
    prop_id: int = Field(ge=0, le=0xFFFFFFFF)
    name: str | None = Field(default=None, max_length=128)
    access: VhalAccess
    change_mode: VhalChangeMode | None = None
    value_type: VhalValueType
    area_ids: tuple[int, ...] = Field(default=(0,), min_length=1, max_length=64)

    @model_validator(mode="after")
    def _type_matches_id(self) -> VhalProperty:
        decoded = decode_prop_id(self.prop_id)
        if decoded.value_type is not self.value_type:
            raise ValueError(
                f"0x{self.prop_id:08X}: по id тип {decoded.value_type}, заявлен {self.value_type}"
            )
        return self

    @property
    def group(self) -> VhalGroup:
        return decode_prop_id(self.prop_id).group


class OemService(Contract):
    # HIDL: vendor.x.vehicle@1.0::IVehicle/default; AIDL: vendor.x.IVehicleExt/default.
    name: str = Field(pattern=r"^[A-Za-z0-9_.\-/@:]{1,160}$")
    interface: str | None = Field(default=None, max_length=200)


class VehicleCapability(StrEnum):
    HVAC_POWER = "hvac_power"
    HVAC_TEMPERATURE = "hvac_temperature"
    HVAC_FAN_SPEED = "hvac_fan_speed"
    HVAC_AC = "hvac_ac"
    HVAC_RECIRCULATION = "hvac_recirculation"
    HVAC_DEFROSTER = "hvac_defroster"
    SEAT_HEATING = "seat_heating"
    STEERING_WHEEL_HEATING = "steering_wheel_heating"
    WINDOW_POSITION = "window_position"
    SUNSHADE_POSITION = "sunshade_position"
    CABIN_LIGHTS = "cabin_lights"
    MEDIA_VOLUME = "media_volume"
    MEDIA_TRANSPORT = "media_transport"
    STEERING_WHEEL_KEYS = "steering_wheel_keys"
    VEHICLE_SPEED = "vehicle_speed"
    GEAR_SELECTION = "gear_selection"
    PARKING_BRAKE = "parking_brake"
    IGNITION_STATE = "ignition_state"
    NIGHT_MODE = "night_mode"
    EV_BATTERY_LEVEL = "ev_battery_level"
    OUTSIDE_TEMPERATURE = "outside_temperature"
    BATTERY_12V_VOLTAGE = "battery_12v_voltage"


class BindingKind(StrEnum):
    VHAL_STANDARD = "vhal_standard"
    VHAL_VENDOR = "vhal_vendor"
    OEM_SERVICE = "oem_service"
    ANDROID_API = "android_api"
    UNAVAILABLE = "unavailable"


class CapabilityBinding(Section):
    capability: VehicleCapability
    kind: BindingKind
    prop_id: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    area_ids: tuple[int, ...] = Field(default=(), max_length=64)
    service_name: str | None = Field(default=None, max_length=160)
    writable: bool

    @model_validator(mode="after")
    def _kind_fields(self) -> CapabilityBinding:
        is_vhal = self.kind in (BindingKind.VHAL_STANDARD, BindingKind.VHAL_VENDOR)
        if is_vhal != (self.prop_id is not None):
            raise ValueError(f"{self.capability}: id свойства нужен только для привязки к VHAL")
        if (self.kind is BindingKind.OEM_SERVICE) != (self.service_name is not None):
            raise ValueError(f"{self.capability}: имя сервиса нужно только для OEM-сервиса")
        if self.prop_id is not None:
            group = decode_prop_id(self.prop_id).group
            if self.kind is BindingKind.VHAL_VENDOR and group is not VhalGroup.VENDOR:
                raise ValueError(f"{self.capability}: привязка vendor к свойству группы {group}")
            if self.kind is BindingKind.VHAL_STANDARD and group is VhalGroup.VENDOR:
                raise ValueError(f"{self.capability}: стандартная привязка к vendor-свойству")
        if self.kind is BindingKind.UNAVAILABLE and self.writable:
            raise ValueError(
                f"{self.capability}: недоступная возможность не может быть записываемой"
            )
        return self


class OemCapabilities(Contract):
    vhal_properties: tuple[VhalProperty, ...] = Field(default=(), max_length=2048)
    services: tuple[OemService, ...] = Field(default=(), max_length=1024)
    bindings: tuple[CapabilityBinding, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def _bindings_resolve(self) -> OemCapabilities:
        props = {prop.prop_id: prop for prop in self.vhal_properties}
        if len(props) != len(self.vhal_properties):
            raise ValueError("свойства VHAL повторяются")
        services = {service.name for service in self.services}
        seen: set[VehicleCapability] = set()
        for binding in self.bindings:
            if binding.capability in seen:
                raise ValueError(f"{binding.capability}: две привязки одной возможности")
            seen.add(binding.capability)
            if binding.prop_id is not None:
                prop = props.get(binding.prop_id)
                if prop is None:
                    raise ValueError(
                        f"{binding.capability}: свойство 0x{binding.prop_id:08X} не найдено в VHAL"
                    )
                if binding.writable and prop.access not in (
                    VhalAccess.WRITE,
                    VhalAccess.READ_WRITE,
                ):
                    raise ValueError(f"{binding.capability}: свойство VHAL только для чтения")
                unknown_areas = set(binding.area_ids) - set(prop.area_ids)
                if unknown_areas:
                    raise ValueError(
                        f"{binding.capability}: зоны {sorted(unknown_areas)} не найдены"
                    )
            if binding.service_name is not None and binding.service_name not in services:
                raise ValueError(f"{binding.capability}: сервис {binding.service_name} не найден")
        return self

    def binding(self, capability: VehicleCapability) -> CapabilityBinding | None:
        return next((b for b in self.bindings if b.capability is capability), None)


class LocalizationLevel(StrEnum):
    L1A = "1A"
    L1B = "1B"
    L2 = "2"
    L3 = "3"


def allowed_localization_levels(
    security: SecurityStatus, overlays: OverlayCapabilities
) -> tuple[LocalizationLevel, ...]:
    """Матрица 4.1 ТЗ: какие уровни физически допускают права доступа машины."""
    levels: list[LocalizationLevel] = []
    if overlays.fabricated_overlays is CapabilityState.AVAILABLE:
        levels.append(LocalizationLevel.L1A)
    levels.append(LocalizationLevel.L1B)
    if security.root_available and security.verity_enabled is True:
        levels.append(LocalizationLevel.L2)
    if (
        security.root_available
        and security.bootloader_locked is False
        and security.verity_enabled is False
    ):
        levels.append(LocalizationLevel.L3)
    return tuple(levels)


def recommended_localization_level(
    security: SecurityStatus, overlays: OverlayCapabilities
) -> LocalizationLevel:
    """Самый безопасный уровень с полной локализацией: оверлеи без root, затем root, затем 1Б."""
    allowed = allowed_localization_levels(security, overlays)
    for level in (LocalizationLevel.L1A, LocalizationLevel.L2, LocalizationLevel.L3):
        if level in allowed:
            return level
    return LocalizationLevel.L1B


@dataclass(frozen=True, slots=True)
class WriteBlocker:
    code: str
    message: str


class VehicleProfile(Contract):
    schema_version: Literal["1.0"] = "1.0"
    profile_id: UUID
    tool_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+([.\-+][A-Za-z0-9.]+)?$")
    captured_at: AwareDatetime
    identity: VehicleIdentity
    build: BuildInfo
    slots: SlotStatus
    users: UserTopology
    owner_data: OwnerDataGuard
    storage: StorageStatus
    security: SecurityStatus
    overlays: OverlayCapabilities
    installer: InstallerStatus
    localization_level: LocalizationLevel
    displays: DisplayTopology
    packages: tuple[PackageRecord, ...] = Field(max_length=4096)
    oem_capabilities: OemCapabilities
    fonts: FontStatus
    network: NetworkStatus
    gps: GpsStatus
    power: PowerStatus
    probes: tuple[ProbeRecord, ...] = Field(min_length=1, max_length=4096)
    attestations: tuple[Attestation, ...] = Field(min_length=1, max_length=256)
    # Добавлено после версии 1.0.8: старые паспорта без этого раздела читаются как None.
    head_unit: HeadUnitFacts | None = None

    def canonical_json(self) -> bytes:
        # Паспорт без раздела head_unit хэшируется как до его появления: журналы старых
        # прогонов (profile_sha256) остаются действительными.
        data = self.model_dump(mode="json")
        if data.get("head_unit") is None:
            data.pop("head_unit", None)
        return canonical_json(data)

    @model_validator(mode="after")
    def _references_resolve(self) -> VehicleProfile:
        probe_ids = [probe.probe_id for probe in self.probes]
        attestation_ids = [item.attestation_id for item in self.attestations]
        if len(probe_ids) != len(set(probe_ids)):
            raise ValueError("id проб повторяются")
        if len(attestation_ids) != len(set(attestation_ids)):
            raise ValueError("id подтверждений повторяются")
        if set(probe_ids) & set(attestation_ids):
            raise ValueError("id пробы совпадает с id подтверждения")
        known = set(probe_ids) | set(attestation_ids)
        for name, value in self._sections():
            missing = set(value.evidence) - known
            if missing:
                raise ValueError(f"{name}: ссылки на неизвестные источники {sorted(missing)}")
        attested = set(attestation_ids)
        required = {
            "owner_data.seat_memory_attestation": self.owner_data.seat_memory_attestation,
            "owner_data.face_id_attestation": self.owner_data.face_id_attestation,
            "owner_data.key_binding_attestation": self.owner_data.key_binding_attestation,
            "power.ready_attestation": self.power.ready_attestation,
        }
        for package in self.packages:
            if package.hide_confirmation is not None:
                required[f"packages.{package.name}"] = package.hide_confirmation
        for field_name, ref in required.items():
            if ref not in attested:
                raise ValueError(f"{field_name}: подтверждение {ref!r} не найдено")
        names = [package.name for package in self.packages]
        if len(names) != len(set(names)):
            raise ValueError("пакеты в списке повторяются")
        allowed = allowed_localization_levels(self.security, self.overlays)
        if self.localization_level not in allowed:
            raise ValueError(
                f"уровень локализации {self.localization_level.value} недоступен: "
                f"права машины допускают только {[level.value for level in allowed]}"
            )
        return self

    def _sections(self) -> list[tuple[str, Section]]:
        sections: list[tuple[str, Section]] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, Section):
                sections.append((name, value))
        sections.extend(
            (f"oem_capabilities.{binding.capability.value}", binding)
            for binding in self.oem_capabilities.bindings
        )
        return sections

    @property
    def vehicle_key(self) -> str:
        return self.identity.vehicle_key

    def attestation(self, attestation_id: str) -> Attestation:
        return next(a for a in self.attestations if a.attestation_id == attestation_id)

    def package(self, name: str) -> PackageRecord | None:
        return next((p for p in self.packages if p.name == name), None)

    def write_blockers(self) -> list[WriteBlocker]:
        """Причины, по которым запись в машину запрещена (Fail-Closed, разделы 1.3 и 2.3 ТЗ)."""
        blockers: list[WriteBlocker] = []

        def block(code: str, message: str) -> None:
            blockers.append(WriteBlocker(code, message))

        if self.slots.ota_state is not OtaState.NONE:
            block("ota_pending", f"Состояние OTA: {self.slots.ota_state.value}. Запись запрещена.")
        if self.slots.ota_auto_update_disabled is not True:
            block("ota_auto_update", "Автообновление ПО по воздуху не выключено в меню машины.")
        if self.slots.ab_update and self.slots.inactive_slot_clean is not True:
            block("inactive_slot", "Неактивный слот A/B не подтверждён как чистый.")
        if not self.storage.meets_reserve:
            free_gib = self.storage.free_after_install_bytes / 1024**3
            block("storage_reserve", f"После установки останется {free_gib:.1f} ГиБ, нужно 5 ГиБ.")
        if self.power.voltage_source is PowerSource.NONE or self.power.voltage_12v is None:
            block("power_source", "Нет источника напряжения 12 В: запись без контроля питания.")
        elif voltage_zone(self.power.voltage_12v) != "green":
            block(
                "voltage_low" if self.power.voltage_12v < GREEN_MIN_VOLTAGE_V else "voltage_high",
                f"Бортсеть {self.power.voltage_12v:.2f} В, запись разрешена от "
                f"{GREEN_MIN_VOLTAGE_V} до {GREEN_MAX_VOLTAGE_V} В: включите READY.",
            )
        if self.attestation(self.power.ready_attestation).result is not AttestationResult.PASSED:
            block(
                "not_ready", "Оператор не подтвердил режим READY, селектор P и стояночный тормоз."
            )
        if self.power.gear is not None and self.power.gear is not VehicleGear.PARK:
            block("gear_not_park", f"Селектор в положении {self.power.gear.name}, нужно P.")
        if self.power.parking_brake_on is False:
            block("parking_brake_off", "Стояночный тормоз не затянут.")
        if self.users.foreground_user_id != self.users.driver_user_id:
            block(
                "driver_not_foreground", "На экране не профиль водителя: войдите в профиль Driver."
            )
        return blockers

    def broken_before(self) -> list[str]:
        """Что у владельца не работало ещё до записи: в отчёт, чтобы не списали на программу."""
        items = (
            self.attestation(self.owner_data.seat_memory_attestation),
            self.attestation(self.owner_data.face_id_attestation),
            self.attestation(self.owner_data.key_binding_attestation),
        )
        return [item.statement for item in items if item.result is AttestationResult.FAILED]
