from __future__ import annotations

import asyncio
import gc
import os
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from textwrap import dedent
from typing import Any, NoReturn

import pytest
from pytest_mock import MockerFixture

import anyio.to_thread
from anyio import (
    CapacityLimiter,
    Event,
    create_task_group,
    from_thread,
    to_thread,
    wait_all_tasks_blocked,
)
from anyio._core._eventloop import current_async_library
from anyio.from_thread import BlockingPortalProvider
from anyio.lowlevel import checkpoint

from .conftest import asyncio_params, no_other_refs


@pytest.fixture
def asyncio_worker_pool(mocker: MockerFixture) -> Iterator[Any]:
    from anyio._backends import _asyncio

    pool = _asyncio.WorkerThreadPool(max_idle_time=60)
    mocker.patch.object(_asyncio, "_threadpool", pool)
    yield pool
    pool.shutdown()


@pytest.mark.parametrize("anyio_backend", asyncio_params)
def test_asyncio_worker_pool_loop_closure(
    asyncio_worker_pool: Any, anyio_backend_options: dict[str, Any]
) -> None:
    workers: list[Any] = []
    loop_factory = anyio_backend_options.get("loop_factory", asyncio.new_event_loop)
    for iteration in range(3):
        loop = loop_factory()
        try:
            if iteration == 2:
                # Wake the reused worker with one final job before checking that
                # it retires without further submissions or loop cleanup.
                asyncio_worker_pool.max_idle_time = 0.1

            workers.append(
                loop.run_until_complete(to_thread.run_sync(threading.current_thread))
            )
            workers[-1].queue.join()
        finally:
            # Deliberately skip shutdown_asyncgens() and any runner cleanup.
            loop.close()

    assert workers[0] is workers[1] is workers[2]
    workers[0].join()
    assert not asyncio_worker_pool.workers
    assert not asyncio_worker_pool.idle_workers

    replacement = anyio.run(to_thread.run_sync, threading.current_thread)
    assert replacement is not workers[0]


def test_asyncio_worker_pool_concurrent_loops(asyncio_worker_pool: Any) -> None:
    barrier = threading.Barrier(3)
    value = ContextVar("value", default=-1)

    def worker(expected: int, loop: asyncio.AbstractEventLoop) -> threading.Thread:
        barrier.wait(5)
        assert value.get() == expected
        assert from_thread.run_sync(asyncio.get_running_loop) is loop
        value.set(-2)
        return threading.current_thread()

    async def main(expected: int) -> threading.Thread:
        value.set(expected)
        result = await to_thread.run_sync(worker, expected, asyncio.get_running_loop())
        assert value.get() == expected
        return result

    with ThreadPoolExecutor(3) as executor:
        futures = [executor.submit(anyio.run, main, n) for n in range(3)]
        workers = [future.result(5) for future in futures]

    assert len(set(workers)) == 3


@pytest.mark.parametrize("anyio_backend", asyncio_params)
async def test_asyncio_worker_pool_assignment_during_retirement(
    asyncio_worker_pool: Any, mocker: MockerFixture
) -> None:
    from queue import Empty

    worker: Any = await to_thread.run_sync(threading.current_thread)
    worker.queue.join()
    timed_out = threading.Event()
    release_timeout = threading.Event()
    original_get = worker.queue.get

    def get(*args: Any, **kwargs: Any) -> Any:
        try:
            return original_get(*args, **kwargs)
        except Empty:
            timed_out.set()
            assert release_timeout.wait(5)
            raise

    mocker.patch.object(worker.queue, "get", side_effect=get)
    try:
        asyncio_worker_pool.max_idle_time = 0.1
        # The current queue.get() may already be waiting; run a job so that the
        # next idle wait uses the patched m