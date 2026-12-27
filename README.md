# Social Media Studio

Turn Markdown or a public article URL into platform drafts, review them, and schedule publication through Mock X, Mock LinkedIn, or Mastodon.

FastAPI · SQLite · Python 3.14 · HTML/CSS/JavaScript dashboard

## Quick start

### Docker

With Docker Desktop's Linux engine running:

```powershell
git clone https://github.com/vuchau0802/social-media-studio.git
cd social-media-studio
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `STUDIO_OPERATOR_USERNAME` and a unique 12–256 character `STUDIO_OPERATOR_PASSWORD` in `.env`, then start:

```powershell
docker compose up --build -d
```

Open [dashboard](http://127.0.0.1:8002/dashboard) or [API docs](http://127.0.0.1:8002/docs). API and worker share a persistent SQLite volume, separate from the local database.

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
.\.venv\Scripts\python.exe -m scripts.configure_operator
.\.venv\Scripts\python.exe -m scripts.run
```

Open [dashboard](http://127.0.0.1:8000/dashboard) or [API docs](http://127.0.0.1:8000/docs). `Ctrl+C` stops the API and worker. Use `--port 8001` for another port.

SQLite tables initialize and upgrade automatically. The default local database is `studio.db`; set `STUDIO_DB_PATH` to change it. Optional sample data:

```powershell
.\.venv\Scripts\python.exe -m scripts.seed
```

## Dashboard workflow

Templates or Gemini generate three drafts from stored source text. Platform validation and numeric grounding apply to generation, edits, and approval; human review is still required.

Gemini receives the article as untrusted JSON data. Generation, edits, and approval reject new link destinations/email addresses, unsafe URL schemes, role markers, HTML, and common instruction-override patterns. Existing source links and the saved article URL may pass. These conservative checks can require manual revision and do not detect every injection or verify factual claims.

1. Save pasted Markdown or a public URL, then **Open article**.
2. **Generate drafts**, edit captions, and **Save changes**.
3. **Approve** or **Reject** each draft. Saving edits requires fresh approval.
4. For Mastodon, select a connected account or the configured default. Choose a future local date/time and **Schedule** the approved variant.
5. Keep the worker running. **Refresh** to inspect jobs, history, and publication links.

The dashboard shows system health, publishing totals, reconciliation, and paginated generation/publish history. Missing token fields stay unknown; totals include reported counts only. Generation outcomes are separate from cost tracking: **saved** means captions passed validation and were stored. Older outcomes remain unknown.

URL ingestion accepts static HTML, Markdown, and plain text, with public-address checks and a 1 MiB limit. `POST /posts` accepts exactly one source:

```json
{"markdown": "# Article title\n\nArticle content."}
```

Or:

```json
{"url": "https://www.python.org/doc/essays/blurb/"}
```

## Configuration

HTTP Basic protects the dashboard, docs, OAuth, and application endpoints; only read-only health checks are public. Missing configuration denies access, and cross-origin browser writes are blocked. Run `python -m scripts.configure_operator` to set a username and 12–256 character password, then recreate Docker containers. This is single-operator access with browser-managed credential caching; use HTTPS beyond localhost.

Five failed credential submissions from one client within 60 seconds trigger a 60-second cooldown (`429` with `Retry-After`), including for valid credentials during the block. Anonymous login prompts do not consume attempts. Limits are process-local, reset on restart, and track at most 1,024 clients; a full table temporarily rejects new clients. Built-in launchers ignore forwarding headers. Multiple API processes require a shared limiter.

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
GEMINI_BILLING_MODE=free
GEMINI_REQUEST_RESERVATION_MICRO_USD=0
GENERATION_BUDGET_MICRO_USD=0
GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE=10
```

Templates remain the default. To enable Gemini in Docker while local tests use templates:

```powershell
$env:CAPTION_GENERATOR = 'gemini'
docker compose up --build -d
Remove-Item Env:CAPTION_GENERATOR
```

Gemini requires an explicit billing mode. `free` assumes your project uses the Free Tier and requires a zero reservation. `paid` requires a positive reservation and model-specific rates; insufficient budget returns 429 before dispatch. Rates are snapshotted per attempt. Reported uncached input, cached input, and output plus thinking tokens determine a micro-USD estimate, rounded up once; unused reservations are released automatically. Missing or inconsistent usage stays reserved. Overruns are recorded in full and affect subsequent budget checks.

For paid mode, set `GEMINI_PRICING_MODEL` equal to `GEMINI_MODEL` and configure `GEMINI_INPUT_RATE_MICRO_USD_PER_MILLION`, `GEMINI_CACHED_INPUT_RATE_MICRO_USD_PER_MILLION`, and `GEMINI_OUTPUT_RATE_MICRO_USD_PER_MILLION` using your [standard text-request rates](https://aistudio.google.com/docs/pricing). A rate of `1000000` means USD 1 per million tokens. Thinking is included in output charges; cached input is not counted twice. An omitted cache count remains unknown unless cached and uncached rates are equal.

These are usage-based estimates, not invoice imports or a guaranteed cap on external charges. Taxes, credits, tools, explicit cache storage, batch pricing, and other billing adjustments are not calculated. Historical attempts without pricing snapshots are not repriced. Free-mode settings need no rate changes.

Requests have bounded input/output, no automatic retries, and no fallback. Timeouts and server failures remain uncertain.

Each article allows 10 Gemini attempts (configurable 1–1000), including failures across models and restarts. There is no timed reset; excess requests return 429 before contacting Gemini. Templates remain available. Budgets use integer micro-USD (1,000,000 = USD 1).

### Mastodon publishing

For real Mastodon publishing and reconciliation, configure an HTTPS server origin and a token with `read:accounts`, `read:statuses`, and `write:statuses`:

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

Mastodon posts use followers-only visibility. Set `PUBLISHER_MASTODON=mock_x` for mock publishing. Jobs retain their selected adapter across configuration changes. Environment variables override `.env`.

### Connect Mastodon with OAuth

Register a Mastodon application with `read:accounts`, `read:statuses`, and `write:statuses`, then add its settings to `.env`. Mastodon labels the Client ID as **Client key**:

```dotenv
MASTODON_CLIENT_ID=your_client_key
MASTODON_CLIENT_SECRET=your_client_secret
MASTODON_REDIRECT_URI=http://127.0.0.1:8002/oauth/mastodon/callback
```

Register that exact callback URI with Mastodon. Its origin must match the dashboard used to start authorization; use port 8000 instead for the local Python dashboard.

With local dependencies installed, generate the encryption key:

```powershell
.\.venv\Scripts\python.exe -m scripts.generate_token_key
```

The script saves `STUDIO_TOKEN_ENCRYPTION_KEY` in `.env` without replacing an existing key. Back it up with the database; losing it makes stored tokens unreadable.

Rebuild Docker and click **Connect Mastodon**, then select the account when scheduling an approved draft. Connected accounts require the `mastodon` adapter; **Configured default** uses a static token or mock.

**Disconnect** revokes authorization. Failed revocations leave the account disabled and retryable; already dispatched posts may complete. Tokens are encrypted with AES-256-GCM; unavailable account credentials block publication without fallback. OAuth and recovery details are in [DESIGN.md](DESIGN.md).

## Workflow rules and recovery

| Profile | Characters | Hashtags | Exclamation marks |
| --- | ---: | ---: | ---: |
| Mock X | 280 | 2 | 1 |
| Mock LinkedIn | 600 | 3 | 0 |
| Mastodon | 400 | 3 | 2 |

These are application profiles. Validation applies to generation, edits, and approval; an invalid generated draft blocks the whole batch. Only approved variants can be scheduled. Scheduled text is locked, and API timestamps require a timezone and are stored in UTC.

Jobs snapshot approved text, adapter, account, and a stable idempotency key. Durable leases, dispatch markers, and persisted retry delays support recovery. Configuration failures remain blocked and recoverable.

SQLite BUSY/LOCKED errors trigger interruptible exponential backoff, capped at 30 seconds. Other database errors stop the worker cleanly. An uncertain write after provider acceptance preserves the dispatch for reconciliation rather than resending.

Ambiguous Mastodon attempts remain blocked. Negative reconciliation requires no-publication evidence for every dispatch. Positive reconciliation verifies the post ID/URL, account, original caption, and dispatch timing through Mastodon; verified evidence can override an earlier rejection. The original failure remains in audit history. Existing OAuth accounts need reconnection with `read:statuses` for followers-only verification. Legacy default-account jobs use the currently configured credentials.

## Monitoring and request tracing

| Endpoint | Meaning |
| --- | --- |
| `/health` | API responds; no database check |
| `/ready` | Database and job table can be queried; Docker API health check |
| `/worker-health` | At least one worker reported within 60 seconds |
| `/publish-summary` | Job totals by status and needs-attention count |

Unavailable readiness or worker checks return HTTP 503. Heartbeats indicate loop activity, not provider connectivity. Dashboard indicators update on page load and refresh.

Responses include `X-Request-ID`; structured logs exclude bodies, queries, and credentials. Dashboard requests time out after 30 seconds or less. Check saved state before retrying a timed-out action.

Verify Docker response-to-log correlation and dummy-credential exclusion:

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_request_tracing
```

## API reference

See [API docs](http://127.0.0.1:8002/docs) for ingestion, review, scheduling, OAuth, usage, and reconciliation endpoints. Missing records return 404, invalid input 422, workflow conflicts 409, and exhausted AI attempts 429.

## Tests and architecture

```mermaid
flowchart LR
    UI[Dashboard or API client] --> API[FastAPI services]
    API --> Gen[Templates or Gemini]
    Gen --> Review[Validation and human approval]
    Review --> DB[(SQLite)]
    API <--> DB
    DB --> Worker[Durable worker]
    Worker --> Targets[Mock X / Mock LinkedIn / Mastodon]
    Worker -->|Attempts and results| DB
```

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Latest local result: **408 tests passed**, including token-based cost estimates, reservation settlement, incomplete reports, and overruns. The rebuilt dashboard showed the new cost display while preserving historical records; paid settlement used simulated providers and rates.

GitHub Actions runs Windows and Ubuntu tests plus Docker build, in-container tests, startup, dashboard HTTP, and request-log privacy checks. Manual checks verified OAuth connection, real publication using selected Account #1, dashboard workflows, reconciliation, and Docker persistence. [Verified OAuth-published post](https://techhub.social/@chautrongvu/117791745728305699).

See [DESIGN.md](DESIGN.md) for layer boundaries and recovery rules, and [BUILDLOG.md](BUILDLOG.md) for verification history.
