from __future__ import annotations

import os
import pathlib
import shutil
import tempfile
from typing import Any, AnyStr
from unittest.mock import patch

import pytest

from anyio import (
    CancelScope,
    NamedTemporaryFile,
    SpooledTemporaryFile,
    TemporaryDirectory,
    TemporaryFile,
    from_thread,
    get_cancelled_exc_class,
    gettempdir,
    gettempdirb,
    mkdtemp,
    mkstemp,
)
from anyio.lowlevel import checkpoint


class TestTemporaryFile:
    async def test_temporary_file(self) -> None:
        data = b"temporary file data"
        async with TemporaryFile[bytes]() as af:
            await af.write(data)
            await af.seek(0)
            result = await af.read()

        assert result == data
        assert af.closed


class TestNamedTemporaryFile:
    async def test_named_temporary_file(self) -> None:
        data = b"named temporary file data"
        async with NamedTemporaryFile[bytes]() as af:
            filename = af.name
            assert os.path.exists(filename)  # type: ignore[arg-type]

            await af.write(data)
            await af.seek(0)
            assert await af.read() == data

        assert not os.path.exists(filename)  # type: ignore[arg-type]

    async def test_exception_handling(self) -> None:
        async with NamedTemporaryFile[bytes]() as af:
            filename = af.name
            assert os.path.exists(filename)  # type: ignore[arg-type]

        assert not os.path.exists(filename)  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            await af.write(b"should fail")


class TestSpooledTemporaryFile:
    async def test_cancelled_during_rollover(self) -> None:
        original = tempfile.TemporaryFile

        def create(**kwargs: Any) -> Any:
            from_thread.run_sync(scope.cancel)
            return original(**kwargs)

        async with SpooledTemporaryFile() as stf:
            await stf.write(b"hello world")
            await stf.seek(5)
            with CancelScope() as scope:
                with patch("anyio._core._tempfile.tempfile.TemporaryFile", create):
                    await stf.rollover()

            assert stf._rolled
            assert await stf.tell() == 5
            await stf.seek(0)
            assert await stf.read() == b"hello world"

    @pytest.mark.parametrize("use_writelines", [False, True])
    async def test_default_max_size_no_rollover(self, use_writelines: bool) -> None:
        data = b"hello world"
        async with SpooledTemporaryFile() as stf:
            if use_writelines:
                await stf.writelines([b"hello", b" world"])
            else:
                assert await stf.write(data) == len(data)

            assert not stf._rolled
            await stf.seek(0)
            assert await stf.read() == data

    async def test_writewithout_rolled(self) -> None:
        rollover_called = False

        async def fake_rollover() -> None:
            nonlocal rollover_called
            rollover_called = True
            await original_rollover()

        async with SpooledTemporaryFile(max_size=10) as stf:
            original_rollover = stf.rollover
            with patch.object(stf, "rollover", fake_rollover):
                assert await stf.write(b"12345") == 5
                assert not rollover_called

                await stf.write(b"67890X")
                assert rollover_called

    async def test_writelines(self) -> None:
        rollover_called = False

        async def fake_rollover() -> None:
            nonlocal rollover_called
            rollover_called = True
            await original_rollover()

        async with SpooledTemporaryFile(max_size=20) as stf:
            original_rollover = stf.rollover
            with patch.object(stf, "rollover", fake_rollover):
                await stf.writelines([b"hello", b"world"])
                assert not rollover_called
                await stf.seek(0)

                assert await stf.read() == b"helloworld"
      