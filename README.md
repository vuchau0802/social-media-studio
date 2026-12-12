# Social Media Studio

Social Media Studio turns a blog post into platform-specific drafts that a human can review, approve, and schedule for publishing.

## Current status

URL and Markdown ingestion, template generation, review, persistent scheduling, mock publishing, publish history, and bounded retries are implemented. A browser dashboard supports ingestion, draft editing and review, scheduling, job filtering, publication links, and manual reconciliation. The Mastodon adapter has offline HTTP tests. Live credentials were verified, and an approved variant was successfully published to Mastodon through the scheduler.

The current test suite contains 89 tests. The latest automated run passed all 89. Dashboard workflows were also checked manually in the browser.

The combined launcher has been manually verified on Windows. After `Ctrl+C`, port `8000` was closed and the worker process had exited.

## Architecture

```mermaid
flowchart TD
    Article[Markdown or public article URL] --> API[FastAPI routes]
    API --> Services[Content and review services]
    Services --> Generator[Template generation and constraint validation]
    Services --> DB[(SQLite)]
    Generator --> Services
    Worker[Background publishing worker] --> DB
    Worker --> Publisher[SocialPublisher interface]
    Publisher --> MockX[Mock X adapter]
    Publisher --> MockLinkedIn[Mock LinkedIn adapter]
    Publisher --> Mastodon[Mastodon adapter]
    MockX --> DB
    MockLinkedIn --> DB
    Mastodon --> Remote[Mastodon API]
    DB --> History[Publish history and mock previews]
```

Routes translate HTTP requests and errors. Services enforce workflow rules. Repositories handle database queries. Publisher adapters share a `publish(text, idempotency_key)` interface.

## Setup

The project is developed with Python 3.14 on Windows PowerShell 5.1. Run the following commands from the repository root after cloning.

```powershell
git clone https://github.com/vuchau0802/social-media-studio.git
cd social-media-studio
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The API, seed script, and worker initialize and upgrade the SQLite tables automatically. The database defaults to `studio.db` in the repository root. Set `STUDIO_DB_PATH` in `.env` or the process environment to select another database. Relative paths resolve from the repository root. Connections use WAL mode, a 5-second busy timeout, and bounded retries when beginning an immediate transaction.

### Start the API and worker together

Run the following command from the repository root and leave the terminal open.

```powershell
.\.venv\Scripts\python.exe -m scripts.run
```

The API and worker share one terminal. Press `Ctrl+C` in that terminal to request cooperative shutdown. Active publishing attempts can finish before the worker exits. The launcher allows a 30-second grace period, then forces cleanup of an unresponsive process tree.

When the worker exits unexpectedly, the API stays running and the launcher restarts the worker with backoff from 1 second up to 30 seconds. The backoff resets after 30 seconds of worker uptime. An API exit stops the launcher and its worker.

To select another API port, use `python -m scripts.run --port 8001` with the project virtual environment's Python executable.

Open [interactive API documentation](http://127.0.0.1:8000/docs) to inspect the endpoints and request schemas.

### Use the dashboard

Open [the campaign workspace](http://127.0.0.1:8000/dashboard) with the API and worker running.

The **System status** panel checks API availability, database readiness, and worker heartbeats on page load and refresh. A stopped worker displays **No recent heartbeat** while the API and database can remain healthy. Checks time out after five seconds and display **Could not check** if a response cannot be obtained. Click **Refresh** to update the indicators after restarting a service.

The **Publishing overview** panel shows total, pending, processing, and published jobs plus jobs needing attention. It counts all jobs in the database, independently of list filters and pagination. Needs attention includes `failed`, `needs_reconciliation`, and `blocked_configuration`. Totals update on page load and refresh. Failed requests clear the displayed totals and show an error instead of retaining old values.

1. Save an article using pasted Markdown or a public URL.
2. Click **Open article** to read the stored source and load its existing drafts.
3. Click **Generate drafts** when the article has no drafts. The dashboard disables generation once drafts exist to avoid duplicate batches.
4. Edit captions and click **Save changes**. Saved edits require fresh approval. Use **Approve** or **Reject** to review a draft.
5. For an approved variant, choose a future local date and time and click **Schedule**. The browser converts the time to UTC. Keep the worker running to process due jobs.
6. Click **Refresh** to update articles, jobs, and history. Filter jobs by status and use the independent pagination controls for each list.
7. Use **View publication** in successful history entries to open a mock JSON preview or the real provider post.

Scheduling with the real Mastodon adapter publishes to the connected account when due. Each job retains the adapter saved at scheduling time.

Failed, ambiguous, and configuration-blocked jobs display a reconciliation form. Inspect the provider first, select the verified outcome, and check the confirmation box before recording it. A published outcome requires the provider post ID and full publication URL. Configuration-blocked jobs offer only **Confirmed not published**. The API also requires a dispatched attempt for a published resolution.

The dashboard uses static HTML, CSS, and JavaScript served by FastAPI. After changing these files, use `Ctrl+F5` to reload browser assets.

### Start the API separately

In the first PowerShell window, run the following command and leave it running.

```powershell
.\.venv\Scripts\python.exe -m uvicorn main:app --reload --no-access-log
```

### Start the worker separately

Open a second PowerShell window in the repository root and leave this command running.

```powershell
.\.venv\Scripts\python.exe -m app.worker
```

The worker checks for due jobs every two seconds when idle. Use `Ctrl+C` in each window to stop its process.

### Create sample data

In another PowerShell window at the repository root, run the seed command.

```powershell
.\.venv\Scripts\python.exe -m scripts.seed
```

Each run creates a fresh sample article and three platform drafts, then prints their IDs and content as JSON. Every generated variant starts as `draft`.

## Run with Docker Compose

Start Docker Desktop with its Linux engine running, then run these commands from the repository root:

```powershell
docker compose config --quiet
docker compose up --build -d
docker compose ps
```

Open [the Docker dashboard](http://127.0.0.1:8002/dashboard) or [the Docker API documentation](http://127.0.0.1:8002/docs). The API is published on localhost port 8002, allowing the local Python application to keep using port 8000. The worker starts after the API health check succeeds. Each container runs as the unprivileged `studio` user and has a 35-second shutdown grace period.

Both containers use `/data/studio.db` in the shared `studio-data` named volume. Docker starts with its own database; the checkout's `studio.db` is separate. Articles, drafts, jobs, and history persist across `docker compose down` and `docker compose up -d`.

Compose reads the Mastodon settings and publisher overrides from the process environment or the root `.env` file and passes the selected values into both containers. It sets `STUDIO_DB_PATH=/data/studio.db` for this deployment. The Docker build excludes local credentials and database files. Real Mastodon scheduling uses the configured account; Mock X can be used for a local publishing check.

Inspect recent logs or stop the stack with:

```powershell
docker compose logs --tail 60 api worker
docker compose down
```

After changing application code or dependencies, rebuild and start with `docker compose up --build -d`. Browser assets are included in the image, so dashboard code changes also require rebuilding.

Docker publishing and persistence were manually verified: a Mock X job published successfully through the dashboard, its preview opened, and its article, job, and history remained after removing and recreating the containers.

## Ingest an article

`POST /posts` accepts exactly one of `markdown` or `url`. Existing Markdown requests use the same format.

```json
{"markdown": "# Article title\n\nArticle content."}
```

To ingest a public article URL with the API running, use this example.

```powershell
$body = @{ url = 'https://www.python.org/doc/essays/blurb/' } | ConvertTo-Json
$post = Invoke-RestMethod -Method Post `
    -Uri 'http://127.0.0.1:8000/posts' `
    -ContentType 'application/json' `
    -Body $body

Invoke-RestMethod -Uri "http://127.0.0.1:8000/posts/$($post.id)"
```

URL ingestion supports public HTTP and HTTPS sources serving static HTML, Markdown, or plain text. HTML extraction prefers article content and removes scripts, styles, and navigation elements. The extracted text and final source URL are saved before generation. Markdown-sourced posts have a null `source_url`. Generation reads the stored text on subsequent requests.

Fetching checks public addresses at each redirect and connects to the checked IP while preserving the original Host header and TLS hostname. It allows three redirects, limits extracted downloads to 1 MiB, and applies network timeouts. Private addresses and embedded credentials are rejected. Unavailable sources return `502`, timeouts return `504`, and invalid sources return `422`.

## Try the mock publishing workflow

With the API and worker running, use this example from another PowerShell window. It creates fresh sample data and selects its Mock X draft, so the example works with an existing database.

```powershell
$seed = (.\.venv\Scripts\python.exe -m scripts.seed | Out-String) | ConvertFrom-Json
$variant = $seed.variants | Where-Object { $_.platform -eq 'mock_x' }

Invoke-RestMethod -Method Post `
    -Uri "http://127.0.0.1:8000/variants/$($variant.id)/approve"

$publishAt = [DateTimeOffset]::UtcNow.AddMinutes(2).ToString('o')
$scheduleBody = @{ scheduled_at = $publishAt } | ConvertTo-Json

Invoke-RestMethod -Method Post `
    -Uri "http://127.0.0.1:8000/variants/$($variant.id)/schedule" `
    -ContentType 'application/json' `
    -Body $scheduleBody
```

After the scheduled time, inspect the history.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/publish-history' |
    ConvertTo-Json -Depth 5
```

A successful mock attempt includes a preview path such as `/mock-publications/1`. Request the returned path to inspect the stored publication.

Repeating the scheduling request with the same variant and future timestamp returns the existing job and idempotency key. Generating variants again creates a fresh batch of drafts.

## Review and platform rules

Variants use the statuses `draft`, `approved`, `rejected`, and `published`. Approval and rejection apply to drafts. A valid edit to an editable variant resets its status to `draft`, requiring fresh approval. Once a variant has a scheduled job, its text is locked.

Only approved variants can be scheduled. Publish times must include a timezone and be in the future. Times are normalized to UTC before storage.

These limits are application constraint profiles.

| Platform | Maximum characters | Maximum hashtags | Maximum exclamation marks |
| --- | --- | --- | --- |
| Mock X | 280 | 2 | 1 |
| Mock LinkedIn | 600 | 3 | 0 |
| Mastodon | 400 | 3 | 2 |

Validation applies to generated text, edits, and approval. An invalid generated draft blocks the entire batch from being saved.

## Mastodon configuration

Real publishing uses an account you own on a server that permits bots. Create an application with `write:statuses` and `read:accounts` permissions once the account is approved.

Create a local `.env` file from the example if one does not already exist.

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

Fill in your server origin and application access token.

```dotenv
MASTODON_BASE_URL=https://your-server.example
MASTODON_ACCESS_TOKEN=REPLACE_WITH_MASTODON_ACCESS_TOKEN
```

`MASTODON_BASE_URL` must be an HTTPS server origin. Process environment variables override `.env` values. Mock adapters can run while Mastodon credentials are unavailable. Credentials are read when the Mastodon adapter is selected.

Replace the sentinel with your actual token in the ignored `.env` file. The configuration loader rejects the sentinel and common placeholder tokens. Commit placeholder values in `.env.example`.

Verify the account credentials with this command.

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_mastodon
```

The script prints the verified account name and server. Verification performs an account lookup. After successful verification, approve a `mastodon` variant and schedule it through the same API used for mock variants. The adapter currently publishes with followers-only visibility, represented by `private` in the Mastodon API.

Live publishing was verified on November 29, 2026, with approved variant 27 scheduled as job 4. Publish history recorded a successful attempt and the live message URL. The verified post uses followers-only visibility. [View the scheduled Mastodon post](https://techhub.social/@chautrongvu/117703587922969346)

## Publisher selection

Configure adapters in `.env` using these defaults.

```dotenv
PUBLISHER_MOCK_X=mock_x
PUBLISHER_MOCK_LINKEDIN=mock_linkedin
PUBLISHER_MASTODON=mastodon
```

Each setting selects the publishing adapter for its platform. The variant keeps its original text constraint profile. Process environment variables override `.env` values.

For example, this setting publishes newly scheduled Mastodon-style variants through the local Mock X adapter.

```dotenv
PUBLISHER_MASTODON=mock_x
```

The selected adapter is saved when a job is scheduled. Existing jobs and retries retain their saved adapter after configuration changes. Jobs created before adapter selection was introduced use their original platform adapter.

Configuration-based switching was verified locally by scheduling a Mastodon-style variant and retrieving its successful Mock X preview. Restore `PUBLISHER_MASTODON=mastodon` when preparing future jobs for real Mastodon publishing.

## Reliability behavior

- A unique `(variant_id, scheduled_at)` constraint identifies each scheduled slot. Each job stores a snapshot of the approved text and platform plus a stable idempotency key.
- Each scheduled job stores its selected publisher adapter. Configuration changes apply to newly scheduled jobs.
- Mock publications enforce uniqueness per platform and key. Reusing a key with different text raises an error.
- Workers claim jobs transactionally using 60-second leases. A durable marker records when dispatch starts. Interrupted mock publishes can recover using their stable keys. An interrupted Mastodon dispatch moves to `needs_reconciliation` before another provider call.
- Each claimed attempt is stored with an outcome of `started`, `success`, `failed`, or `interrupted`. Successful completion updates the attempt, job, and variant in one transaction.
- Definite rejections such as HTTP 429 and connection failures before sending persist their next retry time. The worker respects provider delay headers and exponential backoff. Valid long delays for definite rejections can extend beyond 30 minutes. The original scheduled slot and key remain stable across retries.
- Configuration failures, including missing credentials and HTTP 401/403, move jobs to `blocked_configuration`. The worker checks again after a delay. Configuration and pre-send infrastructure failures are excluded from the provider-attempt budget.
- Provider attempts are limited to five. Other recoverable interrupted work retains the 30-minute window. Failed jobs require reconciliation before scheduling the variant into a new slot.
- Read/write transport failures, invalid successful responses, and Mastodon server errors are treated as ambiguous outcomes and require provider reconciliation.
- Public history omits lease tokens and dispatch markers. Error descriptions are redacted, include available HTTP status codes, and are capped at 500 characters.

Mastodon documents idempotency-key retention of up to one hour. Ambiguous Mastodon outcomes require manual provider verification before another send. [Mastodon publishing documentation](https://docs.joinmastodon.org/methods/statuses/)

## Reconcile a failed or ambiguous job

Inspect the provider account and publish history to establish whether the message exists. Then use `POST /publish-jobs/{job_id}/reconcile` through the interactive API documentation.

A `published` resolution requires a recorded dispatch attempt. Configuration-blocked jobs accept only the `not_published` resolution.

If the provider accepted the message, supply its actual ID and URL using this request shape.

```json
{
  "resolution": "published",
  "provider_post_id": "actual_provider_post_id",
  "url": "https://your-server.example/@account/actual_post_id"
}
```

This records the existing message as a successful publication. When provider inspection confirms that the message was never published, use this request.

```json
{
  "resolution": "not_published"
}
```

The old job becomes `reconciled`, and an approved variant can be scheduled into a new future slot. Reconciliation records the operator's decision and timestamp. Repeating the same resolution returns the existing record. Conflicting resolutions return `409`.

## Query publishing history

`GET /publish-history` returns the latest 50 attempts by default. Use `limit` from 1 to 100 and a non-negative `offset` for pagination. Optional filters are `job_id`, `outcome`, and `platform`.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/publish-history?job_id=4&limit=20&offset=0' |
    ConvertTo-Json -Depth 5
```

## Health checks

`GET /health` returns HTTP 200 with `{"status":"ok"}` when the API responds. It does not access the database.

`GET /ready` queries the SQLite publish-job table and returns HTTP 200 with `{"status":"ready"}` when that query succeeds. Database access errors return HTTP 503 with `{"status":"unavailable"}`; the response omits internal error details. Docker uses `/ready` for its API health check before starting the worker. These endpoints check the API and database, not the worker's activity or provider credentials.

With Docker running, check both endpoints:

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8002/health'
Invoke-RestMethod -Uri 'http://127.0.0.1:8002/ready'
```

`GET /worker-health` separately checks for a worker heartbeat recorded within the last 60 seconds. It returns HTTP 200 with `{"status":"active"}` when at least one worker has reported recently, HTTP 503 with `{"status":"no_recent_heartbeat"}` when none has, and HTTP 503 with `{"status":"unavailable"}` on database access errors.

Each worker records its own heartbeat before each publishing-loop iteration and removes it on cooperative shutdown. Idle workers report about every two seconds. An abrupt exit or a loop that stops advancing is detected after the heartbeat expires. A recent heartbeat indicates loop activity, not successful provider connectivity. Docker's API health check remains on `/ready` so the worker can start after API initialization.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8002/worker-health'
```

To check the stopped state, run `docker compose stop worker`, then open [worker health](http://127.0.0.1:8002/worker-health) in the browser. Restart with `docker compose start worker` and refresh after a few seconds. PowerShell's `Invoke-RestMethod` reports HTTP 503 as an error when no worker is active.

## Request tracing

Request middleware generates a UUID for each HTTP request and adds it to response headers as `X-Request-ID`. Successful requests and handled validation errors include this header. The `studio.requests` logger emits one JSON entry containing `event`, `request_id`, `method`, `route`, `status`, and `duration_ms`. The route is the matched pattern, such as `/posts/{post_id}`, or `unmatched` when no route is available.

These structured entries exclude request bodies, query strings, and authorization headers. The combined launcher and Docker image disable Uvicorn's duplicate access logs with `--no-access-log`, so those startup methods do not emit raw request query strings in access entries. Uvicorn startup and error messages remain enabled. Use the same flag when starting Uvicorn directly, as shown in the setup instructions.

Dashboard action errors display the response's request ID when available, including article ingestion, draft editing and review, scheduling, and reconciliation. Article, job, history, and publishing-total loading errors also retain the ID. Match it to `request_id` in the structured logs to investigate the failed request. Network failures without a server response have no response ID.

Shared dashboard JSON requests time out after 30 seconds, while callers can impose a shorter limit, such as the publishing overview's five seconds. Timed-out requests are not automatically retried. The server may still complete an action after the browser stops waiting, so reload to inspect the saved result before submitting it again.

With the Docker stack running, verify response-to-log correlation and access-log privacy using a fresh dummy credential probe:

```powershell
.\.venv\Scripts\python.exe -m scripts.verify_request_tracing
```

The script makes a health request, validates its UUID4 response ID, locates the matching structured API log, and checks that its dummy query/header credential did not appear in the collected logs. The Docker CI job runs this check after startup.

With Docker running, obtain a response ID and locate its matching log entry:

```powershell
$response = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8002/health'
$response.Headers['X-Request-ID']
docker compose logs --tail 20 api
```

## Publishing totals

`GET /publish-summary` returns `total`, a `by_status` object with counts for each job status, and `needs_attention`. Counts describe jobs rather than publishing attempts, so retries do not inflate the total. Empty databases return zero counts.

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8002/publish-summary' |
    ConvertTo-Json -Depth 5
```

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Check API availability without accessing the database |
| GET | `/ready` | Check database and publish-job table access |
| GET | `/worker-health` | Check for a recent publishing-worker heartbeat |
| GET | `/dashboard` | Open the browser campaign workspace |
| POST | `/posts` | Fetch a public URL or store pasted Markdown |
| GET | `/posts` | List article previews with limit and offset pagination |
| GET | `/posts/{post_id}` | Retrieve the source article |
| POST | `/posts/{post_id}/variants` | Generate and save platform drafts |
| GET | `/posts/{post_id}/variants` | List saved variants |
| PATCH | `/variants/{variant_id}` | Validate and edit text |
| POST | `/variants/{variant_id}/approve` | Approve a draft |
| POST | `/variants/{variant_id}/reject` | Reject a draft |
| POST | `/variants/{variant_id}/schedule` | Schedule an approved variant |
| GET | `/mock-publications/{publication_id}` | Retrieve a mock preview |
| GET | `/publish-history` | List publishing attempts |
| GET | `/publish-jobs` | List jobs with limit, offset, status, and platform filters |
| GET | `/publish-summary` | Retrieve job totals by status and the number needing attention |
| POST | `/publish-jobs/{job_id}/reconcile` | Record the provider-confirmed outcome of a failed or ambiguous job |

Missing records return `404`. Input validation errors return `422`. Workflow conflicts, including scheduling an unapproved variant or editing scheduled text, return `409`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The current suite covers content generation, HTTP-level validation and workflow errors, configuration precedence, saved adapter selection, Mastodon HTTP requests, long rate-limit delays, retry limits, leases, ambiguous dispatch recovery, reconciliation, SQLite lock contention and schema upgrades, article and job browsing, public history pagination, cooperative shutdown, and worker supervision. Tests use temporary databases and simulated Mastodon responses. Several failure-path tests intentionally emit warning messages. Browser checks separately covered ingestion, saved drafts, editing and review, mock scheduling and publication, status filters, history links, and reconciliation using an isolated demo database.

## Project structure

```text
app/
  main.py                 Application startup, error handling, and router registration
  config.py               Mastodon settings and publisher selection
  database.py             SQLite connections and initial schema
  schemas.py              Request models
  generator.py            Template-based text generation
  profiles.py             Platform constraints and validation
  routes/                 HTTP endpoints
  services/               Content, review, scheduling, and retry rules
  repositories/           Database queries and transactional worker operations
  publishers/             Shared publisher interface and platform adapters
  static/                 Dashboard HTML, CSS, and JavaScript
scripts/
  run.py                  Combined API and worker launcher
  seed.py                 Sample article and draft creation
  verify_mastodon.py      Account credential verification
tests/                    Automated regression tests
main.py                   Uvicorn entry point
Dockerfile                Python image running as an unprivileged user
compose.yaml              API and worker services with shared persistent storage
.dockerignore             Files excluded from the Docker build context
```
