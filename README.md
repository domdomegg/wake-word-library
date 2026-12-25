# Wake word library

Give your [Home Assistant Voice Preview Edition](https://www.home-assistant.io/voice-pe/) a new wake word. Add one to your library by picking it, uploading your own or pasting a link, then choose which Voice PEs use it. No USB cable and no ESPHome.

https://github.com/user-attachments/assets/753026a7-09c8-45bc-8b49-8962c6c8c100

Choose from:

- **Okay Nabu**, **Alexa**, **Hey Jarvis**, **Hey Mycroft**, **Okay Computer** and more from [ESPHome](https://github.com/esphome/micro-wake-word-models)
- [**domdomegg-nabu**](https://github.com/domdomegg/domdomegg-nabu), an "Okay Nabu" that hears you more often in everyday use
- any model from a link
- your own model, uploaded as a file. You can [make one with your voice](https://adamjones.me/wake-word-recorder/) in your browser

Not sure which? [Try them in your browser](https://adamjones.me/wake-word-tester/) first.

> **This is unofficial.** The first time, it replaces your Voice PE's firmware with [our build](firmware/NOTICES.md), because the official one can't load new wake words yet. It's built from the official 26.12.0 beta. You can go back at any time. Until you do, updates come from this repository.

## Install

You need Home Assistant 2026.12 or later.

1. Select this button, then **Install**. Restart Home Assistant if it asks.

   [![Open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=domdomegg&repository=wake-word-library&category=integration)

   If the button doesn't work, go to **Settings** > **Marketplace** > **Add from link** and enter `domdomegg/wake-word-library`. It may ask you to connect a GitHub account.

2. Go to **Settings** > **Devices & services** > **Add integration** and choose **Wake word library**.

3. Pick a wake word to add to your library, then tick the Voice PEs that should use it.

4. If any Voice PE needs the new firmware, it lists them. Select **Install the firmware** and wait about a minute for each.

## Change or remove wake words

All of this is in **Settings** > **Devices & services** > **Wake word library**.

- **Add another:** select **Add wake word**. Built-in ones are listed in your library too.
- **Change which one a Voice PE uses:** go to its page and change **Wake word**. The cog next to each wake word links there.
- **Install the firmware later:** if you skipped it, add the wake word again.
- **It wakes too often, or misses you:** select the cog next to the wake word and change **Threshold**. For built-in ones, change **Wake word sensitivity** on your Voice PE's page.
- **Delete one:** each Voice PE that was using it goes back to the one it had before.
- **Go back to official firmware:** select the button with that name. It installs the current official release, which may not be the version you had. Do this before you uninstall.

## Which devices

| Device | Works? |
|---|---|
| Voice PE on official firmware, any version | Yes. Wi-Fi and settings stay |
| Voice PE with your own ESPHome firmware | Yes, once you [add a few lines](#your-own-esphome-firmware). Or it can replace your firmware with ours, after a warning. You'd lose your changes |
| Early 8 MB test units, and customised ones you've renamed | Yes, with changes: [add a few lines](#your-own-esphome-firmware) to your own firmware. The app never replaces it on these |
| Other devices that can already load wake words from Home Assistant, such as [Linux Voice Assistant](https://github.com/OHF-Voice/linux-voice-assistant) | Yes, but not tested |

## Your own ESPHome firmware

If you manage your Voice PE in ESPHome Device Builder, you can keep your changes. You need ESPHome 2026.12.2: these components replace its own, so other versions may not build. Add this to your configuration and install it:

```yaml
external_components:
  - source: github://domdomegg/wake-word-library@v1.0.0
    components: [api, micro_wake_word, voice_assistant]

http_request:
  id: http_req

voice_assistant:
  http_request_id: http_req
```

If you already have `external_components`, `http_request` or `voice_assistant`, add these lines to them instead. Then add a wake word as usual. This app won't offer to change your firmware.

## If something goes wrong

This is unlikely. I've updated the firmware on my own Voice PEs over Wi-Fi hundreds of times and never had anything go wrong. They're really great devices!

- **It didn't come back after the install:** wait 5 minutes, then unplug it and plug it in again. If that doesn't help, connect it to a computer by USB and use the [official installer](https://esphome.github.io/home-assistant-voice-pe/).
- **It doesn't wake:** check **Wake word** on its page.
- **Anything else:** [open an issue](https://github.com/domdomegg/wake-word-library/issues).

## Share a wake word

Put it in a GitHub repository like this, and anyone can paste the repository's link:

```
hacs.json
README.md
LICENSE
custom_wake_words/
  my_wake_word.json
  my_wake_word.tflite
```

To suggest one for the list, add a line to [`presets.json`](custom_components/wake_word_library/presets.json) with a fixed version and both files' SHA-256.

## Develop

```sh
uv run --python 3.14 --with-requirements requirements_test.txt python -m pytest
uv run --python 3.14 --with-requirements requirements_test.txt demo/run.py   # http://127.0.0.1:8199
firmware/build.sh
```

The demo is a throwaway Home Assistant with three pretend Voice PEs. It can't reach real devices.

## Licence

The integration is [MIT](LICENSE). The firmware is GPLv3, with [other parts listed here](firmware/NOTICES.md). [`components`](components/README.md) is from ESPHome, under its own licence. `tests/esphome_fixtures.py` is from Home Assistant, and the test models are Apache-2.0.
