"""Turn Forgejo webhook deliveries into jobs.

Event names are taken from the X-Forgejo-Event-Type header. A reply typed into an inline thread
arrives as `pull_request_comment` carrying only a comment id, and a submitted review arrives as
`pull_request_review_comment` carrying no ids at all, so both simply ask for the pull request's
threads to be re-scanned. A review request for the bot arrives as
`pull_request_review_request`; it asks for a review, and the job checks the request itself.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any

SYNC = "sync"  # review the pull request if its head has not been reviewed yet
REPLY = "reply"  # answer conversations that are waiting for the bot
UNREQUEST = "unrequest"  # the bot was removed as a reviewer

_SYNC_ACTIONS = {"opened", "reopened", "edited", "synchronized"}
_REQUEST_ACTIONS = {"review_requested", "review_request_removed"}
_REVIEW_EVENTS = {
    "pull_request_review_comment",
    "pull_request_review_approved",
    "pull_request_review_rejected",
}


@dataclass(frozen=True)
class TopLevelComment:
    id: int
    author: str
    body: str


@dataclass(frozen=True)
class Event:
    kind: str
    repo: str
    number: int
    comment: TopLevelComment | None = None


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def mentions(body: str, username: str) -> bool:
    pattern = rf"(?<![\w@.-])@{re.escape(username)}(?![\w-])"
    return re.search(pattern, body, flags=re.IGNORECASE) is not None


def repository_name(payload: dict[str, Any]) -> str | None:
    return (payload.get("repository") or {}).get("full_name")


def parse_event(event_type: str, payload: dict[str, Any], bot_username: str) -> Event | None:
    """The job a delivery asks for, or None if it needs no action."""
    repo = repository_name(payload)
    sender = ((payload.get("sender") or {}).get("login") or "").lower()
    if not repo or sender == bot_username.lower():
        return None
    action = payload.get("action")

    if event_type == "pull_request_review_request" or (
        event_type == "pull_request" and action in _REQUEST_ACTIONS
    ):
        number = payload.get("number") or (payload.get("pull_request") or {}).get("number")
        reviewer = (payload.get("requested_reviewer") or {}).get("login") or ""
        if not number or reviewer.lower() != bot_username.lower():
            return None
        if action == "review_requested":
            return Event(SYNC, repo, int(number))
        if action == "review_request_removed":
            return Event(UNREQUEST, repo, int(number))
        return None

    if event_type in ("pull_request", "pull_request_sync"):
        number = payload.get("number") or (payload.get("pull_request") or {}).get("number")
        if action in _SYNC_ACTIONS and number:
            return Event(SYNC, repo, int(number))
        return None

    if event_type in _REVIEW_EVENTS:
        number = payload.get("number") or (payload.get("pull_request") or {}).get("number")
        return Event(REPLY, repo, int(number)) if number else None

    if event_type == "pull_request_comment":
        number = (payload.get("issue") or {}).get("number")
        comment = payload.get("comment") or {}
        if action != "created" or not number or not comment.get("id"):
            return None
        return Event(
            REPLY,
            repo,
            int(number),
            TopLevelComment(
                id=int(comment["id"]),
                author=(comment.get("user") or {}).get("login") or "",
                body=comment.get("body") or "",
            ),
        )

    return None
