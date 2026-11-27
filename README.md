
<p align="center">
   <img src="docs/img/logo.png" alt="Spoolify (Spooly) logo" width="320" />
</p>

<h1 align="center">Spoolify</h1>
<p align="center"><em>spool back your listening history</em></p>

---

<p align="center">
   <b>Spoolify</b> (aka <b>Spooly</b>) converts your Spotify Extended Streaming History JSON into a fast, queryable SQLite database. Designed for speed, privacy, and reproducibility—no Spotify API required.
</p>

<p align="center">
   Use it as a <b>CLI tool</b> for local workflows or run it as a <b>web API</b> with FastAPI.
</p>

---

## ⚡ Features

- Import Spotify Extended Streaming History JSON (file or directory)
- Multi-user support — each account gets its own isolated SQLite database
- Local auth with bcrypt-hashed credentials (no email, no external service)
- Idempotent inserts (no duplicates)
- High-performance bulk insert
- CLI analytics commands (stats, top artists/tracks, monthly/yearly/hourly, trends, wrapped)
- Read-only FastAPI web API for dashboards, scripts, and integrations
- No Spotify API or account required

---

## 🚀 Usage

### CLI Mode

All CLI commands require a username. Pass it with `--user` or set `SPOOLIFY_USER` in your environment to avoid repeating it:

```sh
python entrypoint.py --user <username> import <path_to_json_or_directory>
python entrypoint.py --user <username> stats
python entrypoint.py --user <username> top-artists
python entrypoint.py --user <username> top-tracks
python entrypoint.py --user <username> monthly
python entrypoint.py --user <username> yearly
python entrypoint.py --user <username> hourly
python entrypoint.py --user <username> trends
python entrypoint.py --user <username> insights
python entrypoint.py --user <username> wrapped --year 2025 --json
```

To create an account or reset a password from the shell:

```sh
python entrypoint.py create-user <username>
python entrypoint.py reset-password <username>
```

Imports skip and report records whose timestamps are unusable, and refuse an archive outright
(writing nothing) if any file is not a UTF-8 JSON array. Databases created by earlier versions may
still hold rows with unusable timestamps: they are excluded from time-based views and counted in
`/dashboard-summary` (`data_quality`). To inspect them, and optionally move them into a
`plays_quarantine` table (reversible):

```sh
python entrypoint.py repair-timestamps <username>            # dry run: report only
python entrypoint.py repair-timestamps <username> --apply    # quarantine (take a backup first)
python entrypoint.py repair-timestamps <username> --restore  # undo
```

Failed sign-ins are throttled (state kept in `auth.db`): at most 30 failures per 15 minutes per
client IP, and after 5 failures on one account name each further attempt waits progressively longer
(capped at 5 minutes, never a lockout). Unknown names are treated identically, so throttling does not
reveal which accounts exist. Browsers that have signed in before keep a device cookie and are throttled
on their own, so an attack on an account cannot lock its owner out of their devices. Behind a reverse
proxy, set uvicorn's `FORWARDED_ALLOW_IPS` to the proxy address so real client IPs are used.

Sessions are stored server-side in `auth.db` and checked on every request, so signing out, signing out
everywhere, a password reset or `python entrypoint.py revoke-sessions <username> | --all-users` takes
effect immediately. Session cookies from versions before server-side sessions are not accepted; users
sign in once after upgrading. Restoring an older backup also restores the sessions that existed then;
run `revoke-sessions --all-users` afterwards if that matters. Set `SPOOLIFY_COOKIE_SECURE=1` when
Spoolify is served over HTTPS.

First-run setup in the browser (`/setup`) requires a one-time setup token so that nobody else on the
network can claim a fresh instance. Set `SPOOLIFY_SETUP_TOKEN`, or read the generated token from
`data/.setup_token` (the server log names the file at startup). The token is deleted once the first
account exists. New usernames are 3-32 lowercase letters, digits, `.`, `_` or `-`; passwords are
8 characters to 72 bytes.

Example output:

```
Inserted: 7504
Duplicates skipped: 0
Total rows in database: 7504
```

### Docker Compose

Use the [operations runbook](docs/OPERATIONS.md) to prepare the data directory, start Compose and configure HTTPS. The archive-import application uses no Spotify API credentials.

### Web API Mode

Start the API server:

```sh
python entrypoint.py serve
```

Optional environment variables:

```env
SPOOLIFY_API_HOST=127.0.0.1
SPOOLIFY_API_PORT=8000
SPOOLIFY_LOG_LEVEL=INFO
SPOOLIFY_LOG_FILE=spoolify.log
SPOOLIFY_IMPORT_BASE=C:\Users\you
```

Useful URLs after startup:

- API base: `http://localhost:8000`
- Onboarding UI: `http://localhost:8000/`
- Dashboard UI (main post-import hub): `http://localhost:8000/dashboard`
- Raw stats JSON endpoint: `http://localhost:8000/stats`
- With `SPOOLIFY_API_DOCS=1` for local development, Swagger docs: `http://localhost:8000/docs`
- With the same opt-in, ReDoc: `http://localhost:8000/redoc`

Main endpoints:

- `GET /health`
- `GET /dashboard-summary`
- `GET /stats`
- `GET /top-artists?limit=10`
- `GET /top-tracks?limit=10`
- `GET /monthly`
- `GET /yearly`
- `GET /hourly`
- `GET /trends`
- `GET /wrapped?year=2025`
- `POST /onboarding/validate-archive`
- `POST /onboarding/import`
- `POST /onboarding/validate-archive-zip`
- `POST /onboarding/import-zip`

Auth endpoints:

- `GET /login` — login page
- `GET /setup` — first-run account creation page
- `POST /auth/setup` — create the first account (requires the first-run setup token)
- `POST /auth/login` — sign in, sets session cookie
- `POST /auth/logout` — sign out of this browser (the session is revoked server-side)
- `POST /auth/logout-all` — sign out of every browser and device
- `GET /auth/me` — returns current authenticated username
- `GET /users` — return the signed-in username if it has a local database

See full API details in `docs/API.md`.

### Beachill Authentik sign-in

Spoolify can use `https://auth.beachill.net` to sign in to an existing local account.
In Authentik, create an application with slug `spoolify` and attach a confidential
OAuth2/OpenID Connect provider. Keep the default per-provider issuer and choose a
stable subject mode such as the default hashed user ID. Select an RSA signing
certificate that produces RS256 ID tokens. Add a strict redirect URI for
`https://<spoolify-host>/auth/authentik/callback` and bind the application to the
users or group that should have access.
[Authentik OAuth2 provider documentation](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/)

Copy the settings from `.env_example` into the service's `.env`. Set
`SPOOLIFY_AUTHENTIK_ORIGIN` to Spoolify's public HTTPS origin and
`SPOOLIFY_COOKIE_SECURE=1`. Supply the provider's client ID and secret.
Set `SPOOLIFY_AUTHENTIK_ACCOUNTS` to a JSON object that maps each user's
`sub` claim for this provider to their exact existing Spoolify username.
Use the provider-issued subject value, which depends on the configured subject mode.
Provision local accounts through the existing setup or account creation flow first.
Each linked account retains its imports and listening history.

Restart Spoolify and select **Sign in with Beachill** on the login page.
The page shows the password form when Authentik is disabled. Existing API clients
can still use `POST /auth/login`. Spoolify's sign-out buttons revoke its local sessions. The Authentik browser session has its own sign-out.

### Frontend Routes

When API mode is running:

- `http://localhost:8000/` — onboarding/import flow (redirects to `/login` if not authenticated, `/dashboard` if data already exists)
- `http://localhost:8000/setup` — first-run account creation
- `http://localhost:8000/login` — sign in
- `http://localhost:8000/dashboard` — main listening hub after import

The onboarding flow helps you:

- request and prepare Spotify Extended Streaming History
- validate archive file/folder structure before import
- validate and import the delivered ZIP archive directly
- import in either `historical_backfill` or `ongoing_sync_prep` mode (both ZIP-only)
- choose between first-time full import and recent ZIP top-up behavior
- keep a privacy-first, local-first setup

---

## 💾 Backup and Restore

```sh
python entrypoint.py backup [--output <dir>]   # default: $SPOOLIFY_BACKUP_DIR or ./backups
python entrypoint.py verify-backup <backup-dir>
python entrypoint.py restore <backup-dir> [--force]
```

- A backup set holds `auth.db`, every user's `spoolify.db` and the session signing key `.secret_key`,
  plus `manifest.json` with SHA-256 checksums, sizes and row counts.
- It is consistent across all databases: every database is write-locked at the same time while it is
  copied with SQLite's online backup API, so it can run while the server is up. Writers wait (up to
  30 s) rather than fail; readers are not affected.
- The set is written to a temporary directory and renamed only when complete; every copied database
  passes `PRAGMA integrity_check`.
- Restore verifies the whole set first, refuses a non-empty data directory unless `--force` is given,
  and with `--force` moves the existing data aside (`data.pre-restore-*`) instead of deleting it.
  **Stop the server before restoring.**
- The backup contains the signing key, so keep it as private as the data. Test a restore periodically.

---

## 🛠️ Environment Setup

Spoolify uses a `.env` file for configuration. See `.env_example`:

```
SPOOLIFY_DATA_DIR=data           # Directory for per-user databases and auth.db
SPOOLIFY_SECRET_KEY=             # Optional — auto-generated at data/.secret_key if absent
SPOOLIFY_API_HOST=127.0.0.1
SPOOLIFY_API_PORT=8000
SPOOLIFY_LOG_LEVEL=INFO          # DEBUG / INFO / WARNING / ERROR
SPOOLIFY_LOG_FILE=spoolify.log   # Omit to log to stderr only
SPOOLIFY_IMPORT_BASE=C:\Users\you  # Import paths must be inside this directory
```

Copy `.env_example` to `.env` and adjust as needed:

```sh
cp .env_example .env
# or manually create/edit .env
```

---

## ⚡ Performance

- ~166,000 plays imported in ~14 seconds (~11,700 rows/sec)
- Local-first, no network required

Example (Windows PowerShell):

```
Measure-Command { python main.py import "C:/path/to/Spotify Extended Streaming History" }

Days              : 0
Hours             : 0
Minutes           : 0
Seconds           : 13
Milliseconds      : 923
Total play count  : 166,140
```

---

## 🧪 Tests

The supported Python version is 3.12. Install the development lock (runtime + test/lint tooling) and run:

```sh
pip install --require-hashes -r requirements-dev.txt
python -m pytest
ruff check .
node --test tests/js/   # frontend tests; Node 20+, no npm packages needed
```

Tests use temporary directories for all databases, secret keys and uploads; they never read `.env` or touch `data/`.
The pre-deployment regression tests are in tests/test_known_defects.py.

---

## 🔌 Dependencies

CLI mode works with the standard library.

API mode requires the runtime dependencies, pinned with hashes in `requirements.txt`:

```sh
pip install --require-hashes -r requirements.txt
```

Direct dependencies are declared in `requirements.in` (runtime) and `requirements-dev.in` (development).
After changing either, regenerate both locks with `scripts/compile-locks.sh` (CI fails if the locks are stale).

---

## 📁 Project Structure

```
Spoolify/
├── entrypoint.py
├── api.py
├── auth.py
├── query_data.py
├── main.py
├── db.py
├── queries.py
├── importer.py
├── frontend/
│   ├── index.html
│   ├── login.html
│   ├── setup.html
│   ├── dashboard.html
│   ├── app.js
│   ├── dashboard.js
│   └── styles.css
├── tests/
│   ├── test_analytics.py
│   └── test_importer.py
├── docs/
│   ├── API.md
│   └── img/
│       └── logo.png
├── .env_example
├── ROADMAP.md
└── README.md
```

---

## 📝 Notes

- No Spotify API or account required
- Local database, privacy-first
- Reliability and reproducibility focused

---

## 🔒 Security

Spoolify implements multi-layered security for archive imports and data handling:

- **ZIP bomb protection**: Compression ratio validation, size limits, entry count checks
- **Request limits before parsing**: uploads require a valid session and are capped (200 MB + multipart overhead; 1 MB for other requests) before any body is read, including chunked uploads
- **Path security**: Directory traversal prevention, symlink blocking, encrypted entry rejection
- **Data validation**: Required field checking, type coercion, deduplication via SHA256 hashing
- **Account export detection**: Rejects non-streaming-history exports automatically
- **Privacy-first**: No external API calls, all data stays local; Chart.js and fonts are self-hosted (`frontend/vendor/`)
- **Browser hardening**: Content-Security-Policy (`script-src 'self'`), escaped rendering of imported names, no-sniff/frame/referrer headers

For detailed security documentation, see [docs/SECURITY.md](docs/SECURITY.md).

---

## ⚠️ Disclaimer

Spoolify is not affiliated with Spotify AB or any of its subsidiaries.

---

## 🛣️ Roadmap

See [ROADMAP.md](ROADMAP.md) for upcoming features and development plans.
