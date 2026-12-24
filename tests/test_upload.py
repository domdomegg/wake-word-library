"""Uploads, which could hold anything."""

import io
import json
import struct
import zipfile

import pytest

from custom_components.wake_word_library.model import (
    BareModel,
    InvalidModel,
    unique_name,
    upload_name,
)
from custom_components.wake_word_library.upload import read_upload

from .conftest import FIXTURES


@pytest.fixture
def make_zip(tmp_path):
    def make(files: dict[str, bytes], method=zipfile.ZIP_DEFLATED):
        path = tmp_path / "upload"
        with zipfile.ZipFile(path, "w", method) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        return path

    return make


def _key(*args) -> str:
    with pytest.raises(InvalidModel) as err:
        read_upload(*args)
    return err.value.key


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_recording_page_zip(make_zip, alexa, method) -> None:
    """The model is found by type, among recordings and other .json files."""
    clips = json.dumps({"format": 1, "clips": ["x"] * 5000}).encode()
    files = {
        "README.md": b"# Your wake word",
        "recordings.json": clips,
        "recordings/clip-01.wav": bytes(200_000),
        "some/folder/alexa.json": alexa[0],
        "some/folder/alexa.tflite": alexa[1],
        "__MACOSX/some/folder/._alexa.tflite": b"junk",
    }
    model = read_upload(make_zip(files, method))
    assert (model.wake_word, model.cutoff, model.data) == ("Alexa", 0.9, alexa[1])


@pytest.mark.parametrize(
    ("file_name", "suggestion"),
    [
        ("okay_nabu_real_v9b.tflite", "Okay Nabu"),
        ("Hey-Wren (2).TFLITE", "Hey Wren"),
        ("hal 9000 robot.tflite", "Hal 9000 Robot"),
        ("ça_va.tflite", "Ça Va"),
        ("stream_state_internal_quant.tflite", ""),
        ("model.tflite", ""),
        ("123.tflite", ""),
        ("....tflite", ""),
        ("x" * 200 + ".tflite", "X" + "x" * 59),
    ],
)
def test_model_on_its_own(tmp_path, make_zip, alexa, file_name, suggestion) -> None:
    path = tmp_path / file_name
    path.write_bytes(alexa[1])
    assert read_upload(path) == BareModel(alexa[1], suggestion)
    clips = b'{"format": 1, "clips": []}'
    zipped = make_zip({f"a/{file_name}": alexa[1], "recordings.json": clips})
    assert read_upload(zipped) == BareModel(alexa[1], suggestion)


def test_version_1_models(tmp_path, make_zip) -> None:
    """They'd load, then never wake."""
    data = (FIXTURES / "version_1.tflite").read_bytes()
    (tmp_path / "a.tflite").write_bytes(data)
    assert _key(tmp_path / "a.tflite") == "version_1"
    assert _key(make_zip({"a.tflite": data})) == "version_1"


def test_not_a_model(tmp_path, alexa) -> None:
    (tmp_path / "b").write_bytes(alexa[0])
    assert _key(tmp_path / "b") == "not_a_model_file"
    (tmp_path / "c.tflite").write_bytes(alexa[1][:9000])
    assert _key(tmp_path / "c.tflite") == "damaged"


def test_names_that_climb_out(make_zip, tmp_path, alexa) -> None:
    before = {p.name for p in tmp_path.parent.iterdir()}
    files = {"../../evil.tflite": alexa[1], "/etc/evil.json": alexa[0]}
    assert read_upload(make_zip(files)).wake_word == "Alexa"
    assert {p.name for p in tmp_path.parent.iterdir()} == before


def test_zips_without_one_model(make_zip, alexa) -> None:
    assert _key(make_zip({"recordings/a.wav": b"RIFF"})) == "no_model_in_zip"
    either = {"a.tflite": alexa[1], "b.json": alexa[0], "c.json": alexa[0]}
    assert _key(make_zip(either)) == "several_settings"
    two = {"a.tflite": alexa[1], "b.tflite": alexa[1], "a.json": alexa[0]}
    assert _key(make_zip(two)) == "several_models"
    wrong = json.dumps({**json.loads(alexa[0]), "version": 1}).encode()
    assert _key(make_zip({"a.tflite": alexa[1], "a.json": wrong})) == "wrong_type"
    cut = {"a.tflite": alexa[1][:9000], "a.json": alexa[0]}
    assert _key(make_zip(cut)) == "damaged"


def test_hostile_zips(make_zip, tmp_path, alexa) -> None:
    bomb = make_zip({"a.tflite": bytes(300 * 1024 * 1024), "a.json": alexa[0]})
    assert bomb.stat().st_size < 1024 * 1024
    assert _key(bomb) == "too_big"

    many = make_zip({f"{i}.wav": b"" for i in range(5001)})
    assert _key(many) == "bad_zip"

    # A zip that lies about how big its model is
    data = bytearray(
        make_zip({"a.tflite": bytes(9_000_000), "a.json": alexa[0]}).read_bytes()
    )
    entry = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, entry + 24, 100)
    (tmp_path / "liar").write_bytes(data)
    assert _key(tmp_path / "liar") in {"bad_zip", "too_big", "not_tflite"}

    good = make_zip({"a.tflite": alexa[1], "a.json": alexa[0]}).read_bytes()
    encrypted = bytearray(good)
    encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
    encrypted[6] |= 1
    (tmp_path / "locked").write_bytes(encrypted)
    assert _key(tmp_path / "locked") == "bad_zip"
    for cut in range(100, len(good), 3001):
        data = io.BytesIO(good[:cut]).getvalue()
        (tmp_path / "cut").write_bytes(data)
        assert _key(tmp_path / "cut") in {"bad_zip", "not_a_model_file"}


@pytest.mark.parametrize(
    ("people", "name"),
    [
        (["Alex"], "Alexa (Alex)"),
        (["Alex", " Sam  Lee "], "Alexa (Alex, Sam Lee)"),
        (["Alex", "Me"], "Alexa (custom)"),  # someone has no name
        (["Me"], "Alexa (custom)"),
        ([], "Alexa (custom)"),
        (["x" * 30, "y" * 30], "Alexa (custom)"),  # too long
        (["a\u0000b"], "Alexa (custom)"),
        ([1], "Alexa (custom)"),
        (None, "Alexa (custom)"),
    ],
)
def test_named_after_its_people(make_zip, alexa, people, name) -> None:
    clips = json.dumps({"format": 2, "model": {"people": people}}).encode()
    files = {"recordings.json": clips, "a.json": alexa[0], "alexa.tflite": alexa[1]}
    model = read_upload(make_zip(files))
    assert upload_name(model) == name


@pytest.mark.parametrize("clips", [b"not json", b"[]", b'{"model": null}'])
def test_odd_list_of_recordings(make_zip, alexa, clips) -> None:
    files = {"recordings.json": clips, "a.json": alexa[0], "alexa.tflite": alexa[1]}
    assert upload_name(read_upload(make_zip(files))) == "Alexa (custom)"


def test_second_with_the_same_name() -> None:
    taken = {"Okay Nabu (Alex)", "Alexa"}
    assert unique_name("Okay Nabu (Alex)", taken) == "Okay Nabu (Alex, 2)"
    assert unique_name("Alexa", taken) == "Alexa (2)"
