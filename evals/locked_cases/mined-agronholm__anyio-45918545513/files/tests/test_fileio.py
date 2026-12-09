from __future__ import annotations

import os
import pathlib
import platform
import socket
import stat
import sys
from collections.abc import AsyncIterable

import pytest
from _pytest.fixtures import FixtureRequest
from _pytest.tmpdir import TempPathFactory

from anyio import (
    AsyncFile,
    CancelScope,
    CapacityLimiter,
    Path,
    open_file,
    wrap_file,
)


@pytest.fixture(params=[False, True])
async def limiter(request: FixtureRequest) -> CapacityLimiter | None:
    return CapacityLimiter(10) if request.param else None


class TestAsyncFile:
    @pytest.fixture(scope="class")
    @classmethod
    def testdata(cls) -> bytes:
        return b"".join(bytes([i] * 1000) for i in range(10))

    @pytest.fixture
    def testdatafile(
        self, tmp_path_factory: TempPathFactory, testdata: bytes
    ) -> pathlib.Path:
        file = tmp_path_factory.mktemp("file").joinpath("testdata")
        file.write_bytes(testdata)
        return file

    async def test_open_close(
        self, testdatafile: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        f = await open_file(testdatafile, limiter=limiter)
        assert f.limiter is limiter
        await f.aclose()

    async def test_read(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        async with await open_file(testdatafile, "rb") as f:
            data = await f.read()

        assert f.closed
        assert data == testdata

    async def test_readinto(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        buffer = bytearray(100)
        async with await open_file(testdatafile, "rb") as f:
            assert await f.readinto(buffer) == 100
            assert bytes(buffer) == testdata[:100]

    async def test_readinto1(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        buffer = bytearray(100)
        async with await open_file(testdatafile, "rb") as f:
            assert await f.readinto1(buffer) == 100
            assert bytes(buffer) == testdata[:100]

    async def test_write(self, testdatafile: pathlib.Path, testdata: bytes) -> None:
        async with await open_file(testdatafile, "ab") as f:
            await f.write(b"f" * 1000)

        assert testdatafile.stat().st_size == len(testdata) + 1000

    async def test_async_iteration(self, tmp_path: pathlib.Path) -> None:
        lines = ["blah blah\n", "foo foo\n", "bar bar"]
        testpath = tmp_path.joinpath("testfile")
        testpath.write_text("".join(lines), "ascii")
        async with await open_file(str(testpath)) as f:
            lines_i = iter(lines)
            async for line in f:
                assert line == next(lines_i)

    async def test_wrap_file(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> None:
        path = tmp_path / "testdata"
        with path.open("w") as fp:
            wrapped = wrap_file(fp, limiter=limiter)
            assert wrapped.limiter is limiter
            await wrapped.write("dummydata")

        assert path.read_text() == "dummydata"

    async def test_shielded_aclose(self, tmp_path: pathlib.Path) -> None:
        async with await open_file(tmp_path / "foo", "wb") as f:
            with CancelScope() as scope:
                scope.cancel()
                await f.aclose()

            assert f.closed


class TestPath:
    @pytest.fixture
    async def populated_tmpdir(
        self, tmp_path: pathlib.Path, limiter: CapacityLimiter | None
    ) -> Path:
        path = Path(tmp_path, limiter=limiter)

        await (path / "testfile").touch()
        await (path / "testfile2").touch()

        subdir = path / "subdir"
        sibdir = path / "sibdir"

        for subpath in (subdir, sibdir):
            await subpath.mkdir()
            await (subpath / "dummyfile1.txt").touch()
            await (subpath / "dummyfile2.txt").touch()

        await (subdir / "symlink").symlink_to(sibdir)

        return path

    async def test_properties(self) -> None:
        """
   