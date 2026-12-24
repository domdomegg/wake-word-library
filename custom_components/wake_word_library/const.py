"""Constants for the wake word library."""

from pathlib import Path

DOMAIN = "wake_word_library"
SUBENTRY_WAKE_WORD = "wake_word"
SUBENTRY_FIRMWARE = "official_firmware"  # never created: it's a labelled button

# Home Assistant's own folder and names, from its ESPHome integration.
WAKE_WORDS_DIR = "custom_wake_words"
WAKE_WORDS_URL = "/api/esphome/wake_words"
NO_WAKE_WORD = "no_wake_word"

PRESETS_PATH = Path(__file__).parent / "presets.json"
FIRMWARE_PATH = Path(__file__).parent / "firmware.json"

OWN_FIRMWARE_URL = (
    "https://github.com/domdomegg/wake-word-library#your-own-esphome-firmware"
)
OFFICIAL_INSTALLER_URL = "https://esphome.github.io/home-assistant-voice-pe/"
