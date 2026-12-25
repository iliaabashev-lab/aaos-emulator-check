"""Чтение APK без Android SDK: двоичный AndroidManifest.xml (AXML) и папки lib/.

Формат AXML описан в AOSP, `frameworks/base/libs/androidfw/include/androidfw/ResourceTypes.h`:
файл из блоков (тип, длина заголовка, длина блока); пул строк в UTF-8 или UTF-16;
карта номеров ресурсов для имён атрибутов; узлы начала и конца элементов.
Имена атрибутов `android:*` берутся по номеру ресурса: у обфусцированных APK
строка имени бывает пустой или чужой.

Набор split APK (из `.apks`/`.xapk`) лежит одной папкой: base.apk и split_*.apk.
Для машины из набора берутся базовый файл, разделы без архитектуры и раздел
под архитектуру процессора магнитолы.
"""

from __future__ import annotations

import hashlib
import io
import re
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

MANIFEST_ENTRY = "AndroidManifest.xml"

_RES_STRING_POOL = 0x0001
_RES_XML = 0x0003
_RES_XML_START_ELEMENT = 0x0102
_RES_XML_END_ELEMENT = 0x0103
_RES_XML_RESOURCE_MAP = 0x0180
_UTF8_FLAG = 0x100
_NO_INDEX = 0xFFFFFFFF

_TYPE_NULL = 0x00
_TYPE_REFERENCE = 0x01
_TYPE_STRING = 0x03
_TYPE_INT_DEC = 0x10
_TYPE_INT_HEX = 0x11
_TYPE_BOOLEAN = 0x12

# Атрибуты android:* по номеру ресурса (android.R.attr).
_ATTR_IDS = {
    0x01010003: "name",
    0x01010006: "permission",
    0x01010010: "exported",
    0x01010024: "value",
    0x0101020C: "minSdkVersion",
    0x0101021B: "versionCode",
    0x0101021C: "versionName",
    0x01010270: "targetSdkVersion",
    0x0101028E: "required",
    0x01010576: "versionCodeMajor",
    0x01010599: "foregroundServiceType",
}

# Флаг foregroundServiceType="microphone" (ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE).
FOREGROUND_MICROPHONE = 0x80
# minSdkVersion в виде кодового имени: предварительная сборка SDK, на серийной машине не встанет.
PREVIEW_SDK = 10_000

# Архитектуры процессора SA8155P в порядке предпочтения Android.
DEVICE_ABIS = ("arm64-v8a", "armeabi-v7a", "armeabi")
KNOWN_ABIS = ("arm64-v8a", "armeabi-v7a", "armeabi", "x86", "x86_64", "mips", "mips64", "riscv64")

COMPONENT_TAGS = ("activity", "activity-alias", "service", "receiver", "provider")
GMS_META = "com.google.android.gms.version"

_LIB_ENTRY = re.compile(r"^lib/([^/]+)/[^/]+\.so$")


class ApkError(ValueError):
    """Файл не APK или манифест в нём повреждён: причина в тексте."""


@dataclass(slots=True)
class XmlElement:
    tag: str
    attrs: dict[str, object]
    children: list[XmlElement] = field(default_factory=list)

    def find(self, tag: str) -> list[XmlElement]:
        return [child for child in self.children if child.tag == tag]

    def text(self, name: str) -> str | None:
        value = self.attrs.get(name)
        if value is None or isinstance(value, bool):
            return None
        return str(value)

    def integer(self, name: str) -> int | None:
        value = self.attrs.get(name)
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        if re.fullmatch(r"0x[0-9a-fA-F]+", text):
            return int(text, 16)
        return None

    def flag(self, name: str) -> bool | None:
        value = self.attrs.get(name)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value != 0
        if isinstance(value, str) and value.lower() in {"true", "false"}:
            return value.lower() == "true"
        return None


def _utf8_length(data: bytes, position: int) -> tuple[int, int]:
    first = data[position]
    position += 1
    if first & 0x80:
        first = ((first & 0x7F) << 8) | data[position]
        position += 1
    return first, position


def _string_pool(data: bytes, offset: int) -> list[str]:
    header_size = struct.unpack_from("<H", data, offset + 2)[0]
    count, _styles, flags, strings_start, _styles_start = struct.unpack_from(
        "<IIIII", data, offset + 8
    )
    if count > 1_000_000:
        raise ApkError("пул строк манифеста повреждён")
    offsets = struct.unpack_from(f"<{count}I", data, offset + header_size)
    base = offset + strings_start
    strings: list[str] = []
    for item in offsets:
        position = base + item
        if flags & _UTF8_FLAG:
            _chars, position = _utf8_length(data, position)
            length, position = _utf8_length(data, position)
            strings.append(data[position : position + length].decode("utf-8", errors="replace"))
            continue
        length = struct.unpack_from("<H", data, position)[0]
        position += 2
        if length & 0x8000:
            length = ((length & 0x7FFF) << 16) | struct.unpack_from("<H", data, position)[0]
            position += 2
        raw = data[position : position + 2 * length]
        strings.append(raw.decode("utf-16-le", errors="replace"))
    return strings


def _string(strings: list[str], index: int) -> str:
    return strings[index] if index != _NO_INDEX and index < len(strings) else ""


def _value(strings: list[str], raw: int, data_type: int, value: int) -> object:
    if data_type == _TYPE_STRING:
        return _string(strings, value)
    if raw != _NO_INDEX:
        return _string(strings, raw)
    if data_type == _TYPE_BOOLEAN:
        return value != 0
    if data_type in (_TYPE_INT_DEC, _TYPE_INT_HEX):
        return value
    if data_type == _TYPE_REFERENCE:
        return f"@0x{value:08x}"
    if data_type == _TYPE_NULL:
        return None
    return value


def _element(
    data: bytes, ext: int, strings: list[str], resource_ids: tuple[int, ...]
) -> XmlElement:
    _ns, name, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", data, ext)
    if attr_size < 20:
        raise ApkError("атрибуты манифеста повреждены")
    attrs: dict[str, object] = {}
    for index in range(attr_count):
        position = ext + attr_start + index * attr_size
        _attr_ns, name_index, raw, _size, _res0, data_type, value = struct.unpack_from(
            "<IIIHBBI", data, position
        )
        key = _ATTR_IDS.get(resource_ids[name_index]) if name_index < len(resource_ids) else None
        key = key or _string(strings, name_index)
        if key:
            attrs[key] = _value(strings, raw, data_type, value)
    return XmlElement(_string(strings, name), attrs)


def parse_axml(data: bytes) -> XmlElement:
    """Дерево элементов двоичного XML; текст и пространства имён не нужны и пропускаются."""
    try:
        return _parse_axml(data)
    except (struct.error, IndexError) as exc:
        raise ApkError(f"манифест обрывается или повреждён ({exc})") from exc


def _parse_axml(data: bytes) -> XmlElement:
    if len(data) < 8:
        raise ApkError("манифест пуст")
    kind, header_size, total = struct.unpack_from("<HHI", data, 0)
    if kind != _RES_XML:
        raise ApkError("AndroidManifest.xml не в двоичном формате: это не собранный APK")
    strings: list[str] = []
    resource_ids: tuple[int, ...] = ()
    root: XmlElement | None = None
    stack: list[XmlElement] = []
    offset = header_size
    end = min(total, len(data))
    while offset + 8 <= end:
        chunk_type, chunk_header, chunk_size = struct.unpack_from("<HHI", data, offset)
        if chunk_size < 8 or offset + chunk_size > len(data):
            raise ApkError("блок манифеста выходит за конец файла")
        if chunk_type == _RES_STRING_POOL:
            strings = _string_pool(data, offset)
        elif chunk_type == _RES_XML_RESOURCE_MAP:
            count = (chunk_size - chunk_header) // 4
            resource_ids = struct.unpack_from(f"<{count}I", data, offset + chunk_header)
        elif chunk_type == _RES_XML_START_ELEMENT:
            element = _element(data, offset + chunk_header, strings, resource_ids)
            if stack:
                stack[-1].children.append(element)
            elif root is None:
                root = element
            stack.append(element)
        elif chunk_type == _RES_XML_END_ELEMENT and stack:
            stack.pop()
        offset += chunk_size
    if root is None or root.tag != "manifest":
        raise ApkError("в AndroidManifest.xml нет элемента manifest")
    return root


@dataclass(frozen=True, slots=True)
class Component:
    kind: str
    name: str
    exported: bool | None
    permission: str | None
    foreground_types: int
    actions: tuple[str, ...]
    categories: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ApkInfo:
    package: str
    version_code: int
    version_name: str | None
    split: str | None
    min_sdk: int
    target_sdk: int | None
    permissions: tuple[str, ...]
    # (имя, обязательна) из <uses-library>.
    libraries: tuple[tuple[str, bool], ...]
    meta: tuple[tuple[str, str], ...]
    components: tuple[Component, ...]
    abis: tuple[str, ...]

    def component(self, name: str) -> Component | None:
        full = full_class(self.package, name)
        return next((item for item in self.components if item.name == full), None)

    def find(self, kind: str) -> tuple[Component, ...]:
        return tuple(item for item in self.components if item.kind == kind)


def full_class(package: str, name: str) -> str:
    """.Cls и Cls без точки внутри уточняются пакетом, как это делает PackageManager."""
    if name.startswith("."):
        return package + name
    if "." not in name:
        return f"{package}.{name}"
    return name


def _sdk(element: XmlElement | None, name: str) -> int | None:
    if element is None or name not in element.attrs:
        return None
    number = element.integer(name)
    return number if number is not None else PREVIEW_SDK


def _component(package: str, element: XmlElement) -> Component | None:
    name = element.text("name")
    if not name:
        return None
    actions: list[str] = []
    categories: list[str] = []
    for intent_filter in element.find("intent-filter"):
        actions += [a.text("name") or "" for a in intent_filter.find("action")]
        categories += [c.text("name") or "" for c in intent_filter.find("category")]
    return Component(
        kind=element.tag,
        name=full_class(package, name),
        exported=element.flag("exported"),
        permission=element.text("permission"),
        foreground_types=element.integer("foregroundServiceType") or 0,
        actions=tuple(item for item in actions if item),
        categories=tuple(item for item in categories if item),
    )


def manifest_info(root: XmlElement, abis: tuple[str, ...] = ()) -> ApkInfo:
    package = root.text("package")
    if not package or not re.fullmatch(r"[A-Za-z][\w]*(\.[A-Za-z][\w]*)+", package):
        raise ApkError(f"в манифесте нет имени пакета или оно неверное: {package!r}")
    low = root.integer("versionCode")
    if low is None:
        raise ApkError(f"{package}: в манифесте нет versionCode")
    version_code = ((root.integer("versionCodeMajor") or 0) << 32) | (low & 0xFFFFFFFF)
    uses_sdk = next(iter(root.find("uses-sdk")), None)
    application = next(iter(root.find("application")), None)
    permissions = [
        item.text("name") or ""
        for tag in ("uses-permission", "uses-permission-sdk-23")
        for item in root.find(tag)
    ]
    libraries: list[tuple[str, bool]] = []
    meta: list[tuple[str, str]] = []
    components: list[Component] = []
    if application is not None:
        for library in application.find("uses-library"):
            name = library.text("name")
            if name:
                required = library.flag("required")
                libraries.append((name, True if required is None else required))
        for item in application.find("meta-data"):
            name = item.text("name")
            if name:
                meta.append((name, item.text("value") or ""))
        for tag in COMPONENT_TAGS:
            for element in application.find(tag):
                component = _component(package, element)
                if component is not None:
                    components.append(component)
    return ApkInfo(
        package=package,
        version_code=version_code,
        version_name=root.text("versionName"),
        split=root.text("split") or None,
        min_sdk=_sdk(uses_sdk, "minSdkVersion") or 1,
        target_sdk=_sdk(uses_sdk, "targetSdkVersion"),
        permissions=tuple(dict.fromkeys(item for item in permissions if item)),
        libraries=tuple(libraries),
        meta=tuple(meta),
        components=tuple(components),
        abis=abis,
    )


def read_apk(path: Path) -> ApkInfo:
    """Манифест и архитектуры APK с диска; файл целиком в память не читается."""
    return _read_zip(path, path.name)


def read_apk_data(data: bytes, name: str = "APK") -> ApkInfo:
    return _read_zip(io.BytesIO(data), name)


def _read_zip(source: Path | io.BytesIO, name: str) -> ApkInfo:
    try:
        with zipfile.ZipFile(source) as archive:
            names = archive.namelist()
            if MANIFEST_ENTRY not in names:
                raise ApkError(f"{name}: внутри нет AndroidManifest.xml, это не APK")
            data = archive.read(MANIFEST_ENTRY)
    except zipfile.BadZipFile as exc:
        raise ApkError(f"{name}: файл не ZIP, это не APK ({exc})") from exc
    abis = sorted({m.group(1) for n in names if (m := _LIB_ENTRY.match(n))})
    try:
        return manifest_info(parse_axml(data), tuple(abis))
    except ApkError as exc:
        raise ApkError(f"{name}: {exc}") from exc


def file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@dataclass(frozen=True, slots=True)
class ApkFile:
    path: Path
    info: ApkInfo
    sha256: str
    size_bytes: int


def split_abi(split: str | None) -> str | None:
    """Архитектура раздела config.arm64_v8a и т. п.; None для разделов без архитектуры."""
    if not split or not split.startswith("config."):
        return None
    candidate = split.removeprefix("config.").replace("_", "-")
    if candidate == "x86-64":
        candidate = "x86_64"
    return candidate if candidate in KNOWN_ABIS else None


@dataclass(frozen=True, slots=True)
class ApkSet:
    base: ApkFile
    splits: tuple[ApkFile, ...] = ()

    @property
    def files(self) -> tuple[ApkFile, ...]:
        return (self.base, *self.splits)

    @property
    def info(self) -> ApkInfo:
        return self.base.info

    @property
    def abis(self) -> tuple[str, ...]:
        found = {abi for item in self.files for abi in item.info.abis}
        return tuple(sorted(found))

    @property
    def size_bytes(self) -> int:
        return sum(item.size_bytes for item in self.files)


def read_apk_set(path: Path) -> ApkSet:
    """Один .apk или папка с base.apk и split_*.apk одной версии одного пакета."""
    paths = sorted(path.glob("*.apk")) if path.is_dir() else [path]
    if not paths:
        raise ApkError(f"в папке {path} нет файлов .apk")
    files: list[ApkFile] = []
    for apk_path in paths:
        sha, size = file_sha256(apk_path)
        files.append(ApkFile(apk_path, read_apk(apk_path), sha, size))
    bases = [item for item in files if item.info.split is None]
    if len(bases) != 1:
        names = ", ".join(item.path.name for item in bases) or "нет"
        raise ApkError(f"в наборе должен быть один базовый APK без split, найдено: {names}")
    base = bases[0]
    splits = [item for item in files if item is not base]
    for item in splits:
        if (item.info.package, item.info.version_code) != (
            base.info.package,
            base.info.version_code,
        ):
            raise ApkError(
                f"{item.path.name}: пакет {item.info.package} версии {item.info.version_code}, "
                f"а базовый {base.info.package} версии {base.info.version_code}"
            )
    split_names = [item.info.split for item in splits]
    if len(split_names) != len(set(split_names)):
        raise ApkError("в наборе повторяются разделы split")
    return ApkSet(base, tuple(sorted(splits, key=lambda item: item.info.split or "")))


def select_for_device(apk_set: ApkSet, device_abis: tuple[str, ...] = DEVICE_ABIS) -> ApkSet:
    """Разделы под другие архитектуры отбрасываются; под свою берётся лучший один."""
    abi_splits = [(split_abi(item.info.split), item) for item in apk_set.splits]
    by_abi = {abi: item for abi, item in abi_splits if abi is not None}
    best = next((abi for abi in device_abis if abi in by_abi), None)
    kept = [item for abi, item in abi_splits if abi is None or (best is not None and abi == best)]
    return ApkSet(apk_set.base, tuple(kept))


@dataclass(frozen=True, slots=True)
class Compatibility:
    problems: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.problems


# Библиотеки, которые есть в Android Automotive без сервисов Google.
_PLATFORM_LIBRARIES = frozenset(
    {"android.car", "org.apache.http.legacy", "android.test.runner", "android.test.base"}
)


def compatibility(
    apk_set: ApkSet, *, sdk: int, device_abis: tuple[str, ...] = DEVICE_ABIS
) -> Compatibility:
    """Встанет ли набор на машину: версия Android, архитектура, сервисы Google."""
    info = apk_set.info
    problems: list[str] = []
    warnings: list[str] = []
    if info.min_sdk >= PREVIEW_SDK:
        problems.append("собран под предварительную версию Android SDK")
    elif info.min_sdk > sdk:
        problems.append(f"нужен Android API {info.min_sdk}, в машине API {sdk}")
    abi_splits = [split_abi(item.info.split) for item in apk_set.splits]
    if any(abi_splits) and not any(abi in device_abis for abi in abi_splits if abi):
        problems.append("в наборе нет раздела под архитектуру " + device_abis[0])
    native = apk_set.abis
    if native and not set(native) & set(device_abis):
        problems.append(
            f"библиотеки только для {', '.join(native)}, процессор машины {device_abis[0]}"
        )
    for name, required in info.libraries:
        if name.startswith("com.google."):
            if required:
                problems.append(f"обязательна библиотека Google {name}: без GMS не запустится")
            else:
                warnings.append(f"библиотека Google {name} необязательна, часть функций не будет")
        elif required and name not in _PLATFORM_LIBRARIES:
            warnings.append(f"обязательна библиотека {name}: есть ли она в машине, неизвестно")
    if any(name == GMS_META for name, _value in info.meta):
        warnings.append(
            "приложение ссылается на сервисы Google Play: функции на них в машине не заработают"
        )
    return Compatibility(tuple(problems), tuple(warnings))
