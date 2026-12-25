"""Профиль диагностики головного устройства: шины, адреса, запросы UDS и процедуры.

Профиль лежит в пакете (default_profile.json) и читается через importlib.resources:
так он одинаково находится из папки переноса (bz3x_boot.py, PYTHONPATH) и из
установленного пакета, а runtime seal запечатывает его вместе с кодом. Модель строгая:
лишние поля запрещены, у операции, которая меняет состояние ЭБУ, обязателен
confirmed=True (подтверждено журналом штатного дилерского прибора или испытанием).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator

from bz3x_studio.contracts.common import Contract
from bz3x_studio.obd.transport import ObdError

DEFAULT_PROFILE = "default_profile.json"
HexBytes = Annotated[str, StringConstraints(pattern=r"^([0-9A-F]{2}){1,64}$")]
CanId = Annotated[str, StringConstraints(pattern=r"^[0-7][0-9A-F]{2}$")]
BusName = Literal["hs_can", "ms_can"]
OperationName = Literal[
    "read_vin",
    "read_mcu_serial",
    "read_dtc",
    "clear_dtc",
    "session_extended",
    "session_default",
    "tester_present",
    "routine_usb",
    "ecu_reset",
]
ProcedureName = Literal["prepare_usb_service", "ecu_hard_reset"]


class ObdProfileError(ObdError):
    """Профиль не читается или не проходит проверку."""


class Bus(Contract):
    title: str = Field(max_length=80)
    pins: tuple[int, int]
    # ELM327: ATSP<elm_protocol>. STN: STP <stn_protocol> и STPBR <stn_baud>.
    elm_protocol: Literal["6"] | None = None
    stn_protocol: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,3}$")] | None = None
    stn_baud: int | None = Field(default=None, ge=10_000, le=1_000_000)
    stn_only: bool = False

    @model_validator(mode="after")
    def _has_way(self) -> Bus:
        if self.elm_protocol is None and self.stn_protocol is None:
            raise ValueError(f"{self.title}: нет ни протокола ELM, ни протокола STN")
        if self.stn_only and self.stn_protocol is None:
            raise ValueError(f"{self.title}: шина только для STN без STP")
        if not self.stn_only and self.elm_protocol is None:
            raise ValueError(f"{self.title}: шина для ELM без ATSP")
        return self


class Ecu(Contract):
    title: str = Field(max_length=80)
    tx_id: CanId
    rx_id: CanId


class Operation(Contract):
    title: str = Field(max_length=120)
    request: HexBytes
    positive: HexBytes
    min_length: int = Field(ge=1, le=4095)
    read_only: bool
    confirmed: bool
    # ATST в шагах по 4 мс (ELM327 DS, ATST hh); None: значение адаптера по умолчанию (32).
    timeout_hex: Annotated[str, StringConstraints(pattern=r"^[0-9A-F]{2}$")] | None = None

    @model_validator(mode="after")
    def _confirmed_if_writes(self) -> Operation:
        if not self.read_only and not self.confirmed:
            raise ValueError(f"{self.title}: операция меняет ЭБУ и не подтверждена")
        if not self.positive.startswith(f"{int(self.request[:2], 16) + 0x40:02X}"):
            raise ValueError(f"{self.title}: положительный ответ не к этому сервису UDS")
        return self


class Procedure(Contract):
    title: str = Field(max_length=120)
    steps: tuple[OperationName, ...] = Field(min_length=1, max_length=8)
    pause_after_s: float = Field(ge=0, le=120)


class ObdProfile(Contract):
    schema_version: Literal["1.0"] = "1.0"
    name: str = Field(max_length=120)
    head_unit: Ecu
    buses: dict[BusName, Bus]
    bus_order: tuple[BusName, ...] = Field(min_length=1, max_length=2)
    tester_present_period_s: float = Field(ge=0.5, le=4.0)
    operations: dict[OperationName, Operation]
    procedures: dict[ProcedureName, Procedure]

    @model_validator(mode="after")
    def _references(self) -> ObdProfile:
        missing = [bus for bus in self.bus_order if bus not in self.buses]
        if missing:
            raise ValueError(f"в bus_order неизвестные шины {missing}")
        for name, procedure in self.procedures.items():
            unknown = [step for step in procedure.steps if step not in self.operations]
            if unknown:
                raise ValueError(f"процедура {name}: нет операций {unknown}")
        return self

    def operation(self, name: OperationName) -> Operation:
        try:
            return self.operations[name]
        except KeyError as exc:
            raise ObdProfileError(f"в профиле нет операции {name}") from exc


@dataclass(frozen=True, slots=True)
class LoadedProfile:
    profile: ObdProfile
    sha256: str
    source: str


def load_profile(path: Path | None = None) -> LoadedProfile:
    """Профиль из файла или встроенный; SHA-256 байтов файла идёт в отчёты."""
    if path is None:
        data = resources.files("bz3x_studio.obd").joinpath(DEFAULT_PROFILE).read_bytes()
        source = f"bz3x_studio/obd/{DEFAULT_PROFILE}"
    else:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ObdProfileError(f"профиль {path} не читается: {exc}") from exc
        source = str(path)
    try:
        profile = ObdProfile.model_validate_json(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ObdProfileError(f"профиль {source}: {where}: {first['msg']}") from exc
    return LoadedProfile(profile, hashlib.sha256(data).hexdigest(), source)
