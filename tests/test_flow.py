"""The whole journey, through Home Assistant's real ESPHome integration."""

import asyncio
import hashlib
import itertools
import json
from pathlib import Path
import re
from unittest.mock import patch
import zipfile

import pytest
from yarl import URL

from custom_components.wake_word_library import config_flow, library, satellites
from custom_components.wake_word_library.const import (
    DOMAIN,
    FIRMWARE_PATH,
    OFFICIAL_INSTALLER_URL,
    PRESETS_PATH,
)
from custom_components.wake_word_library.firmware import OFFICIAL
from custom_components.wake_word_library.ota import OtaError, send_firmware
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    UnknownFlow,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import FIXTURES, OFFICE, OFFICE_SELECT, SATELLITE, SELECT
from .fake_ota import FakeOta
from .test_ota import image

PRESETS = {p["id"]: p for p in json.loads(PRESETS_PATH.read_text())}
DOMDOMEGG = "Okay Nabu (improved by domdomegg)"


@pytest.fixture(autouse=True)
def _presets(aioclient_mock) -> None:
    """Stand in for GitHub."""
    for preset in PRESETS.values():
        for url in (preset["url"], preset["url"].replace(".json", ".tflite")):
            data = (FIXTURES / url.rpartition("/")[2]).read_bytes()
            aioclient_mock.get(url, content=data)


def _folder(hass) -> Path:
    return Path(hass.config.path("custom_wake_words"))


def _installed(hass) -> set[str]:
    return {path.name for path in _folder(hass).iterdir()}


async def _start(hass, entry, kind="wake_word"):
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, kind), context={"source": SOURCE_USER}
    )


async def _add(hass, entry, model="domdomegg_nabu", devices=None, **answers):
    """Choose a wake word, and answer whatever comes next."""
    result = await _start(hass, entry)
    result = await _answer(hass, result, {"model": model}, devices)
    if answers:
        assert result["step_id"] == model
        result = await _answer(hass, result, answers, devices)
    return result


async def _answer(hass, result, answer, devices=None):
    """Answer a step, then wait for any work it starts.

    When it asks which devices to use, that's all of them unless `devices` says.
    """
    flows = hass.config_entries.subentries
    result = await flows.async_configure(result["flow_id"], answer)
    result = await _finish(hass, flows, result)
    if result.get("step_id") == "devices":
        assert _ticked(result) == _listed(result)
        answer = {"devices": _listed(result) if devices is None else devices}
        result = await flows.async_configure(result["flow_id"], answer)
        result = await _finish(hass, flows, result)
    return result


def _listed(result) -> list[str]:
    field = result["data_schema"].schema["devices"]
    return [option["value"] for option in field.config["options"]]


def _ticked(result) -> list[str]:
    fields = {str(key): key for key in result["data_schema"].schema}
    return fields["devices"].description["suggested_value"]


async def _pick(hass, result, option):
    assert option in result["menu_options"]
    return await _answer(hass, result, {"next_step_id": option})


async def _finish(hass, manager, result):
    """Wait for work, which may be over before it shows any progress."""
    while result["type"] in ("progress", "progress_done"):
        await asyncio.sleep(0.01)
        result = await manager.async_configure(result["flow_id"])
    return result


async def _cog(hass, entry, title=DOMDOMEGG):
    subentry = next(s for s in entry.subentries.values() if s.title == title)
    return await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)


async def _use(hass, entry, sureness):
    """Change the threshold with the cog."""
    return await _answer(hass, await _cog(hass, entry), {"sureness": sureness})


async def _settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


def _notes(result) -> str:
    return result["description_placeholders"]["notes"]


def _set_info(voice_pe, **changes) -> None:
    device = voice_pe.device
    for info in (device.entry.runtime_data.device_info, device.device_info):
        for name, value in changes.items():
            object.__setattr__(info, name, value)


async def test_setup_goes_straight_to_adding(hass, voice_pe) -> None:
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    kind, flow_id = result["next_flow"]
    assert kind == "config_subentries_flow"
    assert hass.config_entries.subentries.async_get(flow_id)["step_id"] == "user"


async def test_setup_without_any_devices(hass) -> None:
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(result["flow_id"], {})
    assert "next_flow" not in result
    result = await _start(hass, result["result"])
    assert result["reason"] == "no_satellites"


async def test_the_list(hass, entry) -> None:
    result = await _start(hass, entry)
    fields = {str(key): value for key, value in result["data_schema"].schema.items()}
    assert list(fields) == ["model"]
    assert [option["label"] for option in fields["model"].config["options"]] == [
        "Okay Nabu (default)",
        "Okay Nabu (improved by domdomegg)",
        "Alexa",
        "Okay Computer (experimental)",
        "Hey Jarvis",
        "Hey Mycroft",
        "Hey Home Assistant (experimental)",
        "Choo Choo Homie (experimental)",
        "Hey Peppa Pig (experimental)",
        "link",
        "upload",
    ]


@pytest.mark.parametrize("preset", PRESETS.values(), ids=PRESETS)
async def test_every_preset(hass, entry, voice_pe, preset) -> None:
    result = await _add(hass, entry, preset["id"])
    assert (result.get("description") or result["reason"]) == "ready"
    assert hass.states.get(SELECT).state == preset["name"]
    assert result["title"] == preset["name"]
    if preset["built_in"]:
        assert (voice_pe.active, _installed(hass)) == ([preset["id"]], set())


async def test_built_in_needs_nothing(hass, entry, voice_pe, aioclient_mock) -> None:
    """No download and no firmware, even on firmware that can't load any."""
    aioclient_mock.clear_requests()
    voice_pe.can_download = False
    result = await _add(hass, entry, "hey_jarvis")
    assert (result["type"], result["description"]) == ("create_entry", "ready")
    assert (result["title"], result["data"]) == (
        "Hey Jarvis",
        {"built_in": "Hey Jarvis"},
    )
    assert voice_pe.active == ["hey_jarvis"]


async def test_built_in_is_listed_once(hass, entry, voice_pe) -> None:
    await _add(hass, entry, "hey_jarvis")
    await _settle(hass)
    assert not entry.runtime_data.pending
    result = await _add(hass, entry, "hey_jarvis")
    assert (result["type"], result["reason"]) == ("abort", "ready")
    assert [s.title for s in entry.subentries.values()] == ["Hey Jarvis"]

    # Its cog only has links. Deleting it moves devices off it
    result = await _cog(hass, entry, "Hey Jarvis")
    assert (result["type"], result["reason"]) == ("abort", "built_in")
    assert "): Hey Jarvis" in result["description_placeholders"]["devices"]
    subentry = next(iter(entry.subentries.values()))
    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]


# Which devices


@pytest.mark.parametrize("model", ["domdomegg_nabu", "hey_jarvis"])
async def test_only_the_ticked_ones(hass, office, entry, voice_pe, model) -> None:
    result = await _add(hass, entry, model, devices=[OFFICE])
    assert result["description_placeholders"]["ready"] == "Office"
    assert _notes(result) == ""
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    assert office.active != ["okay_nabu"]


@pytest.mark.parametrize("model", ["domdomegg_nabu", "hey_jarvis"])
async def test_just_the_library(hass, entry, voice_pe, firmware, model) -> None:
    """No device ticked: nothing to switch, and no firmware question."""
    voice_pe.can_download = False
    result = await _add(hass, entry, model, devices=[])
    assert (result["type"], result["description"]) == ("create_entry", "added")
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    assert len(entry.subentries) == 1


async def test_adding_it_again_for_other_devices(hass, office, entry, voice_pe) -> None:
    await _add(hass, entry, "hey_jarvis")
    await _settle(hass)
    await _add(hass, entry, devices=[SATELLITE])
    await _settle(hass)
    result = await _add(hass, entry, devices=[OFFICE])
    assert result["description_placeholders"]["ready"] == "Office"
    assert '**Kitchen** went back to "Hey Jarvis"' in _notes(result)
    await _settle(hass)
    assert (voice_pe.active, office.active) == (
        ["hey_jarvis"],
        ["custom_okay_nabu_improved_by_domdomegg"],
    )
    result = await _add(hass, entry, devices=[])
    assert result["reason"] == "added"
    assert '**Office** went back to "Hey Jarvis"' in _notes(result)
    assert len(entry.subentries) == 2


async def test_unticking_one_that_is_offline(hass, office, entry) -> None:
    """One that hasn't switched yet won't. One that has can't be told."""
    await office.device.mock_disconnect(True)
    await _add(hass, entry)
    await _settle(hass)
    assert _notes(await _add(hass, entry, devices=[SATELLITE])) == ""
    await office.device.mock_connect()
    await _settle(hass)
    assert office.active == ["okay_nabu"]

    await _add(hass, entry)
    await _settle(hass)
    await office.device.mock_disconnect(True)
    await _settle(hass)
    result = await _add(hass, entry, devices=[SATELLITE])
    assert "**Office** is offline, so it still uses it" in _notes(result)


async def test_nothing_to_go_back_to(hass, entry, voice_pe) -> None:
    """It says so, instead of picking one nobody chose."""
    await _add(hass, entry, "okay_nabu")
    await _settle(hass)
    result = await _add(hass, entry, "okay_nabu", devices=[])
    assert "still uses it" in _notes(result)
    assert voice_pe.active == ["okay_nabu"]


async def test_the_cog_links_to_each_device(hass, office, entry, voice_pe) -> None:
    office.can_download = False
    await _add(hass, entry, devices=[SATELLITE])
    await _settle(hass)
    await satellites.async_learn(hass, satellites.async_satellites(hass)[1])
    result = await _cog(hass, entry)
    assert [str(key) for key in result["data_schema"].schema] == ["sureness"]
    kitchen, other = result["description_placeholders"]["devices"].split("\n")
    page = f"/config/devices/device/{satellites.async_satellites(hass)[0].device_id}"
    assert kitchen == f"- [Kitchen]({page}): {DOMDOMEGG}"
    assert "): Okay Nabu (can't use this one yet" in other


async def test_threshold_only_touches_devices_using_it(
    hass, office, entry, voice_pe
) -> None:
    await _add(hass, entry, devices=[SATELLITE])
    await _settle(hass)
    assert (await _use(hass, entry, 80))["reason"] == "saved"  # it's the same
    result = await _use(hass, entry, 55)
    assert result["description_placeholders"]["ready"] == "Kitchen"
    assert _notes(result) == ""
    assert office.active == ["okay_nabu"]

    satellite = satellites.async_satellites(hass)[0]
    await satellites.async_select(hass, satellite, "Hey Jarvis")
    await _settle(hass)
    assert (await _use(hass, entry, 60))["reason"] == "saved"
    assert voice_pe.active == ["hey_jarvis"]


async def test_built_in_that_one_device_lacks(hass, office, entry, voice_pe) -> None:
    office.builtin = {"okay_nabu": "Okay Nabu"}
    await satellites.async_rescan(hass)
    result = await _add(hass, entry, "hey_jarvis")
    assert result["description_placeholders"]["ready"] == "Kitchen and Office"
    assert voice_pe.active == ["hey_jarvis"]
    assert office.active == ["custom_hey_jarvis"]


async def test_add_use_switch_back_and_delete(hass, entry, voice_pe) -> None:
    result = await _add(hass, entry)
    assert (result["type"], result["description"]) == ("create_entry", "ready")
    await _settle(hass)
    assert voice_pe.active == ["custom_okay_nabu_improved_by_domdomegg"]
    assert hass.states.get(SELECT).state == DOMDOMEGG
    ours = list(voice_pe.active)

    satellite = satellites.async_satellites(hass)[0]
    await satellites.async_select(hass, satellite, "Hey Jarvis")
    await _settle(hass)
    assert voice_pe.active == ["hey_jarvis"]  # a choice made by hand stays

    # Use it again from the library, then delete it while it's in use
    assert (await _add(hass, entry))["reason"] == "ready"
    assert voice_pe.active == ours
    subentry = next(iter(entry.subentries.values()))
    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await _settle(hass)
    assert voice_pe.active == ["hey_jarvis"]
    assert voice_pe.offered == {}
    assert _installed(hass) == set()


async def test_picking_the_same_one_again(
    hass, entry, voice_pe, aioclient_mock
) -> None:
    await _add(hass, entry)
    await _settle(hass)
    await _add(hass, entry, "hey_jarvis")
    aioclient_mock.clear_requests()  # it doesn't need downloading twice
    result = await _add(hass, entry)
    assert (result["type"], result["reason"]) == ("abort", "ready")
    await _settle(hass)
    assert hass.states.get(SELECT).state == DOMDOMEGG
    assert [e.title for e in entry.subentries.values()] == [DOMDOMEGG, "Hey Jarvis"]
    assert len(_installed(hass)) == 2


# Several devices


async def test_every_device_switches(hass, office, entry, voice_pe) -> None:
    satellite = satellites.async_satellites(hass)[1]
    await satellites.async_select(hass, satellite, "Hey Jarvis")
    await _settle(hass)
    result = await _add(hass, entry)
    assert result["description_placeholders"]["ready"] == "Kitchen and Office"
    assert _notes(result) == ""
    assert voice_pe.active == office.active == ["custom_okay_nabu_improved_by_domdomegg"]
    await _settle(hass)

    # Deleting it gives each device back its own
    subentry = next(iter(entry.subentries.values()))
    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await _settle(hass)
    assert (voice_pe.active, office.active) == (["okay_nabu"], ["hey_jarvis"])


@pytest.mark.parametrize("problem", ["model_is_broken", "crashes"])
async def test_one_device_fails(hass, office, entry, voice_pe, problem) -> None:
    setattr(office, problem, True)
    result = await _add(hass, entry)
    assert result["description"] == "ready"
    assert result["description_placeholders"]["ready"] == "Kitchen"
    assert "**Office** couldn't run" in _notes(result)
    await _settle(hass)
    assert voice_pe.active == ["custom_okay_nabu_improved_by_domdomegg"]
    assert office.active == ["okay_nabu"]  # and it isn't tried again


async def test_offline_device_catches_up(hass, office, entry, voice_pe) -> None:
    await office.device.mock_disconnect(True)
    await _settle(hass)
    result = await _add(hass, entry)
    assert "**Office** is offline" in _notes(result)
    assert office.active == ["okay_nabu"]
    await office.device.mock_connect()
    await _settle(hass)
    assert office.active == ["custom_okay_nabu_improved_by_domdomegg"]
    assert hass.states.get(OFFICE_SELECT).state == DOMDOMEGG

    # After that it's left alone, even when it comes back again
    await satellites.async_select(
        hass, satellites.async_satellites(hass)[1], "Hey Jarvis"
    )
    await _settle(hass)
    await office.device.mock_disconnect(True)
    await office.device.mock_connect()
    await _settle(hass)
    assert office.active == ["hey_jarvis"]


async def test_busy_device_catches_up(hass, office, entry) -> None:
    hass.states.async_set(OFFICE, "responding")
    result = await _add(hass, entry)
    assert "**Office** is busy" in _notes(result)
    await _settle(hass)
    assert office.active == ["okay_nabu"]
    hass.states.async_set(OFFICE, "idle")
    await _settle(hass)
    assert office.active == ["custom_okay_nabu_improved_by_domdomegg"]


async def test_state_survives_a_restart(hass, office, entry) -> None:
    await office.device.mock_disconnect(True)
    await _add(hass, entry)
    await _settle(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await office.device.mock_connect()
    await _settle(hass)
    assert office.active == ["custom_okay_nabu_improved_by_domdomegg"]


async def test_new_device_is_left_alone(hass, entry, voice_pe, add_office) -> None:
    """Nobody ticked it. The cog links to it, though."""
    await _add(hass, entry)
    await _settle(hass)
    office = await add_office()
    await _settle(hass)
    assert office.active == ["okay_nabu"]
    result = await _cog(hass, entry)
    assert "[Office](" in result["description_placeholders"]["devices"]


async def test_failing_goes_back_to_an_added_one(hass, entry, voice_pe) -> None:
    """Not just to a built-in one."""
    await _add(hass, entry, "alexa")
    await _settle(hass)
    voice_pe.model_is_broken = True
    voice_pe.broken_ids = {"custom_okay_nabu_improved_by_domdomegg"}
    result = await _add(hass, entry)
    assert result["reason"] == "not_used"
    await _settle(hass)
    assert voice_pe.active == ["custom_alexa"]
    assert entry.runtime_data.chosen == {SELECT: ["Alexa"]}


async def test_data_from_the_first_version(hass, voice_pe, hass_storage) -> None:
    """It only remembered what each device had before."""
    hass_storage[DOMAIN] = {
        "version": 1,
        "minor_version": 1,
        "key": DOMAIN,
        "data": {SELECT: "Hey Jarvis"},
    }
    data = await library.async_load(hass)
    assert data.previous == {SELECT: "Hey Jarvis"}
    assert (data.chosen, data.applied) == ({}, set())


async def test_data_from_the_second_version(hass, voice_pe, hass_storage) -> None:
    """Every device had the same one."""
    hass_storage[DOMAIN] = {
        "version": 2,
        "minor_version": 1,
        "key": DOMAIN,
        "data": {
            "previous": {SELECT: "Okay Nabu"},
            "chosen": ["Alexa"],
            "applied": [SELECT],
        },
    }
    data = await library.async_load(hass)
    assert data.previous == {SELECT: "Okay Nabu"}
    assert (data.chosen, data.applied) == ({SELECT: ["Alexa"]}, {SELECT})


# Adding one


async def test_failed_download_changes_nothing(
    hass, entry, voice_pe, aioclient_mock
) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(PRESETS["domdomegg_nabu"]["url"], status=404)
    result = await _add(hass, entry)
    assert (result["step_id"], result["errors"]) == (
        "user",
        {"base": "cannot_download"},
    )
    assert voice_pe.active == ["okay_nabu"]
    assert _installed(hass) == set()


async def test_preset_that_was_changed(hass, entry, voice_pe, aioclient_mock) -> None:
    """A tag can be moved, so the hashes have to match."""
    aioclient_mock.clear_requests()
    url = PRESETS["domdomegg_nabu"]["url"]
    settings = json.loads((FIXTURES / "domdomegg_nabu.json").read_bytes())
    settings["micro"]["probability_cutoff"] = 0.1
    aioclient_mock.get(url, json=settings)
    result = await _add(hass, entry)
    assert result["errors"] == {"base": "changed"}
    assert voice_pe.active == ["okay_nabu"]


async def test_upload(hass, entry, voice_pe, hass_client, tmp_path, alexa) -> None:
    """Through Home Assistant's own upload page."""
    assert await async_setup_component(hass, "file_upload", {})
    path = tmp_path / "okay-nabu.zip"
    settings = {**json.loads(alexa[0]), "wake_word": "Okay Nabu"}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("model/x.tflite", alexa[1])
        archive.writestr("model/x.json", json.dumps({**settings, "model": "x.tflite"}))
        archive.writestr("recordings/me.wav", b"PRIVATE" * 1000)
    client = await hass_client()
    with path.open("rb") as file:
        response = await client.post("/api/file_upload", data={"file": file})
    file_id = (await response.json())["file_id"]
    uploads = hass.data["file_upload"].file_dir(file_id)
    assert uploads.exists()

    result = await _add(hass, entry, "upload", file=file_id)
    assert result["description"] == "ready"
    assert result["title"] == "Okay Nabu (custom)"
    assert not uploads.exists()
    for installed in _folder(hass).iterdir():
        assert b"PRIVATE" not in installed.read_bytes()
    assert _installed(hass) == {"custom_okay_nabu.json", "custom_okay_nabu.tflite"}

    result = await _add(hass, entry, "upload", file=file_id)
    assert result["errors"] == {"base": "upload_again"}


async def _upload(hass, hass_client, path) -> str:
    assert await async_setup_component(hass, "file_upload", {})
    client = await hass_client()
    with path.open("rb") as file:
        response = await client.post("/api/file_upload", data={"file": file})
    return (await response.json())["file_id"]


@pytest.mark.parametrize("zipped", [False, True])
async def test_model_without_settings(
    hass, entry, voice_pe, hass_client, tmp_path, zipped
) -> None:
    """It asks for the wake word, and keeps the model while it does."""
    data = (FIXTURES / "domdomegg_nabu.tflite").read_bytes()
    path = tmp_path / "okay_nabu_real_v9b.tflite"
    path.write_bytes(data)
    if zipped:
        with zipfile.ZipFile(tmp_path / "x.zip", "w") as archive:
            archive.write(path, "model/okay_nabu_real_v9b.tflite")
        path = tmp_path / "x.zip"
    file_id = await _upload(hass, hass_client, path)
    result = await _add(hass, entry, "upload", file=file_id)
    assert result["step_id"] == "name"
    field = next(iter(result["data_schema"].schema))
    assert field.description["suggested_value"] == "Okay Nabu"
    for wrong in (" ", "x" * 61):
        result = await _answer(hass, result, {"wake_word": wrong})
        assert result["errors"] == {"wake_word": "bad_name"}
    result = await _answer(hass, result, {"wake_word": "Okay Nabu"})
    assert (result["title"], result["description"]) == ("Okay Nabu (custom)", "ready")
    assert "too often or not enough" in _notes(result)
    settings = json.loads((_folder(hass) / "custom_okay_nabu.json").read_text())
    assert settings["micro"] == {
        "probability_cutoff": 0.9,
        "feature_step_size": 10,
        "sliding_window_size": 5,
        "tensor_arena_size": 64000,
        "minimum_esphome_version": "2024.7.0",
    }


async def test_link_to_a_model(hass, entry, aioclient_mock, alexa) -> None:
    url = "https://raw.githubusercontent.com/a/b/main/hey-there.tflite"
    aioclient_mock.get(url, content=alexa[1])
    link = "https://github.com/a/b/blob/main/hey-there.tflite"
    result = await _add(hass, entry, "link", url=link)
    assert result["step_id"] == "name"
    result = await _answer(hass, result, {"wake_word": "Hey There"})
    assert (result["title"], result["description"]) == ("Hey There", "ready")


async def test_link(hass, entry, voice_pe, aioclient_mock, alexa) -> None:
    base = "https://raw.githubusercontent.com/a/b/main"
    aioclient_mock.get(f"{base}/hey.json", content=alexa[0])
    aioclient_mock.get(f"{base}/alexa.tflite", content=alexa[1])
    link = "https://github.com/a/b/blob/main/hey.json"
    result = await _add(hass, entry, "link", url=link)
    assert (result["title"], result["description"]) == ("Alexa", "ready")


async def test_the_models_own_cutoff_reaches_the_device(
    hass, entry, voice_pe, hass_client_no_auth
) -> None:
    """Also checks the download works when the folder is new."""
    await _add(hass, entry)
    offer = voice_pe.offers[0]
    client = await hass_client_no_auth()
    url = URL(offer.url).path
    manifest = await (await client.get(url)).json()
    assert manifest["micro"]["probability_cutoff"] == 0.8
    response = await client.get(url.rpartition("/")[0] + "/" + manifest["model"])
    assert response.status == 200
    data = await response.read()
    assert data == (FIXTURES / "domdomegg_nabu.tflite").read_bytes()
    assert hashlib.sha256(data).hexdigest() == offer.model_hash


async def test_other_files_are_left_alone(hass, entry, voice_pe, alexa) -> None:
    folder = _folder(hass)
    (folder / "custom_alexa.json").write_bytes(alexa[0])
    (folder / "custom_alexa.tflite").write_bytes(alexa[1])
    result = await _add(hass, entry, "alexa")
    assert (result["title"], result["data"]["model_id"]) == (
        "Alexa (2)",
        "custom_alexa_2",
    )
    await hass.async_block_till_done()
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _installed(hass) == {"custom_alexa.json", "custom_alexa.tflite"}
    assert voice_pe.active == ["okay_nabu"]


@pytest.mark.parametrize("problem", ["model_is_broken", "crashes"])
async def test_model_the_device_cannot_load(hass, entry, voice_pe, problem) -> None:
    setattr(voice_pe, problem, True)
    result = await _add(hass, entry)
    assert result["reason"] == "not_used"
    assert "**Kitchen** couldn't run" in _notes(result)
    await hass.async_block_till_done()
    assert voice_pe.active == ["okay_nabu"]
    assert not entry.subentries
    assert _installed(hass) == set()


async def test_home_assistant_cannot_rescan(hass, entry) -> None:
    with patch(
        "homeassistant.components.esphome.assist_satellite._get_custom_wake_words",
        new=lambda hass: {},
    ):
        result = await _add(hass, entry)
        await hass.async_block_till_done()
    assert result["description"] == "restart_needed"


async def test_says_when_double_checking_stops(hass, entry) -> None:
    with patch(
        "homeassistant.components.voice_support.async_verifies_wake_word",
        lambda _hass, wake_word: wake_word == "Okay Nabu",
    ):
        result = await _add(hass, entry)
    assert "can't double-check" in _notes(result)


# Firmware


@pytest.fixture
def firmware(hass, aioclient_mock):
    """Pretend our firmware is published, and note who it's sent to."""
    about = json.loads(FIRMWARE_PATH.read_text())
    aioclient_mock.get(about["url"], content=image())
    about["sha256"] = hashlib.sha256(image()).hexdigest()
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == FIRMWARE_PATH:
            return json.dumps(about)
        return real(self, *args, **kwargs)

    sent = []
    devices = {}

    async def send(host, data, progress):
        assert data == image()
        sent.append(host)
        if (device := devices.get(host)) is None:
            raise OtaError("the device has an update password")
        device.can_download = True  # it restarts with the new firmware
        _set_info(
            device,
            project_name=satellites.OUR_PROJECT,
            project_version="26.12.0-ww3",
        )
        for satellite in satellites.async_satellites(hass):
            await satellites.async_refresh(hass, satellite)

    send.sent, send.devices = sent, devices
    with (
        patch.object(Path, "read_text", read_text),
        patch.object(config_flow, "send_firmware", send),
    ):
        yield send


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.parametrize("version", ["24.11.2", "25.4.0", "26.9.0", "26.12.0"])
async def test_one_time_firmware(hass, entry, voice_pe, firmware, version) -> None:
    """With the real upload code, against a pretend device."""
    voice_pe.can_download = False
    _set_info(voice_pe, project_version=version)
    device = voice_pe.device.entry
    hass.config_entries.async_update_entry(
        device, data={**device.data, "host": "127.0.0.1"}
    )
    async with FakeOta(1 if version.startswith("24") else 2) as ota:

        async def send(host, data, progress):
            await send_firmware(host, data, progress, ota.port)
            firmware.devices[host] = voice_pe
            await firmware(host, data, progress)

        with patch.object(config_flow, "send_firmware", send):
            result = await _add(hass, entry)
            assert result["step_id"] == "firmware"
            assert ota.received is None  # nothing is sent until it's chosen
            result = await _pick(hass, result, "install_official")
    assert ota.received == image()
    assert result["description"] == "ready"
    assert "Go back to official firmware" in _notes(result)
    assert voice_pe.active == ["custom_okay_nabu_improved_by_domdomegg"]


async def test_firmware_for_several(hass, office, entry, voice_pe, firmware) -> None:
    """One question names them all. One failing doesn't stop the others."""
    voice_pe.can_download = office.can_download = False
    firmware.devices["test.local"] = voice_pe
    result = await _add(hass, entry)
    assert result["description_placeholders"]["devices"] == "Kitchen and Office"
    result = await _pick(hass, result, "install_official")
    assert firmware.sent == ["test.local", "office.local"]
    assert result["description_placeholders"]["ready"] == "Kitchen"
    assert "**Office** didn't get the new firmware" in _notes(result)
    assert (voice_pe.active, office.active) == (["custom_okay_nabu_improved_by_domdomegg"], ["okay_nabu"])


async def test_not_now(hass, office, entry, voice_pe, firmware) -> None:
    office.can_download = False
    result = await _add(hass, entry)
    assert result["description_placeholders"]["devices"] == "Office"
    result = await _pick(hass, result, "skip_official")
    assert firmware.sent == []
    assert result["description_placeholders"]["ready"] == "Kitchen"
    assert "**Office** needs new firmware" in _notes(result)

    # Nobody can use it yet, but it's in the library
    voice_pe.can_download = False
    result = await _add(hass, entry, "alexa")
    result = await _pick(hass, result, "skip_official")
    assert result["description"] == "added"
    await _settle(hass)
    assert "custom_alexa.json" in _installed(hass)


async def test_firmware_that_cannot_be_downloaded(
    hass, entry, voice_pe, aioclient_mock
) -> None:
    voice_pe.can_download = False
    about = json.loads(FIRMWARE_PATH.read_text())
    aioclient_mock.get(about["url"], status=404)
    result = await _pick(hass, await _add(hass, entry), "install_official")
    assert result["description"] == "added"
    assert "couldn't download the firmware" in _notes(result)
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    assert len(entry.subentries) == 1


async def test_closing_the_dialog_cleans_up(hass, entry, voice_pe) -> None:
    voice_pe.can_download = False
    result = await _add(hass, entry)
    assert result["step_id"] == "firmware"
    assert len(_installed(hass)) == 2
    hass.config_entries.subentries.async_abort(result["flow_id"])
    await _settle(hass)
    assert _installed(hass) == set()


RETAIL = {
    "name": "home-assistant-voice-0a1b2c",
    "mac_address": "02:00:00:0A:1B:2C",
    "model": "esp32-s3-devkitc-1",
}
CUSTOM = [
    {**RETAIL, "project_version": "26.11.0-my-own-build"},
    {**RETAIL, "project_version": "dev"},
    # What a device adopted by ESPHome Device Builder looks like
    {**RETAIL, "project_name": "", "project_version": ""},
    {**RETAIL, "project_name": "Someone.Else", "project_version": "1"},
    {**RETAIL, "project_name": satellites.OUR_PROJECT, "project_version": "mine"},
]


@pytest.mark.parametrize(
    "info",
    [
        {**RETAIL, "name": "ha-voice-8mb-0a1b2c"},
        {**RETAIL, "name": "ha-voice-8mb-0a1b2c", "project_version": "dev"},
        {**CUSTOM[2], "name": "ha-voice-8mb-0a1b2c"},
        {**CUSTOM[2], "name": "kitchen-speaker"},
        {**CUSTOM[2], "mac_address": "02:00:00:0A:1B:FF"},  # copied to another board
        {**CUSTOM[2], "model": "esp32-s3-box-3"},
        {**CUSTOM[2], "mac_address": ""},
    ],
)
async def test_devices_we_never_flash(hass, entry, voice_pe, firmware, info) -> None:
    voice_pe.can_download = False
    _set_info(voice_pe, **info)
    result = await _add(hass, entry)
    assert result["description"] == "waiting"  # it switches if they add the lines
    assert "can't be sure it's a Voice PE" in _notes(result)
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    assert firmware.sent == []


@pytest.mark.parametrize("info", CUSTOM)
async def test_custom_firmware_that_loads_models(
    hass, entry, voice_pe, firmware, info
) -> None:
    """It works like ours, and nothing ever offers to replace it."""
    _set_info(voice_pe, **info)
    result = await _add(hass, entry)
    assert (result["description"], _notes(result)) == ("ready", "")
    assert voice_pe.active == ["custom_okay_nabu_improved_by_domdomegg"]
    await _settle(hass)
    assert (await _start(hass, entry, "official_firmware"))[
        "reason"
    ] == "nothing_to_undo"
    options = await hass.config_entries.options.async_init(entry.entry_id)
    assert options["reason"] == "nothing_to_undo"
    assert await hass.config_entries.async_remove(entry.entry_id)
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    assert not ir.async_get(hass).issues
    assert firmware.sent == []


@pytest.mark.parametrize("info", CUSTOM)
async def test_custom_firmware_that_cannot(
    hass, entry, voice_pe, firmware, info
) -> None:
    voice_pe.can_download = False
    _set_info(voice_pe, **info)
    firmware.devices["test.local"] = voice_pe

    result = await _pick(hass, await _add(hass, entry), "replace")
    for answer in ({}, {"confirm": False}):  # it's off unless they tick it
        result = await _answer(hass, result, answer)
        assert result["errors"] == {"base": "confirm_first"}
    assert firmware.sent == []
    result = await _answer(hass, result, {"confirm": True})
    assert firmware.sent == ["test.local"]
    assert result["description"] == "ready"


async def test_keeping_custom_firmware(hass, office, entry, firmware) -> None:
    office.can_download = False
    _set_info(office, project_version="26.11.0-my-own-build")
    result = await _pick(hass, await _add(hass, entry), "keep")
    assert result["description_placeholders"]["ready"] == "Kitchen"
    assert "**Office** runs your own firmware" in _notes(result)
    assert "Add these lines" in _notes(result)
    await _settle(hass)
    assert (firmware.sent, office.active) == ([], ["okay_nabu"])

    # They add the lines, and it switches by itself
    office.can_download = True
    await office.restart()
    await _settle(hass)
    assert office.active == ["custom_okay_nabu_improved_by_domdomegg"]


async def test_restarting_is_shown(hass, entry, voice_pe, firmware) -> None:
    """After 100%, it says it's restarting instead of looking stuck."""
    voice_pe.can_download = False
    firmware.devices["test.local"] = voice_pe
    carry_on = asyncio.Event()
    wait = satellites.async_wait_for_option

    async def slow(*args):
        await carry_on.wait()
        return await wait(*args)

    flows = hass.config_entries.subentries
    result = await _add(hass, entry)
    with patch.object(satellites, "async_wait_for_option", slow):
        result = await flows.async_configure(
            result["flow_id"], {"next_step_id": "install_official"}
        )
        for _ in range(100):
            await asyncio.sleep(0.01)
            result = await flows.async_configure(result["flow_id"])
            if result["progress_action"] == "restart":
                break
        assert result["step_id"] == "install"
        assert result["progress_action"] == "restart"
        assert result["description_placeholders"] == {"device": "Kitchen"}
        carry_on.set()
        result = await _finish(hass, flows, result)
    assert result["description"] == "ready"


@pytest.mark.parametrize("devices", [[SATELLITE], [SATELLITE, OFFICE]])
async def test_the_page_never_asks_too_often(
    hass, office, entry, voice_pe, aioclient_mock, devices
) -> None:
    """The page asks for the next step at each update. Asking after the last is an error."""
    ours = {"project_name": satellites.OUR_PROJECT, "project_version": "26.12.0-ww3"}
    _set_info(voice_pe, **ours)
    _set_info(office, **ours)
    ota = {"path": "x.bin", "sha256": hashlib.sha256(image()).hexdigest()}
    manifest = {"version": "26.9.0", "builds": [{"ota": ota}]}
    aioclient_mock.get(f"{OFFICIAL}manifest.json", json=manifest)
    aioclient_mock.get(f"{OFFICIAL}x.bin", content=image())
    manager = hass.config_entries.subentries
    seen = []

    async def ask(event) -> None:
        try:
            result = await manager.async_configure(event.data["flow_id"])
        except UnknownFlow:
            seen.append("Invalid flow specified")
            return
        where = result.get("description_placeholders", {}).get("device")
        seen.append((result.get("progress_action") or result["reason"], where))

    async def send(host, data, progress) -> None:
        await asyncio.sleep(0.02)

    async def wait(*args) -> bool:
        await asyncio.sleep(0.02)
        return True

    hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, ask)
    result = await _start(hass, entry, "official_firmware")
    with (
        patch.object(config_flow, "send_firmware", send),
        patch.object(satellites, "async_wait_for_option", wait),
    ):
        await manager.async_configure(result["flow_id"], {"devices": devices})
        await asyncio.sleep(0.3)
        await _settle(hass)
    assert "Invalid flow specified" not in seen
    steps = [step for step, _ in itertools.groupby(seen)]
    names = ["Kitchen", "Office"][: len(devices)]
    expected = [step for n in names for step in (("restart", n), ("go_back", None))]
    assert steps == [*expected[:-1], ("restored", None)]


async def test_custom_is_never_part_of_the_other_question(
    hass, office, entry, voice_pe, firmware
) -> None:
    voice_pe.can_download = office.can_download = False
    _set_info(office, project_version="mine")
    firmware.devices["test.local"] = voice_pe
    result = await _add(hass, entry)
    assert result["description_placeholders"]["devices"] == "Kitchen"
    result = await _pick(hass, result, "install_official")
    assert result["step_id"] == "customised"
    assert result["description_placeholders"]["device"] == "Office"
    assert firmware.sent == []
    result = await _pick(hass, result, "keep")
    assert firmware.sent == ["test.local"]
    assert result["description_placeholders"]["ready"] == "Kitchen"


async def test_busy_devices_get_no_firmware(hass, entry, voice_pe, firmware) -> None:
    voice_pe.can_download = False
    hass.states.async_set(SATELLITE, "responding")
    result = await _add(hass, entry)
    assert "but it's busy" in _notes(result)
    assert firmware.sent == []


async def test_official_update_removes_support(hass, entry, voice_pe) -> None:
    """The device must not be left hearing nothing."""
    await _add(hass, entry)
    await _settle(hass)
    satellite = satellites.async_satellites(hass)[0]
    voice_pe.can_download = False
    await voice_pe.restart()
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    issue = f"lost_{satellite.device_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue)

    # It picks the wake word up again if the firmware comes back
    voice_pe.can_download = True
    await voice_pe.restart()
    await _settle(hass)
    assert voice_pe.active == ["custom_okay_nabu_improved_by_domdomegg"]
    assert not ir.async_get(hass).async_get_issue(DOMAIN, issue)


async def test_official_firmware_lists_what_it_cannot_load(
    hass, office, entry, voice_pe, firmware
) -> None:
    """Seen on a real one with 26.9.0: it was tried there and never offered ours."""
    office.can_download = False
    firmware.devices["office.local"] = office
    result = await _add(hass, entry)
    listed = hass.states.get(OFFICE_SELECT).attributes["options"]
    assert "Okay Nabu (improved by domdomegg)" in listed
    assert result["step_id"] == "firmware"
    assert result["description_placeholders"]["devices"] == "Office"
    result = await _pick(hass, result, "install_official")
    assert firmware.sent == ["office.local"]
    assert result["description_placeholders"]["ready"] == "Kitchen and Office"

    # The same when it's one that's already here
    office.can_download = False
    await office.restart()
    await _settle(hass)
    assert office.active == ["okay_nabu"]
    assert (await _add(hass, entry))["step_id"] == "firmware"


async def test_other_devices_are_believed(hass, entry, voice_pe) -> None:
    """Linux Voice Assistant may load a wake word without checking its hash."""
    voice_pe.can_download = False
    _set_info(voice_pe, manufacturer="Open Home Foundation", name="kitchen")
    satellite = satellites.async_satellites(hass)[0]
    await satellites.async_learn(hass, satellite)
    assert satellites.async_can_load(hass, satellite) is True


async def test_a_device_that_does_not_answer(hass, entry, voice_pe, firmware) -> None:
    """Never offer firmware on a guess."""
    voice_pe.can_download = False
    real = voice_pe.client.get_voice_assistant_configuration

    async def silent(timeout, external_wake_words=None):
        if timeout == satellites.PROBE_TIMEOUT:
            raise TimeoutError
        return await real(timeout, external_wake_words)

    voice_pe.client.get_voice_assistant_configuration = silent
    result = await _add(hass, entry)
    assert result["description"] == "added"
    print(_notes(result))
    await _settle(hass)
    assert (firmware.sent, voice_pe.active) == ([], ["okay_nabu"])


async def test_turning_it_off_by_hand(hass, entry, voice_pe) -> None:
    await _add(hass, entry)
    await _settle(hass)
    satellite = satellites.async_satellites(hass)[0]
    await satellites.async_select(hass, satellite, "no_wake_word")
    await _settle(hass)
    assert voice_pe.active == []


@pytest.mark.parametrize("route", ["button", "cog"])
async def test_go_back_to_official_firmware(
    hass, office, entry, voice_pe, aioclient_mock, route
) -> None:
    await _add(hass, entry)
    await _settle(hass)
    ours = {"project_name": satellites.OUR_PROJECT, "project_version": "26.12.0-ww3"}
    _set_info(voice_pe, **ours)
    _set_info(office, **ours)
    ota = {"path": "x.bin", "sha256": hashlib.sha256(image()).hexdigest()}
    manifest = {"version": "26.9.0", "builds": [{"ota": ota}]}
    aioclient_mock.get(f"{OFFICIAL}manifest.json", json=manifest)
    aioclient_mock.get(f"{OFFICIAL}x.bin", content=image())
    sent = []

    async def send(host, data, progress):
        assert voice_pe.active == office.active == ["okay_nabu"]  # switched first
        if host == "office.local":
            raise OtaError("lost the connection")
        sent.append(data)

    if route == "button":
        manager = hass.config_entries.subentries
        result = await _start(hass, entry, "official_firmware")
    else:
        manager = hass.config_entries.options
        result = await manager.async_init(entry.entry_id)
    overview = result["description_placeholders"]["firmware"]
    assert "**Kitchen:** ours (26.12.0-ww3)" in overview
    with patch.object(config_flow, "send_firmware", send):
        nothing = await manager.async_configure(result["flow_id"], {"devices": []})
        assert nothing["errors"] == {"base": "pick_one"}
        assert sent == []
        result = await manager.async_configure(
            result["flow_id"], {"devices": [SATELLITE, OFFICE]}
        )
        result = await _finish(hass, manager, result)
    assert result["reason"] == "restored"
    assert result["description_placeholders"]["devices"] == "Kitchen"
    assert "**Office**" in _notes(result)
    assert sent == [image()]


async def test_removing_the_app_first(hass, entry, voice_pe) -> None:
    """It says which devices still have our firmware, and how to change that."""
    await _add(hass, entry)
    await _settle(hass)
    _set_info(
        voice_pe, project_name=satellites.OUR_PROJECT, project_version="26.12.0-ww3"
    )
    assert await hass.config_entries.async_remove(entry.entry_id)
    await _settle(hass)
    assert voice_pe.active == ["okay_nabu"]
    message = hass.data["persistent_notification"]["wake_word_library_firmware"]
    assert "- Kitchen" in message["message"]
    assert OFFICIAL_INSTALLER_URL in message["message"]


# Sensitivity


async def test_sensitivity(hass, office, entry, voice_pe) -> None:
    """A device only reads the cutoff when it loads, so it has to load again."""
    await _add(hass, entry)
    await _settle(hass)
    path = _folder(hass) / "custom_okay_nabu_improved_by_domdomegg.json"
    histories = []
    for device in (voice_pe, office):
        histories.append(_record(device, path))
    result = await _use(hass, entry, 55)
    assert result["reason"] == "ready"
    wanted = [(["okay_nabu"], 0.55), (["custom_okay_nabu_improved_by_domdomegg"], 0.55)]
    assert histories == [wanted, wanted]

    # Its maker's choice is remembered, so picking the preset again finds it
    subentry = next(iter(entry.subentries.values()))
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    assert result["description_placeholders"]["original"] == "80"
    hass.config_entries.subentries.async_abort(result["flow_id"])
    assert (await _add(hass, entry))["reason"] == "ready"
    assert len(entry.subentries) == 1


def _record(device, path):
    history = []
    real = device.client.set_voice_assistant_configuration

    async def record(active_wake_words):
        cutoff = json.loads(path.read_text())["micro"]["probability_cutoff"]
        history.append((list(active_wake_words), cutoff))
        await real(active_wake_words)

    device.client.set_voice_assistant_configuration = record
    return history


async def test_same_model_with_other_settings(hass, entry, aioclient_mock, alexa):
    """It's a different wake word, not the one that's already there."""
    await _add(hass, entry, "alexa")
    await _settle(hass)
    settings = json.loads(alexa[0])
    settings["micro"]["probability_cutoff"] = 0.5
    aioclient_mock.get("https://example.com/alexa.json", json=settings)
    aioclient_mock.get("https://example.com/alexa.tflite", content=alexa[1])
    result = await _add(hass, entry, "link", url="https://example.com/alexa.json")
    assert result["title"] == "Alexa (2)"


# Wording


def test_every_reason_has_words() -> None:
    folder = PRESETS_PATH.parent
    strings = json.loads((folder / "strings.json").read_text())
    assert strings == json.loads((folder / "translations" / "en.json").read_text())
    words = strings["config_subentries"]["wake_word"]
    code = "".join(path.read_text() for path in folder.glob("*.py"))
    for key in re.findall(r'InvalidModel\(\s*"(\w+)"', code):
        assert key in words["error"]
    for key in re.findall(r'reason="(\w+)"', code) + ["install_failed"]:
        assert key in words["abort"] or key in strings["options"]["abort"]
    for key in ("ready", "waiting", "added"):
        assert key in words["create_entry"] and key in words["abort"]
    assert "not_used" in words["abort"]
    for key in re.findall(r"async_step_(\w+)", code):
        shown = {**words["step"], **strings["options"]["step"], **words["progress"]}
        silent = {"done", "keep", "install_official", "skip_official", "gone_back"}
        assert key in shown or key in silent or key == "go_back"
