# Social Media Studio Design

## Goal
Turn stored Markdown or a public article URL into platform drafts. A person reviews and approves each draft before durable scheduling and publication.

## Layers and constraints
- Routes handle HTTP; services enforce workflows; repositories access SQLite.
- Generators use local templates or Gemini. All drafts pass platform validation and numeric presence checks before saving; these checks do not prove factual meaning.
- Mock X: 280 characters, 2 hashtags, 1 exclamation mark. Mock LinkedIn: 600/3/0. Mastodon: 400/3/2.
- Editing requires fresh approval. Only approved variants can be scheduled; scheduled content is locked.
- Publisher adapters share `publish(text, idempotency_key)`: Mock X and Mock LinkedIn store previews; Mastodon publishes through a real account.

## Data
- `posts`, `variants`: stored source, optional source URL, captions, and review status.
- `generation_usage`: provider/model, cost reservations, attempt status, and nullable token counts. A transactional per-article Gemini cap includes failed attempts and survives restarts.
- `publish_jobs`, `job_publishers`: approved text, UTC slot, stable key, selected account, and adapter snapshot.
- `job_leases`, `publish_attempts`, `job_reconciliations`: worker ownership, outcomes, and manual resolution. `mock_publications` stores previews; `worker_heartbeats` supports monitoring.
- `connected_accounts`, `oauth_flows`: encrypted authorization and revocation state; expiring browser-bound OAuth state and PKCE verifier.

## API
- `POST /posts`: ingest exactly one URL or Markdown source. Generation reads the stored source.
- `/posts/{id}/variants`, `/variants/{id}`: generate, list, edit, review, and schedule.
- `/posts/{id}/generation-usage` and `/generation-history`: article usage and paginated attempts.
- `/oauth/mastodon/start`, `/oauth/mastodon/callback`, `/accounts`: connect, list, and disconnect accounts.
- `/publish-jobs`, `/publish-history`, `/publish-summary`: operations and reconciliation. `/health`, `/ready`, `/worker-health`: monitoring. Exact routes are listed in README and `/docs`.

## Reliability and security
Single-operator HTTP Basic authentication protects application routes, docs, and static assets. Missing configuration fails closed; only read-only health checks are public. Browser writes require the same origin. Credentials come from ignored `.env` or environment variables; public deployments require HTTPS.

SQLite uses WAL, bounded lock retries, and transactional leases. Workers record dispatch before provider calls, reuse stable keys, and respect persisted retry delays. Ambiguous Mastodon outcomes require reconciliation before another send; unavailable configuration blocks the job. Shutdown is cooperative, and the local launcher supervises workers.

Positive Mastodon reconciliation performs read-only provider checks outside the database transaction, then rechecks job/attempt snapshots before committing. Server, account, source text, URL, and timing must match. Verified evidence may override a prior rejection; original failure fields are preserved separately from success.

OAuth uses single-use state, browser binding, and S256 PKCE. Account tokens use AES-256-GCM with random nonces and account-bound context. Disconnect disables new dispatch before remote revocation; failures remain retryable. Logs omit credentials and request content. Secrets stay in ignored `.env`; examples contain no keys.

Gemini costs are recorded as zero for a Free Tier project; the app cannot enforce the external billing tier. Missing usage metadata remains unknown. No automatic generation retry or provider fallback occurs.

## Non-goal
Analytics, engagement tracking, and real X/LinkedIn publishing.
