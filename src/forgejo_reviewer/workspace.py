"""Git checkouts of pull request heads for the agent to read.

Each repository gets a cached bare clone; each job gets a throwaway detached worktree. Symlinks
are checked out as plain files so a pull request cannot point the agent at files outside it.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import uuid
from collections.abc import AsyncIterator
from pathlib import Path


class GitError(Exception):
    pass


class Workspace:
    def __init__(self, forgejo_url: str, token: str, repos_dir: Path, worktrees_dir: Path):
        self._forgejo_url = forgejo_url.rstrip("/")
        self._token = token
        self._repos_dir = repos_dir
        self._worktrees_dir = worktrees_dir
        self._locks: dict[str, asyncio.Lock] = {}

    def _env(self) -> dict[str, str]:
        # The token goes in through git's environment-based config so it is never in argv
        # or written to the clone's config file.
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: token {self._token}",
            "GIT_CONFIG_KEY_1": "core.symlinks",
            "GIT_CONFIG_VALUE_1": "false",
        }

    async def _git(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd,
            env=self._env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        text = output.decode("utf-8", errors="replace")
        if check and process.returncode != 0:
            raise GitError(f"git {args[0]} failed ({process.returncode}): {text.strip()[-500:]}")
        return process.returncode or 0, text

    def _bare_path(self, repo: str) -> Path:
        owner, name = repo.split("/", 1)
        return self._repos_dir / owner / f"{name}.git"

    async def _ensure_clone(self, repo: str) -> Path:
        bare = self._bare_path(repo)
        if not (bare / "HEAD").exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            await self._git("init", "--bare", "--quiet", str(bare))
            await self._git("remote", "add", "origin", f"{self._forgejo_url}/{repo}.git", cwd=bare)
        return bare

    @contextlib.asynccontextmanager
    async def checkout(self, repo: str, number: int, head_sha: str) -> AsyncIterator[Checkout]:
        """Fetch the pull request head and yield a worktree at exactly `head_sha`."""
        lock = self._locks.setdefault(repo, asyncio.Lock())
        worktree = (
            self._worktrees_dir / f"{repo.replace('/', '__')}-{number}-{uuid.uuid4().hex[:8]}"
        )
        async with lock:
            bare = await self._ensure_clone(repo)
            await self._git(
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                f"+refs/pull/{number}/head:refs/reviewer/pull/{number}",
                "+refs/heads/*:refs/remotes/origin/*",
                cwd=bare,
            )
            self._worktrees_dir.mkdir(parents=True, exist_ok=True)
            await self._git(
                "worktree", "add", "--quiet", "--detach", str(worktree), head_sha, cwd=bare
            )
        try:
            yield Checkout(self, bare, worktree, head_sha)
        finally:
            async with lock:
                await self._git(
                    "worktree", "remove", "--force", str(worktree), cwd=bare, check=False
                )
                shutil.rmtree(worktree, ignore_errors=True)
                await self._git("worktree", "prune", cwd=bare, check=False)


class Checkout:
    def __init__(self, workspace: Workspace, bare: Path, path: Path, head_sha: str):
        self._workspace = workspace
        self._bare = bare
        self.path = path
        self.head_sha = head_sha

    async def diff_since(self, old_sha: str) -> str | None:
        """Diff from a previously reviewed commit to the head. None if that commit is gone
        (for example after a force-push that was garbage-collected)."""
        code, _ = await self._workspace._git(
            "cat-file", "-e", f"{old_sha}^{{commit}}", cwd=self._bare, check=False
        )
        if code != 0:
            return None
        code, text = await self._workspace._git(
            "diff",
            "--no-color",
            "--no-ext-diff",
            old_sha,
            self.head_sha,
            cwd=self._bare,
            check=False,
        )
        return text if code == 0 else None
