"""Everything that touches Home Assistant's ESPHome voice satellites.

Home Assistant has no public way to rescan custom_wake_words without a restart
(core PR 177676 would have added one), so `async_rescan` relies on internals of
2026.12. If they change, it reports False and the user is asked to restart.
"""

import asyncio
from dataclasses import dataclass
import logging
import re
from typing import Any

from aioesphomeapi import APIConnectionError, VoiceAssistantExternalWakeWord

from homeassistant.components.assist_satellite import DOMAIN as ASSIST_SATELLITE_DOMAIN
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID, CONF_HOST, STATE_UNAVAILABLE
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .const import NO_WAKE_WORD

_LOGGER = logging.getLogger(__name__)
ESPHOME = "esphome"
OFFICIAL_PROJECT = "Nabu Casa.Home Assistant Voice PE"
OUR_PROJECT = "Community.Voice PE with downloadable wake words"
VOICE_PE_NAME = r"home-assistant-voice-[0-9a-f]{6}"
VOICE_PE_BOARD = "esp32-s3-devkitc-1"
SETTLE_SECONDS = 10
POLL_SECONDS = 3
MOVE_ATTEMPTS = 5
RECONNECT_TIMEOUT = 240
PROBE_TIMEOUT = 4
READY_TIMEOUT = 15
ESPHOME_MANUFACTURER = "Espressif"  # what its firmware says on every ESP32
CAN_LOAD = "wake_word_library_can_load"
# Has no hash, so firmware that can really load wake words won't accept it
PROBE = VoiceAssistantExternalWakeWord(
    id="wake_word_library_check",
    wake_word="Wake word library check",
    trained_languages=["en"],
    model_type="micro",
    model_size=0,
    model_hash="",
    url="",
)


@dataclass(frozen=True)
class Satellite:
    """An ESPHome voice satellite and its first wake word dropdown."""

    entity_id: str
    select_id: str
    entry_id: str
    device_id: str
    name: str


@callback
def async_satellites(hass: HomeAssistant) -> list[Satellite]:
    """Return every ESPHome satellite with a wake word dropdown."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    found = []
    for entity in registry.entities.values():
        if (
            entity.platform != ESPHOME
            or entity.domain != ASSIST_SATELLITE_DOMAIN
            or entity.config_entry_id is None
            or entity.device_id is None
            or (device := devices.async_get(entity.device_id)) is None
        ):
            continue
        for other in er.async_entries_for_device(registry, entity.device_id):
            if other.domain == SELECT_DOMAIN and other.unique_id.endswith("-wake_word"):
                found.append(
                    Satellite(
                        entity.entity_id,
                        other.entity_id,
                        entity.config_entry_id,
                        entity.device_id,
                        device.name_by_user or device.name or entity.entity_id,
                    )
                )
    return sorted(found, key=lambda satellite: satellite.name)


@callback
def async_options(hass: HomeAssistant, satellite: Satellite) -> list[str]:
    """Return the wake words the device says it can run."""
    if (state := hass.states.get(satellite.select_id)) is None:
        return []
    options = state.attributes.get(ATTR_OPTIONS, [])
    unusable = {NO_WAKE_WORD}
    if not async_can_load(hass, satellite):
        unusable |= async_downloadable(hass)
    return [option for option in options if option not in unusable]


@callback
def async_downloadable(hass: HomeAssistant) -> set[str]:
    """Return the wake words Home Assistant offers to its satellites."""
    try:
        from homeassistant.components.esphome import (  # noqa: PLC0415
            assist_satellite as esphome_satellite,
        )

        words = hass.data.get(esphome_satellite._DATA_WAKE_WORDS, {})  # noqa: SLF001
        return {word.wake_word for word in words.values()}
    except (ImportError, AttributeError) as err:
        _LOGGER.warning("Can't list wake words on this version: %r", err)
        return set()


@callback
def _device_info(hass: HomeAssistant, satellite: Satellite) -> Any:
    entry = hass.config_entries.async_get_entry(satellite.entry_id)
    return getattr(getattr(entry, "runtime_data", None), "device_info", None)


def _build(info: Any) -> tuple[str, ...]:
    """Identify one build of firmware on one device."""
    return (
        info.mac_address,
        info.project_name,
        info.project_version,
        info.esphome_version,
        info.compilation_time,
    )


@callback
def async_can_load(hass: HomeAssistant, satellite: Satellite) -> bool | None:
    """Whether a device can load new wake words, or None if we don't know yet.

    Its dropdown can't be trusted: ordinary ESPHome firmware lists every wake
    word Home Assistant offers, and then can't load any of them. Only ESPHome's
    own firmware is checked. Others, such as Linux Voice Assistant, are believed.
    """
    if (info := _device_info(hass, satellite)) is None:
        return None
    if info.manufacturer != ESPHOME_MANUFACTURER:
        return True
    return hass.data.get(CAN_LOAD, {}).get(_build(info))


async def async_learn(hass: HomeAssistant, satellite: Satellite) -> None:
    """Find out whether a device can load wake words, once for each build.

    Ordinary firmware repeats back whatever it's offered. Firmware that can load
    wake words turns down one without a hash. The real ones go along with it,
    because a device forgets any it's no longer offered.
    """
    entity = _entity(hass, satellite)
    if (
        async_can_load(hass, satellite) is not None
        or entity is None
        or not entity.available
        or (info := _device_info(hass, satellite)) is None
    ):
        return
    build = _build(info)
    try:
        from homeassistant.components.esphome.assist_satellite import (  # noqa: PLC0415
            async_get_custom_wake_words,
        )

        words = await async_get_custom_wake_words(hass)
        config = await entity.cli.get_voice_assistant_configuration(
            PROBE_TIMEOUT, external_wake_words=[*words.values(), PROBE]
        )
    except (ImportError, AttributeError, TimeoutError, APIConnectionError) as err:
        _LOGGER.warning("Can't tell what %s can load: %r", satellite.entity_id, err)
        return
    can_load = all(word.id != PROBE.id for word in config.available_wake_words)
    hass.data.setdefault(CAN_LOAD, {})[build] = can_load


@callback
def async_current(hass: HomeAssistant, satellite: Satellite) -> str | None:
    """Return the wake word the satellite listens for."""
    state = hass.states.get(satellite.select_id)
    return (
        state.state
        if state and state.state in state.attributes.get(ATTR_OPTIONS, [])
        else None
    )


async def async_rescan(hass: HomeAssistant) -> bool:
    """Make Home Assistant reread custom_wake_words and tell its satellites."""
    try:
        from homeassistant.components.esphome import (  # noqa: PLC0415
            assist_satellite as esphome_satellite,
        )

        # Dropping hass.data alone isn't enough: the function has its own cache
        esphome_satellite._get_custom_wake_words.cache_clear()  # noqa: SLF001
        hass.data.pop(esphome_satellite._DATA_WAKE_WORDS, None)  # noqa: SLF001
        await esphome_satellite.async_get_custom_wake_words(hass)
    except (ImportError, AttributeError) as err:
        _LOGGER.warning("Can't rescan wake words on this version: %r", err)
        return False
    results = await asyncio.gather(
        *(async_refresh(hass, satellite) for satellite in async_satellites(hass)),
        return_exceptions=True,  # one that drops off catches up when it's back
    )
    return False not in results


@callback
def _entity(hass: HomeAssistant, satellite: Satellite) -> Any:
    component = hass.data.get(ASSIST_SATELLITE_DOMAIN)
    return component.get_entity(satellite.entity_id) if component else None


async def async_refresh(hass: HomeAssistant, satellite: Satellite) -> bool:
    """Ask one satellite what it can run now. Skips ones that are offline."""
    entity = _entity(hass, satellite)
    if entity is None or not entity.available:
        return True
    if (update := getattr(entity, "_update_satellite_config", None)) is None:
        _LOGGER.warning("Can't refresh %s on this version", satellite.entity_id)
        return False
    await update()
    return True


async def async_select(hass: HomeAssistant, satellite: Satellite, option: str) -> None:
    """Pick a wake word the same way the dropdown does.

    Just after a device connects, its dropdown is there but Home Assistant drops
    what you pick, without an error. So wait until something is listening.
    """
    entry = hass.config_entries.async_get_entry(satellite.entry_id)
    data = getattr(entry, "runtime_data", None)
    for _ in range(READY_TIMEOUT * 10):
        if getattr(data, "assist_satellite_set_wake_words_callbacks", True):
            break
        await asyncio.sleep(0.1)
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: satellite.select_id, ATTR_OPTION: option},
        blocking=True,
    )


@callback
def async_online(hass: HomeAssistant, satellite: Satellite) -> bool:
    """Whether Home Assistant is connected to the device."""
    entity = _entity(hass, satellite)
    return entity is not None and entity.available


@callback
def async_idle(hass: HomeAssistant, satellite: Satellite) -> bool:
    """Whether nobody is talking to the device."""
    state = hass.states.get(satellite.entity_id)
    return state is not None and state.state == "idle"


async def async_move(hass: HomeAssistant, satellite: Satellite, option: str) -> bool:
    """Pick a built-in wake word, and wait until the device says it uses it."""
    await async_select(hass, satellite, option)
    for _ in range(MOVE_ATTEMPTS):
        await asyncio.sleep(POLL_SECONDS)
        if await _async_active(hass, satellite) == [option]:
            return True
    return False


async def async_switch(hass: HomeAssistant, satellite: Satellite, option: str) -> bool:
    """Pick a wake word, then check the device really loaded it.

    The dropdown can't be trusted here: it shows the new wake word straight
    away. So does the device, which only falls back once loading has failed.
    A model that crashes the device makes it drop its connection.
    """
    dropped = False

    @callback
    def _watch(event: Event[EventStateChangedData]) -> None:
        nonlocal dropped
        new = event.data["new_state"]
        if new is None or new.state == STATE_UNAVAILABLE:
            dropped = True

    stop = async_track_state_change_event(hass, satellite.entity_id, _watch)
    try:
        await async_select(hass, satellite, option)
        await asyncio.sleep(SETTLE_SECONDS)
        active = await _async_active(hass, satellite)
    finally:
        stop()
    return not dropped and option in active


async def _async_active(hass: HomeAssistant, satellite: Satellite) -> list[str]:
    """Return what the device says it listens for, or nothing if it's silent."""
    entity = _entity(hass, satellite)
    if entity is None or not entity.available:
        return []
    before = entity.async_get_configuration().active_wake_words
    try:
        await async_refresh(hass, satellite)
    except HomeAssistantError, APIConnectionError:
        return []
    config = entity.async_get_configuration()
    if config.active_wake_words is before:  # no answer, so nothing was updated
        return []
    return [
        word.wake_word
        for word in config.available_wake_words
        if word.id in config.active_wake_words
    ]


@callback
def async_double_checked(hass: HomeAssistant, wake_word: str | None) -> bool:
    """Whether the Voice support app double-checks this wake word."""
    try:
        from homeassistant.components import voice_support  # noqa: PLC0415
    except ImportError:
        return False
    return wake_word is not None and voice_support.async_verifies_wake_word(
        hass, wake_word
    )


async def async_wait_until_online(hass: HomeAssistant, satellite: Satellite) -> None:
    """Give a device that crashed time to come back."""
    await async_wait_for_option(hass, satellite, [])


async def async_wait_for_option(
    hass: HomeAssistant, satellite: Satellite, wanted: list[str]
) -> bool:
    """Wait for a restarting device to come back offering one of these wake words.

    With none given, any will do.
    """
    try:
        async with asyncio.timeout(RECONNECT_TIMEOUT):
            while True:
                await asyncio.sleep(POLL_SECONDS)
                await async_learn(hass, satellite)
                entity = _entity(hass, satellite)
                options = async_options(hass, satellite)
                if (
                    entity is not None
                    and entity.available
                    and (set(wanted).intersection(options) if wanted else options)
                ):
                    return True
    except TimeoutError:
        return False


@callback
def async_firmware_blocker(hass: HomeAssistant, satellite: Satellite) -> str | None:
    """Return what stands in the way of replacing this device's firmware, or None.

    "not_voice_pe" and "busy" are final. "customised" means someone's own
    firmware on a Voice PE, which is only replaced if they say so.
    """
    entry = hass.config_entries.async_get_entry(satellite.entry_id)
    info = _device_info(hass, satellite)
    if info is None or not entry or not entry.data.get(CONF_HOST):
        return "not_voice_pe"
    untouched = re.fullmatch(VOICE_PE_NAME, info.name) and (
        _is_ours(hass, satellite) or _is_official(info)
    )
    if not untouched and not _is_voice_pe(info):
        return "not_voice_pe"
    state = hass.states.get(satellite.entity_id)
    if state is None or state.state != "idle":
        return "busy"
    return None if untouched else "customised"


def _is_official(info: Any) -> bool:
    return (
        info.project_name == OFFICIAL_PROJECT
        and re.fullmatch(r"[0-9]+(\.[0-9]+)+", info.project_version) is not None
    )


def _is_voice_pe(info: Any) -> bool:
    """Whether customised firmware is certainly on a retail Voice PE.

    No firmware says which hardware it's on. But official firmware names each
    Voice PE after its own MAC address, and ESPHome Device Builder keeps that
    name. Early 8 MB units are called ha-voice-8mb, and a configuration copied
    to another board has the wrong MAC address. Anything renamed is left alone.
    """
    suffix = info.mac_address.replace(":", "").lower()[-6:]
    return (
        len(suffix) == 6
        and info.name == f"home-assistant-voice-{suffix}"
        and info.model == VOICE_PE_BOARD
    )


def _is_ours(hass: HomeAssistant, satellite: Satellite) -> bool:
    """Whether the device runs our build, exactly as we made it.

    Someone's own firmware may load wake words too. It works the same way, but
    it's never offered official firmware, which would wipe their changes.
    """
    info = _device_info(hass, satellite)
    return (
        info is not None
        and info.project_name == OUR_PROJECT
        and re.fullmatch(r"[0-9.]+-ww[0-9]+", info.project_version) is not None
    )


@callback
def async_with_our_firmware(hass: HomeAssistant) -> list[Satellite]:
    """Return the satellites running the build that can download wake words."""
    return [s for s in async_satellites(hass) if _is_ours(hass, s)]


@callback
def async_firmware(hass: HomeAssistant, satellite: Satellite) -> str:
    """Describe the firmware a device runs."""
    info = _device_info(hass, satellite)
    if info is None:
        return "not known, because it's offline"
    if _is_ours(hass, satellite):
        return f"ours ({info.project_version})"
    if _is_official(info):
        return f"official ({info.project_version})"
    return "custom"
