"""Контракт голосовых намерений (voice_intent_schema), раздел 8.3 ТЗ.

Один разобранный запрос водителя: до пяти намерений (Multi-Intent), уровень
маршрутизации, короткий ответ голосом и необязательная карточка для экрана 14,6".
Флаг requires_parking обязателен у каждого намерения и не имеет значения по
умолчанию. Для опасных намерений валидатор требует True, поэтому ответ языковой
модели не может снять запрет на ходу. Ссылку для Яндекс Навигатора приложение
строит само из координат: модель передаёт только числа, а не адрес ссылки.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from bz3x_studio.contracts.common import Contract

# Сокращения перед названием или номером («ул. Ленина», «д. 5») фразу не заканчивают.
_PREFIX_ABBREVIATIONS = re.compile(
    r"(?<![\w.])(ул|д|г|пр|просп|пер|наб|пл|ш|стр|корп|им)\.", re.IGNORECASE
)
# Единицы и «т.д.» заканчивают фразу, если дальше заглавная буква или конец текста:
# «12 км. Время в пути» это две фразы, «5 км. до поворота» одна.
_SUFFIX_ABBREVIATIONS = re.compile(
    r"\b(?i:(т\.д|т\.п|т\.е|мин|км|руб|тыс|ч))\.(?=\s+[a-zа-яё0-9,;:(\-])"
)
_SENTENCE_END = re.compile(r"[.!?…]+(?:\s+|$)")
MAX_INTENTS = 5


def count_sentences(text: str) -> int:
    cleaned = _PREFIX_ABBREVIATIONS.sub(lambda m: m.group(1), text.strip())
    cleaned = _SUFFIX_ABBREVIATIONS.sub(lambda m: m.group(1), cleaned)
    parts = [part for part in _SENTENCE_END.split(cleaned) if part.strip()]
    return len(parts)


class RouteTier(StrEnum):
    FAST_PATH_OFFLINE = "fast_path_offline"
    SMART_NLU = "smart_nlu"
    GEO_WEB_SEARCH = "geo_web_search"


class Seat(StrEnum):
    DRIVER = "driver"
    PASSENGER = "passenger"
    ALL = "all"


class WindowName(StrEnum):
    DRIVER = "driver"
    PASSENGER = "passenger"
    REAR_LEFT = "rear_left"
    REAR_RIGHT = "rear_right"
    ALL = "all"


class KnownApp(StrEnum):
    NAVIGATOR = "navigator"
    MUSIC = "music"
    RUSTORE = "rustore"
    FILES = "files"
    VIDEO = "video"


class GeoPoint(Contract):
    """WGS-84. Приложение пересчитывает в систему навигатора само."""

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class _IntentBase(Contract):
    intent_id: int = Field(ge=1, le=MAX_INTENTS)
    requires_parking: bool


class ClimatePower(_IntentBase):
    intent: Literal["climate.power"] = "climate.power"
    on: bool


class ClimateTemperature(_IntentBase):
    """Диапазон машины берётся из конфигурации VHAL; здесь только грубая граница."""

    intent: Literal["climate.temperature"] = "climate.temperature"
    zone: Seat
    celsius: float = Field(ge=15, le=32, multiple_of=0.5)


class ClimateFan(_IntentBase):
    intent: Literal["climate.fan"] = "climate.fan"
    level: int = Field(ge=0, le=10)


class ClimateAc(_IntentBase):
    intent: Literal["climate.ac"] = "climate.ac"
    on: bool


class SeatHeat(_IntentBase):
    intent: Literal["seat.heat"] = "seat.heat"
    seat: Seat
    level: int = Field(ge=0, le=3)


class SteeringHeat(_IntentBase):
    intent: Literal["steering.heat"] = "steering.heat"
    on: bool


class WindowPosition(_IntentBase):
    intent: Literal["window.position"] = "window.position"
    window: WindowName
    open_percent: int = Field(ge=0, le=100)


class SunshadePosition(_IntentBase):
    intent: Literal["sunshade.position"] = "sunshade.position"
    open_percent: int = Field(ge=0, le=100)


class CabinLight(_IntentBase):
    intent: Literal["cabin.light"] = "cabin.light"
    on: bool


class MediaVolume(_IntentBase):
    intent: Literal["media.volume"] = "media.volume"
    mode: Literal["set", "delta"]
    value: int = Field(ge=-100, le=100)

    @model_validator(mode="after")
    def _set_is_absolute(self) -> MediaVolume:
        if self.mode == "set" and self.value < 0:
            raise ValueError("абсолютная громкость от 0 до 100")
        return self


class MediaTransport(_IntentBase):
    intent: Literal["media.transport"] = "media.transport"
    action: Literal["play", "pause", "next", "previous"]


class NavigateTo(_IntentBase):
    intent: Literal["nav.route"] = "nav.route"
    destination: Literal["home", "work", "place"]
    place: GeoPoint | None = None
    label: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def _place_needs_point(self) -> NavigateTo:
        if (self.destination == "place") != (self.place is not None):
            raise ValueError("координаты нужны только для произвольной точки")
        return self


class WebSearch(_IntentBase):
    intent: Literal["web.search"] = "web.search"
    query: str = Field(min_length=1, max_length=200)
    use_location: bool


class AppOpen(_IntentBase):
    intent: Literal["app.open"] = "app.open"
    app: KnownApp


class Clarify(_IntentBase):
    intent: Literal["dialog.clarify"] = "dialog.clarify"
    question: str = Field(min_length=1, max_length=200)


Intent = Annotated[
    ClimatePower
    | ClimateTemperature
    | ClimateFan
    | ClimateAc
    | SeatHeat
    | SteeringHeat
    | WindowPosition
    | SunshadePosition
    | CabinLight
    | MediaVolume
    | MediaTransport
    | NavigateTo
    | WebSearch
    | AppOpen
    | Clarify,
    Field(discriminator="intent"),
]

OFFLINE_INTENTS = frozenset(
    {
        "climate.power",
        "climate.temperature",
        "climate.fan",
        "climate.ac",
        "seat.heat",
        "steering.heat",
        "window.position",
        "sunshade.position",
        "cabin.light",
        "media.volume",
        "media.transport",
        "nav.route",
        "app.open",
        "dialog.clarify",
    }
)


def parking_required_by_policy(intent: Intent) -> bool:
    """Минимальный запрет на ходу, который не может снять ни модель, ни конфиг."""
    return isinstance(intent, AppOpen) and intent.app is KnownApp.VIDEO


class CardAction(Contract):
    kind: Literal["navigate", "dismiss"]
    label: str = Field(min_length=1, max_length=24)
    point: GeoPoint | None = None

    @model_validator(mode="after")
    def _navigate_has_point(self) -> CardAction:
        if (self.kind == "navigate") != (self.point is not None):
            raise ValueError("точка нужна только кнопке маршрута")
        return self


class ResultCard(Contract):
    title: str = Field(min_length=1, max_length=60)
    subtitle: str | None = Field(default=None, max_length=80)
    address: str | None = Field(default=None, max_length=120)
    point: GeoPoint | None = None
    distance_m: int | None = Field(default=None, ge=0, le=5_000_000)
    actions: tuple[CardAction, ...] = Field(min_length=1, max_length=2)


class VoiceTurn(Contract):
    schema_version: Literal["1.0"] = "1.0"
    request_id: UUID
    created_at: AwareDatetime
    utterance: str = Field(min_length=1, max_length=500)
    locale: Literal["ru-RU"] = "ru-RU"
    route: RouteTier
    route_reason: str = Field(min_length=1, max_length=120)
    intents: tuple[Intent, ...] = Field(min_length=1, max_length=MAX_INTENTS)
    spoken_reply: str = Field(min_length=1, max_length=280)
    card: ResultCard | None = None

    @model_validator(mode="after")
    def _turn_consistent(self) -> VoiceTurn:
        ids = [intent.intent_id for intent in self.intents]
        if ids != list(range(1, len(ids) + 1)):
            raise ValueError("intent_id идут подряд с 1 в порядке выполнения")
        for intent in self.intents:
            if parking_required_by_policy(intent) and not intent.requires_parking:
                raise ValueError(
                    f"намерение {intent.intent}: на ходу запрещено, нужен флаг стоянки"
                )
        names = {intent.intent for intent in self.intents}
        if self.route is RouteTier.FAST_PATH_OFFLINE:
            online = names - OFFLINE_INTENTS
            if online:
                raise ValueError(f"оффлайн-контур не выполняет {sorted(online)}")
            for intent in self.intents:
                if isinstance(intent, NavigateTo) and intent.destination == "place":
                    raise ValueError("оффлайн-контур строит маршрут только домой и на работу")
            if self.card is not None:
                raise ValueError("карточка с результатом поиска есть только при сети")
        if self.route is RouteTier.GEO_WEB_SEARCH and "web.search" not in names:
            raise ValueError("уровень поиска без намерения web.search")
        if count_sentences(self.spoken_reply) > 2:
            raise ValueError("голосовой ответ длиннее двух фраз")
        return self

    def split_by_motion(self, speed_kmh: float) -> tuple[tuple[Intent, ...], tuple[Intent, ...]]:
        """(разрешено, заблокировано) при текущей скорости. Скорость > 0 блокирует флаг стоянки."""
        if speed_kmh <= 0:
            return self.intents, ()
        allowed = tuple(i for i in self.intents if not i.requires_parking)
        blocked = tuple(i for i in self.intents if i.requires_parking)
        return allowed, blocked
