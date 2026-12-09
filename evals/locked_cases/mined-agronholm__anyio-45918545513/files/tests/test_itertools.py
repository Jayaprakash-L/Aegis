from __future__ import annotations

import itertools
import math
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Iterable,
    Iterator,
)
from typing import Any, TypeVar, cast

import pytest

from anyio import CancelScope, create_task_group, get_cancelled_exc_class
from anyio.itertools import (
    accumulate,
    batched,
    chain,
    combinations,
    combinations_with_replacement,
    compress,
    count,
    cycle,
    dropwhile,
    filterfalse,
    groupby,
    islice,
    pairwise,
    permutations,
    product,
    repeat,
    starmap,
    takewhile,
    tee,
    zip_longest,
)
from anyio.lowlevel import (
    cancel_shielded_checkpoint,
    checkpoint,
    checkpoint_if_cancelled,
)

T = TypeVar("T")


async def collect(iterator: AsyncIterator[T]) -> list[T]:
    return [item async for item in iterator]


class AIter(AsyncIterator[T]):
    def __init__(self, iterable: Iterable[T]) -> None:
        self._iterator: Iterator[T] = iter(iterable)

    def __aiter__(self) -> AIter[T]:
        return self

    async def __anext__(self) -> T:
        await checkpoint_if_cancelled()
        try:
            value = next(self._iterator)
        except StopIteration:
            await cancel_shielded_checkpoint()
            raise StopAsyncIteration from None

        await cancel_shielded_checkpoint()
        return value


def aiter_from(iterable: Iterable[T]) -> AsyncIterator[T]:
    return AIter(iterable)


async def assert_cancelled_on_first_next(iterator: AsyncIterator[Any]) -> None:
    with CancelScope() as cs:
        cs.cancel()
        with pytest.raises(get_cancelled_exc_class()):
            await anext(iterator)


async def assert_checkpoints_on_first_next(iterator: AsyncIterator[Any]) -> None:
    finished = second_finished = False

    async def second_func() -> None:
        nonlocal second_finished
        assert not finished
        second_finished = True

    async with create_task_group() as tg:

        async def func() -> None:
            nonlocal finished
            tg.start_soon(second_func)
            with pytest.raises(StopAsyncIteration):
                await anext(iterator)

            finished = True

        tg.start_soon(func)

    assert finished
    assert second_finished


class TestAccumulate:
    async def test_iterable_variants(self) -> None:
        async def multiply(x: int, y: int) -> int:
            await checkpoint()
            return x * y

        cases = [
            (accumulate([1, 2, 3]), [1, 3, 6]),
            (accumulate([1, 2, 3], multiply), [1, 2, 6]),
            (accumulate([1, 2, 3], initial=10), [10, 11, 13, 16]),
            (accumulate([1, 2, 3], multiply, initial=2), [2, 2, 4, 12]),
        ]
        for iterator, expected in cases:
            assert await collect(iterator) == expected

    async def test_asynciter_variants(self) -> None:
        async def multiply(x: int, y: int) -> int:
            await checkpoint()
            return x * y

        cases = [
            (accumulate(aiter_from([1, 2, 3])), [1, 3, 6]),
            (accumulate(aiter_from([1, 2, 4]), multiply), [1, 2, 8]),
            (accumulate(aiter_from([1, 2, 3]), multiply, initial=2), [2, 2, 4, 12]),
        ]
        for iterator, expected in cases:
            assert await collect(iterator) == expected

    async def test_empty_inputs(self) -> None:
        iterator: AsyncIterator[int]
        for iterator in (accumulate([]), accumulate(aiter_from([]))):
            assert await collect(iterator) == []

    async def test_checkpoints_empty_inputs(self) -> None:
        iterator: AsyncIterator[int]
        for iterator in (accumulate([]), accumulate(aiter_from([]))):
            await assert_cancelled_on_first_next(iterator)

    async def test_checkpoints_initial_value(self) -> None:
        iterator: AsyncIterator[int]
        for iterator in (
            accumulate([], initial=1),
            accumulate(aiter_from([]), initial=1),
        ):
            awa