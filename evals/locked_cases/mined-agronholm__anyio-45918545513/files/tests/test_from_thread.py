from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine
from concurrent import futures
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeVar
from unittest.mock import Mock

import pytest
from pytest import LogCaptureFixture

from anyio import (
    CancelScope,
    Event,
    NoEventLoopError,
    RunFinishedError,
    create_task_group,
    fail_after,
    from_thread,
    get_available_backends,
    get_cancelled_exc_class,
    get_current_task,
    run,
    sleep,
    to_thread,
    wait_all_tasks_blocked,
)
from anyio._core._eventloop import current_async_library
from anyio.from_thread import (
    BlockingPortal,
    BlockingPortalProvider,
    start_blocking_portal,
)
from anyio.lowlevel import EventLoopToken, checkpoint, current_token

from .conftest import asyncio_params, return_non_coro_awaitable

if TYPE_CHECKING:
    from anyio.abc import TaskStatus


T = TypeVar("T")


async def async_add(a: int, b: int) -> int:
    assert threading.current_thread() is threading.main_thread()
    return a + b


async def asyncgen_add(a: int, b: int) -> AsyncGenerator[int, Any]:
    yield a + b


def sync_add(a: int, b: int) -> int:
    assert threading.current_thread() is threading.main_thread()
    return a + b


def thread_worker_async(func: Callable[..., Coroutine[Any, Any, T]], *args: Any) -> T:
    assert threading.current_thread() is not threading.main_thread()
    return from_thread.run(func, *args)


def thread_worker_sync(func: Callable[..., T], *args: Any) -> T:
    assert threading.current_thread() is not threading.main_thread()
    return from_thread.run_sync(func, *args)


async def test_thread_cancelled() -> None:
    event = threading.Event()
    started = finished = False

    def sync_function() -> None:
        nonlocal started, finished
        started = True
        event.wait(3)
        from_thread.check_cancelled()
        finished = True

    async def canceller() -> None:
        await wait_all_tasks_blocked()
        tg.cancel_scope.cancel()
        event.set()

    async with create_task_group() as tg:
        tg.start_soon(canceller)
        await to_thread.run_sync(sync_function)

    assert started
    assert not finished


async def test_thread_cancelled_and_abandoned() -> None:
    event = threading.Event()
    thread_finished_future: Future[None] = Future()

    def sync_function() -> None:
        event.wait(3)
        try:
            from_thread.check_cancelled()
        except BaseException as exc:
            thread_finished_future.set_exception(exc)
        else:
            thread_finished_future.set_result(None)

    async with create_task_group() as tg:
        tg.start_soon(lambda: to_thread.run_sync(sync_function, abandon_on_cancel=True))
        await wait_all_tasks_blocked()
        tg.cancel_scope.cancel()

    event.set()
    with pytest.raises(get_cancelled_exc_class()):
        thread_finished_future.result(3)


def test_thread_cancelled_not_in_worker_thread() -> None:
    with pytest.raises(
        NoEventLoopError,
        match="This function can only be called inside an AnyIO worker thread",
    ):
        from_thread.check_cancelled()


async def test_cancelscope_propagation() -> None:
    async def async_time_bomb() -> None:
        cancel_scope.cancel()
        with fail_after(1):
            await sleep(3)

    with CancelScope() as cancel_scope:
        await to_thread.run_sync(from_thread.run, async_time_bomb)

    assert cancel_scope.cancelled_caught


async def test_cancelscope_propagation_when_abandoned() -> None:
    host_cancelled_event = Event()
    completed_event = Event()

    async def async_time_bomb() -> None:
        cancel_scope.cancel()
        with fail_after(3):
            await host_cancelled_even