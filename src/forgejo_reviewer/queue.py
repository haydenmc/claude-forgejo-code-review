"""Per-pull-request job queue.

Jobs for one pull request never overlap, and events that arrive while one is waiting or running
are merged: five quick pushes produce one follow-up review, not five.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .events import REPLY, SYNC, UNREQUEST, Event, TopLevelComment

log = logging.getLogger(__name__)

Handler = Callable[[str, int, str, list[TopLevelComment]], Awaitable[None]]


@dataclass
class _Pending:
    kinds: set[str] = field(default_factory=set)
    comments: list[TopLevelComment] = field(default_factory=list)


class PRQueue:
    def __init__(self, handler: Handler, *, debounce_seconds: float, max_concurrent: int):
        self._handler = handler
        self._debounce = debounce_seconds
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._pending: dict[tuple[str, int], _Pending] = {}
        self._runners: dict[tuple[str, int], asyncio.Task[None]] = {}

    @property
    def active(self) -> int:
        return len(self._runners)

    def submit(self, event: Event) -> None:
        key = (event.repo, event.number)
        pending = self._pending.setdefault(key, _Pending())
        pending.kinds.add(event.kind)
        if event.comment is not None:
            pending.comments.append(event.comment)
        if key not in self._runners:
            self._runners[key] = asyncio.create_task(self._run(key))

    async def _run(self, key: tuple[str, int]) -> None:
        repo, number = key
        try:
            while True:
                # Wait for a burst of events (several pushes, a review's worth of comments)
                # to settle before acting on it.
                await asyncio.sleep(self._debounce)
                pending = self._pending.pop(key, None)
                if pending is None:
                    return
                # A removed request is applied first, so a review in the same batch sees it.
                for kind in (UNREQUEST, SYNC, REPLY):
                    if kind not in pending.kinds:
                        continue
                    comments = pending.comments if kind == REPLY else []
                    async with self._slots:
                        try:
                            await self._handler(repo, number, kind, comments)
                        except Exception:
                            log.exception("%s job failed for %s#%s", kind, repo, number)
                if key not in self._pending:
                    return
        finally:
            self._runners.pop(key, None)
            if key in self._pending:  # an event slipped in while this runner was finishing
                self._runners[key] = asyncio.create_task(self._run(key))

    async def drain(self) -> None:
        """Wait until every queued job has finished."""
        while self._runners:
            await asyncio.gather(*list(self._runners.values()), return_exceptions=True)

    async def shutdown(self) -> None:
        self._pending.clear()
        tasks = list(self._runners.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
