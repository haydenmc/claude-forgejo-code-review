"""HTTP entry point: receives Forgejo webhooks and queues review jobs."""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .agent import AgentRunner, ClaudeRunner
from .config import Settings, load_settings
from .events import parse_event, repository_name, verify_signature
from .forgejo import Forgejo
from .jobs import Reviewer
from .queue import PRQueue
from .store import Store
from .threads import thread_actions_for
from .workspace import Workspace

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 25 * 1024 * 1024


@dataclass
class Service:
    settings: Settings
    store: Store
    forgejo: Forgejo
    queue: PRQueue
    bot_username: str
    forgejo_version: str


async def build_service(settings: Settings, runner: AgentRunner | None = None) -> Service:
    token = settings.forgejo_token.get_secret_value()
    forgejo = Forgejo(settings.forgejo_url, token)
    try:
        version = await forgejo.version()
        major = await forgejo.major_version()
        bot_username = settings.bot_username or await forgejo.whoami()
    except Exception:
        await forgejo.aclose()
        raise
    store = Store(settings.db_path)
    reviewer = Reviewer(
        settings=settings,
        forgejo=forgejo,
        store=store,
        workspace=Workspace(
            settings.forgejo_url, token, settings.repos_dir, settings.worktrees_dir
        ),
        runner=runner
        or ClaudeRunner(
            model=settings.model,
            max_turns=settings.max_turns,
            max_budget_usd=settings.max_budget_usd,
        ),
        actions=thread_actions_for(forgejo, major),
        bot_username=bot_username,
    )
    queue = PRQueue(
        reviewer.handle,
        debounce_seconds=settings.debounce_seconds,
        max_concurrent=settings.max_concurrent_jobs,
    )
    log.info(
        "connected to Forgejo %s at %s as %s; reviewing %s (%s); conversations %s be resolved",
        version,
        settings.forgejo_url,
        bot_username,
        ", ".join(settings.repos) or "no repositories (REVIEWER_REPOS is empty)",
        "every pull request"
        if settings.review_trigger == "always"
        else "only pull requests the bot is requested on",
        "can" if major >= 18 else "cannot",
    )
    return Service(settings, store, forgejo, queue, bot_username, version)


async def webhook(request: Request) -> JSONResponse:
    service: Service = request.app.state.service
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    headers = request.headers
    signature = headers.get("x-forgejo-signature") or headers.get("x-gitea-signature")
    if not verify_signature(service.settings.webhook_secret.get_secret_value(), body, signature):
        return JSONResponse({"error": "bad signature"}, status_code=401)

    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid payload"}, status_code=400)

    repo = repository_name(payload)
    if not repo or not service.settings.repo_allowed(repo):
        return JSONResponse({"status": "ignored", "reason": "repository not in allow-list"})

    delivery = headers.get("x-forgejo-delivery") or headers.get("x-gitea-delivery")
    if delivery and not service.store.first_delivery(delivery):
        return JSONResponse({"status": "ignored", "reason": "duplicate delivery"})

    event_type = (
        headers.get("x-forgejo-event-type")
        or headers.get("x-gitea-event-type")
        or headers.get("x-forgejo-event")
        or ""
    )
    event = parse_event(event_type, payload, service.bot_username)
    if event is None:
        return JSONResponse({"status": "ignored", "reason": "no action for this event"})
    service.queue.submit(event)
    log.info("queued %s for %s#%s", event.kind, event.repo, event.number)
    return JSONResponse({"status": "queued", "job": event.kind}, status_code=202)


async def healthz(request: Request) -> JSONResponse:
    service: Service = request.app.state.service
    return JSONResponse(
        {
            "status": "ok",
            "version": __version__,
            "forgejo": service.forgejo_version,
            "bot": service.bot_username,
            "active_pull_requests": service.queue.active,
        }
    )


ROUTES = [
    Route("/webhook", webhook, methods=["POST"]),
    Route("/healthz", healthz, methods=["GET"]),
]


def create_app(settings: Settings | None = None, runner: AgentRunner | None = None) -> Starlette:
    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        service = await build_service(settings or load_settings(), runner)
        app.state.service = service
        try:
            yield
        finally:
            await service.queue.shutdown()
            await service.forgejo.aclose()
            service.store.close()

    return Starlette(routes=ROUTES, lifespan=lifespan)


def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
