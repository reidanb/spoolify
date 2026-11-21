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
