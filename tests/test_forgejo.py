from __future__ import annotations

import json

import httpx
import pytest

from forgejo_reviewer.forgejo import Forgejo, ForgejoError, PullRequest, ReviewComment
from forgejo_reviewer.threads import (
    LegacyThreadActions,
    NativeThreadActions,
    group_threads,
    thread_actions_for,
)


def api_comment(comment_id, review_id, user, position=0, original_position=0, resolver=None):
    return {
        "id": comment_id,
        "pull_request_review_id": review_id,
        "user": {"login": user},
        "body": f"body {comment_id}",
        "path": "a.py",
        "position": position,
        "original_position": original_position,
        "resolver": resolver,
        "created_at": "2026-01-01T00:00:00Z",
    }


class Server:
    """Records requests and serves canned Forgejo responses."""

    def __init__(self):
        self.requests: list[tuple[str, str, dict | None]] = []
        self.reviews = [
            {"id": 1, "state": "COMMENT", "comments_count": 2},
            {"id": 2, "state": "PENDING", "comments_count": 1},
            {"id": 3, "state": "APPROVED", "comments_count": 0},
            {"id": 4, "state": "COMMENT", "comments_count": 1},
        ]
        self.comments = {
            1: [api_comment(11, 1, "bot", position=5), api_comment(13, 1, "alice", position=5)],
            4: [api_comment(12, 4, "alice", original_position=9, resolver={"login": "alice"})],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/api/v1")
        self.requests.append((request.method, path, body))
        assert request.headers["authorization"] == "token secret-token"
        if path == "/version":
            return httpx.Response(200, json={"version": "15.0.12+gitea-1.22.0"})
        if path.endswith("/reviews") and request.method == "GET":
            page = int(request.url.params["page"])
            chunk = self.reviews[(page - 1) * 2 : page * 2]  # server caps pages at two items
            return httpx.Response(200, json=chunk, headers={"x-total-count": "4"})
        if path.endswith("/reviews") and request.method == "POST":
            return httpx.Response(200, json={"id": 77})
        if "/reviews/" in path and path.endswith("/comments") and request.method == "GET":
            return httpx.Response(200, json=self.comments[int(path.split("/")[-2])])
        if path.endswith("/missing"):
            return httpx.Response(404, text="not found")
        return httpx.Response(200, json={"id": 500})


@pytest.fixture
def server():
    return Server()


@pytest.fixture
async def forgejo(server):
    client = Forgejo("http://forgejo.test/", "secret-token", transport=httpx.MockTransport(server))
    yield client
    await client.aclose()


async def test_version(forgejo):
    assert await forgejo.major_version() == 15


async def test_all_review_comments_pages_and_skips_pending_and_empty_reviews(forgejo, server):
    comments = await forgejo.all_review_comments("a/b", 1)
    assert [c.id for c in comments] == [11, 12, 13]
    assert (comments[0].line, comments[0].side, comments[0].resolved) == (5, "new", False)
    assert (comments[1].line, comments[1].side, comments[1].resolved) == (9, "old", True)
    fetched = [p for m, p, _ in server.requests if p.endswith("/comments")]
    assert fetched == [
        "/repos/a/b/pulls/1/reviews/1/comments",
        "/repos/a/b/pulls/1/reviews/4/comments",
    ]


async def test_create_review_is_always_a_plain_comment_review(forgejo, server):
    review_id = await forgejo.create_review(
        "a/b",
        1,
        commit_id="abc",
        body="summary",
        comments=[{"path": "a.py", "body": "x", "new_position": 3}],
    )
    assert review_id == 77
    assert server.requests[-1] == (
        "POST",
        "/repos/a/b/pulls/1/reviews",
        {
            "event": "COMMENT",
            "body": "summary",
            "commit_id": "abc",
            "comments": [{"path": "a.py", "body": "x", "new_position": 3}],
        },
    )


async def test_errors_carry_the_status(forgejo):
    with pytest.raises(ForgejoError, match="404"):
        await forgejo._request("GET", "/missing")


def test_threads_group_by_review_path_line_and_side():
    comments = [
        ReviewComment.from_api(api_comment(1, 1, "bot", position=5)),
        ReviewComment.from_api(api_comment(4, 1, "alice", position=5)),
        ReviewComment.from_api(api_comment(2, 1, "bot", position=6)),
        ReviewComment.from_api(api_comment(3, 2, "alice", position=5)),
        ReviewComment.from_api(api_comment(5, 1, "bot", original_position=5)),
    ]
    threads = group_threads(comments)
    assert [[c.id for c in t.comments] for t in threads] == [[1, 4], [2], [3], [5]]
    assert threads[0].root.id == 1 and threads[0].last.id == 4
    assert threads[0].has_author("BOT") and not threads[2].has_author("bot")


async def test_legacy_reply_adds_a_comment_to_the_threads_review(forgejo, server):
    thread = group_threads(
        [ReviewComment.from_api(api_comment(12, 4, "alice", original_position=9))]
    )[0]
    actions = thread_actions_for(forgejo, 15)
    assert isinstance(actions, LegacyThreadActions) and not actions.can_resolve
    await actions.reply("a/b", 1, thread, "hello")
    assert server.requests[-1] == (
        "POST",
        "/repos/a/b/pulls/1/reviews/4/comments",
        {"path": "a.py", "body": "hello", "old_position": 9},
    )
    before = len(server.requests)
    assert await actions.resolve("a/b", thread) is False
    assert len(server.requests) == before


async def test_native_reply_and_resolve_use_the_forgejo_18_endpoints(forgejo, server):
    thread = group_threads([ReviewComment.from_api(api_comment(12, 4, "alice", position=9))])[0]
    actions = thread_actions_for(forgejo, 18)
    assert isinstance(actions, NativeThreadActions) and actions.can_resolve
    await actions.reply("a/b", 1, thread, "hello")
    assert server.requests[-1] == (
        "POST",
        "/repos/a/b/pulls/1/comments/12/replies",
        {"body": "hello"},
    )
    assert await actions.resolve("a/b", thread) is True
    assert server.requests[-1] == ("POST", "/repos/a/b/pulls/comments/12/resolve", None)


def test_pull_request_lists_requested_reviewers():
    pr = PullRequest.from_api(
        "a/b",
        {"number": 3, "requested_reviewers": [{"login": "review-bot"}, {"login": "carol"}]},
    )
    assert pr.requested_reviewers == ("review-bot", "carol")
    assert (
        PullRequest.from_api("a/b", {"number": 3, "requested_reviewers": None}).requested_reviewers
        == ()
    )
