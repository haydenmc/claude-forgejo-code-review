from __future__ import annotations

import hashlib
import hmac

import pytest

from forgejo_reviewer.events import (
    REPLY,
    SYNC,
    UNREQUEST,
    mentions,
    parse_event,
    verify_signature,
)

from .conftest import BOT, fixture


def parse(name: str, bot: str = BOT):
    data = fixture(name)
    return parse_event(data["event_type"], data["payload"], bot)


def test_opened_pull_request_asks_for_a_review():
    event = parse("pull_request_opened")
    assert (event.kind, event.repo, event.number, event.comment) == (SYNC, "alice/demo", 1, None)


def test_push_to_pull_request_asks_for_a_review():
    assert fixture("pull_request_synchronized")["event_type"] == "pull_request_sync"
    assert parse("pull_request_synchronized").kind == SYNC


def test_submitted_review_asks_for_a_thread_scan():
    event = parse("review_submitted")
    assert (event.kind, event.number, event.comment) == (REPLY, 1, None)


def test_comment_asks_for_a_thread_scan_and_carries_the_comment():
    event = parse("comment_created")
    assert event.kind == REPLY and event.number == 1
    assert (event.comment.id, event.comment.author) == (12, "alice")
    assert event.comment.body == "@review-bot please look again"


def test_the_bots_own_events_are_ignored():
    assert parse("review_submitted_by_bot") is None
    assert parse("comment_created", bot="Alice") is None


@pytest.mark.parametrize("action", ["closed", "labeled", "assigned"])
def test_other_pull_request_actions_are_ignored(action):
    data = fixture("pull_request_opened")
    data["payload"]["action"] = action
    assert parse_event(data["event_type"], data["payload"], BOT) is None


def test_edited_or_deleted_comments_and_unknown_events_are_ignored():
    data = fixture("comment_created")
    for action in ("edited", "deleted"):
        data["payload"]["action"] = action
        assert parse_event(data["event_type"], data["payload"], BOT) is None
    assert parse_event("push", fixture("pull_request_opened")["payload"], BOT) is None


def test_signature():
    body = b'{"a": 1}'
    good = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret", body, good)
    assert verify_signature("s3cret", body, good.upper())
    assert not verify_signature("s3cret", body + b" ", good)
    assert not verify_signature("other", body, good)
    assert not verify_signature("s3cret", body, None)
    assert not verify_signature("", body, hmac.new(b"", body, hashlib.sha256).hexdigest())


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("@review-bot hi", True),
        ("hey @Review-Bot, look", True),
        ("(@review-bot)", True),
        ("@review-bot-2 hi", False),
        ("@review-botty", False),
        ("mail me at x@review-bot", False),
        ("no mention", False),
    ],
)
def test_mentions(body, expected):
    assert mentions(body, BOT) is expected


def test_review_request_for_the_bot_asks_for_a_review():
    event = parse("review_requested")
    assert (event.kind, event.repo, event.number) == (SYNC, "alice/demo", 1)


def test_review_request_under_the_generic_pull_request_type_is_understood():
    data = fixture("review_requested")
    assert parse_event("pull_request", data["payload"], BOT).kind == SYNC


def test_removed_review_request_for_the_bot_is_reported():
    data = fixture("review_requested")
    data["payload"]["action"] = "review_request_removed"
    assert parse_event(data["event_type"], data["payload"], BOT).kind == UNREQUEST


def test_review_requests_for_someone_else_are_ignored():
    data = fixture("review_requested")
    data["payload"]["requested_reviewer"] = {"login": "carol"}
    assert parse_event(data["event_type"], data["payload"], BOT) is None


def test_request_removed_by_the_bots_own_review_is_ignored():
    data = fixture("review_requested")
    data["payload"]["action"] = "review_request_removed"
    data["payload"]["sender"] = {"login": BOT}
    assert parse_event(data["event_type"], data["payload"], BOT) is None
