"""Fixtures: a pretend Voice PE behind Home Assistant's real ESPHome integration."""

from collections.abc import Generator
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aioesphomeapi import APIClient, APIVersion, VoiceAssistantFeature
from aioesphomeapi.model import DeviceCapabilities
from aioesphomeapi.model import (
    VoiceAssistantConfigurationResponse,
    VoiceAssistantWakeWord,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.wake_word_library import satellites
from custom_components.wake_word_library.const import DOMAIN

pytest_plugins = ["tests.esphome_fixtures"]
FIXTURES = Path(__file__).parent / "fixtures"
SATELLITE = "assist_satellite.kitchen_assist_satellite"
SELECT = "select.kitchen_wake_word"
OFFICE = "assist_satellite.office_assist_satellite"
OFFICE_SELECT = "select.office_wake_word"


class FakeVoicePE:
    """Answers like a Voice PE. Never opens a connection."""

    def __init__(self, client: APIClient) -> None:
        self.client = client
        self.builtin = {
            "okay_nabu": "Okay Nabu",
            "hey_jarvis": "Hey Jarvis",
            "hey_mycroft": "Hey Mycroft",
        }
        self.active = ["okay_nabu"]
        self.device = None
        self._can_download = True
        self.model_is_broken = False
        self.broken_ids = set()  # all of them, if this is empty
        self.offered: dict[str, str] = {}
        client.get_voice_assistant_configuration = self.get
        client.set_voice_assistant_configuration = self.set
        self.crashes = False
        self.offers = []
        self._asked_since_set = 0

    @property
    def can_download(self) -> bool:
        return self._can_download

    @can_download.setter
    def can_download(self, value: bool) -> None:
        """Change its firmware, which Home Assistant sees as a new build."""
        self._can_download = value
        for info in (
            self.device.device_info,
            self.device.entry.runtime_data.device_info,
        ):
            object.__setattr__(info, "compilation_time", f"can download: {value}")

    async def restart(self) -> None:
        await self.device.mock_disconnect(True)
        await self.device.mock_connect()

    async def get(self, timeout, external_wake_words=None):
        # Ordinary firmware lists whatever it's offered, but can't load it.
        # Ours turns down any without a hash.
        listed = {
            w.id: w.wake_word
            for w in external_wake_words or []
            if w.model_hash or not self.can_download
        }
        self.offers = [w for w in external_wake_words or [] if w.model_hash]
        self.offered = {w.id: w.wake_word for w in self.offers}
        words = {**listed, **self.builtin}
        usable = words if self.can_download else self.builtin
        self._asked_since_set += 1
        broken = not self.broken_ids or self.broken_ids.intersection(self.active)
        if self.model_is_broken and broken and self._asked_since_set > 1:
            self.active = [i for i in self.active if i in self.builtin] or ["okay_nabu"]
        self.active = [i for i in self.active if i in usable]
        return VoiceAssistantConfigurationResponse(
            available_wake_words=[
                VoiceAssistantWakeWord(id=i, wake_word=w, trained_languages=["en"])
                for i, w in words.items()
            ],
            active_wake_words=list(self.active),
            max_active_wake_words=1,
        )

    async def set(self, active_wake_words):
        self.active = list(active_wake_words)
        self._asked_since_set = 0
        if self.crashes and any(i in self.offered for i in self.active):
            # A real device restarts, comes back, and says it's still loading
            await self.device.mock_disconnect(False)
            await self.device.mock_connect()


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations, tmp_path, hass) -> Generator[None]:
    """Use a throwaway config folder, and don't really wait."""
    hass.config.internal_url = "http://192.0.2.1:8123"
    path = hass.config.path
    (tmp_path / "tts").mkdir()

    def fake_path(*parts: str) -> str:
        if parts and parts[0] in ("custom_wake_words", "tts"):
            return str(tmp_path.joinpath(*parts))
        return path(*parts)

    with (
        patch.object(hass.config, "path", fake_path),
        patch.object(satellites, "SETTLE_SECONDS", 0.05),
        patch.object(satellites, "POLL_SECONDS", 0),
        patch.object(satellites, "RECONNECT_TIMEOUT", 2),
    ):
        yield


@pytest.fixture
def mock_tts_cache_dir(tmp_path) -> Path:
    return tmp_path


@pytest.fixture
def alexa() -> tuple[bytes, bytes]:
    return (
        (FIXTURES / "alexa.json").read_bytes(),
        (FIXTURES / "alexa.tflite").read_bytes(),
    )


@pytest.fixture
async def voice_pe(hass, mock_client, mock_esphome_device) -> FakeVoicePE:
    fake = FakeVoicePE(mock_client)
    fake.device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "name": "home-assistant-voice-0a1b2c",
            "friendly_name": "Kitchen",
            "manufacturer": "Espressif",
            "project_name": "Nabu Casa.Home Assistant Voice PE",
            "project_version": "26.9.0",
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE,
        },
    )
    await hass.async_block_till_done()
    return fake


@pytest.fixture
def add_office(hass, voice_pe, mock_client, mock_esphome_device):
    """Add a second one when called."""
    return partial(_add_office, hass, mock_client, mock_esphome_device)


@pytest.fixture
async def office(add_office) -> FakeVoicePE:
    return await add_office()


async def _add_office(hass, mock_client, mock_esphome_device) -> FakeVoicePE:
    client = Mock(spec=APIClient)
    for name in ("connect", "disconnect"):
        setattr(client, name, AsyncMock())
    client.subscribe_logs = Mock()
    client.device_capabilities_compat = AsyncMock(return_value=DeviceCapabilities())
    client.api_version = APIVersion(99, 99)
    client.address = "office.local"
    first = mock_client.side_effect

    def constructor(address, *args, **kwargs):
        return client if address == "office.local" else first(address, *args, **kwargs)

    mock_client.side_effect = constructor
    device = MockConfigEntry(
        domain="esphome",
        data={"host": "office.local", "port": 6053, "password": ""},
        options={"allow_service_calls": False},
    )
    device.add_to_hass(hass)
    fake = FakeVoicePE(client)
    fake.device = await mock_esphome_device(
        mock_client=client,
        entry=device,
        device_info={
            "name": "home-assistant-voice-0d0e0f",
            "friendly_name": "Office",
            "mac_address": "02:00:00:0D:0E:0F",
            "model": "esp32-s3-devkitc-1",
            "manufacturer": "Espressif",
            "project_name": "Nabu Casa.Home Assistant Voice PE",
            "project_version": "26.9.0",
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE,
        },
    )
    await hass.async_block_till_done()
    return fake


@pytest.fixture
async def entry(hass, voice_pe) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Wake word library")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry
