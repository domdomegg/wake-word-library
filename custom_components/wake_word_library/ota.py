"""Send firmware over Wi-Fi, using ESPHome's own update protocol.

The plain form of what `esphome upload` does: no compression, no encryption.
The Voice PE's official firmware accepts that. A device with an update password
or required encryption refuses it before anything is written.
"""

import asyncio
from collections.abc import Callable
import hashlib

PORT = 3232
MAGIC = bytes([0x6C, 0x26, 0xF7, 0x5C, 0x45])
BLOCK = 8192
CONNECT_TIMEOUT = 20
SETUP_TIMEOUT = 60  # flash is erased in here
DATA_TIMEOUT = 160

OK = 0x00
REQUEST_AUTH = (0x01, 0x02)
HEADER_OK = 0x40
AUTH_OK = 0x41
PREPARE_OK = 0x42
MD5_OK = 0x43
RECEIVE_OK = 0x44
END_OK = 0x45
CHUNK_OK = 0x47
ERRORS = {
    0x81: "it couldn't prepare its storage",
    0x83: "it couldn't write to its storage",
    0x84: "it couldn't finish the update",
    0x89: "the firmware is too big for it",
    0x8A: "it has nowhere to put the update",
    0x8B: "the firmware was damaged on the way",
    0x8D: "it only accepts signed firmware",
    0x94: "it only accepts encrypted updates",
    0x95: "it's busy with another update",
}


class OtaError(Exception):
    """The update failed. The device keeps its old firmware unless `unsure`."""

    def __init__(self, message: str, unsure: bool = False) -> None:
        """Say what happened."""
        super().__init__(message)
        self.unsure = unsure


async def send_firmware(
    host: str,
    firmware: bytes,
    progress: Callable[[float], None] = lambda _: None,
    port: int = PORT,
) -> None:
    """Upload firmware and wait until the device has accepted it."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(host, port)
    except (OSError, TimeoutError) as err:
        raise OtaError(f"couldn't connect to {host}: {err!r}") from err

    async def expect(wanted: int | None, timeout: float) -> int:
        async with asyncio.timeout(timeout):
            answer = (await reader.readexactly(1))[0]
        if wanted is not None and answer != wanted:
            if answer in REQUEST_AUTH:
                raise OtaError("the device has an update password")
            reason = ERRORS.get(answer, f"code 0x{answer:02x}")
            raise OtaError(f"the device refused the update: {reason}")
        return answer

    sent_all = False
    try:
        writer.write(MAGIC)
        await expect(OK, SETUP_TIMEOUT)
        version = await expect(None, SETUP_TIMEOUT)
        if version not in (1, 2):
            raise OtaError(f"the device speaks an unknown update version, {version}")
        writer.write(b"\x00")  # no optional features
        await expect(HEADER_OK, SETUP_TIMEOUT)
        await expect(AUTH_OK, SETUP_TIMEOUT)
        writer.write(len(firmware).to_bytes(4, "big"))
        await expect(PREPARE_OK, SETUP_TIMEOUT)
        writer.write(hashlib.md5(firmware, usedforsecurity=False).hexdigest().encode())
        await expect(MD5_OK, SETUP_TIMEOUT)

        for start in range(0, len(firmware), BLOCK):
            writer.write(firmware[start : start + BLOCK])
            async with asyncio.timeout(DATA_TIMEOUT):
                await writer.drain()
            sent_all = start + BLOCK >= len(firmware)
            if version == 2:
                await expect(CHUNK_OK, DATA_TIMEOUT)
            progress(min(1.0, (start + BLOCK) / len(firmware)))

        await expect(RECEIVE_OK, DATA_TIMEOUT)
        await expect(END_OK, DATA_TIMEOUT)
        writer.write(b"\x00")
        await writer.drain()
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
        raise OtaError(f"lost the connection: {err!r}", unsure=sent_all) from err
    finally:
        writer.close()
