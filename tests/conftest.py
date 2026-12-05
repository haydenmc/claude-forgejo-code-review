from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from forgejo_reviewer.agent import AgentUsage
from forgejo_reviewer.config import Settings
from forgejo_reviewer.forgejo import PullRequest, ReviewComment
from forgejo_reviewer.jobs import Reviewer
from forgejo_reviewer.store import Store
from forgejo_reviewer.threads import LegacyThreadActions

FIXTURES = Path(__file__).parent / "fixtures"
BOT = "review-bot"
REPO = "alice/demo"

DIFF = """\
diff --git a/app.py b/app.py
index 1111111..2222222 100644
--- a/app.py
+++ b/app.py
@@ -1,5 +1,9 @@
 import sys


+def divide(a, b):
+    return a / b
+
+
 def main():
     return 0
"""


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "forgejo_url": "http://forgejo.test",
        "forgejo_token": "token",
        "webhook_secret": "s3cret",
        "repos": ["alice/*"],
        "data_dir": tmp_path,
        "debounce_seconds": 0,
    }
    values.update(overrides)
    return Settings(**values)


@dataclass
class FakeForgejo:
    """In-memory stand-in for the Forgejo client, with the same threading rules as Forgejo 15."""

    pr: PullRequest
    diff: str = DIFF
    comments: list[ReviewComment] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    issue_comments: list[str] = field(default_factory=list)
    resolved_calls: list[int] = field(default_factory=list)
    next_id: int = 100

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def add_comment(
        self, review_id: int, author: str, body: str, path: str, line: int, side: str = "new"
    ) -> ReviewComment:
        comment = ReviewComment(
            id=self._id(),
            review_id=review_id,
            author=author,
            body=body,
            path=path,
            line=line,
            side=side,
            resolved=False,
            created_at="",
        )
        self.comments.append(comment)
        return comment

    def resolve_in_ui(self, comment_id: int) -> None:
        self.comments = [
            replace(c, resolved=True) if c.id == comment_id else c for c in self.comments
        ]

    def human_review(self, author: str, body: str, path: str, line: int) -> ReviewComment:
        return self.add_comment(self._id(), author, body, path, line)

    # -- client interface ---------------------------------------------------
    async def pull_request(self, repo: str, number: int) -> PullRequest:
        return self.pr

    async def pull_request_diff(self, repo: str, number: int) -> str:
        return self.diff

    async def all_review_comments(self, repo: str, number: int) -> list[ReviewComment]:
        return sorted(self.comments, key=lambda c: c.id)

    async def review_comments(self, repo: str, number: int, review_id: int) -> list[ReviewComment]:
        return [c for c in self.comments if c.review_id == review_id]

    async def create_review(
        self, repo: str, number: int, *, commit_id: str, body: str, comments: list[dict[str, Any]]
    ) -> int:
        review_id = self._id()
        self.reviews.append({"id": review_id, "commit_id": commit_id, "body": body})
        for item in comments:
            old = item.get("old_position")
            self.add_comment(
                review_id,
                BOT,
                item["body"],
                item["path"],
                old or item["new_position"],
                "old" if old else "new",
            )
        return review_id

    async def add_review_comment(
        self, repo: str, number: int, review_id: int, *, path: str, line: int, side: str, body: str
    ) -> int:
        return self.add_comment(review_id, BOT, body, path, line, side).id

    async def create_issue_comment(self, repo: str, number: int, body: str) -> int:
        self.issue_comments.append(body)
        return self._id()

    async def reply_to_review_comment(
        self, repo: str, number: int, comment_id: int, body: str
    ) -> int:
        root = next(c for c in self.comments if c.id == comment_id)
        return self.add_comment(root.review_id, BOT, body, root.path, root.line, root.side).id

    async def resolve_conversation(self, repo: str, comment_id: int) -> None:
        self.resolved_calls.append(comment_id)
        self.resolve_in_ui(comment_id)


class FakeCheckout:
    def __init__(self, path: Path, incremental: str | None):
        self.path = path
        self._incremental = incremental

    async def diff_since(self, old_sha: str) -> str | None:
        return self._incremental


class FakeWorkspace:
    def __init__(self, path: Path):
        self.path = path
        self.incremental: str | None = "diff --git a/app.py b/app.py\n"
        self.checkouts: list[str] = []

    @contextlib.asynccontextmanager
    async def checkout(self, repo: str, number: int, head_sha: str):
        self.checkouts.append(head_sha)
        yield FakeCheckout(self.path, self.incremental)


class ScriptedRunner:
    """Returns queued outputs (or the result of a callable given the prompt) in order."""

    def __init__(self) -> None:
        self.outputs: list[Any] = []
        self.calls: list[tuple[str, str]] = []

    def queue(self, *outputs: Any) -> None:
        self.outputs.extend(outputs)

    async def __call__(self, prompt: str, schema: type, cwd: Path):
        self.calls.append((schema.__name__, prompt))
        output = self.outputs.pop(0)
        if callable(output):
            output = output(prompt)
        if isinstance(output, Exception):
            raise output
        assert isinstance(output, schema), f"expected {schema.__name__}, got {type(output)}"
        return output, AgentUsage(cost_usd=0.02, input_tokens=1000, output_tokens=100, turns=3)


def make_pr(head_sha: str = "a" * 40, **overrides: Any) -> PullRequest:
    values: dict[str, Any] = {
        "repo": REPO,
        "number": 1,
        "title": "Add divide",
        "body": "Adds a helper.",
        "author": "alice",
        "state": "open",
        "draft": False,
        "merged": False,
        "head_sha": head_sha,
        "head_ref": "feature",
        "base_ref": "main",
        "merge_base": "0" * 40,
    }
    values.update(overrides)
    return PullRequest(**values)


@dataclass
class Harness:
    reviewer: Reviewer
    forgejo: FakeForgejo
    store: Store
    runner: ScriptedRunner
    workspace: FakeWorkspace
    settings: Settings

    def push(self, head_sha: str) -> None:
        self.forgejo.pr = replace(self.forgejo.pr, head_sha=head_sha)


def make_harness(tmp_path: Path, *, actions_cls: type = LegacyThreadActions, **settings: Any):
    config = make_settings(tmp_path, **settings)
    forgejo = FakeForgejo(pr=make_pr())
    store = Store(":memory:")
    runner = ScriptedRunner()
    workspace = FakeWorkspace(tmp_path)
    reviewer = Reviewer(
        settings=config,
        forgejo=forgejo,  # type: ignore[arg-type]
        store=store,
        workspace=workspace,  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
        actions=actions_cls(forgejo),
        bot_username=BOT,
    )
    return Harness(reviewer, forgejo, store, runner, workspace, config)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return make_harness(tmp_path)
