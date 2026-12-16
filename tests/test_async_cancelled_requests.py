"""Cancelled AsyncClient requests must not make a later request fail.

A proxy holds back every reply of the emulator. Requests cancelled by
``asyncio.wait_for`` after they were sent leave their replies on the way; the
next request has to skip all of them, however many there are, and return its
own reply (found by s7-lean's AsyncClient.tla, AsyncClientStale.cfg).
"""

import asyncio

import pytest

from snap7.async_client import AsyncClient
from snap7.server import Server
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client

REPLY_DELAY = 0.2  # seconds


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, delay: dict[str, float]) -> None:
    try:
        while data := await reader.read(65536):
            if delay["seconds"]:
                await asyncio.sleep(delay["seconds"])
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


@pytest.mark.parametrize("cancelled", [1, 4, 8])
async def test_request_after_cancelled_requests_gets_its_own_reply(cancelled: int) -> None:
    server_port = get_free_tcp_port()
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(range(32)))
    server.start(tcp_port=server_port)
    no_delay = {"seconds": 0.0}
    delay = {"seconds": 0.0}

    async def handle(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", server_port)
        await asyncio.gather(_pipe(client_reader, upstream_writer, no_delay), _pipe(upstream_reader, client_writer, delay))

    proxy = await asyncio.start_server(handle, "127.0.0.1", 0)
    client = AsyncClient()
    try:
        await client.connect("127.0.0.1", 0, 1, proxy.sockets[0].getsockname()[1])
        delay["seconds"] = REPLY_DELAY  # every reply from now on is late
        for offset in range(cancelled):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(client.db_read(1, offset, 1), 0.02)
        assert await client.db_read(1, 20, 2) == bytearray([20, 21])
        delay["seconds"] = 0.0
        assert await client.db_read(1, 30, 1) == bytearray([30])
        assert not client._abandoned_sequences
    finally:
        await client.disconnect()
        proxy.close()
        server.stop()
        server.destroy()
