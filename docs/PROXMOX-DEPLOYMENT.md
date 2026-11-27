# Proxmox deployment and verification

This procedure is for an approved Docker guest. Confirm the target before applying it. NetBox returned HTTP 403 to the unauthenticated inventory request and the workstation did not trust the Proxmox API certificate. This acceptance run obtained no live guest, storage, network or proxy selection.

## Record the approved target

| Input | Confirm read-only before the change |
| --- | --- |
| Proxmox node, guest ID, guest type and architecture | Operator inventory or authorised Proxmox API. Use a dedicated Docker guest, with nesting and UID mapping confirmed if it is an LXC. Run Docker commands inside the guest. |
| Guest storage and service directories | Guest `findmnt -T`, `df -h`, `df -i` and `stat`. Choose guest-local storage with SQLite locking and fsync support. Allow space for the DB, rollback copy, backups and at least 1 GiB of temporary archive staging. |
| Docker endpoint, memory and UID mapping | `docker context show`, `docker info`, `uname -m` and `stat -fc %T /sys/fs/cgroup`. Confirm cgroup v2, working Docker memory delegation and enough guest headroom for the web app, sidecar and Docker. |
| Private publication and reverse proxy | Agree the canonical hostname, certificate trust chain, proxy placement, approved backend bind address and port, and the proxy peer address the app actually sees. Check approved reachability at the guest, Proxmox and routing layers. |
| Change and recovery owner | Record the signed commit, scanned image ID, approved downtime, protected backup destination and rollback image ID. |

## Size the guest

Keep the Docker limits at **1 GiB for the web app** and **128 MiB for the sidecar**.
Start a dedicated pilot guest at **2 GiB RAM** and **2 vCPUs**, then measure on the
approved target. The original 1 GiB remains suitable as the web service limit for
the workloads exercised in archive acceptance. A 1 GiB allocation for the whole
guest leaves insufficient headroom for the two services and Docker during
large imports. Archive acceptance recorded roughly 887 MiB for the final Alpine
synthetic peak. A Docker Desktop snapshot of the running pilot showed about
41 MiB for the web service and 22 MiB for the sidecar. Those are point-in-time
working sets. An isolated pilot-image benchmark imported and re-imported
328,000 synthetic rows across ten JSON files and ran dashboard and Wrapped
queries. Peak cgroup usage was 329 MiB with zero OOM events. The benchmark
used direct file imports and ran without concurrent Spotify requests. Rehearse a representative upload while the sidecar is polling and
check the guest and both container cgroups for OOM events and sustained pressure.

Use guest-local persistent storage for the SQLite directory. Size it for the
current databases, retained observations, a full rollback copy and temporary
ZIP staging. Keep verified backups on protected off-guest storage.

## Transfer the tested image

On the build machine, verify the signed commit and tag the locally tested Linux image with the approved commit-derived tag. Record its full image ID using `docker image inspect --format '{{.Id}}' IMAGE`. Save the image and export only the Compose source from the same commit.

```sh
docker image save -o spoolify-image.tar "$IMAGE"
git archive --format=tar "$SIGNED_COMMIT" docker-compose.yml > spoolify-compose.tar
sha256sum spoolify-image.tar spoolify-compose.tar > SHA256SUMS
```

On PowerShell, use `git archive --format=tar -o spoolify-compose.tar` and `Get-FileHash -Algorithm SHA256` to produce equivalent evidence. Transfer the files to an operator-only directory through the approved SSH path. On Windows launch remote copy and SSH commands in the prescribed visible console. Validate the recorded digests through a trusted channel. In the guest run:

```sh
sha256sum -c SHA256SUMS
docker image load -i spoolify-image.tar
test "$(docker image inspect --format '{{.Id}}' "$IMAGE")" = "$APPROVED_IMAGE_ID"
tar -xf spoolify-compose.tar
```

## Stage the Compose deployment

From the approved deployment directory, create a protected environment file named `release.env`. Set each value explicitly:

```dotenv
SPOOLIFY_IMAGE=APPROVED_LOCAL_IMAGE_TAG
SPOOLIFY_DATA_PATH=/ABSOLUTE/GUEST/PATH/data
SPOOLIFY_BACKUP_PATH=/ABSOLUTE/GUEST/PATH/backups
SPOOLIFY_BIND_ADDRESS=127.0.0.1
SPOOLIFY_HOST_PORT=APPROVED_PORT
SPOOLIFY_TRUSTED_PROXY=OBSERVED_PROXY_PEER_ADDRESS
SPOTIFY_CLIENT_ID=APPROVED_PUBLIC_CLIENT_ID
SPOOLIFY_SPOTIFY_USER=EXISTING_SPOOLIFY_ACCOUNT
SPOOLIFY_SPOTIFY_EXPECTED_ACCOUNT=EXPECTED_SPOTIFY_ACCOUNT_ID
```

Restrict `release.env` to the deployment operator with mode 0600.

On a fresh installation, create the directories as the mapped equivalent of container UID/GID 10001 with mode 0700. For conventional rootful Docker with no remapping:

```sh
sudo install -d -m 0700 -o 10001 -g 10001 "$DATA" "$BACKUPS"
stat -c '%u:%g %a %n' "$DATA" "$BACKUPS"
```

Here and below, set shell variables `DATA` and `BACKUPS` to the paths in `release.env`, `IMAGE` to its image tag and `PORT` to its port. For rootless or remapped Docker, determine the guest-visible IDs from the engine and check write access as the actual container account. For an existing directory, take and verify a backup before any ownership correction.

Save this operator-side override as `compose.release.yml`. Keep the Compose project name unique to the approved deployment.

```yaml
services:
  spoolify:
    image: ${SPOOLIFY_IMAGE:?}
    pull_policy: never
    ports: !override
      - "${SPOOLIFY_BIND_ADDRESS:-127.0.0.1}:${SPOOLIFY_HOST_PORT:?}:8000"
    volumes: !override
      - type: bind
        source: ${SPOOLIFY_DATA_PATH:?}
        target: /app/data
        bind:
          create_host_path: false
    environment:
      SPOOLIFY_COOKIE_SECURE: "1"
      FORWARDED_ALLOW_IPS: ${SPOOLIFY_TRUSTED_PROXY:?}
  spotify-sync:
    image: ${SPOOLIFY_IMAGE:?}
    pull_policy: never
    volumes: !override
      - type: bind
        source: ${SPOOLIFY_DATA_PATH:?}
        target: /app/data
        bind:
          create_host_path: false
      - spotify-state:/app/spotify-state
```

Set `PROJECT` to the approved name and define:

```sh
compose() { docker compose -p "$PROJECT" --env-file release.env -f docker-compose.yml -f compose.release.yml "$@"; }
compose config --quiet
compose up -d --no-build --pull never --wait spoolify
cid=$(compose ps -q spoolify)
docker inspect --format '{{.Image}} {{.State.Health.Status}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{json .HostConfig.PortBindings}}' "$cid"
compose exec -T spoolify id
compose exec -T spoolify cat /sys/fs/cgroup/memory.max
compose exec -T spoolify python -c 'import sqlite3; print(sqlite3.sqlite_version); print(sqlite3.connect(":memory:").execute("SELECT sqlite_source_id()").fetchone()[0])'
```

Require the approved image ID, healthy status, UID/GID 10001, memory limit `1073741824` in both Docker and the cgroup, PID limit 128 and the exact approved publication. For loopback, check `curl --fail "http://127.0.0.1:$PORT/health"` locally. For a separate proxy guest, bind only the approved private address and require proxy-only reachability before allowing production traffic. Keep the guest untouched if this requires unapproved firewall, DNS or proxy changes.

## Authorize and verify the sidecar

Start and verify the web app first. Create or identify the intended local account.
Register the exact Spotify PKCE redirect URI `http://127.0.0.1:8765/callback`.
Run authorization in an interactive terminal. Open the printed link, confirm the
Spotify account and paste the full redirect URL into the hidden prompt. The
browser can show a connection error because the terminal consumes the URL.
The worker checks the expected Spotify profile before saving authorization and
on refresh when the expected account is configured. Require that setting for
this deployment. Keep the callback URL and tokens out of logs and transcripts.

```sh
compose stop spotify-sync
compose run --rm --no-deps spotify-sync python spotify_sync.py authorize
compose --profile spotify up -d --no-build --pull never spotify-sync
compose logs --tail 50 spotify-sync
cid=$(compose ps -q spotify-sync)
docker inspect --format '{{.Image}} {{.Config.User}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{json .HostConfig.PortBindings}}' "$cid"
```

Require the approved image, UID/GID 10001, 128 MiB limit, PID limit 32 and no
published worker port. Keep one worker for the configured account. Both services
share the database directory and run under the same UID. The web service has no
OAuth volume mount. The worker requires DNS and outbound HTTPS to Spotify.
Limit access to Docker and the guest to trusted operators.

The sidecar uses two read scopes for Recently Played and Playback State. It
keeps access tokens in memory and atomically replaces the owner-only refresh
token file in the dedicated state volume when Spotify rotates it. To disconnect,
stop the worker, remove the application's access in the Spotify account, and run
`compose run --rm --no-deps spotify-sync python spotify_sync.py forget-authorization`
with the original account and client ID. To change accounts, verify the new
mapping before starting a worker against the intended local database. Never
reuse a local listening database for a different Spotify identity.

## TLS and application verification

For a proxy sharing the Docker guest network namespace, use the loopback backend. For a separate proxy, use the approved private backend and test access from both an allowed and a disallowed source. Configure one canonical TLS hostname with a certificate trusted by the client. Preserve its public `Host`, replace inbound forwarded headers at the trusted proxy, and set the forwarded protocol to HTTPS. Permit 201 MiB of multipart body and a processing timeout adequate for the measured import. Use only the observed trusted proxy peer, including any Docker translation. Avoid a wildcard.

For an approved nginx-compatible proxy, the following is the application location block for the canonical TLS virtual host. Replace the backend placeholders with the confirmed address and port, and retain the proxy's approved certificate and access policy.

~~~nginx
location / {
    client_max_body_size 201m;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_pass http://BACKEND_ADDRESS:BACKEND_PORT;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-Host "";
    proxy_set_header Forwarded "";
}
~~~

Run the proxy's config validation before an approved reload. Keep the existing site config available for rollback.

Before DNS cutover, use `curl --resolve "$HOST:443:$PROXY_ADDRESS" --fail "https://$HOST/health"` with ordinary certificate verification. Request `/health/` and verify its redirect preserves HTTPS. Separately confirm a direct forged forwarded-protocol header does not change redirects from an untrusted peer.

On a disposable test deployment use the generated setup token from `compose exec -T spoolify cat /app/data/.setup_token` in a browser. Keep the token and cookies out of logs. Verify Secure, HttpOnly and SameSite=Lax, HTTPS sign-in, cross-origin write rejection and sign-out revocation. Import a synthetic ZIP, check the known play count, repeat it and check zero inserts. Recreate only the Spoolify service and verify the existing session, signing-key digest and play count. Perform a guest reboot rehearsal only on an approved dedicated acceptance guest or in a separately approved maintenance window.

## Health and capacity monitoring

Monitor authenticated dashboard worker heartbeat, last successful playback
sample and Recently Played fetch, alongside HTTPS `/health` and container
restart counts. The web health endpoint covers the web process. The worker has
no HTTP health endpoint. A heartbeat over 90 seconds old displays as stale.
A fresh heartbeat can coexist with an authorization problem, request failures
or a rate-limit delay. Check logs and success timestamps before restarting.
Track guest memory, Docker cgroup OOM and throttling counters, disk usage,
database size and weekly observation growth.

Default polling is 15 seconds during playback, 5 seconds in the final 25
seconds, 30 seconds paused and 60 to 120 seconds idle. Recently Played runs every
10 minutes, with up to 50 results per page. At constant cadence, playback alone
would make about 720 calls/day at 120 seconds, 5,760 at 15 seconds or 17,280
at 5 seconds. Ordinary use mixes cadences. Add up to 144 scheduled history
polls/day before pagination, token refresh and profile checks. The shared
HTTP 429 deadline honours Retry-After and applies to both polling schedules.
Persistent failures use retry backoff. A long outage can exceed Spotify's
available recent history. Record the gap and fill it with an archive export.

Raw samples, derived intervals and original archive rows are retained for
replay and audit. There is no automatic expiry. Record DB bytes and observation
counts at rollout and after the first week. Set disk alerts with enough headroom
for a full backup, restore and import. Review retention with measured growth
before removing evidence needed for replay or reconciliation.

## Backup, restore and rollback

Verify a backup before every change and copy it to protected storage. Keep its
signing key and account databases confidential. The database backup includes
Spotify observations, intervals, sessions, match state, cursors, health and
reminders. It excludes the refresh token volume. The recovery procedure is to
restore the database and reauthorize the same Spotify identity on the target.
If rolling back on the same guest, preserve the existing protected state volume.
Avoid copying OAuth tokens into ordinary database backups.

```sh
compose run --rm --no-deps -v "$BACKUPS:/backup" spoolify python entrypoint.py backup --output /backup
compose run --rm --no-deps -v "$BACKUPS:/backup:ro" spoolify python entrypoint.py verify-backup "/backup/$BACKUP_SET"
```

To rehearse restore, use a fresh guest-local staging parent writable by the mapped application UID, on the same filesystem as the intended data directory. Here `RESTORE_PARENT` is that approved path and `restored` is a child that does not exist:

```sh
docker run --rm --network none \
  --mount "type=bind,source=$BACKUPS,target=/backup,readonly" \
  --mount "type=bind,source=$RESTORE_PARENT,target=/restore" \
  -e SPOOLIFY_DATA_DIR=/restore/restored "$IMAGE" \
  python entrypoint.py restore "/backup/$BACKUP_SET"
```

Verify this snapshot in a separate loopback-only project. During a live rollback, stop both writers with `compose --profile spotify stop`, retain the current data directory under a timestamped sibling name, and move the validated snapshot into place on the same filesystem if the rollback needs the old data. Set the image tag to the recorded rollback image, check its image ID and ownership, revoke sessions on a restored snapshot where necessary, then start the web service with `--no-build --pull never --wait`. Verify TLS, sign-in, SQLite totals and the expected session behaviour before resuming access. Record evidence and retain both the pre-change backup and displaced directory.

For an archive-only rollback, use the pre-pilot snapshot and archive-only image
and start only the web service. Keep the displaced pilot database and token
volume available for recovery. During a pilot restore rehearsal, compare
observation, session and link counts, cursor, coverage and historical totals
before reconnecting. Verify that samples resume for the intended account and
that an archive re-import inserts zero duplicate rows.

## Release and acceptance gates

Obtain deployment approval and confirm the target guest, storage, private
HTTPS route and recovery owner. Record disposition of the inherited native
library findings against the exact candidate image. The pilot uses the same
base and native package pins as the archive candidate. See the
[container security review](CONTAINER-SECURITY.md#sqlite-follow-up).

### Outstanding pilot acceptance

Obtain a genuine Spotify Extended Streaming History export covering a
representative period of the same account's sidecar operation, ideally at
least one week. Before importing it, record provisional totals, source counts,
gaps and unresolved candidates. Import into a pilot copy, compare daily plays
and minutes, and inspect repeated tracks, gaps, one-to-one replacements,
unexpected merges, suppressed candidates and missed links. Import the same ZIP
again to check idempotence. Retain the summary and protected before/after
backups. Synthetic coverage and the Windows validation harness support
regression testing. Genuine archive overlap remains outstanding.
