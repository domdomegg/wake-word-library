"""Wake word library: add wake words to Home Assistant's voice satellites."""

from functools import partial

from aiohttp.web import StaticResource

from homeassistant.components import persistent_notification
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from . import library, satellites
from .const import DOMAIN, OFFICIAL_INSTALLER_URL, WAKE_WORDS_URL
from .library import LibraryConfigEntry
from .switching import async_remove_unused, async_watch


async def async_setup_entry(hass: HomeAssistant, entry: LibraryConfigEntry) -> bool:
    """Set up the library."""
    await _async_serve_folder(hass)
    entry.runtime_data = await library.async_load(hass)
    await async_remove_deleted(hass, entry)
    entry.async_on_unload(entry.add_update_listener(async_remove_deleted))
    entry.async_on_unload(async_watch(hass, entry))
    return True


async def _async_serve_folder(hass: HomeAssistant) -> None:
    """Make sure satellites can download from custom_wake_words.

    Home Assistant only serves the folder if it existed at startup. Without this,
    the first wake word anyone adds would be a 404 until they restarted.
    """
    directory = library.folder(hass)
    await hass.async_add_executor_job(partial(directory.mkdir, exist_ok=True))
    served = any(
        isinstance(resource, StaticResource) and resource.canonical == WAKE_WORDS_URL
        for resource in hass.http.app.router.resources()
    )
    if not served:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(WAKE_WORDS_URL, str(directory))]
        )


async def async_unload_entry(hass: HomeAssistant, entry: LibraryConfigEntry) -> bool:
    """Unload the library. Its wake words keep working."""
    return True


async def async_remove_entry(hass: HomeAssistant, entry: LibraryConfigEntry) -> None:
    """Put every satellite back and delete the files.

    Home Assistant can't warn before this, so say afterwards if any device still
    has our firmware.
    """
    data = await library.async_load(hass)
    await async_remove_unused(hass, data, set())
    await data.store.async_remove()
    if devices := satellites.async_with_our_firmware(hass):
        names = "\n".join(f"- {satellite.name}" for satellite in devices)
        persistent_notification.async_create(
            hass,
            "These still have the firmware Wake word library installed:\n\n"
            f"{names}\n\n"
            "Their built-in wake words still work. To put the official firmware back,"
            " add Wake word library again and select **Go back to official"
            " firmware**. Or connect them to a computer by USB and use the"
            f" [official installer]({OFFICIAL_INSTALLER_URL}).",
            "Your Voice PE still has unofficial firmware",
            f"{DOMAIN}_firmware",
        )


async def async_remove_deleted(hass: HomeAssistant, entry: LibraryConfigEntry) -> None:
    """Delete the files of wake words the user has deleted."""
    data = entry.runtime_data
    keep = {
        subentry.data.get("model_id") or subentry.data["built_in"]
        for subentry in entry.subentries.values()
    }
    await async_remove_unused(hass, data, keep | data.pending)
