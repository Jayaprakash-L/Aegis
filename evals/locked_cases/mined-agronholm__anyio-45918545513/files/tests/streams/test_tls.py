from __future__ import annotations

import socket
import ssl
from contextlib import AbstractContextManager, ExitStack
from threading import Thread
from typing import NoReturn
from unittest import mock

import pytest
from trustme import CA

from anyio import (
    BrokenResourceError,
    CancelScope,
    EndOfStream,
    Event,
    connect_tcp,
    create_memory_object_stream,
    create_task_group,
    create_tcp_listener,
    to_thread,
)
from anyio.abc import (
    AnyByteStream,
    ObjectStream,
    ObjectStreamConnectable,
    SocketAttribute,
    SocketStream,
)
from anyio.streams.stapled import StapledObjectStream
from anyio.streams.tls import TLSAttribute, TLSConnectable, TLSListener, TLSStream


class TestTLSStream:
    async def test_send_receive(
        self, server_context: ssl.SSLContext, client_context: ssl.SSLContext
    ) -> None:
        def serve_sync() -> None:
            conn, _addr = server_sock.accept()
            data = conn.recv(10)
            conn.send(data[::-1])
            conn.close()

        server_sock = server_context.wrap_socket(
            socket.socket(), server_side=True, suppress_ragged_eofs=False
        )
        server_sock.bind(("127.0.0.1", 0))
        server_sock.listen()
        server_thread = Thread(target=serve_sync)
        server_thread.start()

        async with await connect_tcp(*server_sock.getsockname()) as stream:
            wrapper = await TLSStream.wrap(
                stream, hostname="localhost", ssl_context=client_context
            )
            await wrapper.send(b"hello")
            response = await wrapper.receive()

        server_thread.join()
        server_sock.close()
        assert response == b"olleh"

    async def test_cancelled_send_breaks_stream(
        self, server_context: ssl.SSLContext, client_context: ssl.SSLContext
    ) -> None:
        # Regression test for #1385: a send() cancelled after SSLObject.write()
        # loses an encrypted record, so the stream must refuse further use
        # instead of sending records the peer can no longer decrypt.
        server_send, server_receive = create_memory_object_stream[bytes](1)
        client_send, client_receive = create_memory_object_stream[bytes](1)
        client_stream = StapledObjectStream(client_send, server_receive)
        server_stream = StapledObjectStream(server_send, client_receive)

        async def serve() -> None:
            tls_stream = await TLSStream.wrap(
                server_stream, server_side=True, ssl_context=server_context
            )
            assert await tls_stream.receive() == b"first"

        # Keep the server's transport open, so the client's failures can only come
        # from the TLS layer
        async with server_stream, create_task_group() as tg:
            tg.start_soon(serve)
            wrapper = await TLSStream.wrap(
                client_stream, hostname="localhost", ssl_context=client_context
            )
            await wrapper.send(b"first")
            # The memory stream's send() checkpoints before enqueuing, so the
            # record encrypted by SSLObject.write() is lost here
            with CancelScope() as scope:
                scope.cancel()
                await wrapper.send(b"cancelled")

            assert scope.cancelled_caught
            with pytest.raises(BrokenResourceError):
                await wrapper.send(b"second")

            with pytest.raises(BrokenResourceError):
                await wrapper.receive()

            # Must not attempt the closing handshake on a broken stream
            await wrapper.aclose()

    async def test_unicode_hostname_idna2008(
        self, ca: CA, client_context: ssl.SSLContext
    ) -> None:
        """
        Test that a unicode host name is encoded to ASCII using IDNA 2008 rather
        than the standard library's IDNA 2003 before being matched against the
        peer certificate.

        """
        # "faß.de" encodes to "xn--fa-hia.de" under IDNA 2008, but to the
