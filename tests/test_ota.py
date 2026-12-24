"""The Wi-Fi install, against a pretend device on this computer."""

import hashlib
import json
import re

import pytest

from custom_components.wake_word_library.const import FIRMWARE_PATH
from custom_components.wake_word_library.firmware import (
    FirmwareError,
    check_image,
    fetch_ours,
)
from custom_components.wake_word_library.ota import OtaError, send_firmware

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .fake_ota import FakeOta

pytestmark = pytest.mark.usefixtures("socket_enabled")


def image(chip: int = 9) -> bytes:
    """Build something shaped like an app image."""
    body = bytearray(20000)
    body[0], body[12], body[23] = 0xE9, chip, 1
    return bytes(body) + hashlib.sha256(body).digest()


@pytest.mark.parametrize("version", [1, 2])
async def test_upload(version) -> None:
    seen = []
    async with FakeOta(version) as device:
        await send_firmware("127.0.0.1", image(), seen.append, device.port)
    assert device.received == image()
    assert device.acknowledged
    assert seen == sorted(seen) and seen[-1] == 1


@pytest.mark.parametrize(
    ("options", "message", "unsure"),
    [
        ({"auth": True}, "password", False),
        ({"refuse_at": "size"}, "too big", False),
        ({"refuse_at": "end"}, "couldn't finish", False),
        ({"drop_after": 8192}, "lost the connection", False),
        ({"drop_after": 20032}, "lost the connection", True),
        ({"version": 9}, "unknown update version", False),
    ],
)
async def test_failures(options, message, unsure) -> None:
    async with FakeOta(**options) as device:
        with pytest.raises(OtaError, match=message) as err:
            await send_firmware("127.0.0.1", image(), port=device.port)
    assert err.value.unsure is unsure
    assert device.received is None


async def test_nobody_there() -> None:
    async with FakeOta() as device:
        port = device.port
    with pytest.raises(OtaError, match="couldn't connect"):
        await send_firmware("127.0.0.1", image(), port=port)


async def test_firmware_checks(hass, aioclient_mock) -> None:
    good = image()
    check_image(good, hashlib.sha256(good).hexdigest())
    with pytest.raises(FirmwareError, match="published hash"):
        check_image(good, "0" * 64)
    other = image(chip=0)
    with pytest.raises(FirmwareError, match="chip"):
        check_image(other, hashlib.sha256(other).hexdigest())
    torn = good[:-1] + b"x"
    with pytest.raises(FirmwareError, match="own hash"):
        check_image(torn, hashlib.sha256(torn).hexdigest())

    url = "https://example.com/a.bin"
    aioclient_mock.get(url, content=good)
    session = async_get_clientsession(hass)
    about = {
        "version": "1",
        "url": url,
        "sha256": hashlib.sha256(good).hexdigest(),
    }
    assert (await fetch_ours(session, json.dumps(about))).data == good
    with pytest.raises(FirmwareError, match="published hash"):
        await fetch_ours(session, json.dumps({**about, "sha256": "0" * 64}))
    with pytest.raises(FirmwareError, match="couldn't download"):
        await fetch_ours(session, json.dumps({**about, "url": "http://x/a.bin"}))


def test_firmware_files_agree() -> None:
    """The integration and the device's own updates must name the same build."""
    repository = FIRMWARE_PATH.parents[2]
    ours = json.loads(FIRMWARE_PATH.read_text())
    manifest = json.loads((repository / "firmware" / "manifest.json").read_text())
    build = manifest["builds"][0]
    assert re.fullmatch(r"[0-9a-f]{64}", ours["sha256"])
    assert ours["url"].startswith("https://")
    assert build["chipFamily"] == "ESP32-S3"
    assert build["ota"]["path"] == ours["url"]
    assert build["ota"]["sha256"] == ours["sha256"]
    assert manifest["version"] == ours["version"]
    assert (
        f"version: {ours['version']}\n"
        in (repository / "firmware" / "voice-pe.yaml").read_text()
    )
