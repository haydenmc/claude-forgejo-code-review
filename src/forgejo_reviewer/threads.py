"""Inline comment threads, and the version-dependent actions on them.

Forgejo 15-17: a reply is a comment added to the thread's review at the same path and line, and
conversations cannot be resolved through the API.
Forgejo 18+: dedicated reply and resolve endpoints.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .forgejo import Forgejo, ReviewComment


@dataclass(frozen=True)
class Thread:
    comments: tuple[ReviewComment, ...]  # oldest first

    @property
    def root(self) -> ReviewComment:
        return self.comments[0]

    @property
    def last(self) -> ReviewComment:
        return self.comments[-1]

    @property
    def resolved(self) -> bool:
        return any(comment.resolved for comment in self.comments)

    def has_author(self, login: str) -> bool:
        return any(comment.author.lower() == login.lower() for comment in self.comments)


def group_threads(comments: list[ReviewComment]) -> list[Thread]:
    """Group comments the way Forgejo displays them: by review, path, line and side."""
    groups: dict[tuple[int, str, int, str], list[ReviewComment]] = {}
    for comment in sorted(comments, key=lambda c: c.id):
        groups.setdefault((comment.review_id, comment.path, comment.line, comment.side), []).append(
            comment
        )
    return [Thread(tuple(group)) for group in groups.values()]


class ThreadActions(Protocol):
    can_resolve: bool

    async def reply(self, repo: str, number: int, thread: Thread, body: str) -> int: ...

    async def resolve(self, repo: str, thread: Thread) -> bool: ...


class LegacyThreadActions:
    """Forgejo before 18."""

    can_resolve = False

    def __init__(self, forgejo: Forgejo):
        self._forgejo = forgejo

    async def reply(self, repo: str, number: int, thread: Thread, body: str) -> int:
        root = thread.root
        return await self._forgejo.add_review_comment(
            repo, number, root.review_id, path=root.path, line=root.line, side=root.side, body=body
        )

    async def resolve(self, repo: str, thread: Thread) -> bool:
        return False


class NativeThreadActions:
    """Forgejo 18 and later."""

    can_resolve = True

    def __init__(self, forgejo: Forgejo):
        self._forgejo = forgejo

    async def reply(self, repo: str, number: int, thread: Thread, body: str) -> int:
        return await self._forgejo.reply_to_review_comment(repo, number, thread.root.id, body)

    async def resolve(self, repo: str, thread: Thread) -> bool:
        await self._forgejo.resolve_conversation(repo, thread.root.id)
        return True


def thread_actions_for(forgejo: Forgejo, major_version: int) -> ThreadActions:
    return NativeThreadActions(forgejo) if major_version >= 18 else LegacyThreadActions(forgejo)
