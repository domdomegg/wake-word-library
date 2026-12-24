"""Config flows: set up the library, use wake words, go back to official firmware."""

import asyncio
from collections.abc import Callable, Collection, Coroutine
import json
import logging
from pathlib import Path
from typing import Any, override

import voluptuous as vol

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    OptionsFlow,
    SubentryFlowContext,
    SubentryFlowResult,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowHandler, FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import async_remove_deleted, library, satellites
from .const import (
    DOMAIN,
    FIRMWARE_PATH,
    OWN_FIRMWARE_URL,
    PRESETS_PATH,
    SUBENTRY_FIRMWARE,
    SUBENTRY_WAKE_WORD,
)
from .firmware import Firmware, FirmwareError, fetch_official, fetch_ours
from .library import LibraryConfigEntry
from .model import (
    BareModel,
    InvalidModel,
    WakeWordModel,
    unique_name,
    upload_name,
    with_typical_settings,
)
from .ota import OtaError, send_firmware
from .satellites import Satellite
from .source import download
from .switching import (
    BUSY,
    FAILED,
    OFFLINE,
    READY,
    async_put_back,
    async_stop_using,
    async_use,
    async_uses,
)
from .upload import read_upload

_LOGGER = logging.getLogger(__name__)
UPLOAD = "upload"
LINK = "link"
GO_BACK = (
    "To undo the firmware, go to **Settings** > **Devices & services** > **Wake word"
    " library** and select **Go back to official firmware**."
)
ADJUST = (
    "If it wakes too often or not enough, select the cog next to it in Wake word"
    " library."
)
NOT_DOUBLE_CHECKED = (
    "The Voice support app can't double-check this wake word, so it may wake by"
    " mistake more often."
)


def _explain(err: InvalidModel) -> dict[str, str]:
    _LOGGER.info("Rejected a wake word: %s", err)
    return {"base": err.key}


def _join(devices: list[Satellite]) -> str:
    names = [satellite.name for satellite in devices]
    return " and ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


class LibraryConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the library itself. There is nothing to configure."""

    VERSION = 1

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm and create the entry."""
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(title="Wake word library", data={})

    @override
    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go straight on to adding the first wake word."""
        flow = await self.hass.config_entries.subentries.async_init(
            (result["result"].entry_id, SUBENTRY_WAKE_WORD),
            context=SubentryFlowContext(source=SOURCE_USER),
        )
        if flow["type"] is FlowResultType.FORM:
            result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, flow["flow_id"])
        return result

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: LibraryConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Each wake word is a subentry, so it gets its own add and delete.

        Going back to official firmware is here only because this gives it a
        labelled button. It never creates anything.
        """
        return {
            SUBENTRY_WAKE_WORD: WakeWordFlow,
            SUBENTRY_FIRMWARE: OfficialFirmwareFlow,
        }

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: LibraryConfigEntry) -> OptionsFlow:
        """Return the same flow as the button."""
        return OfficialFirmwareOptions()


class ProgressSteps(FlowHandler):
    """Work that takes a while, done behind a progress screen."""

    _task: asyncio.Task[None] | None = None
    _restarting: Satellite | None = None

    def _show_progress(
        self, step: str, work: Coroutine[Any, Any, None] | None, done: str, **words: str
    ) -> Any:
        """Start the work, wait for it, then go to the next step."""
        if self._task is None:
            assert work
            self._task = self.hass.async_create_task(work)
        elif work:
            work.close()
        if not self._task.done():
            return self.async_show_progress(
                step_id=step,
                progress_action="restart" if self._restarting else step,
                progress_task=self._task,
                description_placeholders={"device": self._restarting.name}
                if self._restarting
                else words,
            )
        task, self._task = self._task, None
        task.result()
        return self.async_show_progress_done(next_step_id=done)

    async def _install(
        self,
        devices: list[Satellite],
        firmware: Firmware,
        options: list[str],
        may_replace: Collection[Satellite] = (),
    ) -> dict[Satellite, str]:
        """Install on one device at a time. Returns what went wrong, if anything."""
        problems = {}
        for index, satellite in enumerate(devices):
            self._show_restarting(None)

            def progress(part: float, index: int = index) -> None:
                self.async_update_progress((index + part) / len(devices))

            try:
                await self._install_one(
                    satellite, firmware, options, progress, satellite in may_replace
                )
            except (OtaError, FirmwareError) as err:
                _LOGGER.warning("Firmware install on %s failed: %s", satellite, err)
                problems[satellite] = str(err)
        # No update here: the page gets one when this ends. Another would make it
        # ask for a step after the last one, and show an error.
        self._restarting = None
        return problems

    def _show_restarting(self, satellite: Satellite | None) -> None:
        """Swap the percentage for a spinner while a device restarts, or go back.

        Sending is the only part with a percentage. Without this, it would sit at
        100% until the device is ready.
        """
        if satellite != self._restarting:
            self._restarting = satellite
            self.async_notify_flow_changed()

    async def _install_one(
        self,
        satellite: Satellite,
        firmware: Firmware,
        options: list[str],
        progress: Callable[[float], None],
        may_replace: bool,
    ) -> None:
        """Send the firmware, and wait for the device to come back with it."""
        entry = self.hass.config_entries.async_get_entry(satellite.entry_id)
        blocker = satellites.async_firmware_blocker(self.hass, satellite)
        if not satellites.async_online(self.hass, satellite) or entry is None:
            raise FirmwareError("it went offline first, so nothing was sent")
        if blocker and not (blocker == "customised" and may_replace):
            raise FirmwareError("it was busy, so nothing was sent")
        await send_firmware(entry.data[CONF_HOST], firmware.data, progress)
        self._show_restarting(satellite)
        if await satellites.async_wait_for_option(self.hass, satellite, options):
            return
        problem = "it didn't come back ready within four minutes"
        if may_replace:
            problem += (
                ". It may need its Wi-Fi set up again, or Home Assistant may be asking"
                " you to confirm its encryption"
            )
        raise FirmwareError(problem)


class WakeWordFlow(ProgressSteps, ConfigSubentryFlow):
    """Pick a wake word and use it on every device."""

    def __init__(self) -> None:
        """Start with nothing chosen."""
        self._names: list[str] = []
        self._bare: BareModel | None = None
        self._source = ""
        self._sha256 = ""
        self._model_id = ""
        self._guessed = False
        self._is_new = False
        self._reload = False
        self._built_in = False
        self._devices: list[Satellite] = []
        self._stop: list[Satellite] = []
        self._went: dict[Satellite, str | None] = {}
        self._finished = False
        self._official: list[Satellite] = []
        self._custom: list[Satellite] = []
        self._replace: list[Satellite] = []
        self._to_install: list[Satellite] = []
        self._installed: list[Satellite] = []
        self._problems: dict[Satellite, str] = {}
        self._outcomes: dict[Satellite, str] = {}
        self._was_double_checked = False

    @property
    def _folder(self) -> Path:
        return library.folder(self.hass)

    # Choosing

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick a wake word."""
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        if not satellites.async_satellites(self.hass):
            return self.async_abort(reason="no_satellites")
        presets = json.loads(
            await self.hass.async_add_executor_job(PRESETS_PATH.read_text)
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input["model"] == UPLOAD:
                return await self.async_step_upload()
            if user_input["model"] == LINK:
                return await self.async_step_link()
            preset = next(p for p in presets if p["id"] == user_input["model"])
            try:
                return await self._use_preset(preset)
            except InvalidModel as err:
                errors = _explain(err)
        options = [SelectOptionDict(value=p["id"], label=p["label"]) for p in presets]
        options += [SelectOptionDict(value=v, label=v) for v in (LINK, UPLOAD)]
        schema = vol.Schema(
            {
                vol.Required("model"): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.LIST,
                        translation_key="model",
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def _use_preset(self, preset: dict[str, Any]) -> SubentryFlowResult:
        """Use the device's own copy if every device has one, or download it."""
        if preset["built_in"]:
            self._names = [preset["name"]]
            if all(
                preset["name"] in satellites.async_options(self.hass, satellite)
                for satellite in satellites.async_satellites(self.hass)
                if satellites.async_online(self.hass, satellite)
            ):
                return await self._use_built_in(preset["name"])
        if existing := await self.hass.async_add_executor_job(
            library.find_source, self._folder, preset["url"]
        ):
            return await self._use_existing(existing)
        model = await download(
            async_get_clientsession(self.hass),
            preset["url"],
            preset["manifest_sha256"],
            preset["model_sha256"],
        )
        assert isinstance(model, WakeWordModel)
        return await self._add(model, preset["name"], preset["url"])

    async def _use_built_in(self, name: str) -> SubentryFlowResult:
        """List a built-in one too, so everything that's been picked is there."""
        self._built_in = True
        self._is_new = all(
            subentry.data.get("built_in") != name
            for subentry in self._get_entry().subentries.values()
        )
        if self._is_new:
            self._model_id = name
            self._get_entry().runtime_data.pending.add(name)
        return await self.async_step_devices()

    async def async_step_link(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Take a link to a model, its settings or a repository."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._source = user_input["url"]
            try:
                return await self._take(
                    await download(async_get_clientsession(self.hass), self._source)
                )
            except InvalidModel as err:
                errors = _explain(err)
        schema = vol.Schema(
            {
                vol.Required("url"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.URL)
                )
            }
        )
        return self.async_show_form(
            step_id="link",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Take a zip or a model."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._source = UPLOAD
            try:
                return await self._take(
                    await self.hass.async_add_executor_job(
                        self._read_upload, user_input["file"]
                    )
                )
            except InvalidModel as err:
                errors = _explain(err)
        return self.async_show_form(
            step_id="upload",
            data_schema=vol.Schema(
                {
                    vol.Required("file"): FileSelector(
                        FileSelectorConfig(accept=".zip,.tflite")
                    )
                }
            ),
            errors=errors,
        )

    def _read_upload(self, file_id: str) -> WakeWordModel | BareModel:
        """Read the upload. Home Assistant deletes it straight afterwards."""
        try:
            with process_uploaded_file(self.hass, file_id) as path:
                return read_upload(path)
        except ValueError as err:
            raise InvalidModel("upload_again", str(err)) from err

    async def _take(self, model: WakeWordModel | BareModel) -> SubentryFlowResult:
        """Add a model, once we know what its wake word is."""
        if isinstance(model, BareModel):
            self._bare = model
            return await self.async_step_name()
        name = upload_name(model) if self._source == UPLOAD else model.wake_word
        return await self._add(model, name, self._source)

    async def async_step_name(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask for the wake word of a model that came without settings."""
        assert self._bare
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                return await self._take(
                    with_typical_settings(self._bare, user_input["wake_word"])
                )
            except InvalidModel as err:
                _explain(err)
                errors = {"wake_word": "bad_name"}
        return self.async_show_form(
            step_id="name",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("wake_word"): TextSelector()}),
                user_input or {"wake_word": self._bare.suggestion},
            ),
            errors=errors,
        )

    async def _add(
        self, model: WakeWordModel, name: str, source: str
    ) -> SubentryFlowResult:
        """Put a checked model in the library, unless it's there already."""
        if existing := await self.hass.async_add_executor_job(
            library.find, self._folder, model
        ):
            return await self._use_existing(existing)
        taken = await self.hass.async_add_executor_job(library.names, self._folder)
        for satellite in satellites.async_satellites(self.hass):
            taken |= set(satellites.async_options(self.hass, satellite))
        name = unique_name(name, taken)
        self._names = [*self._names, name]
        self._source = source
        self._sha256 = model.sha256
        self._guessed = model.guessed
        self._model_id = await self.hass.async_add_executor_job(
            library.install, self._folder, model, name, source
        )
        self._is_new = True
        self._get_entry().runtime_data.pending.add(self._model_id)
        if not await satellites.async_rescan(self.hass):
            return self._finish("restart_needed")
        return await self.async_step_devices()

    async def _use_existing(self, model_id: str) -> SubentryFlowResult:
        ours = await self.hass.async_add_executor_job(library.installed, self._folder)
        self._names = [*self._names, ours[model_id]]
        return await self.async_step_devices()

    @override
    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change how easily it wakes, and say where to choose it."""
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        picked = self._get_reconfigure_subentry().data
        if "built_in" in picked:
            self._names = [picked["built_in"]]
            return self.async_abort(
                reason="built_in",
                description_placeholders={
                    "wake_word": self._names[0],
                    "devices": self._pages(),
                },
            )
        model_id = picked["model_id"]
        ours = await self.hass.async_add_executor_job(library.installed, self._folder)
        if model_id not in ours:
            return self.async_abort(reason="files_gone")
        cutoff, original = await self.hass.async_add_executor_job(
            library.cutoffs, self._folder, model_id
        )
        self._names = [ours[model_id]]
        if user_input is not None:
            if user_input["sureness"] == round(cutoff * 100):
                return self.async_abort(reason="saved")
            await self.hass.async_add_executor_job(
                library.set_cutoff,
                self._folder,
                model_id,
                user_input["sureness"] / 100,
            )
            self._reload = True
            self._devices = [
                satellite
                for satellite in satellites.async_satellites(self.hass)
                if satellites.async_current(self.hass, satellite) in self._names
            ]
            if not self._devices:
                return self.async_abort(reason="saved")
            return await self.async_step_switch()
        slider = NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=100,
                step=1,
                unit_of_measurement="%",
                mode=NumberSelectorMode.SLIDER,
            )
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("sureness"): slider}),
                {"sureness": round(cutoff * 100)},
            ),
            description_placeholders={
                "wake_word": self._names[0],
                "original": str(round(original * 100)),
                "devices": self._pages(can_load=True),
            },
        )

    # Devices

    def _pages(self, can_load: bool = False) -> str:
        """Link to each device's page, where its wake word is chosen.

        `can_load` points out the ones that can't load wake words yet.
        """
        lines = []
        for satellite in satellites.async_satellites(self.hass):
            line = f"- [{satellite.name}](/config/devices/device/{satellite.device_id})"
            if current := satellites.async_current(self.hass, satellite):
                line += f": {current}"
            if can_load and satellites.async_can_load(self.hass, satellite) is False:
                line += " (can't use this one yet. To see why, add it again)"
            lines.append(line)
        return "\n".join(lines)

    def _devices_field(self) -> dict[Any, SelectSelector]:
        options = [
            SelectOptionDict(value=satellite.entity_id, label=satellite.name)
            for satellite in satellites.async_satellites(self.hass)
        ]
        config = SelectSelectorConfig(
            options=options, multiple=True, mode=SelectSelectorMode.LIST
        )
        return {vol.Required("devices"): SelectSelector(config)}

    def _using(self) -> list[str]:
        """Return the devices that use this wake word, or will once they can."""
        data = self._get_entry().runtime_data
        return [
            satellite.entity_id
            for satellite in satellites.async_satellites(self.hass)
            if async_uses(self.hass, data, satellite).intersection(self._names)
        ]

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """It's ready to go in the library. Now pick which devices use it."""
        if user_input is not None:
            return await self._take_devices(user_input["devices"])
        everything = [s.entity_id for s in satellites.async_satellites(self.hass)]
        return self.async_show_form(
            step_id="devices",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(self._devices_field()), {"devices": everything}
            ),
            description_placeholders={"wake_word": self._names[-1]},
        )

    async def _take_devices(self, ticked: list[str]) -> SubentryFlowResult:
        using = self._using()
        found = satellites.async_satellites(self.hass)
        self._devices = [s for s in found if s.entity_id in ticked]
        self._stop = [
            s for s in found if s.entity_id in using and s.entity_id not in ticked
        ]
        return await self._check_firmware()

    # Firmware

    async def _check_firmware(self) -> SubentryFlowResult:
        """Find the devices that can't load this wake word yet."""
        for satellite in self._devices:
            await satellites.async_learn(self.hass, satellite)
            if (
                not satellites.async_online(self.hass, satellite)
                or satellites.async_can_load(self.hass, satellite) is None
                or set(self._names).intersection(
                    satellites.async_options(self.hass, satellite)
                )
            ):
                continue
            blocker = satellites.async_firmware_blocker(self.hass, satellite)
            if blocker is None:
                self._official.append(satellite)
            elif blocker == "customised":
                self._custom.append(satellite)
        if self._official:
            return await self.async_step_firmware()
        return await self._next_custom()

    async def async_step_firmware(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer our firmware to every device on the official one."""
        return self.async_show_menu(
            step_id="firmware",
            menu_options=["install_official", "skip_official"],
            description_placeholders={"devices": _join(self._official)},
        )

    async def async_step_install_official(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Agree to the firmware."""
        self._to_install = list(self._official)
        return await self._next_custom()

    async def async_step_skip_official(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Leave those devices as they are."""
        return await self._next_custom()

    async def _next_custom(self) -> SubentryFlowResult:
        """Ask about each device with its owner's own firmware, one by one."""
        if self._custom:
            return await self.async_step_customised()
        if self._to_install:
            return await self.async_step_install()
        if self._devices:
            return await self.async_step_switch()
        await self._stop_using()
        return await self.async_step_done()

    async def async_step_customised(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Let someone with their own firmware choose what happens to it."""
        return self.async_show_menu(
            step_id="customised",
            menu_options=["keep", "replace"],
            description_placeholders={
                "device": self._custom[0].name,
                "help_url": OWN_FIRMWARE_URL,
            },
        )

    async def async_step_keep(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Leave their firmware alone."""
        self._custom.pop(0)
        return await self._next_custom()

    async def async_step_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Replace someone's own firmware, once they've ticked the warning."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input["confirm"] is True:
                satellite = self._custom.pop(0)
                self._replace.append(satellite)
                self._to_install.append(satellite)
                return await self._next_custom()
            errors = {"base": "confirm_first"}
        return self.async_show_form(
            step_id="replace",
            data_schema=vol.Schema(
                {vol.Required("confirm", default=False): BooleanSelector()}
            ),
            description_placeholders={"device": self._custom[0].name},
            errors=errors,
        )

    async def async_step_install(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Install our firmware on the devices that were agreed to."""
        return self._show_progress(
            "install",
            self._install_ours(),
            "switch",
            devices=_join(self._to_install),
        )

    async def _install_ours(self) -> None:
        about = await self.hass.async_add_executor_job(FIRMWARE_PATH.read_text)
        try:
            firmware = await fetch_ours(async_get_clientsession(self.hass), about)
        except FirmwareError as err:
            _LOGGER.warning("Can't get the firmware: %s", err)
            self._problems = dict.fromkeys(self._to_install, str(err))
            return
        self._problems = await self._install(
            self._to_install, firmware, self._names, self._replace
        )
        self._installed = [s for s in self._to_install if s not in self._problems]

    # Switching

    async def async_step_switch(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Use the wake word on every ticked device that can."""
        return self._show_progress(
            "switch", self._switch(), "done", wake_word=self._names[-1]
        )

    async def _stop_using(self) -> None:
        self._went = await async_stop_using(
            self.hass, self._get_entry().runtime_data, set(self._names), self._stop
        )

    async def _switch(self) -> None:
        await self._stop_using()
        self._was_double_checked = any(
            satellites.async_double_checked(
                self.hass, satellites.async_current(self.hass, satellite)
            )
            for satellite in self._devices
        )
        self._outcomes = await async_use(
            self.hass,
            self._get_entry().runtime_data,
            self._names,
            self._devices,
            self._reload,
        )

    async def async_step_done(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Say how it went, device by device."""
        ready = [s for s, outcome in self._outcomes.items() if outcome == READY]
        waiting = False
        notes = []
        for satellite, outcome in self._outcomes.items():
            if outcome == READY:
                continue
            note, will_switch = self._note(satellite, outcome)
            notes.append(f"- **{satellite.name}** {note}")
            waiting = waiting or will_switch
        for satellite, wake_word in self._went.items():
            if wake_word:
                note = f'went back to "{wake_word}".'
            elif not satellites.async_online(self.hass, satellite):
                note = "is offline, so it still uses it. Change it on its page when it's back."
            else:
                note = (
                    "still uses it, because it has nothing to go back to. Choose"
                    " another on its page."
                )
            notes.append(f"- **{satellite.name}** {note}")
        if self._installed:
            notes.append(f"\n{GO_BACK}")
        if ready and self._guessed:
            notes.append(f"\n{ADJUST}")
        if (
            ready
            and self._was_double_checked
            and not satellites.async_double_checked(self.hass, self._names[0])
        ):
            notes.append(f"\n{NOT_DOUBLE_CHECKED}")
        if ready:
            outcome = "ready"
        elif waiting:
            outcome = "waiting"
        elif FAILED in self._outcomes.values():
            outcome = "not_used"  # so it isn't kept, if it's new
        else:
            outcome = "added"
        return self._finish(outcome, _join(ready), "\n".join(notes))

    def _note(self, satellite: Satellite, outcome: str) -> tuple[str, bool]:
        """Say what a device needs, and whether it'll then switch by itself."""
        if problem := self._problems.get(satellite):
            return (
                f"didn't get the new firmware: {problem}. If it doesn't come back"
                " within a few minutes, unplug it and plug it in again.",
                False,
            )
        if outcome == OFFLINE:
            return "is offline. It switches when it's back, if it can.", True
        if outcome == BUSY:
            return "is busy. It switches when it's finished.", True
        if outcome == FAILED:
            return (
                "couldn't run this wake word, so it went back to the one it had.",
                False,
            )
        blocker = satellites.async_firmware_blocker(self.hass, satellite)
        if blocker is None:
            return (
                "needs new firmware first. To install it, add this wake word again.",
                False,
            )
        if blocker == "busy":
            return "needs new firmware first, but it's busy. Try again later.", False
        if blocker == "customised":
            return (
                "runs your own firmware, which can't load wake words yet. [Add these"
                f" lines to it]({OWN_FIRMWARE_URL}), and it switches by itself.",
                True,
            )
        return (
            "can't load new wake words, and we can't be sure it's a Voice PE, so we"
            " won't change its firmware. If it runs your own ESPHome firmware, [add"
            f" these lines to it]({OWN_FIRMWARE_URL}), and it switches by itself.",
            True,
        )

    def _finish(
        self, outcome: str, ready: str = "", notes: str = ""
    ) -> SubentryFlowResult:
        placeholders = {
            "wake_word": self._names[-1],
            "ready": ready,
            "notes": notes,
        }
        if not self._is_new or outcome == "not_used":
            return self.async_abort(
                reason=outcome, description_placeholders=placeholders
            )
        self._finished = True
        return self.async_create_entry(
            title=self._names[-1],
            data={"built_in": self._model_id}
            if self._built_in
            else {
                "model_id": self._model_id,
                "source": self._source,
                "sha256": self._sha256,
            },
            description=outcome,
            description_placeholders=placeholders,
            unique_id=f"built_in {self._model_id}" if self._built_in else self._model_id,
        )

    @callback
    @override
    def async_remove(self) -> None:
        """Delete the files if the user closed the dialog part way."""
        if self._task and not self._task.done():
            self._task.cancel()
        if not self._is_new:
            return
        entry = self.hass.config_entries.async_get_entry(self.handler[0])
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return
        entry.runtime_data.pending.discard(self._model_id)
        if not self._finished:
            self.hass.async_create_task(async_remove_deleted(self.hass, entry))


class OfficialFirmwareSteps(ProgressSteps):
    """Put official firmware back."""

    _devices: list[Satellite]
    _failed: dict[Satellite, str]

    def _library(self) -> LibraryConfigEntry:
        raise NotImplementedError

    async def _choose(self, step: str, user_input: dict[str, Any] | None) -> Any:
        """Pick devices that run our build. Submitting is the confirmation."""
        if self._library().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        found = satellites.async_satellites(self.hass)
        ours = satellites.async_with_our_firmware(self.hass)
        overview = "\n".join(
            f"- **{s.name}:** {satellites.async_firmware(self.hass, s)}" for s in found
        )
        if not ours:
            return self.async_abort(
                reason="nothing_to_undo",
                description_placeholders={"firmware": overview},
            )
        errors: dict[str, str] = {}
        if user_input is not None:
            self._devices = [s for s in ours if s.entity_id in user_input["devices"]]
            if self._devices:
                return await self.async_step_go_back()
            errors = {"base": "pick_one"}
        schema = vol.Schema(
            {
                vol.Required("devices"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=s.entity_id, label=s.name)
                            for s in ours
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or {"devices": [s.entity_id for s in ours]}
            ),
            description_placeholders={"firmware": overview},
            errors=errors,
        )

    async def async_step_go_back(self, user_input: dict[str, Any] | None = None) -> Any:
        """Show progress while the firmware is sent."""
        return self._show_progress(
            "go_back", self._go_back(), "gone_back", devices=_join(self._devices)
        )

    async def _go_back(self) -> None:
        try:
            firmware = await fetch_official(async_get_clientsession(self.hass))
        except FirmwareError as err:
            self._failed = dict.fromkeys(self._devices, str(err))
            return
        # Switch first: a device remembers which built-in wake words are off
        data = self._library().runtime_data
        ours = await self.hass.async_add_executor_job(
            library.installed, library.folder(self.hass)
        )
        async with data.lock:
            for satellite in self._devices:
                if satellites.async_current(self.hass, satellite) in ours.values():
                    await async_put_back(self.hass, satellite, data, set(ours.values()))
            await data.async_save()
        await asyncio.sleep(satellites.POLL_SECONDS)
        self._failed = await self._install(self._devices, firmware, [])

    async def async_step_gone_back(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Say how it went."""
        done = [s for s in self._devices if s not in self._failed]
        notes = "\n".join(
            f"- **{s.name}** wasn't changed, or didn't come back: {problem}."
            for s, problem in self._failed.items()
        )
        return self.async_abort(
            reason="restored" if done else "install_failed",
            description_placeholders={"devices": _join(done), "notes": notes},
        )

    @callback
    @override
    def async_remove(self) -> None:
        """Stop if the dialog is closed. A device keeps its old firmware."""
        if self._task and not self._task.done():
            self._task.cancel()


class OfficialFirmwareFlow(OfficialFirmwareSteps, ConfigSubentryFlow):
    """The button that goes back to official firmware."""

    @override
    def _library(self) -> LibraryConfigEntry:
        return self._get_entry()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick devices."""
        return await self._choose("user", user_input)


class OfficialFirmwareOptions(OfficialFirmwareSteps, OptionsFlow):
    """The same, from the cog."""

    @override
    def _library(self) -> LibraryConfigEntry:
        return self.config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick devices."""
        return await self._choose("init", user_input)
