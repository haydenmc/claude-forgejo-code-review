from __future__ import annotations

import asyncio

from forgejo_reviewer.events import REPLY, SYNC, UNREQUEST, Event, TopLevelComment
from forgejo_reviewer.queue import PRQueue


class Recorder:
    def __init__(self, delay: float = 0.0, fail: bool = False):
        self.calls: list[tuple[str, int, str, list[int]]] = []
        self.running = 0
        self.max_running = 0
        self.running_per_pr: dict[tuple[str, int], int] = {}
        self.overlap = False
        self._delay = delay
        self._fail = fail

    async def __call__(self, repo, number, kind, comments):
        key = (repo, number)
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.running_per_pr[key] = self.running_per_pr.get(key, 0) + 1
        self.overlap = self.overlap or self.running_per_pr[key] > 1
        self.calls.append((repo, number, kind, [c.id for c in comments]))
        await asyncio.sleep(self._delay)
        self.running -= 1
        self.running_per_pr[key] -= 1
        if self._fail:
            raise RuntimeError("job failed")


def comment(comment_id: int) -> TopLevelComment:
    return TopLevelComment(comment_id, "alice", "body")


async def test_burst_of_events_becomes_one_job_per_kind():
    recorder = Recorder()
    queue = PRQueue(recorder, debounce_seconds=0.01, max_concurrent=2)
    for _ in range(5):
        queue.submit(Event(SYNC, "a/b", 1))
    queue.submit(Event(REPLY, "a/b", 1, comment(1)))
    queue.submit(Event(REPLY, "a/b", 1, comment(2)))
    await queue.drain()
    assert recorder.calls == [("a/b", 1, SYNC, []), ("a/b", 1, REPLY, [1, 2])]
    assert queue.active == 0


async def test_event_during_a_running_job_triggers_another_pass_without_overlap():
    recorder = Recorder(delay=0.05)
    queue = PRQueue(recorder, debounce_seconds=0.01, max_concurrent=4)
    queue.submit(Event(SYNC, "a/b", 1))
    await asyncio.sleep(0.03)  # the first job is now running
    queue.submit(Event(SYNC, "a/b", 1))
    await queue.drain()
    assert [c[2] for c in recorder.calls] == [SYNC, SYNC]
    assert not recorder.overlap


async def test_different_pull_requests_run_side_by_side_up_to_the_limit():
    recorder = Recorder(delay=0.05)
    queue = PRQueue(recorder, debounce_seconds=0.0, max_concurrent=2)
    for number in range(1, 5):
        queue.submit(Event(SYNC, "a/b", number))
    await queue.drain()
    assert len(recorder.calls) == 4
    assert recorder.max_running == 2


async def test_a_failing_job_does_not_stop_the_queue():
    recorder = Recorder(fail=True)
    queue = PRQueue(recorder, debounce_seconds=0.0, max_concurrent=1)
    queue.submit(Event(SYNC, "a/b", 1))
    queue.submit(Event(REPLY, "a/b", 1))
    await queue.drain()
    queue.submit(Event(SYNC, "a/b", 1))
    await queue.drain()
    assert [c[2] for c in recorder.calls] == [SYNC, REPLY, SYNC]


async def test_a_removed_request_is_applied_before_the_review():
    recorder = Recorder()
    queue = PRQueue(recorder, debounce_seconds=0.01, max_concurrent=1)
    queue.submit(Event(SYNC, "a/b", 1))
    queue.submit(Event(REPLY, "a/b", 1))
    queue.submit(Event(UNREQUEST, "a/b", 1))
    await queue.drain()
    assert [c[2] for c in recorder.calls] == [UNREQUEST, SYNC, REPLY]
