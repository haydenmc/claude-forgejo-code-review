from __future__ import annotations

from forgejo_reviewer.store import ADDRESSED, OPEN, BotComment, Store


def comment(comment_id: int, **overrides) -> BotComment:
    values = dict(
        comment_id=comment_id,
        review_id=1,
        path="a.py",
        line=3,
        side="new",
        body="b",
        status=OPEN,
        created_sha="abc",
    )
    values.update(overrides)
    return BotComment(**values)


def test_state_survives_reopening(tmp_path):
    path = tmp_path / "sub" / "reviewer.db"
    store = Store(path)
    store.set_last_reviewed_sha("a/b", 1, "sha1")
    store.add_comment("a/b", 1, comment(5))
    store.mark_handled("a/b", 9)
    store.close()

    store = Store(path)
    assert store.last_reviewed_sha("a/b", 1) == "sha1"
    assert store.last_reviewed_sha("a/b", 2) is None
    assert store.comments("a/b", 1) == [comment(5)]
    assert store.is_handled("a/b", 9) and not store.is_handled("a/b", 10)


def test_comment_status_and_filtering():
    store = Store(":memory:")
    store.add_comment("a/b", 1, comment(1))
    store.add_comment("a/b", 1, comment(2))
    store.add_comment("a/b", 2, comment(3))
    store.set_comment_status("a/b", 1, ADDRESSED)
    assert [c.comment_id for c in store.comments("a/b", 1, OPEN)] == [2]
    assert [c.comment_id for c in store.comments("a/b", 1)] == [1, 2]


def test_oversize_flag_follows_the_latest_look():
    store = Store(":memory:")
    assert not store.was_oversize("a/b", 1)
    store.set_last_reviewed_sha("a/b", 1, "s1", oversize=True)
    assert store.was_oversize("a/b", 1)
    store.set_last_reviewed_sha("a/b", 1, "s2")
    assert not store.was_oversize("a/b", 1)
    assert store.last_reviewed_sha("a/b", 1) == "s2"


def test_duplicate_deliveries_are_detected():
    store = Store(":memory:")
    assert store.first_delivery("d1")
    assert not store.first_delivery("d1")
    assert store.first_delivery("d2")


def test_job_log_counts_per_pull_request():
    store = Store(":memory:")
    job = store.start_job("a/b", 1, "review")
    store.start_job("a/b", 2, "review")
    store.finish_job(job, "ok", cost_usd=0.1, input_tokens=5, output_tokens=6, turns=2)
    assert store.jobs_last_day("a/b", 1) == 1
    row = store._db.execute("SELECT status, cost_usd, turns FROM jobs WHERE id = ?", (job,))
    assert tuple(row.fetchone()) == ("ok", 0.1, 2)


def test_review_requests_are_remembered_until_cleared(tmp_path):
    path = tmp_path / "reviewer.db"
    store = Store(path)
    assert not store.is_requested("a/b", 1)
    store.set_requested("a/b", 1)
    store.set_requested("a/b", 1)
    store.close()

    store = Store(path)
    assert store.is_requested("a/b", 1) and not store.is_requested("a/b", 2)
    store.clear_requested("a/b", 1)
    assert not store.is_requested("a/b", 1)
