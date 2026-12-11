# forgejo-reviewer

A small self-hosted service that has Claude review pull requests on a [Forgejo](https://forgejo.org) server.

- Reviews each new pull request in the repositories you choose (or, if you prefer, only those it is requested to review) and posts its findings as inline comments on the relevant lines.
- Answers replies in those comment threads, and any comment that mentions the bot.
- When new commits are pushed, re-checks its earlier comments, marks the ones that were addressed, and comments on new problems only.

It is driven by Forgejo webhooks and acts through an ordinary Forgejo account, so the reviewed repositories need no workflow files or other changes.

## How it works

```
Forgejo ──webhook──> forgejo-reviewer ──> per-PR job queue ──> job
                     (verify signature,                         ├─ check out the PR head (read-only)
                      check allow-list)                         ├─ run Claude with Read/Grep/Glob only
                                                                └─ post the result through the Forgejo API
```

| Trigger | What the bot does |
|---|---|
| Pull request opened, reopened, or taken out of draft | First review: a summary plus inline comments |
| Bot account requested as a reviewer | The same first review; required before anything else happens when `REVIEWER_REVIEW_TRIGGER=requested` |
| New commits pushed | Follow-up: replies "Addressed in `<commit>`" in threads that were fixed, then posts a new review containing only new findings |
| Reply in a thread the bot is part of, or an `@bot` mention | Answers in the same thread (or with a pull request comment for a top-level mention) |

Reviews are always posted as plain comments. The bot never approves or requests changes, so it cannot block a merge.

### Forgejo versions

| | Forgejo 15 – 17 | Forgejo 18+ |
|---|---|---|
| Inline review comments | Yes | Yes |
| Threaded replies | Yes | Yes |
| Marking a conversation resolved | No (the API does not offer it). The bot replies "Addressed in …" and leaves the thread open; threads you resolve by hand are respected. | Yes, the bot resolves the conversation after replying |

The version is detected at startup. Developed and tested against Forgejo 15.0; the Forgejo 18 code path is written against the development API and covered by unit tests only.

## Setup

### 1. Create the bot account

1. Create a regular user on your Forgejo server, for example `review-bot`.
2. Add it as a collaborator with **read** permission on each repository it should review (or add it to a team with read access).
3. Signed in as the bot, create an access token under *Settings → Applications* with these scopes:
   - `write:repository` (Forgejo requires it to post reviews; with read-only collaborator access the bot still cannot push or change the repository)
   - `write:issue` (pull request comments)
   - `read:user` (lets the service look up its own account name)

### 2. Configure and start the service

```sh
curl -O https://raw.githubusercontent.com/haydenmc/claude-forgejo-code-review/main/compose.yaml
curl -o .env https://raw.githubusercontent.com/haydenmc/claude-forgejo-code-review/main/.env.example
$EDITOR .env          # Forgejo URL, bot token, webhook secret, repositories, Claude credentials
podman compose up -d  # or: docker compose up -d
curl http://localhost:8080/healthz
```

All settings are environment variables, documented in [`.env.example`](.env.example). The same settings can be given in a TOML file instead (see [`config.example.toml`](config.example.toml)); environment variables take precedence.

State lives in the `/data` volume: a SQLite database (what has been reviewed, the bot's comments, a job log with costs) and cached clones of the reviewed repositories.

### 3. Add the webhook

Add a webhook of type **Forgejo** in one of these places. Repositories that are not in `REVIEWER_REPOS` are ignored, so a broad webhook is safe.

- On each repository (*repository → Settings → Webhooks*).
- On the account that owns the repositories (*Settings → Webhooks*, signed in as the owner), which covers every repository that account owns.
- On an organisation, for repositories it owns.
- Once for the whole server (*Site administration → Integrations → Webhooks*).

Do not add it under the bot account's own settings: an account-level webhook only fires for repositories that account owns, so Forgejo would never deliver anything.

- **Target URL:** `http://<reviewer-host>:8080/webhook`
- **HTTP method / content type:** `POST`, `application/json`
- **Secret:** the value of `REVIEWER_WEBHOOK_SECRET`
- **Trigger on:** custom events → the pull request events: *Pull request* (opened, reopened, edited), *Synchronized*, *Comments*, *Reviews* (approved, rejected, comments) and *Review requested*. Sending all events also works; the rest are ignored.

Or with the API:

```sh
curl -X POST "$FORGEJO_URL/api/v1/repos/OWNER/REPO/hooks" \
  -H "Authorization: token $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"type": "forgejo", "active": true,
       "events": ["pull_request", "pull_request_sync", "pull_request_comment",
                  "pull_request_review_comment", "pull_request_review_approved",
                  "pull_request_review_rejected", "pull_request_review_request"],
       "config": {"url": "http://reviewer:8080/webhook", "content_type": "json",
                  "secret": "YOUR_WEBHOOK_SECRET"}}'
```

By default Forgejo only delivers webhooks to public addresses. If the reviewer is on a private address or a Docker network, allow its host in Forgejo: `[webhook] ALLOWED_HOST_LIST = external,reviewer` in `app.ini`, or `FORGEJO__webhook__ALLOWED_HOST_LIST=external,reviewer` in Forgejo's container environment.

When Forgejo and the reviewer share a compose project or Docker network, use the service names for both directions (`REVIEWER_FORGEJO_URL=http://forgejo:3000`, webhook target `http://reviewer:8080/webhook`) and drop the published port. The comments in [`compose.yaml`](compose.yaml) list the changes.

The service does not need to be reachable from the internet, only from Forgejo. It has no authentication of its own beyond the webhook signature, so do not expose it publicly without a reason.

## Claude credentials and cost

The agent runs through the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) and takes its credentials from the environment. Set one of:

- `ANTHROPIC_API_KEY`: an API key, billed at API rates. On a Max, Ultra or Team plan, a key from a Console organisation linked to the plan draws on the plan's monthly API credit, and requests stop when the credit runs out.
- `CLAUDE_CODE_OAUTH_TOKEN`: a token from `claude setup-token`, which draws on your subscription's usage limits. Anthropic's terms intend subscription sign-in for your own individual use; use an API key if the bot serves other people.

If both are set, the API key is used.

An agentic review reads files across the repository, so it costs more than a single prompt, and every push and reply is another run. These settings bound it:

| Setting | Default | Effect |
|---|---|---|
| `REVIEWER_MODEL` | `claude-sonnet-5-5` | Model for all runs |
| `REVIEWER_MAX_BUDGET_USD` | `2.0` | Estimated spend cap for one run (client-side estimate, can overshoot slightly) |
| `REVIEWER_MAX_TURNS` | `40` | Tool-use turns allowed in one run |
| `REVIEWER_MAX_DIFF_BYTES` | `200000` | Larger pull requests get a "too large" comment instead of a review |
| `REVIEWER_MAX_JOBS_PER_PR_PER_DAY` | `30` | Stops runaway loops on one pull request |
| `REVIEWER_DEBOUNCE_SECONDS` | `20` | Bursts of pushes or comments are handled as one run |

Every run's estimated cost, token counts and turn count are logged and stored. To see what reviews are costing you:

```sh
podman compose exec reviewer python -c "
import sqlite3
for row in sqlite3.connect('/data/reviewer.db').execute(
    'select kind, count(*), round(avg(cost_usd), 3), round(sum(cost_usd), 2) from jobs group by kind'):
    print(row)"
```

## Security

Pull request content is untrusted input: anyone who can open a pull request can put text in front of the model. The service is built so that a successful prompt injection has little to work with.

- The agent has only the Read, Grep and Glob tools: no shell, no network, no file writes.
- A hook refuses any tool call that points outside the pull request checkout, and symlinks in the checkout are materialised as plain files.
- No settings, instructions or skills are loaded from the reviewed repository.
- The agent never has the Forgejo token or the webhook secret. They are removed from the process environment at startup, and the service does all posting itself from the agent's structured output.
- The bot account needs only read access to repositories.
- The bot ignores its own events and never answers itself.

What remains: a pull request can still try to talk the reviewer into a wrong or misleading review, and the model's Claude credentials are present in the service's environment. Treat the bot's comments as advice from a reviewer, not as a gate.

## Behaviour details

- **Review only on request:** with `REVIEWER_REVIEW_TRIGGER=requested` the bot does nothing on a pull request, replies and mentions included, until its account is requested as a reviewer. After that the pull request stays opted in: pushes get follow-up reviews even though Forgejo clears the request once the bot has posted its review. Removing the bot as a reviewer opts the pull request out again. Requests made to a team the bot belongs to are not recognised; request the bot account itself. Pull requests reviewed before switching to this mode are left alone until the bot is requested on them.
- **Drafts** (pull requests Forgejo marks as work in progress) are skipped until marked ready, unless `REVIEWER_REVIEW_DRAFTS=true`.
- **Findings on lines outside the diff** cannot be shown inline, so they are listed in the review summary.
- **Force-pushes and rebases** are handled: if the previously reviewed commit is gone, the follow-up works from the full diff.
- **Failed runs** (budget exceeded, API error) post nothing and are retried on the next event for that pull request.
- **Replies typed through the API** rather than the web interface do not fire a webhook in Forgejo 15; they are picked up at the next event on the pull request.
- The bot answers a thread when the latest message is from someone else and either the bot has already commented in it or the message mentions the bot. Resolved threads are left alone.

## Development

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run forgejo-reviewer   # with REVIEWER_* variables set; REVIEWER_DATA_DIR=./data for local runs
```

| Module | Purpose |
|---|---|
| `app.py` | HTTP endpoint, signature check, startup |
| `events.py` | Webhook payloads → jobs |
| `queue.py` | One job at a time per pull request, with coalescing |
| `jobs.py` | First review, follow-up, replies |
| `agent.py` | Claude Agent SDK call, tool restrictions, output schemas |
| `prompts/` | The instructions given to the agent |
| `forgejo.py`, `threads.py` | Forgejo API client; version-specific reply and resolve |
| `diffmap.py` | Which diff lines can carry an inline comment |
| `workspace.py` | Cached clones and per-job checkouts |
| `store.py` | SQLite state |

### Releasing

Pushing a tag of the form `vX.Y.Z` runs the tests, then builds the image and publishes it to `ghcr.io/<owner>/<repo>` tagged `X.Y.Z`, `X.Y` and `latest`.
A release candidate tag such as `v0.2.0-rc.1` publishes only `0.2.0-rc.1` and leaves `latest` alone.

```sh
git tag v0.1.0 && git push origin v0.1.0
```

## Licence

[MIT](LICENSE)
