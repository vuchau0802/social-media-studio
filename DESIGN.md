# Social Media Studio Design

## Goal
Turn stored Markdown or a public article URL into platform drafts. A person reviews and approves each draft before durable scheduling and publication.

## Layers and constraints
- Routes handle HTTP; services enforce workflows; repositories access SQLite.
- Templates or Gemini produce drafts. Generation, edits, and approval share one validator for platform limits, numeric presence, links, and instruction-like content; human review remains required.
- Mock X: 280 characters, 2 hashtags, 1 exclamation mark. Mock LinkedIn: 600/3/0. Mastodon: 400/3/2.
- Editing requires fresh approval. Scheduling prevents duplicate jobs for a variant; repeating the same slot retains its key. Workers quarantine legacy duplicates before dispatch. Scheduled content is locked.
- Publisher adapters share `publish(text, idempotency_key)`: Mock X and Mock LinkedIn store previews; Mastodon publishes through a real account.

## Data
- `posts`, `variants`: stored source, optional source URL, captions, and review status.
- `generation_usage`: model/rate snapshots, reservations, cost estimates, separate generation outcomes, and nullable token counts. Transactional article limits include failed attempts and survive restarts.
- `publish_jobs`, `job_publishers`: approved text, UTC slot, stable key, selected account, and adapter snapshot.
- `job_leases`, `publish_attempts`, `job_reconciliations`: worker ownership, outcomes, and manual resolution. `mock_publications` stores previews; `worker_heartbeats` supports monitoring.
- `connected_accounts`, `oauth_flows`: encrypted authorization and expiring browser-bound OAuth/PKCE state. Retry/reset tables retain revocation leases, attempt limits, cooldowns, and resume audit; `job_retry_resets` records publishing retry cycles.

## API
- `POST /posts`: ingest exactly one URL or Markdown source. Generation reads the stored source.
- `/posts/{id}/variants`, `/variants/{id}`: generate, list, edit, review, and schedule.
- `/posts/{id}/generation-usage` and `/posts/{id}/generation-history`: article usage and paginated attempts.
- `/oauth/mastodon/start`, `/oauth/mastodon/callback`, `/accounts`: connect, list, disconnect, and resume paused revocation.
- `/publish-jobs`, `/publish-history`, `/publish-summary`: operations, reconciliation, and paused-job resume. `/health`, `/ready`, `/worker-health`: monitoring. Exact routes are in `/docs`.

## Reliability and security
Single-operator HTTP Basic protects application routes, docs, and assets; only read-only health checks are public. Five failed credential submissions per client within a minute trigger a one-minute, process-local cooldown. Browser writes require the same origin. Credentials use ignored `.env` or environment variables; public deployments require HTTPS.

SQLite uses WAL, lock backoff, and transactional leases. Numbered migrations in `app/migrations` are recorded in `schema_migrations`; startup adopts unversioned databases, applies pending steps atomically, and rejects unknown histories. Workers persist dispatch and retry timing. Job configuration/infrastructure failures allow five attempts per 30-minute cycle, then pause; audited resume retains the job/key. Ambiguous Mastodon dispatches require reconciliation. Shutdown is cooperative; the local launcher supervises workers.

Online backups include committed WAL data. Restore verification uses a temporary database, checks integrity and optionally token decryption, and never starts workers. Live recovery requires stopped processes and review of outstanding jobs; the encryption key is retained separately.

Positive Mastodon reconciliation checks provider evidence outside the transaction, then rechecks snapshots before committing. Server, account, text, URL, and a bounded dispatch interval must match; late recovery never widens that interval. Verified evidence may override a prior rejection; original failure fields remain in the audit.

OAuth uses single-use browser-bound state and S256 PKCE. Tokens use AES-256-GCM with random nonces and account-bound context. Disconnect disables dispatch before remote revocation. Leases serialize revocation; retries are capped at five per 30-minute cycle, and permanent errors pause immediately. Audited resume respects provider cooldowns. Logs omit credentials and request content.

Gemini uses explicit free/paid configuration, stored rates, and reported tokens. Drafts and usage finalize atomically. Definite non-billable failures release reservations; stale pending attempts expire after 15 minutes, keeping unknown paid costs held until audited billing reconciliation. Attempt limits remain intact. Estimates are not invoices. Source text is untrusted JSON; output checks are conservative, with no automatic retry or fallback.

## Non-goal
Analytics, engagement tracking, and real X/LinkedIn publishing.
