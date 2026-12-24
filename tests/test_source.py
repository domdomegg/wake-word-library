"""Downloading from links. Nothing leaves this computer."""

import json

import pytest

from custom_components.wake_word_library.model import BareModel, InvalidModel
from custom_components.wake_word_library.source import download
from homeassistant.helpers.aiohttp_client import async_get_clientsession

RAW = "https://raw.githubusercontent.com/someone/hey-wren/abc123"
API = "https://api.github.com/repos/someone/hey-wren"


def _repo(mock, alexa, files, hacs=None, folder="custom_wake_words") -> None:
    mock.get(f"{API}/commits/HEAD", json={"sha": "abc123"})
    if hacs is None:
        mock.get(f"{RAW}/hacs.json", status=404)
    else:
        mock.get(f"{RAW}/hacs.json", json=hacs)
    listing = [{"type": "file", "name": name} for name in files]
    mock.get(f"{API}/contents/{folder}?ref=abc123", json=listing)
    base = f"{RAW}/{folder}/" if folder else f"{RAW}/"
    mock.get(f"{base}hey_wren.json", content=alexa[0])
    mock.get(f"{base}alexa.tflite", content=alexa[1])


async def _key(hass, link, *hashes) -> str:
    with pytest.raises(InvalidModel) as err:
        await download(async_get_clientsession(hass), link, *hashes)
    return err.value.key


@pytest.mark.parametrize("link", ["", "/", ".git"])
async def test_roadmap_repository(hass, aioclient_mock, alexa, link) -> None:
    """The layout planned for the Marketplace works unchanged."""
    _repo(aioclient_mock, alexa, ["hey_wren.json", "hey_wren.tflite"], {"name": "x"})
    found = await download(
        async_get_clientsession(hass), f"https://github.com/someone/hey-wren{link}"
    )
    assert found.wake_word == "Alexa"


async def test_repository_content_in_root(hass, aioclient_mock, alexa) -> None:
    files = ["hacs.json", "hey_wren.json", "hey_wren.tflite", "README.md"]
    _repo(aioclient_mock, alexa, files, {"content_in_root": True}, "")
    session = async_get_clientsession(hass)
    assert await download(session, "https://github.com/someone/hey-wren")


@pytest.mark.parametrize(
    "files", [[], ["a.json"], ["a.json", "a.tflite", "b.json", "b.tflite"]]
)
async def test_repository_without_one_wake_word(
    hass, aioclient_mock, alexa, files
) -> None:
    _repo(aioclient_mock, alexa, files)
    link = "https://github.com/someone/hey-wren"
    assert await _key(hass, link) == "no_wake_word_in_repository"


async def test_file_page_link(hass, aioclient_mock, alexa) -> None:
    base = "https://raw.githubusercontent.com/a/b/main/models"
    aioclient_mock.get(f"{base}/alexa.json", content=alexa[0])
    aioclient_mock.get(f"{base}/alexa.tflite", content=alexa[1])
    link = "https://github.com/a/b/blob/main/models/alexa.json"
    assert await download(async_get_clientsession(hass), link)


async def test_model_links(hass, aioclient_mock, alexa) -> None:
    """A model without settings still works. The user is asked for the rest."""
    base = "https://raw.githubusercontent.com/a/b/main"
    aioclient_mock.get(f"{base}/hey_wren_v2.tflite", content=alexa[1])
    aioclient_mock.get(f"{base}/page.tflite", content=b"<html>" * 100)
    session = async_get_clientsession(hass)
    bare = BareModel(alexa[1], "Hey Wren")
    link = "https://github.com/a/b/blob/main/hey_wren_v2.tflite"
    assert await download(session, link) == bare
    assert await _key(hass, f"{base}/page.tflite") == "not_tflite"

    _repo(aioclient_mock, alexa, ["alexa.tflite"])
    assert await download(session, "https://github.com/someone/hey-wren") == BareModel(
        alexa[1], "Alexa"
    )


async def test_refusals(hass, aioclient_mock, alexa) -> None:
    link = "https://example.com/alexa.json"
    assert await _key(hass, "http://example.com/alexa.json") == "not_https"
    assert await _key(hass, "file:///etc/passwd") == "not_https"

    aioclient_mock.get(link, status=404)
    assert await _key(hass, link) == "cannot_download"

    aioclient_mock.clear_requests()
    aioclient_mock.get(link, content=alexa[0])
    aioclient_mock.get("https://example.com/alexa.tflite", content=alexa[1])
    assert await _key(hass, link, "0" * 64) == "changed"
    assert await _key(hass, link, None, "0" * 64) == "changed"

    aioclient_mock.clear_requests()
    manifest = {**json.loads(alexa[0]), "model": "http://192.168.1.1/alexa.tflite"}
    aioclient_mock.get(link, json=manifest)
    assert await _key(hass, link) == "not_https"

    aioclient_mock.clear_requests()
    aioclient_mock.get(link, content=alexa[0])
    aioclient_mock.get("https://example.com/alexa.tflite", content=bytes(2**20 + 1))
    assert await _key(hass, link) == "too_big"
