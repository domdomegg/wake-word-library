"""Pretend Voice PEs that speak ESPHome's real network protocol.

There's one with official firmware, one with its owner's firmware that can load
models, and one with its owner's firmware that can't.

Each lists wake words, and with new enough "firmware" it downloads and checks
models the way ESPHome PR 17928 does. It also accepts Wi-Fi updates, which only
flip it to that firmware. Everything stays on this computer.
"""

import asyncio
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from aioesphomeapi import api_pb2 as pb
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO

sys.path.insert(0, str(Path(__file__).parents[1] / "tests"))
from fake_ota import FakeOta  # noqa: E402

TYPES = {proto: number for number, proto in MESSAGE_TYPE_TO_PROTO.items()}
OFFICIAL = ("Nabu Casa.Home Assistant Voice PE", "26.12.0")
OURS = ("Community.Voice PE with downloadable wake words", "26.12.0-ww3")
OWN = ("", "")


@dataclass(frozen=True)
class Pretend:
    """One device."""

    title: str
    mac: str
    host: str  # each is this computer, spelled differently to tell them apart
    api_port: int
    ota_port: int
    project: tuple[str, str]
    loads: bool = False

    @property
    def name(self) -> str:
        return "home-assistant-voice-" + self.mac.replace(":", "")[-6:].lower()


DEVICES = [
    Pretend("Kitchen", "02:00:00:0A:1B:2C", "127.0.0.1", 16053, 13232, OFFICIAL),
    Pretend("Office", "02:00:00:0A:1B:2D", "localhost", 16054, 13233, OWN, True),
    Pretend("Bedroom", "02:00:00:0A:1B:2E", "LOCALHOST", 16055, 13234, OWN),
]


def varint(value: int) -> bytes:
    out = b""
    while value > 0x7F:
        out += bytes([value & 0x7F | 0x80])
        value >>= 7
    return out + bytes([value])


async def read_varint(reader) -> int:
    result = shift = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result
        shift += 7


class FakeVoicePE:
    def __init__(self, about: Pretend) -> None:
        self.about = about
        self.loads = about.loads
        self.project = about.project
        self.active = ["okay_nabu"]
        self.builtin = {"okay_nabu": "Okay Nabu", "hey_jarvis": "Hey Jarvis",
                        "hey_mycroft": "Hey Mycroft"}  # fmt: skip
        self.offered = {}
        self.loaded = {}
        self.writers = set()

    async def handle(self, reader, writer) -> None:
        self.writers.add(writer)

        def send(message) -> None:
            data = message.SerializeToString()
            writer.write(
                b"\0" + varint(len(data)) + varint(TYPES[type(message)]) + data
            )

        try:
            while True:
                assert await reader.readexactly(1) == b"\0"
                size, kind = await read_varint(reader), await read_varint(reader)
                message = MESSAGE_TYPE_TO_PROTO[kind]()
                message.ParseFromString(await reader.readexactly(size))
                await self.answer(message, send)
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            self.writers.discard(writer)
            writer.close()

    async def answer(self, message, send) -> None:
        name = type(message).__name__
        if name == "HelloRequest":
            send(pb.HelloResponse(api_version_major=1, api_version_minor=14,
                                  server_info="pretend", name=self.about.name))  # fmt: skip
        elif name == "DeviceInfoRequest":
            send(pb.DeviceInfoResponse(
                name=self.about.name, friendly_name=self.about.title,
                mac_address=self.about.mac, esphome_version="2026.12.2",
                model="esp32-s3-devkitc-1", manufacturer="Espressif",
                project_name=self.project[0], project_version=self.project[1],
                voice_assistant_feature_flags=1 | 2 | 4 | 16))  # fmt: skip
        elif name == "ListEntitiesRequest":
            send(pb.ListEntitiesDoneResponse())
        elif name == "PingRequest":
            send(pb.PingResponse())
        elif name == "DisconnectRequest":
            send(pb.DisconnectResponse())
        elif name == "VoiceAssistantConfigurationRequest":
            self.offered = {w.id: w for w in message.external_wake_words}
            words = {**self.builtin}
            # Ordinary firmware lists whatever it's offered, but can't load it.
            # Ours turns down any without a hash.
            words |= {i: w.wake_word for i, w in self.offered.items()
                      if w.model_hash or not self.loads}  # fmt: skip
            usable = words if self.loads else self.builtin
            self.active = [i for i in self.active if i in usable]
            response = pb.VoiceAssistantConfigurationResponse(
                active_wake_words=self.active, max_active_wake_words=2)  # fmt: skip
            for i, word in words.items():
                response.available_wake_words.add(
                    id=i, wake_word=word, trained_languages=["en"])  # fmt: skip
            send(response)
        elif name == "VoiceAssistantSetConfiguration":
            self.active = list(message.active_wake_words)
            for i in self.active:
                if self.loads and i in self.offered and i not in self.builtin:
                    await self.download(i)
            print(self.about.title, "LISTENING FOR", self.active, flush=True)

    async def download(self, model_id: str) -> None:
        offer = self.offered[model_id]
        async with aiohttp.ClientSession() as session:
            async with session.get(offer.url) as response:
                manifest = json.loads(await response.read())
            url = offer.url.rsplit("/", 1)[0] + "/" + manifest["model"]
            async with session.get(url) as response:
                data = await response.read()
        good = hashlib.sha256(data).hexdigest() == offer.model_hash
        print(
            *(self.about.title, "DOWNLOADED", url, len(data)),
            *("hash ok" if good else "BAD HASH", manifest["micro"]),
            flush=True,
        )
        if not good:
            self.active = ["okay_nabu"]

    async def updated(self) -> None:
        """Restart with whatever "firmware" was just sent."""
        self.project = OFFICIAL if self.project == OURS else OURS
        self.loads = self.project == OURS
        print(self.about.title, "RESTARTED AS", self.project, flush=True)
        for writer in list(self.writers):
            writer.close()


async def start(about: Pretend) -> None:
    device = FakeVoicePE(about)
    ota = FakeOta()

    async def handle_ota(reader, writer) -> None:
        ota.received = None
        await ota._handle(reader, writer)
        if ota.received:
            await device.updated()

    await asyncio.start_server(handle_ota, "127.0.0.1", about.ota_port)
    api = await asyncio.start_server(device.handle, "127.0.0.1", about.api_port)
    print("Pretend", about.title, "ready", flush=True)
    await api.serve_forever()


async def main() -> None:
    await asyncio.gather(*map(start, DEVICES))


if __name__ == "__main__":
    asyncio.run(main())
