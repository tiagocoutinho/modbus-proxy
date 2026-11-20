"""Exception replies whose MBAP length field does not match the frame.

The Marstek Venus D (Control/EMS v150) answers a read of an unimplemented
register with a nine byte exception whose length field reads 4 where the
protocol requires 3. Reading that field literally makes readexactly() wait for
a tenth byte the device never sends, so the bridge loses the reply and holds
its device lock until the timeout - twice, because write_read retries.

These tests pin the three shapes a device can send: the short frame seen in the
field, a correct frame, and a padded frame that a future firmware might send if
it made the bytes match the oversized field instead of correcting the field.
All three must reach the client as a well formed exception, and none of them may
disturb the reply that follows on the same connection.
"""

import asyncio

import pytest
import pytest_asyncio

from modbus_proxy import ModBus

# read_holding_registers(unit=1, start=1, size=4) - served normally
#      |tid | tcp   | size  |uni|cod|s .addr|nb. reg|
REQ_OK = b"m\xf5\x00\x00\x00\x06\x01\x03\x00\x01\x00\x04"
REP_OK = b"m\xf5\x00\x00\x00\x0b\x01\x03\x08\x00\x01\x00\x02\x00\x03\x00\x04"

# read_holding_registers(unit=1, start=0x9858 = 39000, size=1) - rejected
REQ_BAD = b"m\xf5\x00\x00\x00\x06\x01\x03\x98\x58\x00\x01"

#                   |tid | tcp   | size  |uni|cod|exc|
EXC_SHORT = b"m\xf5\x00\x00\x00\x04\x01\x83\x02"          # Venus D: says 4, is 9 bytes
EXC_CORRECT = b"m\xf5\x00\x00\x00\x03\x01\x83\x02"        # what the protocol wants
EXC_PADDED = b"m\xf5\x00\x00\x00\x04\x01\x83\x02\x00"     # says 4 and pads to match

# Whatever the device sent, this is what the client has to see.
EXPECTED = EXC_CORRECT


@pytest_asyncio.fixture(params=["short", "correct", "padded"])
async def quirky_device(request):
    """A device that rejects one register, in one of three frame shapes."""
    exception_reply = {
        "short": EXC_SHORT,
        "correct": EXC_CORRECT,
        "padded": EXC_PADDED,
    }[request.param]

    async def cb(reader, writer):
        try:
            while True:
                data = await reader.readexactly(6)
                size = int.from_bytes(data[4:6], "big")
                data += await reader.readexactly(size)
                writer.write(exception_reply if data == REQ_BAD else REP_OK)
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(cb, host="127.0.0.1")
    server.address = server.sockets[0].getsockname()
    server.variant = request.param
    try:
        yield server
    finally:
        server.close()
        await server.wait_closed()


@pytest_asyncio.fixture
async def bridge(quirky_device):
    modbus = ModBus(
        {
            "modbus": {"url": "{}:{}".format(*quirky_device.address), "timeout": 1},
            "listen": {"bind": "127.0.0.1:0"},
        }
    )
    async with modbus:
        await modbus.start()
        modbus.variant = quirky_device.variant
        yield modbus


async def ask(bridge, request, timeout=2):
    """Send one request through the bridge and read one reply back."""
    reader, writer = await asyncio.open_connection(*bridge.address)
    try:
        writer.write(request)
        await writer.drain()
        header = await asyncio.wait_for(reader.readexactly(6), timeout)
        size = int.from_bytes(header[4:6], "big")
        return header + await asyncio.wait_for(reader.readexactly(size), timeout)
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_exception_reaches_the_client(bridge):
    """The rejection must arrive, and arrive with a length the client can parse."""
    reply = await ask(bridge, REQ_BAD)
    assert reply == EXPECTED, f"variant {bridge.variant}: got {reply!r}"


@pytest.mark.asyncio
async def test_exception_is_not_a_timeout(bridge):
    """It has to be fast. A stall here is the bug this guards against."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    await ask(bridge, REQ_BAD)
    assert loop.time() - start < 0.5, f"variant {bridge.variant} took too long"


@pytest.mark.asyncio
async def test_next_reply_is_undisturbed(bridge):
    """A surplus byte must not end up in front of the following reply."""
    assert await ask(bridge, REQ_BAD) == EXPECTED
    assert await ask(bridge, REQ_OK) == REP_OK


@pytest.mark.asyncio
async def test_normal_traffic_is_untouched(bridge):
    """Replies without the exception bit keep their own length field."""
    assert await ask(bridge, REQ_OK) == REP_OK
    assert await ask(bridge, REQ_OK) == REP_OK
