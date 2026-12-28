# Social Media Studio

Turn Markdown or a public article URL into platform drafts, review them, and schedule publication through Mock X, Mock LinkedIn, or Mastodon.

FastAPI · SQLite · Python 3.14 · HTML/CSS/JavaScript dashboard

## Quick start

With Docker Desktop's Linux engine running:

```powershell
git clone https://github.com/vuchau0802/social-media-studio.git
cd social-media-studio
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set `STUDIO_OPERATOR_USERNAME` and a unique 12–256 character `STUDIO_OPERATOR_PASSWORD` in `.env`, then run:

```powershell
docker compose up --build -d
```

Open the [dashboard](http://127.0.0.1:8002/dashboard) or [API docs](http://127.0.0.1:8002/docs). Fresh installs use mock publishers, including Mastodon drafts. API and worker share a persistent SQLite volume. `docker compose down` preserves data. Rebuild after code changes; use `Ctrl+F5` to refresh browser assets.

For local Python, from the cloned repository with `.env` configured:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m scripts.configure_operator
.\.venv\Scripts\python.exe -m scripts.run
```

The local dashboard uses port **8000**; `Ctrl+C` stops both processes. SQLite initializes and applies pending versioned migrations automatically in `studio.db`; override with `STUDIO_DB_PATH`. Optional sample data: `python -m scripts.seed` using the virtual environment.

## Workflow

1. Save pasted Markdown or a public URL, then **Open article**.
2. **Generate drafts**, edit captions, and **Save changes**.
3. **Approve** or **Reject**. Edits require fresh approval.
4. Select a publishing account, choose a future local time, and **Schedule**. Keep the worker running; **Refresh** to inspect history and publication links.

| Profile | Characters | Hashtags | Exclamation marks |
| --- | ---: | ---: | ---: |
| Mock X | 280 | 2 | 1 |
| Mock LinkedIn | 600 | 3 | 0 |
| Mastodon | 400 | 3 | 2 |

Only approved variants can be scheduled; scheduled text is locked. URL ingestion accepts public static HTML, Markdown, and text up to 1 MiB. `POST /posts` accepts exactly one of `markdown` or `url`.

## Gemini captions

Templates are the default. Gemini accepts articles up to 20,000 characters. Configure it in the ignored `.env`:

```dotenv
CAPTION_GENERATOR=template
GEMINI_API_KEY=your_private_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_BILLING_MODE=free
GEMINI_REQUEST_RESERVATION_MICRO_USD=0
GENERATION_BUDGET_MICRO_USD=0
GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE=10
```

Enable Gemini in Docker while keeping local tests on templates:

```powershell
$env:CAPTION_GENERATOR = 'gemini'
docker compose up --build -d
Remove-Item Env:CAPTION_GENERATOR
```

`free` assumes your project uses the Free Tier. `paid` requires a positive reservation, sufficient article budget, and matching model/input/cached-input/output rates from [.env.example](.env.example). Budgets and rates use micro-USD; 1,000,000 micro-USD = USD 1. Per-million-token rates should match your [pricing tier](https://aistudio.google.com/docs/pricing).

Reported tokens and stored rates determine estimates, including thinking and caching. Complete reports and definite non-billable rejections release reservations; incomplete reports remain held. Overruns are recorded in full. Estimates are not invoice charges or an external spending cap.

Abandoned pending attempts expire after 15 minutes when usage is read or generation starts. Unknown paid costs stay held. After stopping the application and checking provider billing, native installs can use `python -m scripts.reconcile_generation --usage-id ID --actual-micro-usd AMOUNT --reason "Billing evidence checked"`. For Docker, run the same command with `docker compose run --rm --no-deps api python -m scripts.reconcile_generation ...` after `docker compose stop`. Settlement is audited and preserves attempt limits.

Each article allows 10 Gemini attempts by default, including failures across restarts. Limits return 429 before dispatch. Generation has no automatic retry or fallback. Missing token fields stay unknown; **saved** means validated captions were stored, independently of cost status.

## Mastodon

Register an application with `read:accounts`, `read:statuses`, and `write:statuses`. Add these settings to `.env`; Mastodon calls the Client ID **Client key**:

```dotenv
MASTODON_BASE_URL=https://your-server.example
MASTODON_CLIENT_ID=your_client_key
MASTODON_CLIENT_SECRET=your_client_secret
MASTODON_REDIRECT_URI=http://127.0.0.1:8002/oauth/mastodon/callback
PUBLISHER_MASTODON=mastodon
```

Register the exact callback URI; its origin must match your dashboard. For local Python, change `MASTODON_REDIRECT_URI` in `.env` and the Mastodon application to `http://127.0.0.1:8000/oauth/mastodon/callback`. With local dependencies installed, generate the encryption key:

```powershell
.\.venv\Scripts\python.exe -m scripts.generate_token_key
```

Back up the database and `STUDIO_TOKEN_ENCRYPTION_KEY`; losing the key makes stored tokens unreadable. Rebuild Docker, click **Connect Mastodon**, and select the account when scheduling. Posts use followers-only visibility.

For static-token publishing, set `MASTODON_ACCESS_TOKEN` and run `python -m scripts.verify_mastodon` using the virtual environment. Set `PUBLISHER_MASTODON=mock_x` for mock publishing. Environment variables override `.env`; existing jobs retain their adapter and account selection.

## Security and recovery

- HTTP Basic protects application routes, docs, and assets. Five failed credential submissions per client within a minute trigger a one-minute cooldown. Throttling is process-local; use HTTPS beyond localhost.
- Source text is untrusted. Generation, edits, and approval check platform limits, numeric presence, links, and common instruction patterns. These conservative checks do not prove factual meaning or prevent every injection; human review remains required.
- Job configuration/infrastructure retries allow five attempts per 30-minute cycle with persisted backoff. Correct settings, then use **Resume publishing retries** for an audited cycle with the original job/key.
- Revocation is serialized and capped at five attempts per 30-minute cycle; permanent errors pause immediately. **Resume disconnection retries** respects provider cooldowns. Accounts stay disabled until revocation is confirmed.
- Ambiguous Mastodon dispatches require reconciliation before another send. Negative resolution requires no-publication evidence; positive resolution verifies the provider post, account, caption, and timing. Original failures remain in audit history.

SQLite contention uses interruptible backoff; shutdown is cooperative. Read-only `/health`, `/ready`, and `/worker-health` are public. Logs omit credentials and request content; errors include `X-Request-ID`. Inspect containers with `docker compose logs --tail 60 api worker`.

## Backups

For the Docker database, choose a new filename for each snapshot:

```powershell
docker compose exec -T api python -m scripts.backup_database --output /data/backups/studio-backup.db
docker compose exec -T api python -m scripts.verify_backup --backup /data/backups/studio-backup.db --verify-tokens
```

Snapshots include committed WAL data and refuse existing destinations. Verification restores into temporary storage, checks integrity and references, and optionally verifies account tokens using the original encryption key (`--verify-tokens`). It never starts an API or worker. Omit that flag for database-only verification.

Copy verified snapshots out of the Docker volume and protect them; retain the encryption key separately. For native Python, use the same modules with the virtual environment and local paths. Before activating a live restore, stop the API and workers and review outstanding jobs against provider history. Verification never activates restored data or backs up `.env`.

## Architecture and verification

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
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Ruff checks undefined names (`F821`) and unused imports (`F401`) on Windows and Ubuntu CI.

Optional Chromium workflow test (also run by Ubuntu CI):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m unittest discover -s browser_tests -v
```

It starts an isolated server with temporary data and mock publishers, then checks creation, editing, fresh approval, scheduling, and the publication link. Playwright is in `requirements.txt`; Chromium is installed separately for browser tests.

Local verification: **clean lint, 481 core tests, and 1 browser test passed**. CI covers lint, Windows/Ubuntu tests, the browser workflow, Docker startup, and log privacy. Failure paths and paid settlement use simulated providers. [Verified OAuth-published post](https://techhub.social/@chautrongvu/117791745728305699).

See [DESIGN.md](DESIGN.md) for implementation decisions and [BUILDLOG.md](BUILDLOG.md) for verification history.
