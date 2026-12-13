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

1. Save pasted Markdown or a public URL, then **Open article**.
2. **Generate drafts**, edit captions, and **Save changes**.
3. **Approve** or **Reject** each draft. Saving edits requires fresh approval.
4. Choose a future local date/time and **Schedule** an approved variant.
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

### Encrypted account storage

The account repository uses AES-256-GCM with fresh nonces and authenticated platform/server/account context. Metadata excludes tokens, and reconnecting preserves the local account ID. OAuth routes and publishing through connected-account records are subsequent integration work; current real publishing uses the configured static token.

Generate and verify the encryption key without printing it:

```powershell
.\.venv\Scripts\python.exe -m scripts.generate_token_key
.\.venv\Scripts\python.exe -c "from app.config import load_token_cipher; load_token_cipher(); print('Encryption configuration verified.')"
```

The script stores `STUDIO_TOKEN_ENCRYPTION_KEY` in `.env`, preserves existing keys, and leaves other settings intact. Keep the key securely with the database backup: losing or changing it makes stored tokens unreadable. `.env.example` contains only an empty placeholder.

## Workflow rules and recovery

| Profile | Characters | Hashtags | Exclamation marks |
| --- | ---: | ---: | ---: |
| Mock X | 280 | 2 | 1 |
| Mock LinkedIn | 600 | 3 | 0 |
| Mastodon | 400 | 3 | 2 |

These are application profiles. Validation applies to generation, edits, and approval; an invalid generated draft blocks the whole batch. Only approved variants can be scheduled. Scheduled text is locked, and API timestamps require a timezone and are stored in UTC.

Jobs snapshot text, platform, adapter, and a stable idempotency key. Workers use transactional 60-second leases and record dispatch before contacting a provider. SQLite uses WAL, a busy timeout, and bounded lock retries. Provider attempts are capped at five; definite rejections respect persisted retry delays. Configuration failures enter `blocked_configuration` and are rechecked without consuming the provider-attempt budget.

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
| POST | `/variants/{variant_id}/schedule` | Schedule approved text |
| GET | `/publish-jobs` | Filter and paginate jobs |
| GET | `/publish-history` | Filter and paginate attempts |
| GET | `/mock-publications/{publication_id}` | Inspect mock publication |
| POST | `/publish-jobs/{job_id}/reconcile` | Record verified provider outcome |

## Tests and architecture

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Latest local result: **112 tests passed**. Tests cover ingestion, review, scheduling, retries, crash recovery, reconciliation, configuration, encryption, account storage, monitoring, and supervision. They use temporary databases and simulated provider responses.

GitHub Actions runs Windows and Ubuntu tests plus Docker build, in-container tests, startup, dashboard HTTP, and request-log privacy checks. Manual checks verified real Mastodon publishing, dashboard workflows, reconciliation, and Docker persistence. [Verified Mastodon post](https://techhub.social/@chautrongvu/117703587922969346).

Routes handle HTTP, services enforce workflow rules, repositories access SQLite, and publisher adapters implement `publish(text, idempotency_key)`. Templates generate captions without model API costs. See [DESIGN.md](DESIGN.md) for design and [BUILDLOG.md](BUILDLOG.md) for implementation and verification history.
