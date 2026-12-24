"""The wake words this integration has put in custom_wake_words."""

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, WAKE_WORDS_DIR
from .model import WakeWordModel, slugify_id


class LibraryStore(Store[dict[str, Any]]):
    """Where LibraryData is saved."""

    @override
    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Version 1 only held `previous`. Version 2 had one choice for everything."""
        if old_major_version == 1:
            return {"previous": old_data, "chosen": {}, "applied": []}
        names = old_data["chosen"]
        chosen = {select: names for select in old_data["applied"]} if names else {}
        return {**old_data, "chosen": chosen}


@dataclass
class LibraryData:
    """State kept while the integration runs."""

    store: LibraryStore
    # What each dropdown was set to before this integration changed it
    previous: dict[str, str]
    # The wake word picked here for each dropdown. A second name is for when it
    # doesn't have the first one built in
    chosen: dict[str, list[str]]
    # Dropdowns that have had their turn. They're left alone after that, so
    # anyone can still give one device a different wake word
    applied: set[str]
    # IDs and built-in names belonging to a flow that hasn't finished
    pending: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def async_save(self) -> None:
        """Save what has to survive a restart."""
        await self.store.async_save(
            {
                "previous": dict(self.previous),
                "chosen": dict(self.chosen),
                "applied": sorted(self.applied),
            }
        )


type LibraryConfigEntry = ConfigEntry[LibraryData]


async def async_load(hass: HomeAssistant) -> LibraryData:
    """Load the saved state, or start afresh."""
    store = LibraryStore(hass, 3, DOMAIN)
    saved = await store.async_load() or {}
    return LibraryData(
        store,
        saved.get("previous", {}),
        saved.get("chosen", {}),
        set(saved.get("applied", [])),
    )


def folder(hass: HomeAssistant) -> Path:
    """Return the folder Home Assistant offers to satellites."""
    return Path(hass.config.path(WAKE_WORDS_DIR))


def install(directory: Path, model: WakeWordModel, name: str, source: str) -> str:
    """Write a model and its manifest, and return its ID."""
    directory.mkdir(exist_ok=True)
    taken = {path.stem for path in directory.iterdir()}
    model_id = slugify_id(model.wake_word, taken)
    file_name = f"{model_id}.tflite"
    # The manifest goes last: Home Assistant looks for that one
    (directory / file_name).write_bytes(model.data)
    (directory / f"{model_id}.json").write_text(
        json.dumps(model.manifest(name, file_name, source), indent=2),
        encoding="utf-8",
    )
    return model_id


def installed(directory: Path) -> dict[str, str]:
    """Return the ID and name of each wake word this integration installed."""
    found = {}
    for path in directory.glob("custom_*.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if isinstance(manifest, dict) and DOMAIN in manifest:
            found[path.stem] = manifest["wake_word"]
    return found


def find(directory: Path, model: WakeWordModel) -> str | None:
    """Return the ID of a model that's already installed, or None.

    The same model with other settings counts as a different one.
    """
    for model_id in installed(directory):
        manifest = json.loads((directory / f"{model_id}.json").read_text("utf-8"))
        ours, micro = manifest[DOMAIN], manifest["micro"]
        if (
            ours["sha256"] == model.sha256
            and ours.get("cutoff", micro["probability_cutoff"]) == model.cutoff
            and micro["sliding_window_size"] == model.window
        ):
            return model_id
    return None


def find_source(directory: Path, source: str) -> str | None:
    """Return the ID of a wake word that came from this link, or None."""
    for model_id in installed(directory):
        manifest = json.loads((directory / f"{model_id}.json").read_text("utf-8"))
        if manifest[DOMAIN]["source"] == source:
            return model_id
    return None


def cutoffs(directory: Path, model_id: str) -> tuple[float, float]:
    """Return a wake word's cutoff, and the one its maker chose."""
    manifest = json.loads((directory / f"{model_id}.json").read_text("utf-8"))
    current = manifest["micro"]["probability_cutoff"]
    return current, manifest[DOMAIN].get("cutoff", current)


def set_cutoff(directory: Path, model_id: str, cutoff: float) -> None:
    """Change how sure the device has to be. It reads this when it loads."""
    path = directory / f"{model_id}.json"
    manifest = json.loads(path.read_text("utf-8"))
    micro = manifest["micro"]
    manifest[DOMAIN].setdefault("cutoff", micro["probability_cutoff"])
    micro["probability_cutoff"] = cutoff
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def names(directory: Path) -> set[str]:
    """Return every name in the folder, whoever put it there."""
    found = set()
    for path in directory.glob("*.json"):
        try:
            found.add(json.loads(path.read_text(encoding="utf-8"))["wake_word"])
        except OSError, ValueError, KeyError, TypeError:
            continue
    return found


def remove(directory: Path, model_id: str) -> None:
    """Delete a wake word, if this integration installed it."""
    if model_id not in installed(directory):
        return
    for suffix in (".json", ".tflite"):
        (directory / f"{model_id}{suffix}").unlink(missing_ok=True)
