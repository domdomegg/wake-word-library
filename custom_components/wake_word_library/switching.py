"""Switch devices between wake words, without ever leaving one deaf."""

import asyncio
from collections.abc import Callable

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from . import library, satellites
from .const import DOMAIN, NO_WAKE_WORD
from .library import LibraryConfigEntry, LibraryData
from .satellites import Satellite

READY = "ready"
FAILED = "failed"
OFFLINE = "offline"
BUSY = "busy"
CANNOT = "cannot"  # its firmware doesn't offer the wake word


async def async_put_back(
    hass: HomeAssistant, satellite: Satellite, data: LibraryData, avoid: set[str]
) -> str | None:
    """Return a device to the wake word it had before, or any built-in one."""
    wanted = _fallback(hass, satellite, data, avoid)
    data.previous.pop(satellite.select_id, None)
    if wanted:
        await satellites.async_select(hass, satellite, wanted)
    return wanted


@callback
def async_uses(hass: HomeAssistant, data: LibraryData, satellite: Satellite) -> set[str]:
    """Return the wake word a device uses, or will once it can."""
    waiting = satellite.select_id not in data.applied
    if waiting and (names := data.chosen.get(satellite.select_id)):
        return set(names)
    if current := satellites.async_current(hass, satellite):
        return {current}
    if satellites.async_online(hass, satellite):
        return set()
    return set(data.chosen.get(satellite.select_id, []))


async def async_stop_using(
    hass: HomeAssistant, data: LibraryData, names: set[str], devices: list[Satellite]
) -> dict[Satellite, str | None]:
    """Move devices off a wake word. Says where each went, or None if it couldn't.

    A device always needs one to listen for. If there's nothing sensible to go
    back to, it stays as it is, rather than getting one nobody chose.
    """
    went = {}
    async with data.lock:
        for satellite in devices:
            previous = data.previous.get(satellite.select_id)
            options = satellites.async_options(hass, satellite)
            data.chosen.pop(satellite.select_id, None)
            if not satellites.async_online(hass, satellite):
                if satellite.select_id in data.applied:
                    went[satellite] = None  # it can't be told now
                continue
            if not names.intersection({satellites.async_current(hass, satellite)}):
                continue  # it was only waiting for it
            if not {previous, "Okay Nabu"}.difference(names).intersection(options):
                went[satellite] = None
                continue
            went[satellite] = await async_put_back(hass, satellite, data, names)
        await data.async_save()
    return went


def _fallback(
    hass: HomeAssistant, satellite: Satellite, data: LibraryData, avoid: set[str]
) -> str | None:
    options = [o for o in satellites.async_options(hass, satellite) if o not in avoid]
    for wanted in (data.previous.get(satellite.select_id), "Okay Nabu"):
        if wanted in options:
            return wanted
    return next(iter(options), None)


async def async_use(
    hass: HomeAssistant,
    data: LibraryData,
    names: list[str],
    devices: list[Satellite],
    reload: bool = False,
) -> dict[Satellite, str]:
    """Switch devices to a wake word, and say how each one went.

    `reload` makes devices already using it read its settings again.
    """
    async with data.lock:
        before = dict(data.chosen)
        for satellite in devices:
            data.chosen[satellite.select_id] = names
            data.applied.discard(satellite.select_id)
        results = await asyncio.gather(
            *(_async_use(hass, data, satellite, reload) for satellite in devices)
        )
        outcomes = dict(zip(devices, results, strict=True))
        for satellite, outcome in outcomes.items():
            if outcome == FAILED:  # it went back
                data.chosen.pop(satellite.select_id)
                if satellite.select_id in before:
                    data.chosen[satellite.select_id] = before[satellite.select_id]
        await data.async_save()
    return outcomes


def _name_for(
    hass: HomeAssistant, data: LibraryData, satellite: Satellite
) -> str | None:
    options = satellites.async_options(hass, satellite)
    names = data.chosen.get(satellite.select_id, [])
    return next((name for name in names if name in options), None)


async def _async_ours(hass: HomeAssistant) -> set[str]:
    folder = library.folder(hass)
    return set((await hass.async_add_executor_job(library.installed, folder)).values())


async def _async_use(
    hass: HomeAssistant, data: LibraryData, satellite: Satellite, reload: bool = False
) -> str:
    """Switch one device to the wake word chosen for it."""
    if not satellites.async_online(hass, satellite):
        return OFFLINE
    await satellites.async_learn(hass, satellite)
    if (name := _name_for(hass, data, satellite)) is None:
        return CANNOT
    if not satellites.async_idle(hass, satellite):
        return BUSY
    ours = await _async_ours(hass)
    before = satellites.async_current(hass, satellite)
    if before and before not in ours and before != name:
        data.previous[satellite.select_id] = before
    # Whatever happens next, it has had its turn: a model that crashes a device
    # mustn't be tried again and again
    data.applied.add(satellite.select_id)
    await data.async_save()
    moved = True
    if reload and before == name:
        other = _fallback(hass, satellite, data, ours)
        moved = other is not None and await satellites.async_move(
            hass, satellite, other
        )
    if moved and await satellites.async_switch(hass, satellite, name):
        ir.async_delete_issue(hass, DOMAIN, f"lost_{satellite.device_id}")
        return READY
    await satellites.async_wait_until_online(hass, satellite)
    if before != name and before in satellites.async_options(hass, satellite):
        await satellites.async_select(hass, satellite, before)
    else:
        await async_put_back(hass, satellite, data, ours | {name})
    return FAILED


async def async_remove_unused(
    hass: HomeAssistant, data: LibraryData, keep: set[str]
) -> None:
    """Delete our wake words except `keep`, first moving devices off them.

    `keep` has the IDs of files, and the names of built-in wake words.
    """
    directory = library.folder(hass)
    ours = await hass.async_add_executor_job(library.installed, directory)
    gone = {model_id: name for model_id, name in ours.items() if model_id not in keep}
    built_in = {
        name
        for names in data.chosen.values()
        for name in names
        if not set(names).intersection(ours.values()) and name not in keep
    }
    for satellite in satellites.async_satellites(hass):
        if built_in.intersection(data.chosen.get(satellite.select_id, [])):
            await async_stop_using(hass, data, built_in, [satellite])
    if not gone:
        return
    async with data.lock:
        data.chosen = {
            select_id: names
            for select_id, names in data.chosen.items()
            if not set(names).intersection(gone.values())
        }
        for satellite in satellites.async_satellites(hass):
            if satellites.async_current(hass, satellite) in gone.values():
                await async_put_back(hass, satellite, data, set(ours.values()))
        for model_id in gone:
            await hass.async_add_executor_job(library.remove, directory, model_id)
        await satellites.async_rescan(hass)
        await data.async_save()


@callback
def async_watch(hass: HomeAssistant, entry: LibraryConfigEntry) -> Callable[[], None]:
    """Look after devices as they come and go.

    One that was offline, busy, or couldn't load wake words gets the one chosen
    for it as soon as it can use it. One whose firmware stops loading wake words
    goes back to a built-in one: it remembers that those are off, so otherwise
    it would hear nothing.
    """
    data = entry.runtime_data

    @callback
    def _wants(event_data: EventStateChangedData) -> bool:
        return event_data["entity_id"].startswith(("select.", "assist_satellite."))

    @callback
    def _changed(event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        for satellite in satellites.async_satellites(hass):
            if entity_id in (satellite.entity_id, satellite.select_id):
                _look_after(satellite)

    @callback
    def _look_after(satellite: Satellite) -> None:
        if (
            (
                satellites.async_online(hass, satellite)
                and satellites.async_can_load(hass, satellite) is None
            )
            or _is_deaf(hass, data, satellite)
            or _is_due(hass, data, satellite)
        ):
            entry.async_create_background_task(
                hass,
                _async_look_after(hass, data, satellite),
                f"{DOMAIN}_{satellite.select_id}",
            )

    for satellite in satellites.async_satellites(hass):
        _look_after(satellite)
    return hass.bus.async_listen(EVENT_STATE_CHANGED, _changed, event_filter=_wants)


def _is_deaf(hass: HomeAssistant, data: LibraryData, satellite: Satellite) -> bool:
    """Whether a device we switched may have lost its wake word."""
    state = hass.states.get(satellite.select_id)
    return (
        state is not None
        and state.state == NO_WAKE_WORD
        and satellite.select_id in data.previous
        # Firmware can't take away a built-in one, so someone turned that off
        and bool(
            satellites.async_downloadable(hass).intersection(
                data.chosen.get(satellite.select_id, [])
            )
        )
        and bool(satellites.async_options(hass, satellite))
    )


def _is_due(hass: HomeAssistant, data: LibraryData, satellite: Satellite) -> bool:
    """Whether a device can now use the chosen wake word, and hasn't yet."""
    return (
        satellite.select_id not in data.applied
        and _name_for(hass, data, satellite) is not None
        and satellites.async_online(hass, satellite)
        and satellites.async_idle(hass, satellite)
    )


async def _async_look_after(
    hass: HomeAssistant, data: LibraryData, satellite: Satellite
) -> None:
    async with data.lock:  # things may have changed while waiting for it
        await satellites.async_learn(hass, satellite)
        if _is_deaf(hass, data, satellite):
            ours = await _async_ours(hass)
            if ours.intersection(satellites.async_options(hass, satellite)):
                return  # the user turned the wake word off
            back = await async_put_back(hass, satellite, data, set())
            data.applied.discard(satellite.select_id)
            if ours:
                _tell_about_lost(hass, satellite, back)
        elif _is_due(hass, data, satellite):
            await _async_use(hass, data, satellite)
        await data.async_save()


@callback
def _tell_about_lost(
    hass: HomeAssistant, satellite: Satellite, back: str | None
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"lost_{satellite.device_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="lost_wake_word",
        translation_placeholders={
            "device": satellite.name,
            "wake_word": back or "none",
        },
    )
