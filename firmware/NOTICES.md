# What's in the firmware

An unofficial build of the Home Assistant Voice Preview Edition firmware. It isn't made or supported by Nabu Casa, ESPHome or the Open Home Foundation.

The firmware as a whole is under the **GNU GPL version 3**. Its complete source is the `-source.tar.gz` file published next to it, and `build.sh` turns that recipe back into the same file. You can change it and install your own version over Wi-Fi: the device doesn't check who made it.

| Part | From | Licence |
|---|---|---|
| Firmware code | [ESPHome](https://github.com/esphome/esphome), [Voice PE](https://github.com/esphome/home-assistant-voice-pe) | GPLv3 (C++), MIT (the rest) |
| Wake word downloads | Kevin Ahrendt and Michael Hansen's [branch](https://github.com/synesthesiam/esphome/tree/synesthesiam-20260916-runtime-wake-words) of [ESPHome PR 17928](https://github.com/esphome/esphome/pull/17928), changed as `runtime-wake-words.patch` shows | GPLv3 |
| ESP-IDF 6.1.1 | [Espressif](https://github.com/espressif/esp-idf/tree/v6.1.1) | Apache-2.0 |
| Libraries | `managed_components/` in the source archive | See each folder |
| Built-in wake words | [microWakeWord](https://github.com/kahrendt/microWakeWord), Kevin Ahrendt | Apache-2.0 |
| Sounds | [Voice PE sounds](https://github.com/esphome/home-assistant-voice-pe/tree/26.12.0/sounds), © 2024 Clayton Charles Tapp | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| Audio chip firmware 1.3.1 | [voice-kit-xmos-firmware](https://github.com/esphome/voice-kit-xmos-firmware/tree/v1.3.1), derived from XMOS software. Its source is there | [XMOS Public Licence 1](https://github.com/esphome/voice-kit-xmos-firmware/blob/v1.3.1/LICENSE.rst) |

There's no warranty.
