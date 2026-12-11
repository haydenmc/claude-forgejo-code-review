from __future__ import annotations

import re
from dataclasses import replace

import pytest

from forgejo_reviewer.agent import (
    AgentError,
    AgentUsage,
    Finding,
    FollowupOutput,
    Reply,
    ReplyOutput,
    ReviewOutput,
    Verdict,
)
from forgejo_reviewer.events import SYNC, UNREQUEST, TopLevelComment
from forgejo_reviewer.store import ADDRESSED, OBSOLETE, OPEN, RESOLVED
from forgejo_reviewer.threads import NativeThreadActions

from .conftest import BOT, DIFF, REPO, Harness, make_harness

REVIEW = ReviewOutput(
    summary="Adds a divide helper.",
    findings=[
        Finding(path="app.py", line=5, severity="issue", body="Division by zero."),
        Finding(path="app.py", line=4, severity="nit", body="Name is vague."),
    ],
)


def verdicts(status_by_position: list[str], findings: list[Finding] | None = None):
    """A follow-up output giving the listed statuses to the open comments, in prompt order."""

    def build(prompt: str) -> FollowupOutput:
        ids = [int(i) for i in re.findall(r"### Comment (\d+)", prompt)]
        return FollowupOutput(
            summary="Follow-up.",
            verdicts=[
                Verdict(comment_id=i, status=s, note="Checked.")  # type: ignore[arg-type]
                for i, s in zip(ids, status_by_position, strict=True)
            ],
            findings=findings or [],
        )

    return build


def answer_all(prompt: str) -> ReplyOutput:
    ids = [int(i) for i in re.findall(r"### Thread (\d+)", prompt)]
    return ReplyOutput(replies=[Reply(thread_id=i, should_reply=True, body="Answer.") for i in ids])


async def test_initial_review_posts_inline_comments(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)

    assert len(harness.forgejo.reviews) == 1
    review = harness.forgejo.reviews[0]
    assert review["commit_id"] == harness.forgejo.pr.head_sha
    assert review["body"].startswith("Adds a divide helper.")
    assert [(c.path, c.line) for c in harness.forgejo.comments] == [("app.py", 5), ("app.py", 4)]
    assert harness.forgejo.comments[0].body == "**Issue:** Division by zero."
    assert [c.status for c in harness.store.comments(REPO, 1)] == [OPEN, OPEN]
    assert harness.store.last_reviewed_sha(REPO, 1) == harness.forgejo.pr.head_sha


async def test_same_head_is_not_reviewed_twice(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.runner.calls) == 1
    assert len(harness.forgejo.reviews) == 1


async def test_findings_outside_the_diff_go_into_the_summary(harness: Harness):
    harness.runner.queue(
        ReviewOutput(
            summary="Summary.",
            findings=[
                Finding(path="app.py", line=400, severity="issue", body="Far away."),
                Finding(path="other.py", line=1, severity="nit", body="Not in the PR."),
            ],
        )
    )
    await harness.reviewer.sync(REPO, 1)
    assert harness.forgejo.comments == []
    body = harness.forgejo.reviews[0]["body"]
    assert "`app.py:400`: **Issue:** Far away." in body
    assert "`other.py:1`: **Nit:** Not in the PR." in body


async def test_findings_on_one_line_become_one_comment(harness: Harness):
    harness.runner.queue(
        ReviewOutput(
            summary="Summary.",
            findings=[
                Finding(path="app.py", line=5, severity="issue", body="First."),
                Finding(path="app.py", line=5, severity="nit", body="Second."),
            ],
        )
    )
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.forgejo.comments) == 1
    assert harness.forgejo.comments[0].body == "**Issue:** First.\n\n**Nit:** Second."


@pytest.mark.parametrize(
    "overrides",
    [{"draft": True}, {"state": "closed"}, {"merged": True}],
)
async def test_drafts_and_closed_pull_requests_are_skipped(harness: Harness, overrides):
    harness.forgejo.pr = replace(harness.forgejo.pr, **overrides)
    await harness.reviewer.sync(REPO, 1)
    assert harness.runner.calls == []
    assert harness.forgejo.reviews == []


async def test_draft_is_reviewed_once_marked_ready(harness: Harness):
    harness.forgejo.pr = replace(harness.forgejo.pr, draft=True)
    await harness.reviewer.sync(REPO, 1)
    harness.forgejo.pr = replace(harness.forgejo.pr, draft=False)
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput"]


async def test_oversize_diff_is_reported_once_and_reviewed_when_it_shrinks(tmp_path):
    harness = make_harness(tmp_path, max_diff_bytes=50)
    await harness.reviewer.sync(REPO, 1)
    harness.push("b" * 40)
    await harness.reviewer.sync(REPO, 1)
    assert harness.runner.calls == []
    assert len(harness.forgejo.issue_comments) == 1
    assert "larger than" in harness.forgejo.issue_comments[0]

    harness.forgejo.diff = "\n".join(DIFF.splitlines()[:8]) + "\n"
    harness.settings.max_diff_bytes = 10_000
    harness.push("c" * 40)
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput"]  # a first review


async def test_follow_up_closes_addressed_comments_and_adds_new_findings(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, second = harness.store.comments(REPO, 1)

    harness.push("b" * 40)
    new_finding = Finding(path="app.py", line=6, severity="suggestion", body="New point.")
    harness.runner.queue(verdicts(["addressed", "still_open"], [new_finding]))
    await harness.reviewer.sync(REPO, 1)

    statuses = {c.comment_id: c.status for c in harness.store.comments(REPO, 1)}
    assert statuses[first.comment_id] == ADDRESSED
    assert statuses[second.comment_id] == OPEN

    # The addressed thread got a reply in place; the open one was left alone.
    in_first_thread = [c for c in harness.forgejo.comments if (c.path, c.line) == ("app.py", 5)]
    assert in_first_thread[-1].body.startswith("Addressed in `bbbbbbbbbb`.")
    assert in_first_thread[-1].review_id == first.review_id
    assert len([c for c in harness.forgejo.comments if (c.path, c.line) == ("app.py", 4)]) == 1

    # One new review on the new head, carrying only the new finding.
    assert len(harness.forgejo.reviews) == 2
    review = harness.forgejo.reviews[1]
    assert review["commit_id"] == "b" * 40
    assert "Earlier comments: 1 addressed, 1 still open." in review["body"]
    new_comments = [c for c in harness.forgejo.comments if c.review_id == review["id"]]
    assert [c.body for c in new_comments] == ["**Suggestion:** New point."]
    assert harness.forgejo.resolved_calls == []  # not possible before Forgejo 18


async def test_follow_up_prompt_lists_only_open_comments(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, second = harness.store.comments(REPO, 1)

    harness.push("b" * 40)
    harness.runner.queue(verdicts(["obsolete", "still_open"]))
    await harness.reviewer.sync(REPO, 1)
    assert harness.store.comments(REPO, 1)[0].status == OBSOLETE

    harness.push("c" * 40)
    harness.runner.queue(verdicts(["still_open"]))
    await harness.reviewer.sync(REPO, 1)
    prompt = harness.runner.calls[-1][1]
    assert f"### Comment {second.comment_id} " in prompt
    assert f"### Comment {first.comment_id} " not in prompt


async def test_follow_up_respects_threads_resolved_by_a_person(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, second = harness.store.comments(REPO, 1)
    harness.forgejo.resolve_in_ui(first.comment_id)

    harness.push("b" * 40)
    harness.runner.queue(verdicts(["still_open"]))
    await harness.reviewer.sync(REPO, 1)

    statuses = {c.comment_id: c.status for c in harness.store.comments(REPO, 1)}
    assert statuses[first.comment_id] == RESOLVED
    assert f"### Comment {first.comment_id} " not in harness.runner.calls[-1][1]


async def test_follow_up_ignores_verdicts_for_unknown_comments(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    harness.push("b" * 40)
    harness.runner.queue(
        FollowupOutput(
            summary="s", verdicts=[Verdict(comment_id=99999, status="addressed", note="n")]
        )
    )
    await harness.reviewer.sync(REPO, 1)
    assert [c.status for c in harness.store.comments(REPO, 1)] == [OPEN, OPEN]


async def test_follow_up_after_force_push_says_no_incremental_diff(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    harness.workspace.incremental = None
    harness.push("b" * 40)
    harness.runner.queue(verdicts(["still_open", "still_open"]))
    await harness.reviewer.sync(REPO, 1)
    assert "no longer available" in harness.runner.calls[-1][1]


async def test_follow_up_resolves_conversations_on_forgejo_18(tmp_path):
    harness = make_harness(tmp_path, actions_cls=NativeThreadActions)
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, _ = harness.store.comments(REPO, 1)
    harness.push("b" * 40)
    harness.runner.queue(verdicts(["addressed", "still_open"]))
    await harness.reviewer.sync(REPO, 1)
    assert harness.forgejo.resolved_calls == [first.comment_id]


async def test_failed_agent_run_is_recorded_and_retried_on_the_next_event(harness: Harness):
    harness.runner.queue(AgentError("boom", AgentUsage(cost_usd=0.5, turns=7)))
    with pytest.raises(AgentError):
        await harness.reviewer.sync(REPO, 1)
    assert harness.store.last_reviewed_sha(REPO, 1) is None
    assert harness.forgejo.reviews == []
    row = harness.store._db.execute("SELECT status, cost_usd, turns, error FROM jobs").fetchone()
    assert tuple(row) == ("failed", 0.5, 7, "boom")

    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.forgejo.reviews) == 1


async def test_daily_cap_stops_further_agent_runs(tmp_path):
    harness = make_harness(tmp_path, max_jobs_per_pr_per_day=1)
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    harness.push("b" * 40)
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.runner.calls) == 1
    assert harness.store.last_reviewed_sha(REPO, 1) == "a" * 40  # picked up again later


async def test_reply_in_a_thread_the_bot_started(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, _ = harness.store.comments(REPO, 1)
    harness.forgejo.add_comment(first.review_id, "alice", "Are you sure?", "app.py", 5)

    harness.runner.queue(answer_all)
    await harness.reviewer.reply(REPO, 1, [])

    thread = [c for c in harness.forgejo.comments if (c.path, c.line) == ("app.py", 5)]
    assert [c.author for c in thread] == [BOT, "alice", BOT]
    assert thread[-1].body == "Answer."
    prompt = harness.runner.calls[-1][1]
    assert "Are you sure?" in prompt and "Division by zero." in prompt

    # Nothing is waiting any more, so a second scan does not call the agent.
    await harness.reviewer.reply(REPO, 1, [])
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput", "ReplyOutput"]


async def test_reply_only_where_the_bot_is_involved(harness: Harness):
    harness.forgejo.human_review("alice", "A note for bob.", "app.py", 4)
    await harness.reviewer.reply(REPO, 1, [])
    assert harness.runner.calls == []

    mention = harness.forgejo.human_review("alice", f"@{BOT} is this ok?", "app.py", 5)
    harness.runner.queue(answer_all)
    await harness.reviewer.reply(REPO, 1, [])
    replies = [c for c in harness.forgejo.comments if c.author == BOT]
    assert [(c.review_id, c.line) for c in replies] == [(mention.review_id, 5)]


async def test_no_reply_when_the_agent_declines_and_it_is_not_asked_again(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, _ = harness.store.comments(REPO, 1)
    harness.forgejo.add_comment(first.review_id, "alice", "Thanks!", "app.py", 5)

    harness.runner.queue(ReplyOutput(replies=[Reply(thread_id=1, should_reply=False)]))
    await harness.reviewer.reply(REPO, 1, [])
    await harness.reviewer.reply(REPO, 1, [])
    assert [c.author for c in harness.forgejo.comments if c.line == 5] == [BOT, "alice"]
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput", "ReplyOutput"]


async def test_resolved_threads_are_not_answered(harness: Harness):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, _ = harness.store.comments(REPO, 1)
    harness.forgejo.add_comment(first.review_id, "alice", "Fixed.", "app.py", 5)
    harness.forgejo.resolve_in_ui(first.comment_id)
    await harness.reviewer.reply(REPO, 1, [])
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput"]


async def test_top_level_mention_is_answered_once(harness: Harness):
    mention = TopLevelComment(id=7, author="alice", body=f"@{BOT} what does this do?")
    other = TopLevelComment(id=8, author="alice", body="no mention here")
    harness.runner.queue(answer_all)
    await harness.reviewer.reply(REPO, 1, [mention, other, mention])
    assert harness.forgejo.issue_comments == [f"> @{BOT} what does this do?\n\n@alice Answer."]
    await harness.reviewer.reply(REPO, 1, [mention])
    assert len(harness.runner.calls) == 1


async def test_inline_reply_delivered_as_comment_event_is_not_treated_as_top_level(
    harness: Harness,
):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    first, _ = harness.store.comments(REPO, 1)
    reply = harness.forgejo.add_comment(first.review_id, "alice", f"@{BOT} why?", "app.py", 5)

    harness.runner.queue(answer_all)
    trigger = TopLevelComment(id=reply.id, author="alice", body=reply.body)
    await harness.reviewer.reply(REPO, 1, [trigger])
    assert harness.forgejo.issue_comments == []
    assert harness.forgejo.comments[-1].review_id == first.review_id
    assert harness.runner.calls[-1][1].count("### Thread ") == 1


async def test_oversize_pull_request_is_reviewed_after_the_limit_is_raised(tmp_path, caplog):
    harness = make_harness(tmp_path, max_diff_bytes=50)
    with caplog.at_level("INFO"):
        await harness.reviewer.sync(REPO, 1)
        await harness.reviewer.sync(REPO, 1)  # same head, still too large
    assert harness.runner.calls == []
    assert len(harness.forgejo.issue_comments) == 1  # told once, not on every event
    assert caplog.text.count("over the 50 byte limit; not reviewing") == 2

    harness.settings.max_diff_bytes = 10_000
    harness.runner.queue(REVIEW)
    with caplog.at_level("INFO"):
        await harness.reviewer.sync(REPO, 1)  # same head, no new push
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput"]
    assert "starting review of aaaaaaaaaa" in caplog.text
    assert not harness.store.was_oversize(REPO, 1)


async def test_repeat_event_for_a_reviewed_head_says_so(harness: Harness, caplog):
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    with caplog.at_level("INFO"):
        await harness.reviewer.sync(REPO, 1)
    assert "already reviewed, nothing to do" in caplog.text


# -- request-only mode ------------------------------------------------------


def requested_harness(tmp_path) -> Harness:
    return make_harness(tmp_path, review_trigger="requested")


def request_bot(harness: Harness, requested: bool = True) -> None:
    harness.forgejo.pr = replace(
        harness.forgejo.pr, requested_reviewers=(BOT.upper(),) if requested else ()
    )


async def test_requested_mode_skips_pull_requests_the_bot_was_not_requested_on(tmp_path):
    harness = requested_harness(tmp_path)
    harness.forgejo.human_review("alice", f"@{BOT} what about this?", "app.py", 5)
    mention = TopLevelComment(id=900, author="alice", body=f"@{BOT} hello")
    await harness.reviewer.sync(REPO, 1)
    await harness.reviewer.reply(REPO, 1, [mention])
    assert harness.runner.calls == []
    assert harness.forgejo.reviews == [] and harness.forgejo.issue_comments == []
    assert not harness.store.is_requested(REPO, 1)


async def test_requested_mode_keeps_following_up_after_forgejo_clears_the_request(tmp_path):
    harness = requested_harness(tmp_path)
    request_bot(harness)
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.forgejo.reviews) == 1
    assert harness.store.is_requested(REPO, 1)

    # Forgejo removes the request once the bot has posted its review.
    request_bot(harness, requested=False)
    harness.push("b" * 40)
    harness.runner.queue(verdicts(["still_open", "still_open"]))
    await harness.reviewer.sync(REPO, 1)
    assert [name for name, _ in harness.runner.calls] == ["ReviewOutput", "FollowupOutput"]
    assert len(harness.forgejo.reviews) == 2


async def test_requested_mode_stops_once_the_bot_is_removed_as_reviewer(tmp_path):
    harness = requested_harness(tmp_path)
    request_bot(harness)
    harness.runner.queue(REVIEW)
    await harness.reviewer.handle(REPO, 1, SYNC, [])

    request_bot(harness, requested=False)
    await harness.reviewer.handle(REPO, 1, UNREQUEST, [])
    harness.push("b" * 40)
    await harness.reviewer.handle(REPO, 1, SYNC, [])
    assert len(harness.runner.calls) == 1
    assert not harness.store.is_requested(REPO, 1)


async def test_requested_mode_remembers_a_request_on_a_draft(tmp_path):
    harness = requested_harness(tmp_path)
    request_bot(harness)
    harness.forgejo.pr = replace(harness.forgejo.pr, draft=True)
    await harness.reviewer.sync(REPO, 1)
    assert harness.runner.calls == []

    harness.forgejo.pr = replace(harness.forgejo.pr, draft=False, requested_reviewers=())
    harness.runner.queue(REVIEW)
    await harness.reviewer.sync(REPO, 1)
    assert len(harness.forgejo.reviews) == 1


async def test_requested_mode_answers_mentions_on_requested_pull_requests(tmp_path):
    harness = requested_harness(tmp_path)
    harness.store.set_requested(REPO, 1)
    harness.runner.queue(answer_all)
    mention = TopLevelComment(id=900, author="alice", body=f"@{BOT} hello")
    await harness.reviewer.reply(REPO, 1, [mention])
    assert len(harness.forgejo.issue_comments) == 1
