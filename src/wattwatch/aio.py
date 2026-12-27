"""asyncio helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def wait_for(awaitable: Awaitable[T], timeout: float) -> T:
    """asyncio.wait_for as Python 3.12 and later have it. In 3.11 a cancellation that arrives together with the
    result is lost: the task carries on, and whoever cancelled it and waits for it to end waits forever. So anything
    that runs in a task which gets cancelled uses this one."""
    async with asyncio.timeout(timeout):
        return await awaitable
