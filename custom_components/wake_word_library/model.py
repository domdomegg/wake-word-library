"""Check a microWakeWord model before anything loads it.

A Voice PE only looks at the file's header, so a damaged or incompatible model
can crash it. These checks follow what ESPHome's micro_wake_word accepts. They
can't tell whether the model is any good at hearing its wake word.
"""

from dataclasses import dataclass, replace
import hashlib
import json
import re
import struct
from typing import Any

MAX_MANIFEST_SIZE = 8192  # the device's own limit
MAX_MODEL_SIZE = 1024 * 1024
MAX_ARENA_SIZE = 1024 * 1024
MAX_WINDOW = 50
MAX_NAME = 60
STEP_SIZE = 10
FEATURES = 40
SCHEMA_VERSION = 3
TYPICAL_CUTOFF = 0.9  # published models use 0.80 to 0.97
INT8, UINT8 = 9, 3

# TFLite operators the device has code for: streaming_model.cpp in ESPHome 2026.12
OPERATORS = {
    0: "ADD", 1: "AVERAGE_POOL_2D", 2: "CONCATENATION", 3: "CONV_2D",
    4: "DEPTHWISE_CONV_2D", 9: "FULLY_CONNECTED", 14: "LOGISTIC",
    17: "MAX_POOL_2D", 18: "MUL", 22: "RESHAPE", 34: "PAD", 40: "MEAN",
    45: "STRIDED_SLICE", 83: "PACK", 102: "SPLIT_V", 114: "QUANTIZE",
    129: "CALL_ONCE", 142: "VAR_HANDLE", 143: "READ_VARIABLE",
    144: "ASSIGN_VARIABLE",
}  # fmt: skip


class InvalidModel(Exception):
    """The model can't be used. The key names a translated reason."""

    def __init__(self, key: str, detail: str = "") -> None:
        """Keep the reason for the user and the detail for the log."""
        super().__init__(f"{key}: {detail}" if detail else key)
        self.key = key


@dataclass(frozen=True)
class WakeWordModel:
    """A checked manifest and the model file it describes."""

    wake_word: str
    author: str
    website: str
    languages: tuple[str, ...]
    cutoff: float
    window: int
    arena: int
    data: bytes
    guessed: bool = False  # it came without settings, so these are typical ones
    people: tuple[str, ...] = ()  # whose voices it learnt, if we know them all

    @property
    def sha256(self) -> str:
        """Return the model file's hash."""
        return hashlib.sha256(self.data).hexdigest()

    def manifest(self, name: str, file_name: str, source: str) -> dict[str, Any]:
        """Write a fresh manifest, so nothing unchecked reaches the device.

        The device would follow a full URL in "model", so it is always replaced
        with the name of the local file.
        """
        return {
            "type": "micro",
            "wake_word": name,
            "author": self.author,
            "website": self.website,
            "model": file_name,
            "trained_languages": list(self.languages),
            "version": 2,
            "micro": {
                "probability_cutoff": self.cutoff,
                "feature_step_size": STEP_SIZE,
                "sliding_window_size": self.window,
                "tensor_arena_size": self.arena,
                "minimum_esphome_version": "2024.7.0",
            },
            "wake_word_library": {
                "source": source,
                "sha256": self.sha256,
                # What its maker chose, in case it's changed above
                "cutoff": self.cutoff,
            },
        }


def parse_manifest(raw: bytes) -> dict[str, Any]:
    """Check the .json file and return it."""
    if len(raw) > MAX_MANIFEST_SIZE:
        raise InvalidModel("not_a_manifest", f"{len(raw)} bytes")
    try:
        manifest = json.loads(raw)
    except ValueError as err:
        raise InvalidModel("not_a_manifest", str(err)) from err
    if not isinstance(manifest, dict) or "wake_word" not in manifest:
        raise InvalidModel("not_a_manifest", "no wake_word")
    if manifest.get("type") != "micro" or manifest.get("version") != 2:
        raise InvalidModel(
            "wrong_type", f"{manifest.get('type')} v{manifest.get('version')}"
        )

    def number(value: Any, low: float, high: float, whole: bool) -> bool:
        kinds = (int,) if whole else (int, float)
        return (
            isinstance(value, kinds)
            and not isinstance(value, bool)
            and low <= value <= high
        )

    micro = manifest.get("micro")
    languages = manifest.get("trained_languages", [])
    if (
        not isinstance(micro, dict)
        or not number(micro.get("probability_cutoff"), 0.01, 1, False)
        or not number(micro.get("sliding_window_size"), 1, MAX_WINDOW, True)
        or not number(micro.get("tensor_arena_size"), 1, MAX_ARENA_SIZE, True)
        or not isinstance(manifest["wake_word"], str)
        or not manifest["wake_word"].strip()
        or len(manifest["wake_word"]) > 60
        or not isinstance(manifest.get("model"), str)
        or not isinstance(languages, list)
        or not all(isinstance(language, str) for language in languages)
    ):
        raise InvalidModel("bad_settings", str(manifest)[:300])
    if micro.get("feature_step_size") != STEP_SIZE:
        raise InvalidModel("wrong_step", str(micro.get("feature_step_size")))
    return manifest


@dataclass(frozen=True)
class BareModel:
    """A checked model file that came without its settings."""

    data: bytes
    suggestion: str  # what its wake word might be, going by the file name


def bare_model(data: bytes, file_name: str) -> BareModel:
    """Check a model file that has no settings.

    Version 1 models look much the same, but expect a step of audio every 20 ms
    instead of 10, so they'd load and then never wake. They take one step at a
    time, unlike version 2 ones, so without settings to vouch for it that's
    refused.
    """
    if check_tflite(data) == 1:
        raise InvalidModel("version_1")
    words = re.sub(r"\.tflite$", "", file_name, flags=re.IGNORECASE)
    words = re.sub(r"[^\w']+|_+", " ", words).strip()
    words = re.sub(r"( real| v?\d+[a-z]?| copy| final| model)+$", "", words, flags=re.I)
    if not re.search(r"[^\W\d_]", words) or words.lower() in (
        "model",
        "stream state internal quant",  # what the training notebook calls it
    ):
        words = ""
    return BareModel(data, words.title()[:60])


def with_typical_settings(bare: BareModel, wake_word: str) -> WakeWordModel:
    """Give a model file the settings most version 2 models use.

    Published ones ask for 22 to 37 KB of working memory. The device measures
    what it needs and only keeps that, so asking for more does no harm.
    """
    manifest = {
        "type": "micro",
        "version": 2,
        "wake_word": wake_word,
        "model": "model.tflite",
        "micro": {
            "probability_cutoff": TYPICAL_CUTOFF,
            "feature_step_size": STEP_SIZE,
            "sliding_window_size": 5,
            "tensor_arena_size": 64000,
        },
    }
    model = build_model(parse_manifest(json.dumps(manifest).encode()), bare.data)
    return replace(model, guessed=True)


def build_model(manifest: dict[str, Any], data: bytes) -> WakeWordModel:
    """Combine a parsed manifest with its model file, after checking the file."""
    check_tflite(data)
    micro = manifest["micro"]
    return WakeWordModel(
        wake_word=manifest["wake_word"].strip(),
        author=str(manifest.get("author") or "")[:100],
        website=str(manifest.get("website") or "")[:200],
        languages=tuple(manifest.get("trained_languages", [])),
        cutoff=float(micro["probability_cutoff"]),
        window=micro["sliding_window_size"],
        arena=micro["tensor_arena_size"],
        data=data,
    )


class _Reader:
    """Just enough of a FlatBuffers reader, which never reads out of bounds."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def unpack(self, fmt: str, at: int) -> int:
        if at < 0:
            raise InvalidModel("damaged", "negative offset")
        try:
            return struct.unpack_from(fmt, self.data, at)[0]
        except struct.error as err:
            raise InvalidModel("damaged", str(err)) from err

    def field(self, table: int, index: int) -> int | None:
        """Return where a table's field is, or None if it is left out."""
        vtable = table - self.unpack("<i", table)
        slot = 4 + 2 * index
        if slot >= self.unpack("<H", vtable):
            return None
        offset = self.unpack("<H", vtable + slot)
        return table + offset if offset else None

    def value(self, table: int, index: int, fmt: str) -> int:
        at = self.field(table, index)
        return 0 if at is None else self.unpack(fmt, at)

    def vector(self, table: int, index: int, width: int = 4) -> tuple[int, int]:
        """Return where a vector starts and how many items it has."""
        at = self.field(table, index)
        if at is None:
            return 0, 0
        start = at + self.unpack("<I", at)
        count = self.unpack("<I", start)
        if start + 4 + count * width > len(self.data):
            raise InvalidModel("damaged", "vector past the end")
        return start + 4, count

    def ints(self, table: int, index: int) -> list[int]:
        start, count = self.vector(table, index)
        return [self.unpack("<i", start + 4 * i) for i in range(count)]

    def tables(self, table: int, index: int) -> list[int]:
        start, count = self.vector(table, index)
        return [start + 4 * i + self.unpack("<I", start + 4 * i) for i in range(count)]


def check_tflite(data: bytes) -> int:
    """Raise InvalidModel unless a Voice PE could run this model.

    Returns how many steps of audio it takes at a time.
    """
    if len(data) > MAX_MODEL_SIZE:
        raise InvalidModel("too_big", f"{len(data)} bytes")
    if len(data) < 8 or data[4:8] != b"TFL3":
        raise InvalidModel("not_tflite")
    reader = _Reader(data)
    root = reader.unpack("<I", 0)
    if reader.value(root, 0, "<I") != SCHEMA_VERSION:
        raise InvalidModel("damaged", "schema version")

    for code in reader.tables(root, 1):
        # Older files only fill in the first of these two fields
        operator = max(reader.value(code, 0, "<b"), reader.value(code, 3, "<i"))
        if operator not in OPERATORS:
            raise InvalidModel("unsupported_operator", str(operator))
    for buffer in reader.tables(root, 4):
        reader.vector(buffer, 0, width=1)

    graphs = reader.tables(root, 2)
    if not graphs:
        raise InvalidModel("damaged", "no graph")
    tensors = reader.tables(graphs[0], 0)

    def only_tensor(index: int) -> tuple[list[int], int]:
        ids = reader.ints(graphs[0], index)
        if len(ids) != 1 or not 0 <= ids[0] < len(tensors):
            raise InvalidModel("wrong_shape", str(ids))
        return reader.ints(tensors[ids[0]], 0), reader.value(tensors[ids[0]], 1, "<b")

    shape, kind = only_tensor(1)
    if (
        len(shape) != 3
        or shape[0] != 1
        or not 1 <= shape[1] <= 255
        or shape[2] != FEATURES
        or kind != INT8
    ):
        raise InvalidModel("wrong_shape", f"input {shape} type {kind}")
    steps = shape[1]
    shape, kind = only_tensor(2)
    if shape != [1, 1] or kind != UINT8:
        raise InvalidModel("wrong_shape", f"output {shape} type {kind}")
    return steps


def slugify_id(wake_word: str, taken: set[str]) -> str:
    """Pick a file name, which is also the ID the device knows the model by.

    Always starts "custom_": a device ignores a download whose ID matches a
    built-in model such as okay_nabu. It also drops IDs over 63 characters.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", wake_word.lower()).strip("_")[:45] or "wake_word"
    candidate = base = f"custom_{slug}"
    number = 2
    while candidate in taken:
        candidate = f"{base}_{number}"
        number += 1
    return candidate


def upload_name(model: WakeWordModel) -> str:
    """Tell someone's own model apart from the wake word everyone has."""
    name = model.wake_word
    if name.endswith(")"):  # they've already labelled it
        return name
    label = f"{name} ({', '.join(model.people)})"
    return label if model.people and len(label) <= MAX_NAME else f"{name} (custom)"


def unique_name(wake_word: str, taken: set[str]) -> str:
    """Pick a name the "Wake word" dropdown doesn't have yet.

    Home Assistant looks wake words up by name, so two called "Okay Nabu" can't
    both be picked.
    """
    inside = wake_word.endswith(")")  # "Okay Nabu (Alex)" becomes "(Alex, 2)"
    name = wake_word
    number = 2
    while name in taken:
        name = f"{wake_word[:-1]}, {number})" if inside else f"{wake_word} ({number})"
        number += 1
    return name
