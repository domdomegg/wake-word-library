"""Firmware this integration may install.

There are only two sources, and nothing a person pastes or uploads is one of
them. Our build is checked against a SHA-256 that ships with the integration,
and the official release against the one ESPHome publishes with it.
"""

from dataclasses import dataclass
import hashlib
import json

import aiohttp

from .model import InvalidModel
from .source import fetch

OFFICIAL = "https://firmware.esphome.io/home-assistant-voice-pe/home-assistant-voice/"
MAX_SIZE = 0x7C0000  # one app slot on a Voice PE
ESP32_S3 = 9


class FirmwareError(Exception):
    """The firmware is missing or fails its checks."""


@dataclass(frozen=True)
class Firmware:
    """Checked firmware, ready to send."""

    version: str
    data: bytes


def check_image(data: bytes, sha256: str) -> None:
    """Raise FirmwareError unless this is an intact ESP32-S3 app image."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise FirmwareError("the firmware doesn't match its published hash")
    if len(data) > MAX_SIZE or len(data) < 1024 or data[0] != 0xE9:
        raise FirmwareError("not an app image")
    if int.from_bytes(data[12:14], "little") != ESP32_S3 or data[23] != 1:
        raise FirmwareError("not for a Voice PE's chip")
    if hashlib.sha256(data[:-32]).digest() != data[-32:]:
        raise FirmwareError("the image's own hash is wrong")


async def fetch_ours(session: aiohttp.ClientSession, about: str) -> Firmware:
    """Download the build firmware.json describes, and check it."""
    build = json.loads(about)
    try:
        data = await fetch(session, build["url"], MAX_SIZE)
    except InvalidModel as err:
        raise FirmwareError(f"couldn't download the firmware: {err}") from err
    check_image(data, build["sha256"])
    return Firmware(build["version"], data)


async def fetch_official(session: aiohttp.ClientSession) -> Firmware:
    """Download the current official release and check it."""
    try:
        manifest = json.loads(await fetch(session, f"{OFFICIAL}manifest.json", 262144))
        ota = manifest["builds"][0]["ota"]
        data = await fetch(session, f"{OFFICIAL}{ota['path']}", MAX_SIZE)
        check_image(data, ota["sha256"])
        return Firmware(manifest["version"], data)
    except (InvalidModel, KeyError, IndexError, ValueError) as err:
        raise FirmwareError(f"couldn't get the official firmware: {err}") from err
