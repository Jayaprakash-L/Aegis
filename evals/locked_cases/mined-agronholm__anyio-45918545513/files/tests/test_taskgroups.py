from __future__ import annotations

import asyncio
import gc
import math
import re
import sys
import time
from asyncio import CancelledError
from collections.abc import AsyncGenerator, Coroutine
from contextlib import aclosing
from contextvars import ContextVar, copy_context
from inspect import CORO_CLOSED, getcoroutinestate
from typing import TYPE_CHECKING, Any, NoReturn, cast
from unittest import mock

import pytest
from pytest import FixtureRequest, MonkeyPatch
from pytest_mock import MockerFixture

import anyio
from anyio import (
    TASK_STATUS_IGNORED,
    CancelScope,
    Event,
    TaskCancelled,
    TaskFailed,
    TaskHandle,
    TaskNotFinished,
    create_task_group,
    current_effective_deadline,
    current_time,
    fail_after,
    fail_at,
    get_cancelled_exc_class,
    get_current_task,
    move_on_after,
    move_on_at,
    sleep,
    sleep_forever,
    wait_all_tasks_blocked,
)
from anyio.lowlevel import checkpoint

from .conftest import asyncio_params, no_other_refs

if TYPE_CHECKING:
    from anyio.abc import TaskGroup, TaskStatus


async def async_error(text: str, delay: float = 0.1) -> NoReturn:
    try:
        if delay:
            await sleep(delay)
    finally:
        raise Exception(text)


async def test_already_closed() -> None:
    async with create_task_group() as tg:
        pass

    with pytest.raises(RuntimeError) as exc:
        tg.start_soon(async_error, "fail")

    exc.match("This task group is not active; no new tasks can be started")


async def test_success() -> None:
    async def async_add(value: str) -> None:
        results.add(value)

    results: set[str] = set()
    async with create_task_group() as tg:
        tg.start_soon(async_add, "a")
        tg.start_soon(async_add, "b")

    assert results == {"a", "b"}


@pytest.mark.parametrize(
    "modulename",
    [
        pytest.param("asyncio"),
        pytest.param("trio"),
    ],
)
def test_run_natively(modulename: str) -> None:
    async def testfunc() -> None:
        async with create_task_group() as tg:
            tg.start_soon(sleep, 0)

    module = pytest.importorskip(modulename, reason=f"{modulename} is not available")
    if module is asyncio:
        asyncio.run(testfunc())
    else:
        module.run(testfunc)


async def test_start_soon_while_running() -> None:
    async def task_func() -> None:
        tg.start_soon(sleep, 0)

    async with create_task_group() as tg:
        tg.start_soon(task_func)


async def test_start_soon_after_error() -> None:
    with pytest.raises(ExceptionGroup):
        async with create_task_group() as tg:
            a = 1 / 0  # noqa: F841  # type: ignore[misc]

    with pytest.raises(RuntimeError) as exc:
        tg.start_soon(sleep, 0)

    exc.match("This task group is not active; no new tasks can be started")


@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize(
    "suspend", [pytest.param(False, id="return"), pytest.param(True, id="suspend")]
)
@pytest.mark.parametrize(
    "eager", [pytest.param(False, id="lazy"), pytest.param(True, id="eager")]
)
async def test_start_soon_closes_coroutines_when_create_task_fails(
    suspend: bool, eager: bool
) -> None:
    wrapper_coro: Coroutine[Any, Any, None] | None = None
    expected_error = RuntimeError("task creation failed")

    async def task_func() -> None:
        if suspend:
            await checkpoint()

    def task_factory(
        loop: asyncio.AbstractEventLoop,
        coro: Coroutine[Any, Any, Any],
        **kwargs: Any,
    ) -> asyncio.Task[Any]:
        nonlocal wrapper_coro
        wrapper_coro = coro
        if eager:
            try:
                coro.send(None)
            except StopIteration:
                pass

        raise expected_error

    loop = asyncio.get_running_loop()
    original_task_factory = loop.get_task_factory()
    task_func_coro = task_func()
    async with create_task_group() as tg:
        loop.set_task_factory(task_factory)
        try:
          