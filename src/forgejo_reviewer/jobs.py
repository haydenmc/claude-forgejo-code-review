"""The three things the reviewer does: first review, follow-up after pushes, answering replies."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from importlib import resources

from .agent import (
    AgentError,
    AgentRunner,
    AgentUsage,
    Finding,
    FollowupOutput,
    ReplyOutput,
    ReviewOutput,
)
from .config import Settings
from .diffmap import DiffMap
from .events import REPLY, SYNC, UNREQUEST, TopLevelComment, mentions
from .forgejo import Forgejo, PullRequest, position_fields
from .store import ADDRESSED, GONE, OBSOLETE, OPEN, RESOLVED, BotComment, Store
from .threads import Thread, ThreadActions, group_threads
from .workspace import Workspace

log = logging.getLogger(__name__)

SEVERITY_LABELS = {
    "blocker": "Blocker",
    "issue": "Issue",
    "suggestion": "Suggestion",
    "nit": "Nit",
}


def _prompt(name: str) -> str:
    return resources.files("forgejo_reviewer.prompts").joinpath(f"{name}.md").read_text("utf-8")


def _short(sha: str) -> str:
    return sha[:10]


def _block(tag: str, text: str) -> str:
    return f"<{tag}>\n{text.rstrip()}\n</{tag}>"


def _pr_section(pr: PullRequest) -> str:
    return "\n".join(
        [
            "## Pull request",
            "",
            f"- Repository: {pr.repo}",
            f"- Number: {pr.number}",
            f"- Author: {pr.author}",
            f"- Branches: {pr.head_ref} into {pr.base_ref}",
            f"- Head commit: {pr.head_sha}",
            "",
            "Title and description, as written by the author:",
            "",
            _block("pr_title", pr.title),
            _block("pr_description", pr.body or "(no description)"),
        ]
    )


def format_finding(finding: Finding) -> str:
    return f"**{SEVERITY_LABELS[finding.severity]}:** {finding.body.strip()}"


def _thread_text(thread: Thread, bot: str) -> str:
    lines = []
    for comment in thread.comments:
        who = "you" if comment.author.lower() == bot.lower() else comment.author
        lines.append(f"[{who}]\n{comment.body.strip()}")
    return "\n\n".join(lines)


@dataclass
class _JobRecord:
    usage: AgentUsage | None = None


class Reviewer:
    def __init__(
        self,
        *,
        settings: Settings,
        forgejo: Forgejo,
        store: Store,
        workspace: Workspace,
        runner: AgentRunner,
        actions: ThreadActions,
        bot_username: str,
    ):
        self._settings = settings
        self._forgejo = forgejo
        self._store = store
        self._workspace = workspace
        self._runner = runner
        self._actions = actions
        self._bot = bot_username

    async def handle(
        self, repo: str, number: int, kind: str, comments: list[TopLevelComment]
    ) -> None:
        async with asyncio.timeout(self._settings.job_timeout_seconds):
            if kind == UNREQUEST:
                self._store.clear_requested(repo, number)
                log.info("%s#%s: bot removed as reviewer", repo, number)
            elif kind == SYNC:
                await self.sync(repo, number)
            elif kind == REPLY:
                await self.reply(repo, number, comments)

    # -- helpers ------------------------------------------------------------

    def _opted_in(self, pr: PullRequest) -> bool:
        """Whether the bot may work on this pull request under the configured trigger."""
        if self._settings.review_trigger == "always":
            return True
        bot = self._bot.lower()
        if any(login.lower() == bot for login in pr.requested_reviewers):
            if not self._store.is_requested(pr.repo, pr.number):
                log.info("%s#%s: bot requested as reviewer", pr.repo, pr.number)
            self._store.set_requested(pr.repo, pr.number)
            return True
        return self._store.is_requested(pr.repo, pr.number)

    def _over_daily_cap(self, repo: str, number: int) -> bool:
        if self._store.jobs_last_day(repo, number) < self._settings.max_jobs_per_pr_per_day:
            return False
        log.warning("%s#%s: daily job cap reached, skipping", repo, number)
        return True

    @contextlib.contextmanager
    def _job(self, repo: str, number: int, kind: str) -> Iterator[_JobRecord]:
        """Record an agent run and what it cost, whether it succeeds or fails."""
        job_id = self._store.start_job(repo, number, kind)
        record = _JobRecord()
        try:
            yield record
        except BaseException as error:
            usage = error.usage if isinstance(error, AgentError) else record.usage or AgentUsage()
            self._store.finish_job(
                job_id,
                "failed",
                cost_usd=usage.cost_usd,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                turns=usage.turns,
                error=str(error)[:500] or type(error).__name__,
            )
            raise
        usage = record.usage or AgentUsage()
        self._store.finish_job(
            job_id,
            "ok",
            cost_usd=usage.cost_usd,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            turns=usage.turns,
        )
        log.info(
            "%s#%s: %s done (cost ~$%.3f, %s turns)",
            repo,
            number,
            kind,
            usage.cost_usd or 0.0,
            usage.turns,
        )

    async def _post_review(
        self, pr: PullRequest, diff_map: DiffMap, summary: str, findings: list[Finding]
    ) -> None:
        """Post one review: findings on diff lines inline, the rest folded into the body."""
        inline: list[Finding] = []
        elsewhere: list[Finding] = []
        seen: set[tuple[str, int, str, str]] = set()
        for finding in findings:
            key = (finding.path, finding.line, finding.side, finding.body)
            if key in seen:
                continue
            seen.add(key)
            if diff_map.commentable(finding.path, finding.line, finding.side):
                inline.append(finding)
            else:
                elsewhere.append(finding)

        body = summary.strip()
        if elsewhere:
            notes = "\n".join(
                f"- `{f.path}:{f.line}`: {format_finding(f)}".replace("\n", "\n  ")
                for f in elsewhere
            )
            body += f"\n\n**Notes on lines outside the diff**\n\n{notes}"
        body += f"\n\n<sub>Automated review by Claude of commit `{_short(pr.head_sha)}`.</sub>"

        # Forgejo shows comments on the same line of one review as a single thread, so
        # findings that share a line are posted as one comment.
        merged: dict[tuple[str, int, str], list[str]] = {}
        for finding in inline:
            merged.setdefault((finding.path, finding.line, finding.side), []).append(
                format_finding(finding)
            )

        review_id = await self._forgejo.create_review(
            pr.repo,
            pr.number,
            commit_id=pr.head_sha,
            body=body,
            comments=[
                {"path": path, "body": "\n\n".join(bodies), **position_fields(line, side)}
                for (path, line, side), bodies in merged.items()
            ],
        )
        if not inline:
            return
        # Read the comments back for their ids, and for the line Forgejo actually stored.
        for comment in await self._forgejo.review_comments(pr.repo, pr.number, review_id):
            self._store.add_comment(
                pr.repo,
                pr.number,
                BotComment(
                    comment_id=comment.id,
                    review_id=review_id,
                    path=comment.path,
                    line=comment.line,
                    side=comment.side,
                    body=comment.body,
                    status=OPEN,
                    created_sha=pr.head_sha,
                ),
            )

    # -- review / follow-up -------------------------------------------------

    async def sync(self, repo: str, number: int) -> None:
        """Review the pull request's head commit unless that has been done already."""
        pr = await self._forgejo.pull_request(repo, number)
        if pr.state != "open" or pr.merged:
            return
        # Before the draft check, so a request on a draft is remembered for when it is ready.
        if not self._opted_in(pr):
            log.info("%s#%s: bot not requested as reviewer, not reviewing", repo, number)
            return
        if pr.draft and not self._settings.review_drafts:
            log.info("%s#%s: draft, not reviewing", repo, number)
            return
        last = self._store.last_reviewed_sha(repo, number)
        was_oversize = self._store.was_oversize(repo, number)
        # A head that was only skipped for size is looked at again, in case the limit was
        # raised since.
        if last == pr.head_sha and not was_oversize:
            log.info("%s#%s: %s already reviewed, nothing to do", repo, number, _short(last))
            return

        diff = await self._forgejo.pull_request_diff(repo, number)
        if not diff.strip():
            self._store.set_last_reviewed_sha(repo, number, pr.head_sha)
            return
        diff_bytes = len(diff.encode())
        if diff_bytes > self._settings.max_diff_bytes:
            log.info(
                "%s#%s: diff is %d bytes, over the %d byte limit; not reviewing",
                repo,
                number,
                diff_bytes,
                self._settings.max_diff_bytes,
            )
            if not was_oversize:
                await self._forgejo.create_issue_comment(
                    repo,
                    number,
                    "This pull request's diff is larger than the automated reviewer is "
                    f"configured to read ({self._settings.max_diff_bytes // 1000} kB), so it "
                    "was not reviewed. Splitting it into smaller pull requests would let it "
                    "be reviewed.",
                )
            self._store.set_last_reviewed_sha(repo, number, pr.head_sha, oversize=True)
            return
        if self._over_daily_cap(repo, number):
            return

        diff_map = DiffMap(diff)
        log.info(
            "%s#%s: starting %s of %s (%d byte diff)",
            repo,
            number,
            "review" if last is None or was_oversize else "follow-up",
            _short(pr.head_sha),
            diff_bytes,
        )
        if last is None or was_oversize:
            await self._initial_review(pr, diff, diff_map)
        else:
            await self._follow_up(pr, diff, diff_map, last)
        self._store.set_last_reviewed_sha(repo, number, pr.head_sha)

    async def _initial_review(self, pr: PullRequest, diff: str, diff_map: DiffMap) -> None:
        prompt = "\n\n".join(
            [
                _prompt("review"),
                "---",
                _pr_section(pr),
                "## Diff of the pull request",
                _block("diff", diff),
            ]
        )
        async with self._workspace.checkout(pr.repo, pr.number, pr.head_sha) as checkout:
            with self._job(pr.repo, pr.number, "review") as job:
                output, job.usage = await self._runner(prompt, ReviewOutput, checkout.path)
        await self._post_review(pr, diff_map, output.summary, output.findings)

    async def _follow_up(self, pr: PullRequest, diff: str, diff_map: DiffMap, last: str) -> None:
        repo, number = pr.repo, pr.number
        threads = group_threads(await self._forgejo.all_review_comments(repo, number))
        thread_of = {comment.id: thread for thread in threads for comment in thread.comments}

        # Drop comments that were deleted or that someone resolved by hand.
        open_comments: list[BotComment] = []
        for comment in self._store.comments(repo, number, OPEN):
            thread = thread_of.get(comment.comment_id)
            if thread is None:
                self._store.set_comment_status(repo, comment.comment_id, GONE)
            elif thread.resolved:
                self._store.set_comment_status(repo, comment.comment_id, RESOLVED)
            elif thread.root.id != comment.comment_id:
                # A reply of ours inside someone else's thread, not a finding of its own.
                continue
            else:
                open_comments.append(comment)

        if open_comments:
            earlier = "\n\n".join(
                f"### Comment {c.comment_id} on `{c.path}` line {c.line}"
                f"{' (removed side)' if c.side == 'old' else ''}\n\n"
                + _block("thread", _thread_text(thread_of[c.comment_id], self._bot))
                for c in open_comments
            )
        else:
            earlier = "(none are open)"

        async with self._workspace.checkout(repo, number, pr.head_sha) as checkout:
            incremental = await checkout.diff_since(last)
            if incremental is None:
                since = (
                    f"The previously reviewed commit `{_short(last)}` is no longer available "
                    "(the branch was probably rebased or force-pushed), so there is no "
                    "incremental diff. Work from the full diff and the code."
                )
            elif len(incremental.encode()) > self._settings.max_diff_bytes:
                since = "The incremental diff is too large to include. Work from the full diff."
            elif not incremental.strip():
                since = "No file contents changed since the last review (history was rewritten)."
            else:
                since = _block("diff_since_last_review", incremental)
            prompt = "\n\n".join(
                [
                    _prompt("followup"),
                    "---",
                    _pr_section(pr),
                    f"## Your earlier comments that are still open\n\n{earlier}",
                    f"## Changes since last review (`{_short(last)}` to `{_short(pr.head_sha)}`)",
                    since,
                    "## Diff of the whole pull request",
                    _block("diff", diff),
                ]
            )
            with self._job(repo, number, "followup") as job:
                output, job.usage = await self._runner(prompt, FollowupOutput, checkout.path)

        by_id = {c.comment_id: c for c in open_comments}
        counts = {"addressed": 0, "obsolete": 0}
        handled: set[int] = set()
        for verdict in output.verdicts:
            comment = by_id.get(verdict.comment_id)
            if comment is None or comment.comment_id in handled or verdict.status == "still_open":
                continue
            handled.add(comment.comment_id)
            thread = thread_of[comment.comment_id]
            lead = (
                f"Addressed in `{_short(pr.head_sha)}`."
                if verdict.status == "addressed"
                else f"No longer applies as of `{_short(pr.head_sha)}`."
            )
            try:
                await self._actions.reply(repo, number, thread, f"{lead} {verdict.note.strip()}")
                await self._actions.resolve(repo, thread)
            except Exception:
                log.exception("%s#%s: could not close thread %s", repo, number, comment.comment_id)
            self._store.set_comment_status(
                repo, comment.comment_id, ADDRESSED if verdict.status == "addressed" else OBSOLETE
            )
            counts[verdict.status] += 1

        still_open = len(open_comments) - len(handled)
        summary = output.summary.strip()
        if open_comments:
            parts = [f"{counts['addressed']} addressed"]
            if counts["obsolete"]:
                parts.append(f"{counts['obsolete']} no longer applicable")
            parts.append(f"{still_open} still open")
            summary += f"\n\nEarlier comments: {', '.join(parts)}."
        await self._post_review(pr, diff_map, summary, output.findings)

    # -- replies ------------------------------------------------------------

    async def reply(self, repo: str, number: int, triggers: list[TopLevelComment]) -> None:
        """Answer inline threads and mentions that are waiting for the bot."""
        pr = await self._forgejo.pull_request(repo, number)
        if pr.state != "open" or pr.merged:
            return
        if not self._opted_in(pr):
            log.info("%s#%s: bot not requested as reviewer, not answering", repo, number)
            return
        bot = self._bot.lower()
        review_comments = await self._forgejo.all_review_comments(repo, number)
        inline_ids = {comment.id for comment in review_comments}

        waiting_threads: list[Thread] = []
        for thread in group_threads(review_comments):
            last = thread.last
            if last.author.lower() == bot or thread.resolved:
                continue
            if self._store.is_handled(repo, last.id):
                continue
            if thread.has_author(self._bot) or mentions(last.body, self._bot):
                waiting_threads.append(thread)

        waiting_mentions: list[TopLevelComment] = []
        for comment in triggers:
            if comment.id in inline_ids or comment.author.lower() == bot:
                continue  # inline replies are covered by the thread scan above
            if self._store.is_handled(repo, comment.id) or not mentions(comment.body, self._bot):
                continue
            if all(comment.id != other.id for other in waiting_mentions):
                waiting_mentions.append(comment)

        if not waiting_threads and not waiting_mentions:
            return
        if self._over_daily_cap(repo, number):
            return
        log.info(
            "%s#%s: answering %d conversation(s)",
            repo,
            number,
            len(waiting_threads) + len(waiting_mentions),
        )

        sections: list[str] = []
        targets: dict[int, Thread | TopLevelComment] = {}
        for thread in waiting_threads:
            thread_id = len(targets) + 1
            targets[thread_id] = thread
            root = thread.root
            side = " (removed side)" if root.side == "old" else ""
            sections.append(
                f"### Thread {thread_id}: inline on `{root.path}` line {root.line}{side}\n\n"
                + _block("thread", _thread_text(thread, self._bot))
            )
        for comment in waiting_mentions:
            thread_id = len(targets) + 1
            targets[thread_id] = comment
            sections.append(
                f"### Thread {thread_id}: general comment on the pull request\n\n"
                + _block("thread", f"[{comment.author}]\n{comment.body.strip()}")
            )

        diff = await self._forgejo.pull_request_diff(repo, number)
        if len(diff.encode()) > self._settings.max_diff_bytes:
            diff_section = "The diff is too large to include. Read the files you need directly."
        else:
            diff_section = _block("diff", diff)
        prompt = "\n\n".join(
            [
                _prompt("reply"),
                "---",
                _pr_section(pr),
                "## Conversations waiting for your answer",
                *sections,
                "## Diff of the whole pull request",
                diff_section,
            ]
        )

        async with self._workspace.checkout(repo, number, pr.head_sha) as checkout:
            with self._job(repo, number, "reply") as job:
                output, job.usage = await self._runner(prompt, ReplyOutput, checkout.path)

        answered: set[int] = set()
        for item in output.replies:
            target = targets.get(item.thread_id)
            if target is None or item.thread_id in answered:
                continue
            answered.add(item.thread_id)
            if not item.should_reply or not item.body.strip():
                continue
            try:
                if isinstance(target, Thread):
                    await self._actions.reply(repo, number, target, item.body.strip())
                else:
                    quote = target.body.strip().splitlines()[0][:200] if target.body.strip() else ""
                    prefix = f"> {quote}\n\n" if quote else ""
                    await self._forgejo.create_issue_comment(
                        repo, number, f"{prefix}@{target.author} {item.body.strip()}"
                    )
            except Exception:
                log.exception("%s#%s: could not post reply", repo, number)

        # Mark everything that was put to the agent as dealt with, answered or not, so the
        # same message is never processed twice.
        for target in targets.values():
            last_id = target.last.id if isinstance(target, Thread) else target.id
            self._store.mark_handled(repo, last_id)
