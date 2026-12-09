from __future__ import annotations

import pytest

from anyio import (
    ClosedResourceError,
    DelimiterNotFound,
    EndOfStream,
    IncompleteRead,
    create_memory_object_stream,
)
from anyio.abc import ObjectStream, ObjectStreamConnectable
from anyio.streams.buffered import (
    BufferedByteReceiveStream,
    BufferedByteStream,
    BufferedConnectable,
)
from anyio.streams.stapled import StapledObjectStream


async def test_receive_skips_empty_messages() -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](6)
    with send_stream, receive_stream:
        stream = BufferedByteReceiveStream(receive_stream)
        for chunk in (b"", b"", b"abcd", b"", b"ef", b""):
            send_stream.send_nowait(chunk)

        send_stream.close()
        assert await stream.receive(2) == b"ab"
        assert stream.buffer == b"cd"
        assert await stream.receive(2) == b"cd"
        assert await stream.receive(2) == b"ef"
        with pytest.raises(EndOfStream):
            await stream.receive(2)


async def test_receive_exactly() -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](2)
    buffered_stream = BufferedByteReceiveStream(receive_stream)
    await send_stream.send(b"abcd")
    await send_stream.send(b"efgh")
    result = await buffered_stream.receive_exactly(8)
    assert result == b"abcdefgh"
    assert isinstance(result, bytes)

    send_stream.close()
    receive_stream.close()


async def test_receive_exactly_incomplete() -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](1)
    buffered_stream = BufferedByteReceiveStream(receive_stream)
    await send_stream.send(b"abcd")
    await send_stream.aclose()
    with pytest.raises(IncompleteRead):
        await buffered_stream.receive_exactly(8)

    send_stream.close()
    receive_stream.close()


@pytest.mark.parametrize(
    "method, args",
    [
        pytest.param("receive", (2,), id="receive"),
        pytest.param("receive_exactly", (2,), id="receive_exactly"),
        pytest.param("receive_until", (b"\n", 10), id="receive_until"),
    ],
)
async def test_receive_closed_with_buffer(
    method: str, args: tuple[object, ...]
) -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](1)
    with send_stream, receive_stream:
        buffered_stream = BufferedByteReceiveStream(receive_stream)
        buffered_stream.feed_data(b"abcd\n")
        await buffered_stream.aclose()
        with pytest.raises(ClosedResourceError):
            await getattr(buffered_stream, method)(*args)


async def test_receive_until() -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](2)
    buffered_stream = BufferedByteReceiveStream(receive_stream)
    await send_stream.send(b"abcd")
    await send_stream.send(b"efgh")

    result = await buffered_stream.receive_until(b"de", 10)
    assert result == b"abc"
    assert isinstance(result, bytes)

    result = await buffered_stream.receive_until(b"h", 10)
    assert result == b"fg"
    assert isinstance(result, bytes)

    send_stream.close()
    receive_stream.close()


async def test_receive_until_incomplete() -> None:
    send_stream, receive_stream = create_memory_object_stream[bytes](1)
    buffered_stream = BufferedByteReceiveStream(receive_stream)
    await send_stream.send(b"abcd")
    await send_stream.aclose()
    with pytest.raises(IncompleteRead):
        assert await buffered_stream.receive_until(b"de", 10)

    assert buffered_stream.buffer == b"abcd"

    send_stream.close()
    receive_stream.close()


@pytest.mark.parametrize(
    "stream_class", [BufferedByteReceiveStream, BufferedByteStream]
)
@pytest.mark.parametrize("layout", ["one-chunk", "split", "buffered"])
@pytest.mark.parametrize(
    "data,delimiter,limit",
    [(b"abcde!", b"!", 3), (b"abc\r\n", b"\r\n", 4)],
)
async def test_delimiter_beyond_limit(
    stream_class: type[BufferedByteReceiveStream | BufferedByteStream],
    layout: s