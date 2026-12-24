"""A local stand-in for the update server in ESPHome's firmware."""

import asyncio
import hashlib


class FakeOta:
    """Follows ota_esphome.cpp, answering a client that asks for no extras."""

    def __init__(self, version=2, refuse_at=None, auth=False, drop_after=None) -> None:
        self.version = version
        self.refuse_at = refuse_at
        self.auth = auth
        self.drop_after = drop_after
        self.received: bytes | None = None
        self.acknowledged = False

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            await self._update(reader, writer)
        except asyncio.IncompleteReadError:
            pass  # the client hung up
        finally:
            writer.close()

    async def _update(self, reader, writer):
        assert await reader.readexactly(5) == bytes([0x6C, 0x26, 0xF7, 0x5C, 0x45])
        writer.write(bytes([0x00, self.version]))
        await reader.readexactly(1)
        writer.write(b"\x40")
        if self.auth:
            writer.write(b"\x02")
            return
        writer.write(b"\x41")
        size = int.from_bytes(await reader.readexactly(4), "big")
        if self.refuse_at == "size":
            writer.write(b"\x89")
            return
        writer.write(b"\x42")
        md5 = (await reader.readexactly(32)).decode()
        writer.write(b"\x43")
        data = b""
        while len(data) < size:
            data += await reader.readexactly(min(8192, size - len(data)))
            if self.drop_after and len(data) >= self.drop_after:
                return
            if self.version == 2:
                writer.write(b"\x47")
        writer.write(b"\x44")
        if hashlib.md5(data).hexdigest() != md5 or self.refuse_at == "end":
            writer.write(b"\x84")
            return
        self.received = data
        writer.write(b"\x45")
        self.acknowledged = await reader.readexactly(1) == b"\x00"
