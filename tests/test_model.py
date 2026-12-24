"""The model checks, against a real public model and damaged copies of it."""

import json
import random

import pytest

from custom_components.wake_word_library.model import (
    InvalidModel,
    bare_model,
    build_model,
    check_tflite,
    parse_manifest,
    slugify_id,
    unique_name,
    with_typical_settings,
)

from .conftest import FIXTURES


PUBLISHED = [path for path in FIXTURES.glob("*.json") if path.stem != "manifest"]


def _key(function, *args) -> str:
    with pytest.raises(InvalidModel) as err:
        function(*args)
    return err.value.key


def test_real_model(alexa) -> None:
    model = build_model(parse_manifest(alexa[0]), alexa[1])
    assert (model.wake_word, model.window, model.cutoff) == ("Alexa", 5, 0.9)
    manifest = model.manifest("Alexa", "custom_alexa.tflite", "https://x/y.json")
    assert manifest["model"] == "custom_alexa.tflite"
    assert parse_manifest(json.dumps(manifest).encode())["micro"] == manifest["micro"]


@pytest.mark.parametrize("path", PUBLISHED, ids=lambda path: path.stem)
def test_typical_settings_suit_published_models(path) -> None:
    """A guess gives each of them enough memory, and a cutoff near its own."""
    own = parse_manifest(path.read_bytes())
    data = path.with_suffix(".tflite").read_bytes()
    guess = with_typical_settings(bare_model(data, path.name), own["wake_word"])
    assert guess.guessed
    assert guess.window == own["micro"]["sliding_window_size"]
    assert guess.arena >= own["micro"]["tensor_arena_size"]
    assert abs(guess.cutoff - own["micro"]["probability_cutoff"]) <= 0.1001


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"type": "openWakeWord"}, "wrong_type"),
        ({"version": 1}, "wrong_type"),
        ({"wake_word": " "}, "bad_settings"),
        ({"model": None}, "bad_settings"),
        ({"trained_languages": "en"}, "bad_settings"),
        ({"micro": None}, "bad_settings"),
        ({"micro.probability_cutoff": 0}, "bad_settings"),
        ({"micro.probability_cutoff": 1.5}, "bad_settings"),
        ({"micro.sliding_window_size": 0}, "bad_settings"),
        ({"micro.sliding_window_size": True}, "bad_settings"),
        ({"micro.tensor_arena_size": 2**31}, "bad_settings"),
        ({"micro.feature_step_size": 20}, "wrong_step"),
    ],
)
def test_bad_manifest(alexa, change, key) -> None:
    manifest = json.loads(alexa[0])
    for name, value in change.items():
        parent, _, child = name.rpartition(".")
        (manifest[parent] if parent else manifest)[child] = value
    assert _key(parse_manifest, json.dumps(manifest).encode()) == key


@pytest.mark.parametrize("raw", [b"<html>", b"[]", b"{}", b"\xff", b" " * 9000])
def test_not_a_manifest(raw) -> None:
    assert _key(parse_manifest, raw) == "not_a_manifest"


def test_bad_model_files(alexa) -> None:
    data = alexa[1]
    assert _key(check_tflite, b"<html>not here</html>") == "not_tflite"
    assert _key(check_tflite, data + bytes(1024 * 1024)) == "too_big"
    for size in (8, 100, 5000, len(data) // 2, len(data) - 2000):
        assert _key(check_tflite, data[:size]) in {"damaged", "wrong_shape"}


def test_damage_never_escapes(alexa) -> None:
    """Whatever is in the file, it's accepted or InvalidModel, not a crash."""
    rng = random.Random(0)
    for _ in range(2000):
        data = bytearray(alexa[1])
        for _ in range(rng.randint(1, 40)):
            data[rng.randrange(8, len(data))] = rng.randrange(256)
        try:
            check_tflite(bytes(data[: rng.randint(8, len(data))]))
        except InvalidModel:
            pass


def test_names() -> None:
    assert slugify_id("Okay Nabu", set()) == "custom_okay_nabu"
    assert slugify_id("Okay Nabu", {"custom_okay_nabu"}) == "custom_okay_nabu_2"
    assert slugify_id("Алиса", set()) == "custom_wake_word"
    assert len(slugify_id("x" * 60, {f"custom_{'x' * 45}"})) < 64
    assert unique_name("Alexa", {"Okay Nabu"}) == "Alexa"
    taken = {"Okay Nabu", "Okay Nabu (custom)"}
    assert unique_name("Okay Nabu", taken) == "Okay Nabu (2)"
