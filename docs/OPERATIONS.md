# Operations runbook

## Install

Use a Linux Docker host with the Compose v2 plugin. Check out the reviewed release commit and keep the source directory writable by the deployment operator. The Compose service runs as UID and GID 10001 and retains the existing `./data` bind mount.

```sh
sudo install -d -m 0700 -o 10001 -g 10001 data backups
docker compose config --quiet
docker compose up -d --build --wait
curl --fail http://127.0.0.1:8000/health
```

For an existing installation, stop Spoolify, take a verified backup and check ownership of the existing data before changing the service identity. The data directory and its contents must be writable by the mapped container UID and GID. On rootless or remapped Docker, use the corresponding host identities. Keep the mount on storage that supports SQLite locking. Allow roughly 1 GiB of writable temporary storage for a maximum-size ZIP request, in addition to space for the database and backups.

Open `/setup` from a local browser or through the authorised HTTPS proxy. The generated token can be read by the deployment operator with `docker compose exec -T spoolify cat /app/data/.setup_token`. Treat that output as a credential. Enter it once with the new account credentials. Additional accounts are provisioned interactively with `docker compose exec spoolify python entrypoint.py create-user <username>`. Import a Spotify Extended Streaming History ZIP from the browser to initialise the dashboard.

## Configure

| Setting | Deployment |
| --- | --- |
| `SPOOLIFY_HOST_PORT` | Optional host loopback port in `.env`. Defaults to 8000. |
| `SPOOLIFY_COOKIE_SECURE` | Set to `1` before using the HTTPS proxy. Leave unset for an isolated HTTP test. |
| `FORWARDED_ALLOW_IPS` | Exact address or network of the trusted proxy as seen by Uvicorn. Avoid a wildcard. |
| `SPOOLIFY_IMPORT_BASE` | Container-side directory for optional server-path imports. Defaults to `/app/imports`. Mount only a dedicated archive directory when using this feature. |
| `SPOOLIFY_LOG_LEVEL` | Defaults to `INFO`. Inspect via `docker compose logs`. |
| `SPOOLIFY_SECRET_KEY` | Optional operator-managed signing key. If unset, the instance persists a generated key in `data/.secret_key`. Back up the external key separately if configured. |
| `SPOOLIFY_API_DOCS` | Disabled by default. Enable only in a local development instance. |

The default loopback publication suits a proxy on the Docker host. A proxy on a separate network needs an explicitly configured private path. Route the canonical hostname explicitly. Preserve its public `Host`, replace incoming forwarded headers with proxy-generated values, and allow the 200 MiB upload limit plus 1 MiB of multipart overhead. Use one canonical HTTPS origin. Spoolify needs no Spotify API credentials for archive imports or analytics.

## Back up and verify

From the project directory, mount the protected backup directory separately from the data directory. The backup command coordinates SQLite snapshots across the auth and user databases and includes the generated signing key. Keep a protected copy off the Docker host.

```sh
docker compose run --rm --no-deps -v "$PWD/backups:/backup" spoolify \
  python entrypoint.py backup --output /backup
docker compose run --rm --no-deps -v "$PWD/backups:/backup:ro" spoolify \
  python entrypoint.py verify-backup /backup/<backup-set>
```

## Restore

1. Verify the candidate backup, then stop Spoolify with `docker compose stop spoolify`.
2. Restore to a separate directory on the same host filesystem. The restore command swaps directories, so target a child of a writable mount. With the reviewed source installed under Python 3.12 and the runtime dependencies available, run `SPOOLIFY_DATA_DIR="$PWD/restored-data" python entrypoint.py restore "$PWD/backups/<backup-set>"` under an identity with access to the backup and destination.
3. Verify the ownership and permissions of `restored-data`. Move the current `data` directory aside, then rename `restored-data` to `data`. Keep the previous directory until recovery is confirmed.
4. Revoke pre-restore sessions if the restored snapshot may contain sessions revoked since backup. Run `docker compose run --rm --no-deps spoolify python entrypoint.py revoke-sessions --all-users` before starting the service.
5. Run `docker compose up -d --wait`. Check health, sign in and confirm a known dashboard total and account isolation.

## Upgrade and roll back

Record the running Git commit and image ID. Take and verify a backup before switching to the reviewed upgrade commit. Build and start with `docker compose up -d --build --wait`. Verify sign-in, dashboard and a synthetic re-import on the isolated deployment before advancing to live use.

For rollback, stop the service, switch to the previous reviewed commit or image, and restore the pre-upgrade backup if schema or data compatibility is uncertain. Keep the newer data directory available for investigation. Check health and the same account totals after rollback.

## Troubleshoot

- Inspect `docker compose ps` and `docker compose logs --tail 100 spoolify` if startup or health fails. Check port conflicts and ownership of `data`.
- If login works directly but fails through the proxy, check public `Host`, HTTPS, cookie flags and trusted proxy settings. HTTP clients will not send a Secure cookie.
- If all users hit rate limits together, check whether the application sees the proxy address as every client's address.
- A proxy-generated upload error may come from its own body-size limit or timeout. Inspect proxy logs and compare with the service logs. A 503 reporting another ZIP is in progress means the archive slot is busy. Retry after the current validation or import finishes.
- If startup returns to first-run setup after an upgrade, check the persistent mount before creating another account.

## Spotify sidecar

The worker is opt-in and runs for one existing Spoolify username. In Spotify
Developer Dashboard, select Web API and register the redirect URI
`http://127.0.0.1:8765/callback`. In your Compose project `.env`:

```dotenv
SPOTIFY_CLIENT_ID=your_spotify_app_client_id
SPOOLIFY_SPOTIFY_USER=your_existing_spoolify_username
SPOOLIFY_SPOTIFY_EXPECTED_ACCOUNT=your_spotify_account_id
SPOOLIFY_SPOTIFY_INTERVAL=600
SPOOLIFY_SPOTIFY_ACTIVE=15
SPOOLIFY_SPOTIFY_NEAR_END=5
SPOOLIFY_SPOTIFY_PAUSED=30
SPOOLIFY_SPOTIFY_IDLE_MIN=60
SPOOLIFY_SPOTIFY_IDLE_MAX=120
SPOOLIFY_SPOTIFY_END_WINDOW=25
```

Intervals are in seconds. The end window determines when the 5-second
interval applies. Recently Played remains on its own schedule. Both
schedules share the Spotify rate-limit deadline.

```sh
docker compose build spoolify spotify-sync
docker compose stop spotify-sync spoolify
# Create and verify a Spoolify backup before starting the new image.
docker compose run --rm spotify-sync python spotify_sync.py authorize
docker compose up -d spoolify spotify-sync
docker compose logs -f spotify-sync
```

Open the printed authorization URL. After granting access, paste the full
redirect URL into the hidden terminal prompt. A browser connection error
on the loopback callback is expected because the CLI reads the URL directly.
An existing authorization for Recently Played needs renewed consent for
Playback State. The token is stored in the separate Spotify state volume
and is outside the database backup. Reauthorize when restoring to a host
without that state volume or after Spotify expires the refresh token.

For an existing Docker Desktop installation that uses the named
`spoolify-local-data` volume, use that same volume for both updated
containers. Mount the separate Spotify state volume only into the sidecar.
Keep a single sidecar writer for the configured account.

### Pilot engineering review

| Area | Result and operational boundary |
| --- | --- |
| Migration and rollback | The playback schema is additive for archive-only databases. An older experimental Spotify schema can have placeholder API duration and skip values cleared. Keep the verified pre-pilot snapshot and image for rollback. |
| SQLite writers and backup | The web app and worker use the same guest-local database and a 30-second busy timeout. Archive rows and reconciliation commit together per file. Coverage and reminder state advance after a complete import, with no extra reconciliation pass. API request time stays outside the write transaction. Online database backups cover sidecar evidence and cursor state. Reauthorize separately after restoring onto a new guest. |
| OAuth and account isolation | The deployment binds one worker to one local account and verifies the expected Spotify profile. The token volume is mounted only into the worker. The worker is trusted with the shared data mount, which includes the authentication database, signing key and all local user databases. Web requests use the authenticated account's database. |
| Reconciliation | The archive wins where sources overlap. Only one-to-one candidates acquire links. Ambiguous provisional candidates can be excluded from analytics to avoid double-counting while evidence stays available. A unique timestamp match can still be coincidental and different timestamps can miss a true overlap. Validate this with the genuine export before closing the pilot. |
| Resilience, rate limits and storage | Dashboard heartbeat, request success times and gap status reveal degraded collection. Restart records a gap, retry backoff bounds repeated failures and HTTP 429 holds both polling schedules. Raw evidence accumulates without expiry. Track disk growth, lock duration and query latency with normal use before making retention or estimator changes. |
| Container isolation | Both services drop capabilities and run as UID/GID 10001 with no-new-privileges. The worker has no published port and needs outbound HTTPS. Expose the web service only through the approved private HTTPS route. |
| Dashboard | The dashboard distinguishes recorded, estimated and unknown duration, shows archive coverage and worker health, and offers 30-day snooze and 120-day dismissal. The pilot acceptance check includes validating these labels and actions with real overlap. |

See the [Proxmox pilot runbook](PROXMOX-DEPLOYMENT.md) for sizing, authorization,
health checks, recovery and the outstanding overlapping export check.

### Product model and production acceptance

Spoolify uses API-derived playback as provisional listening history.
Estimator v2 remains in use. Extended Streaming History is the authoritative
record for supported playback events. An overlapping import backfills
missed plays and replaces estimates when the evidence supports a unique
match. Raw observations, stored Recently Played events and archive rows remain
available for review.

The pilot uses adaptive polling with 15 seconds while playing, five
seconds near completion, 30 seconds during established pauses, and
60–120 seconds while idle. The optional brief 10-second resume probe is
enabled on the Windows validation pilot for a minute after a recent pause. Recently Played
continues every ten minutes. The mixed-listening replay supported adaptive
sampling with fewer requests. Shorter events can still be missed or
underestimated. All intervals remain configurable.

The dashboard's Data quality and archive panel shows recorded coverage,
the last successful import and reconciliation, and the range of provisional
plays. Older databases can report a recorded date without an import date.
Invite users to refresh about 120 days after the latest recorded coverage.
Snooze for 30 days or dismiss for the current 120-day cycle. Importing the
same coverage again leaves the account's reminder preference intact.
Advancing coverage clears the previous postponement.

To refresh, open Spotify Account Privacy, use Download your data, and
select Extended Streaming History. Import the ZIP from the dashboard when
Spotify sends it. Keep all refresh and provisional state in the user's
own SQLite database. [Spotify data downloads](https://support.spotify.com/uk/article/understanding-your-data/)

| Area | Acceptance |
| --- | --- |
| Continuous operation | Verify healthy capture through normal listening, OAuth refresh and recovery, rate limits, worker restart, and temporary network loss. |
| Event identity | The demonstrated late-history event projects as one play. Verify distinct repeats remain separate and competing matches remain unresolved with raw evidence preserved. |
| Archive updates | An overlapping import backfills missed plays and credits recorded duration once. Test both arrival orders and repeat the same import. |
| Account isolation | Verify data, OAuth state, reminder preferences and archive dates stay scoped to the authenticated account. |
| Storage and recovery | Verify historical aggregates through migration, backup and restore. Keep a rollback copy for pilot changes. |
| Listening stats | Review ordinary listening for reasonable provisional estimates. Keep extreme skips, seeks and pauses as regression cases. Imperfect estimates in those cases do not independently block release. |

Late matching uses same-track identity, a near-end observation, a distinctly
different next track on the same device, and an independently observed
state marker that agrees with the history timestamp while the next
track's progress remains continuous. The clock window alone cannot
resolve a play. The same one-to-one constraints apply across ordinary
and late candidates. Archive timestamps can locate that session
within its observed ending bracket and replace both provisional
representations. History-only events without sufficient overlap
evidence remain separate.

The archive-refresh pilot verification replayed the preserved natural-track
duplicate on a read-only copy and projected one provisional play while
retaining both source records. A simulated overlapping archive on a
throwaway copy replaced it with recorded time, and a repeat import added
zero rows. The actual pilot migration retained 182,993 historical plays
and checked yearly duration and skip aggregates. A fresh overlapping
Spotify export remains the real-world confirmation for archive updates.

Port 8766 uses the new `spoolify-playback-validation-data-archive` volume.
The pre-refresh data volume, its verified backup, and containers with the
`-v2` suffix are retained for isolated rollback. Stop the current pilot
before restoring the former containers and their original names. Leave
port 8000 outside that operation.

### Staged implementation and acceptance

| Stage | Acceptance criteria |
| --- | --- |
| Schema and compatibility | The first open creates the playback tables and analytics view in one savepoint. Existing archive rows and totals are preserved. Legacy API placeholders become NULL. A second open is idempotent. Hold a concurrent writer lock, verify the sampler resumes after release, and verify backups and restore with both schema versions. |
| Capture and reconstruction | Verify active, near-end, paused and idle scheduling. A 429 prevents either request schedule from sending before the shared deadline. Controlled cases cover progress, pauses, seeks, repeats, device and track transitions, stale samples, gaps and restart. Rebuilding from the same observations reproduces the sessions. |
| Reconciliation and analytics | Preserve raw events regardless of import order. Verify replay and repeat import do not duplicate plays, recorded duration takes precedence, ambiguous candidates remain visible in status, and eligible estimates appear in dashboard and Wrapped. Unknown durations stay NULL and unknown skips stay outside the skip-rate denominator. |
| Live accuracy | Run a controlled session with the authorized account, then obtain a new export overlapping a representative week. Compare daily minute error, missed and extra plays, duplicate matches and sampled coverage. Use the results to review matching windows and polling cadence before claiming measured accuracy. |

The sampler stores UTC receipt time, Spotify's playback-state timestamp,
track and device identifiers, track metadata, playing state, position, and
the planned poll interval. Track length controls the near-end schedule and
helps recognize a possible repeat. Estimated milliseconds come from
plausible progress bounded by elapsed time. Unsampled fragments and
outages can undercount. A restart writes an observation gap. Same-track
playback with evidence of continuity can resume its session without
crediting time across that gap.

Each account's existing SQLite database holds samples, reconstructed
sessions, cursors, health status and reconciliation records. No network
call runs inside a database transaction. Archive imports and the sidecar
serialize writes through SQLite. The backup's existing write locks and
whole-file copy include the new tables and view. The dashboard's Spotify
sync details show the last successful polls, heartbeat, gaps, rate limiting
and unresolved match candidates. Candidates stay in the database and the
provisional duplicates are withheld from totals until they can be linked.

To re-run the estimator, stop the sidecar and use
`docker compose run --rm spotify-sync python spotify_sync.py rebuild`.
The command recomputes sessions and matches using the existing observations.
Before a schema rollback, stop both writers, verify the pre-migration backup,
and restore it to a separate data directory. Start the earlier image against
that restored copy after confirming its row counts and integrity. Preserve
the migrated database as a backup if you need to retain evidence collected
after the upgrade.

### Windows desktop validation

The development controller uses the approved Windows PowerShell host and
the native WinRT GSMTC projection. It identifies the desktop application
by its exact AppUserModelId. The dry run takes no playback action. Run
GSMTC discovery in the Windows login that is running Spotify.

```powershell
.\scripts\spotify-validation\SpotifyPlayback.ps1 -Mode Discover
```

On the validation PC, `Spotify.exe` exposed metadata, playback status,
timeline, pause, next, previous, seek, repeat and shuffle while playing.
Play availability depends on current state. Success from a control command
is just the request acknowledgement. The journal and report preserve the
interval between the last sample before an effect and the first sample that
shows it. The controller restores repeat, shuffle and play or pause state
when it can read and change them. Skips and seeks change the live queue
position and are inherently disruptive to the current track.

The media session advertises WinRT metadata, playback and timeline events.
Windows PowerShell rejects WinRT event subscription on this host, and local
Application Control blocked the compiled WinRT controller. The supported
fallback is a 250 ms observation loop, with elapsed time measured on a
monotonic clock. The test logs missing samples, uncertain transitions and
slow observations separately. If a control is unavailable, use the
specific Spotify window to perform it during a supervised test and log the
time. Device switching and Spotify offline mode need separate manual
validation. The isolated network test interrupts the candidate worker's
Docker network while Spotify continues to play.

Keep the validation web container, worker, data volume and OAuth volume
separate from the ordinary installation. The initial isolated rehearsal
on port 8766 used SQLite's online backup from a read-only source mount and
copied the user database without copying the live authentication store.
Both the desktop account and the isolated Spoolify account must be
confirmed before capture. Set `SPOOLIFY_SPOTIFY_VALIDATION_ACCOUNT` for
the authorization command to verify the consenting Spotify profile before
writing a refresh token. Set `SPOOLIFY_SPOTIFY_VALIDATION_TRACE=1` for the
isolated worker to log request endpoint, status and UTC time. The trace
excludes headers, tokens, and query strings.

```powershell
$dir = $env:TEMP
$journal = Join-Path $dir 'spoolify-playback-smoke.jsonl'
.\scripts\spotify-validation\SpotifyPlayback.ps1 -Mode Run -Plan .\scripts\spotify-validation\smoke.json -Journal $journal -AllowPlaybackControls -AllowIsolatedDockerControls
python scripts/spotify-validation/compare.py $journal --save-snapshot (Join-Path $dir 'spoolify-playback-api.json') --output (Join-Path $dir 'spoolify-playback-report.json')
```

The Docker controls are limited to the explicitly named isolated validation
worker and its separate network. The short smoke plan covers playback,
pauses, seeks, skips, and restarting the worker. The high-resolution plan
covers natural transition from near track end, rapid skips, short pauses,
and network recovery. The extended plan covers a full-track attempt, all
specified timed skips, extended pause, repeat and Recently Played
reconciliation. The current track must be long enough to exercise each
scenario and short enough to finish inside the bounded full-track window.
A failed control or missing transition makes that scenario inconclusive.

For a five-second active API capture, add `--high-resolution-api` to the
comparison command to replay the observed API data at 5, 10, 15 and 30
seconds and with adaptive timing. Replays count selected samples. The live
request count also includes failed requests, authorization and history
polls within the scenario window. Replays cannot recreate missing
upstream samples, and transitions between reference observations remain
uncertain. Unmatched metadata and close duplicate timestamps are candidates
for review. Keep personal journals and snapshots outside the repository.
The scrubbed synthetic fixtures in `scripts/spotify-validation/fixtures`
allow the reporter to run without a desktop session, network, or Docker
when passed with `--snapshot`.

### Findings and revised live acceptance

- Preserve the same recorded duration, play count, known-skip denominator,
  skip count and yearly aggregates across the genuine-history migration.
  The isolated rehearsal preserved 182,993 archive plays across 13 yearly
  groups and 18,911,459,741 recorded milliseconds. All 46,638 recorded skips
  and their denominator were unchanged. The isolated backup restored with
  SQLite integrity intact and included the new playback observations.
- Require independently observed command effects before using a scenario
  for estimator validation. Treat a short play that falls between samples
  as missing observation evidence. Recently Played may recover its event
  identity later, but still provides no listened duration.
- Check estimator bias by scenario. The implementation discards time
  spanning an unconfirmed transition or discontinuity, which can understate
  time. A seek or pause that occurs entirely between samples can still
  resemble steady playback and overstate it. Restart and network gaps
  must remain visible, even if a session can be resumed on the same track.
- Treat same-track repetitions and device handoffs as attribution risks.
  Validate one-to-one links across all three sources using a fresh
  overlapping export, and inspect unresolved candidates before changing
  thresholds. Preserve the raw inputs when rebuilding estimates.
- Keep the account verification guard enabled during validation. The
  production authorization path scopes storage by local username and
  client ID, but it does not currently prevent an operator from authorizing
  a different Spotify profile for that same local user.
- Compare multiple normal listening days against an overlapping export
  before choosing a permanent cadence. Report signed daily bias,
  absolute error, missed plays and duplicate candidates alongside
  reference coverage. Controlled runs support a pilot cadence choice.
  Measured archive-relative accuracy requires the overlapping export.

#### Initial live results

Three supervised captures used the verified desktop account and the
isolated Spoolify account. The confirmed seek to the beginning and the
natural transition bracketed one complete track. Its native reference
was 193.2–205.7 seconds, and Spoolify estimated 196.8 seconds. The other
captures showed more substantial errors.

| Scenario | Native reference | Spoolify estimate |
| --- | ---: | ---: |
| Complete track | 193.2–205.7 s | 196.8 s |
| Timed 2/5/10/15/30-second skips | 63.2–69.2 s | 42.2 s |
| Extended pause and resume | 16.6–18.7 s | 2.6 s |
| Same-track repeat | 36.8–40.2 s | 28.7 s |
| Isolated worker network outage | 63.3–67.2 s | 16.5 s |

On replay of the timed-skip capture, the fixed 5-, 10-, 15-, and 30-second
schedules yielded 42.2, 20.8, 15.6, and 0.1 seconds using 14, 7, 5, and
3 selected Playback State samples respectively. The adaptive replay for
the complete track yielded 197.5 seconds from 15 selected samples,
compared with 196.8 seconds from 39 at five-second active sampling.
The near-end experiment recovered playback with five-second sampling that
the coarser schedules missed. It did not isolate near-end timing from the
effects of faster sampling throughout the scenario.

The observed short-skip windows had no Recently Played entries in the
settled capture. Other windows had entries, with no confirmed
session-to-history links in this run. Two same-track history timestamps
fell roughly ten seconds after the last sampled position. Keep those
separate until an overlapping export or more independently observed
examples justify a matching adjustment. The close-timestamp duplicate
check found none, with limited coverage of repeat and handoff cases.

The network test logged a failed playback request and recovery. The code
review found that a 429 on the ten-minute history feed could previously
extend a shorter Retry-After into a fifteen-minute shared hold. Retry
delay now grows independently of the scheduled cadence. A simulated
429 test verified that neither feed sends before the shared deadline.
The live trial used ordinary requests and the isolated network failure.

Keep five-second active sampling for the isolated measurement pilot,
with 30 seconds while paused, 60–120 while idle, and a ten-minute
history poll. It preserves more evidence for offline cadence comparison.
The normal installation's cadence remains in place. Review startup and
resume undercount, terminal fragments, and one-to-one match coverage
before choosing a permanent production cadence or claiming
archive-relative accuracy. Device switching and offline Spotify playback
are still manual validation cases.

### Estimator revision and acceptance targets

Estimator v1 remains callable with `store_observation(..., version=1)`
and `reconstruct(..., version=1)` in the offline harness. V2 records
timestamped attribution intervals with a reason, lower estimate, best
estimate, and upper estimate. Rebuild from preserved raw observations
when switching algorithms. The dashboard exposes the estimated portion's
range in Spotify sync details. Time without useful observations is shown
separately from that range. Bounds express what the sampled evidence
supports. Hidden pauses or coincident seeks can still make them optimistic.

V2 allocates corroborated track starts when the reported position agrees
with elapsed time since Spotify's state-change timestamp. It credits a
tail as a natural ending when the remaining time and observed transition
agree. A skip without that evidence gets a possible tail rather than
credited seconds. Partial pause and resume intervals are anchored to the
change timestamp. Position jumps that exceed the available wall time
stay uncertain. A same-track reset requires plausible natural-boundary
evidence before opening another play. Restart and network gaps can retain
session continuity with matching evidence, while contributing no
listening time. A response taking more than 1.5 seconds or an older
Spotify change timestamp can leave an interval unobserved. Existing raw
samples predate round-trip timing and repeat-mode capture.

In the original timed-skip trace, v1 credited 42.2 seconds and v2
credited 59.4 seconds against 63.2–69.2 seconds in the Windows reference.
Missing transition candidates fell from six to five. The extended pause
still credited only 2.2 seconds against 16.6–18.7 seconds. Spotify
reported a large seek at the first sample after resume, which replaced
the resume timing evidence. Correct interval placement also moved some
previously prorated credit outside the scenario. In the original
repeat test the observed reset arrived before the API's own track length
supported an ending. V2 kept that boundary uncertain. None of these
changes adds elapsed time across an outage.

Run an offline before-and-after comparison from a private journal and
API snapshot:

```powershell
python scripts/spotify-validation/revision_compare.py $journal $apiSnapshot $report --high-resolution
```

Pass `--high-resolution` only when the source API trace used five-second
active sampling. Reports show scenario errors, missed and ambiguous
transition candidates, close duplicate candidates, reasons for discarded
coverage, and interval bounds. Reference-range accuracy is the poorer
of the results against the two ends of the native range. A point
estimate within the range can have zero error outside the range without
establishing a 95% or 98% accuracy result.

The isolated pilot runs at five seconds active, including near track
end. For the first minute after a recent pause it checks every ten
seconds. It returns to 30 seconds for an established pause and 60–120
seconds when idle. The resume probe is opt-in through
`SPOOLIFY_SPOTIFY_RESUME_WINDOW` and adds a small, bounded cluster of
requests after a pause. Absent playback notification evidence the API
still cannot immediately detect idle-to-active playback.

The validation run used 95% and 98% duration targets for research. Those
thresholds have been retired as production release gates. Keep the traces
as regressions for estimation and evidence quality. Review identity and transition evidence before declaring
any missing or duplicate candidate confirmed. Record a verified native
natural transition and compare the unfiltered Recently Played publication
probe with the sidecar cursor and strict one-to-one rules before making
any timestamp matching change.

The pilot v2 clone was rebuilt on a separate Docker volume with its v1
volume and verified backup retained. Each yearly archive row count,
duration and skip numerator and denominator matched before and after
rebuild. Port 8766 serves the clone. To roll back the isolated candidate,
stop the v2 services and restart the retained v1 containers on their
original data volume. The port 8000 services and their volume are outside
this operation.

#### Natural-track publication check

The first attempt stayed paused and did not establish an ending. The
independent run then completed a different track and observed its
natural transition within a 265 ms Windows receipt window. A separate,
unfiltered first-page probe queried every 15 seconds. The same canonical
track URI first appeared about 35–50 seconds after the ending. Spotify's
`played_at` was about 7.6 seconds after the native transition. The
event was ahead of the worker cursor at discovery. Spotify advertised
further pages, but this event was on the first page and carried no
relinked URI. The application had no closed same-URI candidate within
its current session window.

Treat publication time, Spotify's event timestamp, and the observed
transition as separate evidence. Use canonical URI and one-to-one
occurrence constraints. Leave out-of-window events unresolved until
repeated natural endings or an overlapping export establish enough
timing and identity evidence to resolve them. In particular, a late
publication is not a reason to rewrite the event timestamp or add a
general time allowance around every session.

The separate probe and analysis can be reproduced against the candidate
without changing its ordinary history schedule:

```powershell
Get-Content -Raw scripts/spotify-validation/recent_probe.py | docker exec -e SPOOLIFY_SPOTIFY_VALIDATION_TRACE=0 -i spoolify-playback-validation-sync python - --seconds 600 > $publicationLog
python scripts/spotify-validation/publication_report.py $journal $apiSnapshot $publicationLog $publicationReport
```

#### Independent holdout results

| Scenario | Windows reference | V1 | V2 | Conservative accuracy floor |
| --- | ---: | ---: | ---: | ---: |
| Warm-up and initial playback | 22.7–26.2 s | 0.0 s | 0.0 s | 0% |
| Natural track | 218.4–232.8 s | 217.9 s | 227.7 s | 95.73% |
| Mixed listening, 5½ minutes | 295.4–316.0 s | 301.4 s | 310.9 s | 94.75% |
| Skip, resume and seek | 34.2–38.8 s | 16.9 s | 25.0 s | 64.58% |
| Repeat | 36.5–40.2 s | 31.0 s | 31.0 s | 76.98% |

Keep the pilot at five seconds active. Offline adaptive replay used 21
selected samples versus 62 for the mixed segment and produced 302.1
seconds versus 310.9 seconds. Both fit its broad native reference. In
the short skip, resume and seek segment, adaptive replay fell to 8.4
seconds versus 25.0 seconds with nine five-second samples. This supports
the five-second validation cadence while coverage around transitions
remains inadequate. The warm-up had no useful Playback State samples
and shows the unresolved idle-start limitation. In the mixed segment,
the resume probe exposed an 8.9-second interval with corroborated
partial-resume evidence. Playback State round trips in that segment
had a 155 ms median and a 364 ms 95th percentile.

The ordinary ten-minute poll persisted the observed natural-track
history event. The canonical projection simultaneously contained the
sample-based play and the history row, so the zero-duplicate gate failed.
The history row carried unknown milliseconds. The defect inflated the
play count without adding time to this particular listening total.
The two non-merge requirements for future matching are cited above.
The pilot remains isolated. A fresh overlapping export and repeated
ordinary listening captures are required to establish archive-relative
accuracy and validate any late-event reconciliation rule.
