"""Minimal async client for the parts of the Forgejo API the reviewer uses."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

PAGE_SIZE = 50


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int
    title: str
    body: str
    author: str
    state: str
    draft: bool
    merged: bool
    head_sha: str
    head_ref: str
    base_ref: str
    merge_base: str
    requested_reviewers: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, repo: str, data: dict[str, Any]) -> PullRequest:
        return cls(
            repo=repo,
            number=int(data["number"]),
            title=data.get("title") or "",
            body=data.get("body") or "",
            author=(data.get("user") or {}).get("login") or "",
            state=data.get("state") or "",
            draft=bool(data.get("draft")),
            merged=bool(data.get("merged")),
            head_sha=(data.get("head") or {}).get("sha") or "",
            head_ref=(data.get("head") or {}).get("ref") or "",
            base_ref=(data.get("base") or {}).get("ref") or "",
            merge_base=data.get("merge_base") or "",
            requested_reviewers=tuple(
                user.get("login") or "" for user in data.get("requested_reviewers") or []
            ),
        )


@dataclass(frozen=True)
class ReviewComment:
    """An inline comment. `line` is a file line number; `side` says in which version."""

    id: int
    review_id: int
    author: str
    body: str
    path: str
    line: int
    side: str  # "new" or "old"
    resolved: bool
    created_at: str

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> ReviewComment:
        old = int(data.get("original_position") or 0)
        new = int(data.get("position") or 0)
        return cls(
            id=int(data["id"]),
            review_id=int(data.get("pull_request_review_id") or 0),
            author=(data.get("user") or {}).get("login") or "",
            body=data.get("body") or "",
            path=data.get("path") or "",
            line=old if old > 0 and new == 0 else new,
            side="old" if old > 0 and new == 0 else "new",
            resolved=data.get("resolver") is not None,
            created_at=data.get("created_at") or "",
        )


def position_fields(line: int, side: str) -> dict[str, int]:
    return {"old_position": line} if side == "old" else {"new_position": line}


class ForgejoError(Exception):
    pass


class Forgejo:
    def __init__(
        self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v1",
            headers={"Authorization": f"token {token}", "Accept": "application/json"},
            timeout=60,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self._http.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise ForgejoError(
                f"{method} {path} failed with {response.status_code}: {response.text[:300]}"
            )
        return response

    async def _paginate(self, path: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._request("GET", path, params={"page": page, "limit": PAGE_SIZE})
            batch = response.json()
            if not batch:
                return items
            items.extend(batch)
            # The server may cap the page size below what was asked for, so only an empty
            # page (or the reported total) ends the listing.
            total = response.headers.get("x-total-count")
            if total is not None and len(items) >= int(total):
                return items
            page += 1

    # -- server -------------------------------------------------------------
    async def version(self) -> str:
        return (await self._request("GET", "/version")).json()["version"]

    async def major_version(self) -> int:
        match = re.match(r"(\d+)", await self.version())
        return int(match.group(1)) if match else 0

    async def whoami(self) -> str:
        return (await self._request("GET", "/user")).json()["login"]

    # -- pull requests ------------------------------------------------------
    async def pull_request(self, repo: str, number: int) -> PullRequest:
        data = (await self._request("GET", f"/repos/{repo}/pulls/{number}")).json()
        return PullRequest.from_api(repo, data)

    async def pull_request_diff(self, repo: str, number: int) -> str:
        response = await self._request(
            "GET", f"/repos/{repo}/pulls/{number}.diff", headers={"Accept": "text/plain"}
        )
        return response.text

    # -- reviews ------------------------------------------------------------
    async def reviews(self, repo: str, number: int) -> list[dict[str, Any]]:
        return await self._paginate(f"/repos/{repo}/pulls/{number}/reviews")

    async def review_comments(self, repo: str, number: int, review_id: int) -> list[ReviewComment]:
        response = await self._request(
            "GET", f"/repos/{repo}/pulls/{number}/reviews/{review_id}/comments"
        )
        return [ReviewComment.from_api(item) for item in response.json()]

    async def all_review_comments(self, repo: str, number: int) -> list[ReviewComment]:
        comments: list[ReviewComment] = []
        for review in await self.reviews(repo, number):
            if review.get("state") == "PENDING" or not review.get("comments_count"):
                continue
            comments.extend(await self.review_comments(repo, number, int(review["id"])))
        return sorted(comments, key=lambda c: c.id)

    async def create_review(
        self,
        repo: str,
        number: int,
        *,
        commit_id: str,
        body: str,
        comments: list[dict[str, Any]],
    ) -> int:
        """Post a non-blocking ("COMMENT") review. Returns the review id."""
        response = await self._request(
            "POST",
            f"/repos/{repo}/pulls/{number}/reviews",
            json={"event": "COMMENT", "body": body, "commit_id": commit_id, "comments": comments},
        )
        return int(response.json()["id"])

    async def add_review_comment(
        self, repo: str, number: int, review_id: int, *, path: str, line: int, side: str, body: str
    ) -> int:
        """Add a comment to an existing review. At the same path and line it joins that thread."""
        response = await self._request(
            "POST",
            f"/repos/{repo}/pulls/{number}/reviews/{review_id}/comments",
            json={"path": path, "body": body, **position_fields(line, side)},
        )
        return int(response.json()["id"])

    async def create_issue_comment(self, repo: str, number: int, body: str) -> int:
        response = await self._request(
            "POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body}
        )
        return int(response.json()["id"])

    # -- Forgejo 18+ --------------------------------------------------------
    async def reply_to_review_comment(
        self, repo: str, number: int, comment_id: int, body: str
    ) -> int:
        response = await self._request(
            "POST",
            f"/repos/{repo}/pulls/{number}/comments/{comment_id}/replies",
            json={"body": body},
        )
        return int(response.json()["id"])

    async def resolve_conversation(self, repo: str, comment_id: int) -> None:
        await self._request("POST", f"/repos/{repo}/pulls/comments/{comment_id}/resolve")
