"""Read a wake word from files someone uploads.

A zip may hold the person's recordings as well as the model.
Only the model, its settings and the names of the people in it are read. Nothing is unpacked to disk, names in
the zip are never used as paths, and every read stops at a size limit.
"""

from dataclasses import replace
import json
from pathlib import Path, PurePosixPath
from typing import IO, Any
import zipfile
import zlib

from .model import (
    MAX_MANIFEST_SIZE,
    MAX_MODEL_SIZE,
    BareModel,
    InvalidModel,
    WakeWordModel,
    bare_model,
    build_model,
    parse_manifest,
)

MAX_FILES = 5000
MAX_LIST_SIZE = 4 * 1024 * 1024
UNNAMED = "Me"  # stands for someone without a name


def read_upload(path: Path) -> WakeWordModel | BareModel:
    """Read a zip or a .tflite file."""
    if zipfile.is_zipfile(path):
        return _read_zip(path)
    with path.open("rb") as file:
        if file.read(8)[4:] != b"TFL3":
            raise InvalidModel("not_a_model_file")
        file.seek(0)
        return bare_model(_read(file, MAX_MODEL_SIZE, "too_big"), path.name)


def _read(file: IO[bytes], limit: int, key: str) -> bytes:
    """Read a whole file, whatever size it claims to be."""
    data = file.read(limit + 1)
    if len(data) > limit:
        raise InvalidModel(key, f"over {limit} bytes")
    return data


def _read_zip(path: Path) -> WakeWordModel | BareModel:
    """Find the one model in a zip by its type, wherever it is."""
    try:
        with zipfile.ZipFile(path) as archive:
            files = [
                info
                for info in archive.infolist()
                if not info.is_dir() and not _is_clutter(info.filename)
            ]
            if len(files) > MAX_FILES:
                raise InvalidModel("bad_zip", f"{len(files)} files")
            models = [i for i in files if i.filename.lower().endswith(".tflite")]
            if not models:
                raise InvalidModel("no_model_in_zip")
            if len(models) > 1:
                raise InvalidModel("several_models", str(len(models)))
            manifest = _find_manifest(archive, files, models[0])
            with archive.open(models[0]) as file:
                data = _read(file, MAX_MODEL_SIZE, "too_big")
            if manifest is None:
                return bare_model(data, PurePosixPath(models[0].filename).name)
            return replace(
                build_model(manifest, data), people=_find_people(archive, files)
            )
    except (
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        NotImplementedError,  # a kind of compression Python can't read
        RuntimeError,  # password protected
        OSError,
    ) as err:
        raise InvalidModel("bad_zip", repr(err)) from err


def _find_people(
    archive: zipfile.ZipFile, files: list[zipfile.ZipInfo]
) -> tuple[str, ...]:
    """Return who the model learnt from, or nobody unless everyone is named.

    It's only a label, so anything odd in the list is no reason to refuse.
    """
    lists = [i for i in files if PurePosixPath(i.filename).name == "recordings.json"]
    if len(lists) != 1 or lists[0].file_size > MAX_LIST_SIZE:
        return ()
    with archive.open(lists[0]) as file:
        data = _read(file, MAX_LIST_SIZE, "bad_zip")
    try:
        names = json.loads(data)["model"]["people"]
        people = tuple(" ".join(name.split()) for name in names)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return ()
    if any(not name.isprintable() or name in ("", UNNAMED) for name in people):
        return ()
    return people


def _is_clutter(name: str) -> bool:
    """Whether a file was added by the computer that made the zip."""
    parts = PurePosixPath(name).parts
    return any(part == "__MACOSX" or part.startswith("._") for part in parts)


def _find_manifest(
    archive: zipfile.ZipFile, files: list[zipfile.ZipInfo], model: zipfile.ZipInfo
) -> dict[str, Any] | None:
    """Return the settings that go with the model, or None if there are none."""
    model_name = PurePosixPath(model.filename).name
    problem = None
    found = []
    for info in files:
        if not info.filename.lower().endswith(".json"):
            continue
        if info.file_size > MAX_MANIFEST_SIZE:
            continue  # the list of recordings, for example
        with archive.open(info) as file:
            data = _read(file, MAX_MANIFEST_SIZE, "bad_zip")
        try:
            found.append(parse_manifest(data))
        except InvalidModel as err:
            if err.key != "not_a_manifest":
                problem = err  # settings, but ones the device can't use
    matching = [m for m in found if PurePosixPath(m["model"]).name == model_name]
    if len(matching or found) == 1:
        return (matching or found)[0]
    if problem:
        raise problem
    if found:
        raise InvalidModel("several_settings", str(len(found)))
    return None
