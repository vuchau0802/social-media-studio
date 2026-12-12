# Build Log

## Project

Social Media Studio turns stored Markdown articles into platform drafts that a person reviews and schedules for publishing. The implementation uses Python, FastAPI, SQLite, two local mock publishers, and a Mastodon adapter.

## AI assistance

I used Codex throughout development to help break the capstone into steps, design the application structure, draft code, investigate errors, and prepare documentation. AI assistance covered a substantial part of the implementation.

Codex helped with the following work.

- Designing platform constraint profiles and the publisher interface.
- Implementing ingestion, template generation, review, editing, and scheduling.
- Separating HTTP routes, services, repositories, and publisher adapters.
- Implementing stable idempotency keys, transactional job claiming, leases, attempt history, and bounded retries.
- Adding a Mastodon adapter with simulated HTTP tests and environment-based configuration.
- Saving adapter selection per job so retries retain the chosen adapter.
- Writing tests, sample-data scripts, a credential-check script, and a combined API and worker launcher.
- Expanding and updating the README.

Much of the code was supplied through chat instructions that I applied locally. Codex also edited workspace files directly when requested, including route refactors, worker and retry changes, regression tests, and documentation.

Campaign text generation currently uses templates and stored source text.

## Corrections during development

### Package and route refactoring

Moving the Python modules into the `app` package required changing imports to their new locations. A remaining `from profiles import PROFILES` caused an import failure and was changed to `from app.profiles import PROFILES`.

Moving the SQLite path into `app/database.py` left a `Path` reference in `app/main.py`. Removing that old assignment resolved the undefined-name warning.

Moving endpoints into routers required changing `@app` decorators to `@router`, updating imports, and replacing calls between routers with a shared post lookup service. A leftover unreachable `return post` was also removed.

After an earlier route-edit confirmation, a follow-up inspection found that the working file still contained the old endpoints. Codex reapplied the change and checked the saved Git diff and application imports.

### PowerShell commands

An AI-proposed multiline Python command using `python -c` failed under Windows PowerShell 5.1 because the quotes were lost during argument passing. Piping the script into `python -` resolved the issue.

### Scheduling and process checks

Publish-history checks initially happened before a job's scheduled time. The saved UTC timestamp confirmed that the job was still pending. After the scheduled time, job 3 completed successfully and its mock preview was retrieved.

An initial shutdown check found a process still listening on port 8000. After identifying and stopping the listener, a fresh combined-launcher cycle was tested. Pressing `Ctrl+C` then closed port 8000 and left no matching worker process.

## Verification performed

I ran the application commands locally, shared their output during development, and reran tests after changes.

The initial functional milestone passed 33 tests. After the reliability review, the automated suite passed all 56 tests. The suite includes checks for the following behavior.

- Rejecting blank articles and invalid generated batches.
- Saving generated drafts from stored articles.
- Configuration precedence and publisher selection.
- Mastodon request formatting and simulated HTTP failures.
- Parsing retry delays and enforcing retry limits.
- Preventing early retry claims and stale-worker completion.
- Recovering after provider acceptance and an abrupt child-process exit.
- Preserving a scheduled job's adapter after configuration changes.

Manual API checks covered ingestion, retrieval, draft generation, approval, rejection, editing, scheduling, mock previews, and publish history. Editing approved text returned it to draft. Scheduling unapproved text and editing scheduled text produced workflow errors.

Repeated mock publish calls returned the same publication ID. Reusing an idempotency key with changed text raised an error. The recovery tests checked that interrupted work produced one mock publication and one successful attempt.

The seed command created a sample article and three drafts. The combined launcher was checked for API startup, worker startup, and shutdown.

Configuration-based adapter switching was demonstrated by scheduling Mastodon-style variant 24 with the `mock_x` adapter. Job 3 published successfully, and `/mock-publications/5` showed the stored Mock X publication.

## Fresh-clone verification

Verified setup from a fresh clone of the public repository in a temporary folder using Windows PowerShell 5.1 and a new virtual environment.

- Installed dependencies from `requirements.txt` successfully.
- Passed all 33 automated tests in the fresh environment.
- Created sample article 1 and three draft variants with `scripts.seed`.
- Started the API and worker together with `scripts.run`.
- Loaded `/docs` and `/openapi.json`, with both requests returning HTTP 200.
- Stopped the launcher with `Ctrl+C`. The worker reported that it stopped, and the port 8000 connection check returned `False`.

An existing Uvicorn reload process initially occupied port 8000 and prevented the fresh clone from starting. Inspection identified a surviving multiprocessing child from the original checkout. After that child was stopped and the listener check returned no rows, the fresh-clone launcher started successfully.

## Reliability review follow-up

A subsequent review identified ambiguity after provider acceptance, permanent failures caused by configuration outages, process supervision and shutdown gaps, SQLite contention settings, and an unbounded history response exposing lease tokens.

Codex implemented the review changes and added regression tests for them.

- A dispatch marker is committed before a provider call. An interrupted Mastodon dispatch enters `needs_reconciliation`. Read/write transport failures and server errors receive the same conservative treatment.
- A manual reconciliation endpoint records provider-confirmed publication or non-publication. Failed and ambiguous jobs block scheduling a new slot until reconciled.
- Missing credentials and authorization failures are recoverable configuration blocks. Definite rejections retain their delayed retries, including valid waits beyond 30 minutes.
- Connections use WAL mode and a 5-second busy timeout. Immediate transactions have bounded lock retries. Existing schemas gain the new fields without rebuilding the tables.
- The worker uses cooperative stop signals. The launcher keeps the API alive while restarting failed workers with backoff and allows a 30-second shutdown grace period before forced cleanup.
- History exposes explicit public fields with filters and pagination. Stored error descriptions are bounded and redacted. Request schemas reject blank content, and example access-token sentinels are rejected.

The 56-test run included HTTP-level status checks, actual subprocess exit after simulated Mastodon acceptance, configuration recovery, long rate-limit delays, reconciliation, migration, and lock-contention regressions. An isolated Windows lifecycle check used a temporary database and a separate port. The API stayed available after its test worker was stopped, a replacement worker started, and cooperative shutdown released the port.

## URL ingestion follow-up

Added URL input alongside pasted Markdown. The API requires exactly one input source. HTML article text is extracted and stored with the final source URL before generating variants. Existing Markdown rows are preserved by an additive source URL schema upgrade.

The URL fetcher validates public DNS addresses and redirect targets, connects to the checked address with the original HTTP Host and TLS hostname, and applies download and timeout limits. Tests cover stored-source generation, redirects, blocked private addresses, source failures, and existing-row migration.

All 72 automated tests passed. A live HTTPS smoke check fetched the public Python.org Python overview page and extracted 1,722 characters. Local brief PDFs and the text note were added to `.gitignore`.

## Dashboard follow-up: December 2-3, 2026

Added paginated article previews and publish-job browsing endpoints, with HTTP regression tests for pagination, filters, and invalid query parameters. The automated suite passed all 74 tests.

Built a static HTML, CSS, and JavaScript dashboard served by FastAPI at `/dashboard`. The dashboard supports Markdown and public URL ingestion, source viewing, loading existing drafts, generation, caption editing, approval and rejection, local-time scheduling, job status filters, publish history, and publication links. Codex supplied instructions that I applied locally and directly added the history section when requested.

Manual browser checks verified the following:

- Saved Markdown as article 9 and fetched the Python.org overview as article 10. A localhost source URL was rejected with a public-address validation message.
- Generated three drafts for article 10 and reopened it to load the same saved variants. Caption edits required fresh approval, and rejected captions returned to draft after editing.
- Scheduled Mock X variant 28 through the dashboard as job 5. It remained pending while only the API was running. Starting the worker published it to `/mock-publications/6`. After stopping the older API listener, the combined launcher started both processes successfully.
- Loaded publish history, opened the mock publication link, and checked status filtering between an empty reconciliation list and the published jobs.
- On December 3, used a separate temporary database and an API on port 8001 without a worker to verify reconciliation. Demo job 1 had a dispatched attempt and a stored mock publication; recording the published resolution updated its job and history to success. Demo job 2 had never been dispatched and offered only the not-published resolution; recording it changed the job to reconciled.

The demo server was stopped and the process-level `STUDIO_DB_PATH` override removed afterward. The original application database was unchanged by the reconciliation demo. The historical uncertainty message remains visible alongside the successful reconciliation result.

## Docker follow-up: December 3, 2026

Added `Dockerfile`, `.dockerignore`, and `compose.yaml` using instructions supplied by Codex that I applied locally. The Python 3.14 image runs as an unprivileged user. Compose starts separate API and worker containers, waits for the API health check before starting the worker, and shares a named SQLite data volume. The API is exposed on localhost port 8002. Credentials and local database files are excluded from the build context.

Docker Desktop was installed but its Linux engine was initially stopped. After starting Docker Desktop, the build and startup completed: `docker compose ps` showed a healthy API and a running worker.

Through the Docker dashboard, I saved article 1, generated drafts, approved a Mock X variant, and scheduled job 1. The worker published it successfully, and publish history linked to `/mock-publications/1` on port 8002. I then ran `docker compose down` followed by `docker compose up -d`. The API returned to healthy status, the worker restarted, and the dashboard still showed article 1, the published job, and its successful history entry. This verified persistence across container removal and recreation.

## CI and health checks follow-up: December 4, 2026

GitHub Actions passed all three configured checks: Python 3.14 tests on Ubuntu, Python 3.14 tests on Windows, and Docker build and startup. The Docker job builds the image, runs the suite inside it, starts the API and worker, checks the dashboard HTTP response, collects logs, and stops the containers.

Added `/health` for API availability and `/ready` for database and publish-job table access, following Codex instructions that I applied locally. Readiness returns HTTP 503 with a generic response on database errors. The Docker health check now calls `/ready`. Three HTTP regression tests cover database-independent liveness, successful readiness, and failure responses that omit private error details.

All 77 automated tests passed locally. After rebuilding Docker, the API was healthy and the worker was running. Manual requests on port 8002 returned `ok` from `/health` and `ready` from `/ready`. This checks API and database readiness; it does not establish worker activity or provider connectivity.

## Worker heartbeat follow-up: December 4, 2026

Added a worker-heartbeat table and repository, a unique ID per running worker, heartbeat recording before each publishing-loop iteration, and cleanup during cooperative shutdown. `/worker-health` reports whether at least one worker has a recent heartbeat. It returns a generic HTTP 503 response when no recent heartbeat exists or the database cannot be queried. Docker's API health check continues using `/ready` to avoid making API startup depend on an already-running worker.

The suite passed all 84 tests. New tests cover missing, recent, and stale heartbeats; independent heartbeat removal for multiple workers; and worker-health HTTP responses. After rebuilding Docker, `/worker-health` returned `active`. The worker container was stopped and restarted, and a subsequent request again returned `active`. Codex supplied the implementation steps that I applied locally and updated the documentation afterward.

## Dashboard system status follow-up: December 4, 2026

Added a System status panel showing API availability, database readiness, and recent worker activity. The dashboard calls `/health`, `/ready`, and `/worker-health` on page load and refresh, with a five-second timeout per request. Each indicator includes text as well as color.

After rebuilding Docker, I stopped the worker and clicked Refresh. The dashboard showed API Available, Database Ready, and Worker No recent heartbeat. After restarting the worker and refreshing again, Worker returned to Active while API and database remained healthy. Codex supplied the implementation instructions that I applied locally and then updated the README and build log.

## Publishing overview follow-up: December 7, 2026

Added `/publish-summary` to count jobs by status across the database, with a total and a combined needs-attention count for failed, ambiguous, and configuration-blocked jobs. Two HTTP regression tests cover changing job counts and empty databases. All 86 automated tests passed, and the rebuilt Docker API returned one published job and zero jobs needing attention.

Codex supplied the API and test instructions that I applied locally, then directly added the dashboard overview when requested. The overview uses the aggregate endpoint independently of list filters and pagination. It refreshes with the other dashboard panels, applies a five-second request timeout, and clears old values when a request fails.

The initial browser view showed the new overview markup but no populated totals. The saved JavaScript included the request, so an older cached script was suspected. Codex added versioned asset URLs. After rebuilding and recreating the containers and reloading the page, the overview displayed Total jobs 1, Pending 0, Processing 0, Published 1, and Needs attention 0. System status remained Available, Ready, and Active.

## Request logging follow-up: December 12, 2026

Added ASGI request middleware following Codex instructions that I applied locally. It generates a fresh request UUID, attaches it to response headers, and records JSON request entries with the ID, method, matched route pattern, status, and elapsed milliseconds. Structured entries exclude request bodies, query strings, and authorization headers. Uvicorn access logs remain separate.

Three regression tests cover valid and unique request IDs, headers on validation errors, and matching structured logs without supplied query or authorization secrets. All 89 tests passed locally. After rebuilding Docker, `/health` returned request ID `7cb56601-367e-472a-bd68-b075db406dfc`; the matching JSON log entry recorded HTTP 200 and 1.49 milliseconds. The API was healthy and the worker started successfully. Codex then updated the README and build log with these results.

## Dashboard error tracing follow-up: December 12, 2026

Codex updated the shared dashboard JSON request helper to include response request IDs in error messages and routed article creation through it. A partially edited optional-chaining expression had invalid spacing; this was corrected and JavaScript syntax checks passed. Manual Docker verification rejected a local source URL with HTTP 422. The dashboard displayed request ID `11089c17-bcec-43e0-a218-7a190cac7a07`, matching the POST `/posts` JSON log entry.

Before committing, extended the same helper to article, job, and history list loading and publishing-summary requests. Loading errors retain their panel context and request ID. Versioned JavaScript URLs were updated so browsers fetch the revised script. Requests without a server response cannot provide a response ID.

Added a 30-second timeout to shared JSON requests, preserving shorter caller cancellation limits and clearing timers and event listeners after completion. Timeout messages ask the operator to reload and check saved state before retrying because a server action may complete after the browser stops waiting. The client does not automatically retry mutations.

Before the combined commit, Codex also disabled Uvicorn's duplicate access logs in the combined launcher and Docker image and updated the direct-start instructions to use the same flag. The structured request logger remains enabled and excludes query strings. Uvicorn startup and error logs remain available. The installed Uvicorn CLI was checked to confirm `--no-access-log` support.

Added `scripts.verify_request_tracing` and a Docker CI step to check the running stack. The script sends a unique dummy query/header credential to `/health`, validates the response request ID, checks its matching structured log fields, and rejects logs containing the probe. This adds an integration check for response-to-log correlation and duplicate access-log privacy.

## Implementation decisions

- Template generation keeps text generation deterministic and free of model API costs.
- SQLite stores source articles, drafts, job snapshots, selected adapters, leases, retries, and publishing attempts.
- Provider attempts are capped at five. Definite rejections can honor delays beyond 30 minutes. Ambiguous Mastodon outcomes require manual reconciliation, and configuration failures remain recoverable.
- Mock adapters enforce uniqueness per platform and idempotency key. The Mastodon adapter sends the job's persisted key to the provider.
- Mastodon posts currently use followers-only visibility.

## Real platform verification

On November 29, 2026, credentials were verified for `@chautrongvu` on `https://techhub.social`.

Mastodon variant 27 was approved and scheduled as job 4, with `mastodon` saved as its adapter. The scheduled time was `2026-11-30T04:50:19.314943+00:00`, corresponding to November 29 at 10:50:19 PM Central.

The worker published the message successfully. Publish history recorded attempt 4 with outcome `success`, job status `published`, and the live message URL. The post uses followers-only visibility. [Published message](https://techhub.social/@chautrongvu/117703587922969346)
