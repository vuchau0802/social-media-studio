# Build log

## Project and AI assistance

Built Social Media Studio with FastAPI, SQLite, platform adapters, a worker, and a browser dashboard. Captions use local templates or Gemini with source validation and human approval.

Codex helped design the architecture, supplied code and commands that I applied locally, and edited files directly when requested. I ran local tests and browser checks and shared their output. AI assistance included debugging, reliability reviews, regression tests, and documentation.

## Milestones

| Period | Work and verification |
| --- | --- |
| Initial implementation | Markdown ingestion, three platform drafts, validation, editing, approval, scheduling, mock publishing, and persistent attempt history. An earlier fresh-clone check installed dependencies, passed the then-current 33 tests, seeded data, and verified startup and shutdown. |
| November 29, 2026 | Verified Mastodon credentials and published approved variant 27 as job 4. History recorded success and a real followers-only post. |
| Reliability review | Added durable dispatch markers, conservative reconciliation after ambiguous sends, recoverable configuration blocks, bounded retries, WAL and lock handling, cooperative shutdown, worker supervision, and safe paginated history. Recovery and subprocess tests checked stable keys and stale-worker protection. |
| URL ingestion | Added public-address and redirect validation, checked-IP connections, bounded downloads, stored source URLs, and HTML extraction. A live Python.org fetch extracted 1,722 characters; 72 tests passed. |
| December 2–3 | Added paginated browsing and the dashboard: ingestion, source viewing, drafts, editing, review, scheduling, filters, history, and publication links. A scheduled mock job published successfully. An isolated database verified published and not-published reconciliation without changing the main database; 74 tests passed. |
| December 3 | Added Docker API and worker containers with shared named-volume storage. Verified mock publication, then removed and recreated containers; the article, job, and history persisted. |
| December 4 | Added API readiness and worker heartbeats with dashboard indicators. Stopping the worker showed no recent heartbeat while API/database stayed healthy; restarting restored Active. Windows, Ubuntu, and Docker CI checks passed; the local suite reached 84 tests. |
| December 7 | Added database-wide publishing totals and dashboard overview. The Docker API and browser showed one published job and zero needing attention; 86 tests passed. |
| December 12 | Added request IDs, structured logs, dashboard error references, request timeouts, and disabled duplicate access logs. A browser error ID matched its HTTP 422 log. The runtime tracing script verified matching IDs and exclusion of a unique dummy credential; CI checks passed. The local suite reached 89 tests. |
| December 13 | Added AES-256-GCM encryption, key configuration, encrypted account records, and safe key generation; 112 tests passed. Added OAuth configuration, S256 PKCE, expiring browser-bound single-use state, token exchange, callback handling, and dashboard connection controls. Live authorization connected @chautrongvu on techhub.social. Publisher-factory tests brought the local suite to 156. |
| December 15 | Added account binding to jobs, API scheduling, worker lookup, and dashboard selection; 167 tests passed. Verified that job 3 used Mastodon and Account #1, published successfully, and appeared on Mastodon through Social Media Studio OAuth with Followers visibility. |
| December 17 | Added account revocation, pending/revoked states, scheduling and dispatch guards, and an origin-protected disconnect endpoint; 194 tests passed. Dashboard disconnection was verified, and all three CI checks passed. |
| December 17 — generation | Extracted a template provider interface, added numeric presence checks, persistent article budgets, usage summaries, and a dashboard usage panel; 222 tests passed. The browser displayed the existing article's zero-cost summary. Paid generation is not enabled. |
| December 17 — Gemini | Added Gemini configuration, bounded requests, safe errors, and usage tracking. Live `gemini-3.5-flash-lite` generation saved three drafts. Improved rejection/timeout tracking; 236 tests passed. |
| December 18 — tokens | Persisted input/output/thinking tokens and added API totals and dashboard display; 248 tests passed. Article #3 saved three drafts with 229 input, 172 output, and 0 thinking tokens. Two earlier failed attempts retained unknown metadata. |
| December 18 — history | Added a paginated generation-history API and dashboard panel; 252 tests passed. Article #3 showed one completed attempt with token counts and two uncertain attempts with unknown metadata. |
| December 19 — attempt limit | Added a configurable per-article Gemini cap, transactional enforcement, HTTP 429 responses, and dashboard counters; 263 tests passed. Article #3 showed 3/10 attempts used and 7 remaining. |
| December 19 — hardening | Enforced numeric grounding on edits/approval, blocked unsafe negative Mastodon reconciliation and rescheduling, and added single-operator HTTP Basic with cross-origin write protection. Browser login verified; 296 tests passed. |
| Reconciliation follow-up | Added durable no-publication evidence for confirmed rejections/pre-send failures. Corrected credentials reuse the original job/key; earlier uncertainty still blocks retries. Added 10 regression tests; 306 passed. |
| December 22 — verified reconciliation | Added provider checks for positive Mastodon reconciliation, snapshot fencing, and preserved failure audit. Added `read:statuses`; live Account #1 reconnected successfully. All 322 tests passed. |
| December 22 — worker resilience | Added interruptible backoff for SQLite BUSY/LOCKED errors during startup and processing. Non-transient errors stop cleanly. Eight regression tests cover recovery and no resend after acceptance; 330 tests passed. |
| December 22 — generation outcomes | Preserved partial token reports and separated saved/rejected/truncated/failed outcomes from cost tracking. All 342 tests passed. Live Gemini saved three drafts with 180 input, 81 output, and unknown thinking tokens. |
| December 23 — budget reservations | Added explicit free/paid configuration and budget checks before Gemini dispatch. Paid reservations remain held while costs are unknown, including after success or timeout; 345 tests passed. |
| December 23 — authentication throttling | Added bounded per-client failure tracking and a 60-second cooldown after five failures. Disabled forwarding-header rewriting in built-in launchers. All 359 tests passed; the rebuilt dashboard loaded normally. |
| December 23 — caption safety | Encoded source text as untrusted JSON and checked generated, edited, and approved captions for new destinations and common instruction patterns. All 380 tests passed; the rebuilt dashboard loaded normally. Human review remains required. |
| December 23 — cost accounting | Added model-specific pricing snapshots, integer token-cost estimates, and automatic reservation settlement. Incomplete reports stay reserved; overruns are recorded in full. All 408 tests passed; the dashboard preserved legacy costs with unknown basis. |
| December 27 — retry lifecycle | Bounded configuration and revocation retries, added persistent backoff, leases, audited resume controls, and provider cooldown protection. Fixed three compatibility regressions; all 433 tests passed. The rebuilt dashboard loaded normally. |
| Maintenance pass | Shared caption validation; added an isolated browser workflow, online backup/restore verification, versioned migrations, and focused lint checks. Lint, all 453 core tests, and the browser test passed locally. |
| Review follow-up | Blocked duplicate scheduling/dispatch, restored revocation transaction ownership and late permanent pauses, aligned Mastodon URL/proxy handling, and corrected documentation and path validation. Lint, 465 core tests, and the browser workflow passed locally. |
| Second review | Added atomic generation saves, stale-attempt recovery and audited cost settlement; bounded reconciliation timing, fixed retry policy persistence, and corrected mock defaults and shutdown/input handling. Lint, 481 core tests, and the browser workflow passed locally. |

## Important corrections

- Package and router refactoring required updated imports and removal of obsolete database-path code.
- PowerShell 5.1 lost quotes in a multiline `python -c` command; piping a here-string into `python -` fixed it.
- A surviving Uvicorn reload child occupied port 8000. Stopping the identified child allowed clean startup; subsequent shutdown checks confirmed the port and worker were released.
- A scheduled job stayed pending while only the API was running. Starting the worker published it; the combined launcher runs both processes.
- A nested test method was not discovered. Fixing indentation restored the expected test count.
- An older cached dashboard script left overview totals blank. Versioned asset URLs and a rebuild/reload loaded the updated script.
- Gemini listed `gemini-2.5-flash-lite` but rejected new-user requests with 404. Switching to `gemini-3.5-flash-lite` resolved it. Earlier uncertain records were preserved.
- Authentication stayed unavailable until valid credentials were saved and the image rebuilt. The password minimum was changed to 12 characters at my request; tests cover the boundaries.
- The initial reconciliation guard was too broad: it blocked confirmed authentication rejections. Explicit evidence now distinguishes these from uncertain sends without trusting legacy error labels.
- A verification fixture selected the latest attempt instead of the intended earlier ambiguous attempt. Explicit attempt selection fixed the regression.

## Design and security decisions

- Routes, services, repositories, and publisher adapters keep HTTP, workflow, storage, and provider concerns separate.
- Jobs retain approved text, adapter and account selection, and stable idempotency keys. Missing account credentials block publication without static-token fallback. Ambiguous outcomes require reconciliation before another send.
- Configuration and revocation retries are bounded; explicit resume is audited and preserves publication safety and provider cooldowns.
- Public responses omit lease tokens and account credentials. Structured logs exclude request bodies, query strings, and authorization headers.
- Account tokens use fresh nonces and authenticated account context. Tests reject tampering, wrong keys, and ciphertext moved between accounts. Key generation preserves existing values and does not print secrets.
- OAuth state expires after ten minutes, requires the initiating browser binding, and is consumed atomically. Tests cover replay and concurrent callbacks; PKCE matches the RFC test vector.

## Verification summary

Latest verification: **clean lint, 481 core tests, and 1 browser test passed**. Review fixes await CI. Failure paths and paid settlement use simulated providers; cost estimates are not invoices.

Live publishing verification: Docker job 3 used encrypted Account #1 on December 15, 2026, at 12:30 PM Central. Mastodon identified Social Media Studio OAuth with Followers visibility. [Verified post](https://techhub.social/@chautrongvu/117791745728305699).
