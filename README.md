# Social Media Studio

Turn Markdown or a public article URL into platform drafts, review them, and schedule publication through Mock X, Mock LinkedIn, or Mastodon.

FastAPI · SQLite · Python 3.14 · HTML/CSS/JavaScript dashboard

## Quick start

### Docker

With Docker Desktop's Linux engine running:

```powershell
git clone https://github.com/vuchau0802/social-media-studio.git
cd social-media-studio
docker compose up --build -d
```

Open [dashboard](http://127.0.0.1:8002/dashboard) or [API docs](http://127.0.0.1:8002/docs). Compose starts the worker after API readiness. Both services share `/data/studio.db` in a named volume, separate from the local checkout's database.

```powershell
docker compose logs --tail 60 api worker
docker compose down
```

Data survives `down` and `up`. Rebuild with `docker compose up --build -d` after code changes; use `Ctrl+F5` for updated browser assets.

### Local Python

From the repository root, using Windows PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m scripts.run
```

Open [dashboard](http://127.0.0.1:8000/dashboard) or [API docs](http://127.0.0.1:8000/docs). Leave the terminal running; `Ctrl+C` stops the API and worker. The launcher restarts a failed worker with backoff while keeping the API available. Use `--port 8001` for another port.

SQLite tables initialize and upgrade automatically. The default local database is `studio.db`; set `STUDIO_DB_PATH` to change it. Optional sample data:

```powershell
.\.venv\Scripts\python.exe -m scripts.seed
```

## Dashboard workflow

Generation supports local templates and Gemini. Platform limits and numeric presence checks apply before drafts are saved; human review is still required. Article budgets use integer micro-USD (1,000,000 = USD 1); unfinished or uncertain reservations remain counted after a restart.

Open an article to view generation usage and reported input, output, and thinking tokens. Missing metadata stays unknown; totals cover reported attempts only. Attempt counts include failures; a successful attempt produces three drafts. Older drafts do not count retroactively.

The paginated attempt history shows each provider/model, status, UTC timestamps, and token counts. Completed attempts may still produce captions that fail validation.

1. Save pasted Markdown or a public URL, then **Open article**.
2. **Generate drafts**, edit captions, and **Save changes**.
3. **Approve** or **Reject** each draft. Saving edits requires fresh approval.
4. For Mastodon, select a connected account or the configured default. Choose a future local date/time and **Schedule** the approved variant.
5. Keep the worker running. **Refresh** to inspect jobs, history, and publication links.

The dashboard also provides pagination, status filters, system health, database-wide publishing totals, and reconciliation forms. Needs attention includes failed, ambiguous, and configuration-blocked jobs. Mock publication links display JSON; real Mastodon links open the provider post.

URL ingestion accepts static HTML, Markdown, and plain text. It validates public addresses and redirects, pins the checked IP, and applies timeouts and a 1 MiB download limit. Extracted text and the final URL are saved before generation. `POST /posts` accepts exactly one source:

```json
{"markdown": "# Article title\n\nArticle content."}
```

Or:

```json
{"url": "https://www.python.org/doc/essays/blurb/"}
```

## Configuration

Create `.env` without overwriting an existing file:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

### Gemini captions

Keep these settings in the ignored `.env`:

```dotenv
CAPTION_GENERATOR=template
GEMINI_API_KEY=your_private_key
GEMINI_MODEL=gemini-3.5-flash-lite
GENERATION_BUDGET_MICRO_USD=0
GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE=10
```

Templates remain the default. To enable Gemini in Docker while local tests use templates:

```powershell
$env:CAPTION_GENERATOR = 'gemini'
docker compose up --build -d
Remove-Item Env:CAPTION_GENERATOR
```

Use a Google Free Tier project. Recorded Gemini costs assume that tier; the app cannot prevent charges on a paid project. Requests have bounded input/output and no automatic retries. Definite rejections are finalized; timeouts and server failures remain uncertain. No provider or model fallback occurs.

Each article allows 10 Gemini attempts by default (configurable from 1–1000). All attempts count across models and restarts, with no timed reset. The API rejects excess requests with HTTP 429 before calling Gemini; templates remain available. The dashboard shows attempts used and remaining.

### Mastodon publishing

For real Mastodon publishing, configure an HTTPS server origin and an application token with `read:accounts` and `write:statuses` permissions:

```dotenv
MASTODON_BASE_URL=https://your-server.example
MASTODON_ACCESS_TOKEN=REPLACE_WITH_MASTODON_ACCESS_TOKEN
PUBLISHER_MOCK_X=mock_x
PUBLISHER_MOCK_LINKEDIN=mock_linkedin
PUBLISHER_MASTODON=mastodon
```

Replace the token placeholder in the ignored `.env`, then verify:

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_mastodon
```

Mastodon posts use followers-only (`private`) visibility. Scheduling with the real adapter publishes to the configured account when due. Set `PUBLISHER_MASTODON=mock_x` to route newly scheduled Mastodon-style variants to a mock adapter. Jobs retain their saved adapter across retries and configuration changes. Process environment variables override `.env`; Compose forwards these settings into both containers.

### Connect Mastodon with OAuth

Register a Mastodon application with `read:accounts` and `write:statuses`, then add its settings to `.env`. Mastodon labels the Client ID as **Client key**:

```dotenv
MASTODON_CLIENT_ID=your_client_key
MASTODON_CLIENT_SECRET=your_client_secret
MASTODON_REDIRECT_URI=http://127.0.0.1:8002/oauth/mastodon/callback
```

Register that exact callback URI with Mastodon. Its origin must match the dashboard used to start authorization; use port 8000 instead for the local Python dashboard.

With local dependencies installed, generate and verify the encryption key without printing it:

```powershell
.\.venv\Scripts\python.exe -m scripts.generate_token_key
.\.venv\Scripts\python.exe -c "from app.config import load_token_cipher; load_token_cipher(); print('Encryption configuration verified.')"
```

The script stores `STUDIO_TOKEN_ENCRYPTION_KEY` in `.env`, preserves existing keys, and leaves other settings intact. Keep the key securely with the database backup: losing or changing it makes stored tokens unreadable. `.env.example` contains only an empty placeholder.

Rebuild Docker, open the dashboard, and click **Connect Mastodon**. After authorization, the account appears in the list. Approve a Mastodon draft and select that account when scheduling. Connected accounts require the `mastodon` adapter; **Configured default** uses the existing static token or mock adapter.

**Disconnect** revokes publishing authorization and removes the account from scheduling choices. Failed revocations leave the account disabled with **Retry disconnection** available. Reconnect after a completed disconnection to authorize it again. Already dispatched publications may still complete.

OAuth uses S256 PKCE, ten-minute single-use state, and an HttpOnly browser-binding cookie. Tokens are encrypted with AES-256-GCM and authenticated account context; public metadata excludes credentials. Reconnecting preserves the account ID and updates its token. Each job retains its selected account ID; unavailable credentials block the job without falling back to another account.

## Workflow rules and recovery

| Profile | Characters | Hashtags | Exclamation marks |
| --- | ---: | ---: | ---: |
| Mock X | 280 | 2 | 1 |
| Mock LinkedIn | 600 | 3 | 0 |
| Mastodon | 400 | 3 | 2 |

These are application profiles. Validation applies to generation, edits, and approval; an invalid generated draft blocks the whole batch. Only approved variants can be scheduled. Scheduled text is locked, and API timestamps require a timezone and are stored in UTC.

Jobs snapshot text, platform, adapter, selected account, and a stable idempotency key. Workers use transactional 60-second leases and record dispatch before contacting a provider. SQLite uses WAL, a busy timeout, and bounded lock retries. Provider attempts are capped at five; definite rejections respect persisted retry delays. Configuration failures enter `blocked_configuration` and are rechecked without consuming the provider-attempt budget.

Ambiguous Mastodon outcomes enter `needs_reconciliation` before another send. Inspect the provider, then record **Confirmed published** with its post ID and full URL, or **Confirmed not published**. Published reconciliation requires a dispatched attempt; configuration-blocked jobs accept only not-published. A not-published resolution marks the old job `reconciled`, allowing an approved variant to be scheduled again. Decisions and timestamps are recorded.

## Monitoring and request tracing

| Endpoint | Meaning |
| --- | --- |
| `/health` | API responds; no database check |
| `/ready` | Database and job table can be queried; Docker API health check |
| `/worker-health` | At least one worker reported within 60 seconds |
| `/publish-summary` | Job totals by status and needs-attention count |

Unavailable readiness or worker checks return HTTP 503. Heartbeats indicate loop activity, not provider connectivity. Dashboard indicators update on page load and refresh.

Responses passing through request middleware include `X-Request-ID`. Structured logs record the ID, method, route pattern, status, and duration without bodies, query strings, or authorization headers. The launcher and Docker disable duplicate Uvicorn access logs. Dashboard errors retain available request IDs. Shared JSON requests time out after 30 seconds, with shorter limits for monitoring panels. Check saved state before retrying a timed-out action; the client does not automatically retry it.

Verify Docker response-to-log correlation and dummy-credential exclusion:

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_request_tracing
```

## API reference

See `/docs` for schemas and filters. Missing records return `404`, invalid input `422`, and workflow conflicts `409`.

| Method | Path | Purpose |
| --- | --- | --- |
| POST / GET | `/posts` | Save an article / list previews |
| GET | `/posts/{post_id}` | Retrieve stored source |
| POST / GET | `/posts/{post_id}/variants` | Generate / list drafts |
| PATCH | `/variants/{variant_id}` | Edit caption |
| POST | `/variants/{variant_id}/approve` | Approve draft |
| POST | `/variants/{variant_id}/reject` | Reject draft |
| POST | `/variants/{variant_id}/schedule` | Schedule approved text with optional `account_id` |
| GET | `/accounts` | List public connected-account metadata |
| GET | `/posts/{post_id}/generation-usage` | Show generation costs, reservations, remaining budget, and token totals |
| GET | `/posts/{post_id}/generation-history` | List generation attempts with limit/offset pagination |
| POST | `/accounts/{account_id}/disconnect` | Revoke authorization from the configured dashboard origin |
| POST | `/oauth/mastodon/start` | Start same-origin OAuth authorization |
| GET | `/oauth/mastodon/callback` | Verify authorization and save encrypted credentials |
| GET | `/publish-jobs` | Filter and paginate jobs |
| GET | `/publish-history` | Filter and paginate attempts |
| GET | `/mock-publications/{publication_id}` | Inspect mock publication |
| POST | `/publish-jobs/{job_id}/reconcile` | Record verified provider outcome |

## Tests and architecture

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Latest local result: **263 tests passed**, using temporary databases and simulated providers. Live Gemini reported 229 input, 172 output, and 0 thinking tokens. The dashboard verified history and 3/10 AI attempts used, with 7 remaining.

GitHub Actions runs Windows and Ubuntu tests plus Docker build, in-container tests, startup, dashboard HTTP, and request-log privacy checks. Manual checks verified OAuth connection, real publication using selected Account #1, dashboard workflows, reconciliation, and Docker persistence. [Verified OAuth-published post](https://techhub.social/@chautrongvu/117791745728305699).

Routes handle HTTP, services enforce workflow rules, repositories access SQLite, and adapters handle caption generation or publication. See [DESIGN.md](DESIGN.md) and [BUILDLOG.md](BUILDLOG.md).
