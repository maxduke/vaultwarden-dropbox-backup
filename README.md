# Vaultwarden Dropbox Backup

A lightweight, one-shot SQLite Vaultwarden backup tool for Synology and Docker Compose. Uses the official Dropbox Python SDK, not rclone or Dropbox-Uploader. Initial MVP; do not replace a working backup system until a real restore has been tested.

## Safety model

- SQLite online backup with a five-minute progress deadline and integrity check.
- Includes database, attachments, sends, config.json and common RSA key files when present; excludes live WAL/SHM, symlinks and special files. External volumes, deployment environment and non-SQLite databases are outside scope.
- age public-key encryption. No private decryption key needed on the NAS. Temporary database and ciphertext use a size-limited tmpfs; configure encrypted swap or disable swap as appropriate.
- Refresh token authentication and explicit expected account_id check before writes. Dedicated non-root Dropbox folder, unique filenames, chunked uploads and independent remote content-hash/size verification.
- Pruning disabled by default. Only after a verified upload and complete paginated listing. Exact new-format filenames only, 30 days, 12 calendar weeks, 12 calendar months and at least seven newest backups, 50-file cap, revision-conditional deletes. Legacy files never selected.
- Non-root, read-only container, dropped capabilities, no Docker socket, overlap lock. One-shot scheduler job.

## Setup

Generate an age key on a trusted computer:

    umask 077
    age-keygen -o vaultwarden-restore-key.txt
    age-keygen -y vaultwarden-restore-key.txt

Keep two protected offline copies of the private identity. Only the public age1 recipient belongs in .env.

Clone to a new directory on the NAS, separate from the old backup service:

    umask 077
    mkdir -p secrets state
    cp .env.example .env
    chmod 600 .env
    chmod 700 secrets state

Set the actual Vaultwarden data path, appropriate numeric UID/GID with read access to SQLite including WAL/SHM and write access to state, and age recipient in .env. Do not change ownership of the live database. Adjust WORK_SIZE for the snapshot plus encrypted archive and overhead.

Using a trusted local editor, create secrets/dropbox_app_key, secrets/dropbox_app_secret and secrets/dropbox_refresh_token, each containing only the respective raw value, not shell assignments. Reuse existing OAuth credentials where possible. Set mode 0600 and ownership readable by the container UID/GID. Do not put tokens, keys or real backups in Git or chat.

Dropbox scopes: account_info.read, files.metadata.read, files.content.write, and files.content.read if using API downloads. Prefer App Folder access. Create the vaultwarden-v1 subfolder in the Dropbox app root using the web UI. Never revoke the existing token while the old service is running.

    docker compose build
    docker compose run --rm backup account-id

Verify the account ID belongs to the intended account and set DROPBOX_ACCOUNT_ID in .env.

    docker compose run --rm backup check
    docker compose run --rm backup backup

The final command uploads an encrypted backup and previews retention; it does not delete files with ENABLE_PRUNE=false. Check exit status, verified-upload logs and the actual Dropbox file.

## Restore rehearsal (required before migration)

Download the newest encrypted archive onto a trusted machine with age and sqlite3 installed. Use a private, fresh directory. Never extract into the live data folder.

    umask 077
    mkdir restore-test
    age -d -i /safe/path/vaultwarden-restore-key.txt -o restore-test/backup.tar.gz downloaded.tar.gz.age
    tar -tzf restore-test/backup.tar.gz
    mkdir restore-test/data
    tar -xzf restore-test/backup.tar.gz -C restore-test/data
    sqlite3 restore-test/data/db.sqlite3 'PRAGMA integrity_check;'

Expect ok. Start an isolated Vaultwarden test instance of the same version, disable external integrations, and test login, vault items and known attachments. Remove plaintext test material securely. For real restore stop the server, preserve current data, restore to a new empty directory with correct ownership and matching deployment configuration; never combine restored DB with stale WAL/SHM.

SQLite snapshot is transactionally consistent, but attachment and Send files are not atomically captured with it. For strict consistency use a coordinated maintenance window or filesystem snapshot. Read-only SQLite may fail if WAL/SHM cannot be accessed; do not use immutable=1 to bypass this.

## Schedule and migration

Run daily at 01:00 using DSM Task Scheduler from the cloned project directory:

    docker compose run --rm backup backup

Enable scheduler error notifications. Keep the old service until several successful new runs and a successful restore rehearsal. Only then disable the old task and consider ENABLE_PRUNE=true. Keep legacy encrypted archives and their restore credentials separately.

## Testing and limitations

Run python -m unittest discover -s tests -v. CI builds the image and exercises age encryption and decryption offline. Real Dropbox integration needs local credentials, never CI secrets for a personal vault. SDK pinned, but base image and transitive dependencies are not fully hash locked. Optional failure notifications and tiered retention are available; no automated application-level restore yet. Not audited or production-certified.

References: [Vaultwarden backup guide](https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault), [Dropbox SDK](https://github.com/dropbox/dropbox-sdk-python), [Dropbox content hash](https://www.dropbox.com/developers/reference/content-hash), [age](https://github.com/FiloSottile/age).

## Migrate legacy Dropbox-Uploader credentials

If using the earlier shell-based backup tool, securely copy its .dropbox_uploader file to a private local temporary path (never the repository). Instead of manually creating secrets/, run this on a trusted host with Python 3:

    umask 077
    python3 migrate_legacy.py /private/path/.dropbox_uploader

It extracts only OAUTH_APP_KEY, OAUTH_APP_SECRET and OAUTH_REFRESH_TOKEN as literal text without sourcing the shell. It refuses an existing secrets directory. If you followed the manual setup and created an empty secrets directory, remove it with rmdir first. Adjust local ownership for the container user and remove the temporary legacy config after import. Never delete the old container's active config. Continue with account-id, check, a new backup and a restore rehearsal.

## Tiered retention

Defaults: RETENTION_DAYS=30 keeps all recent backups, RETENTION_WEEKS=12 keeps the newest backup in each of the last 12 UTC calendar weeks (including the current week), RETENTION_MONTHS=12 keeps the newest backup in each of the last 12 UTC calendar months (including the current month). The union plus the newest MIN_BACKUPS=7 is protected. Set weeks/months to zero to disable those tiers. Pruning remains off until explicitly enabled. Legacy paths are never selected. Never enable deletion before restore validation; the 50-file cap is intentional.

## Optional failure notification

DSM failure alerts work without configuration. For Telegram or an HTTPS webhook, create notifications/config.json outside Git with mode 0600, readable by the container UID. Telegram example (placeholders):

    {"type":"telegram","bot_token":"REPLACE_ME","chat_id":"REPLACE_ME"}

Webhook example:

    {"type":"webhook","url":"https://example.invalid/backup-alert"}

Run with both Compose files:

    docker compose -f compose.yaml -f compose.notifications.yaml run --rm backup backup

Notifications contain only a generic failure message; redirects are disabled. Delivery errors never replace the backup exit code. Failures before container startup need DSM alerts.

## Published images

Release tags (vMAJOR.MINOR.PATCH, optionally a prerelease suffix) trigger the GHCR workflow. Both amd64 and arm64 test jobs must pass before publication. No floating latest tag is created. The repository owner may need to configure GHCR package visibility. The published image override is optional; use an explicit tested tag or digest in BACKUP_IMAGE:

    docker compose -f compose.yaml -f compose.image.yaml pull
    docker compose -f compose.yaml -f compose.image.yaml run --rm backup check

Do not use the release override until a tag exists and its publication succeeds. See [Chinese guide](README.zh-CN.md).

### Preview images

The publication workflow can also run manually from main or when its definition changes on main. A successful run publishes `preview-<12-character commit SHA>` to GHCR after both architecture test jobs pass. Preview images are for evaluation only; no `latest` tag is published. Package visibility may require owner configuration before anonymous pulls work. The release build rebuilds from the tested source revision; base and transitive dependencies are not fully locked.

## Image-only deployment (Linux VPS or NAS)

No checkout is needed at runtime. Keep a private directory with compose.deploy.yaml (or your existing compose.nas.yaml), .env, secrets/, state/ and optional notifications/. Copy the deployment Compose file from the corresponding source revision. Pin BACKUP_IMAGE to a published digest, and keep the previous digest for rollback. Never delete the directory containing actual data or credentials.

    docker compose -f compose.deploy.yaml pull
    docker compose -f compose.deploy.yaml run --rm backup check
    docker compose -f compose.deploy.yaml run --rm backup status
    docker compose -f compose.deploy.yaml run --rm backup list
    docker compose -f compose.deploy.yaml run --rm backup prune-plan
    docker compose -f compose.deploy.yaml run --rm backup verify

The verify command downloads the latest ciphertext, checks its exact Dropbox revision and content hash, asks for the native private key with no echo, validates the entire archive and checks SQLite. It does not modify production data or Dropbox. Use a trusted host: the key and plaintext briefly exist in tmpfs, which may be swapped. Increase WORK_SIZE for recovery (ciphertext + compressed plaintext + database, plus overhead). Never store an identity in .env or a scheduled job. Optional exact filename after verify selects an older backup.

Export to a separate, private host directory (never a production data path):

    umask 077
    mkdir -m 700 /private/restore-export
    docker compose -f compose.deploy.yaml run --rm -v /private/restore-export:/restore backup download
    docker compose -f compose.deploy.yaml run --rm -v /private/restore-export:/restore backup restore

download exports encrypted data only. restore prompts for the key, refuses unsafe archive members, and creates a new private restore-* directory. Check output ownership before using it. Application login/attachment usability still requires an isolated Vaultwarden instance. Never extract directly over live data. Plaintext exports persist until manually removed.

status reports cloud freshness (MAX_BACKUP_AGE_HOURS=36), not decryption validity. prune-plan never deletes. Retention changes apply on the next successful backup only when ENABLE_PRUNE=true.

For Linux VPS, schedule using root crontab (adjust time zone and Docker path; use -T for noninteractive runs):

    0 1 * * * cd /opt/docker/vaultwarden-dropbox-backup && /usr/bin/docker compose -f compose.deploy.yaml run --rm -T backup backup >> /var/log/vaultwarden-backup.log 2>&1

Configure logrotate and alerting for scheduler failures. Use DSM Task Scheduler instead on Synology. Keep the old backup service until the new schedule and restore are verified. Running as root emits a warning; use a dedicated UID with read access to data/WAL/SHM and write access to state when possible. Do not alter live data ownership blindly.

The new image builds age v1.4.0 from the upstream Go module with checksum verification. Existing X25519 backups and keys remain compatible; native PQ recipients are also accepted. Do not rotate an existing key without retaining the old identity for all earlier archives. Go/Python base tags and Python transitive dependencies remain mutable; prefer pinning the published image digest.

## Release 1.0 operations

Pruning is gated by an interactive successful `verify` with the currently configured key, account and folder, refreshed every 90 days. The state marker contains only a public-key hash, account/folder context and verified file metadata. If missing, expired or invalid, uploads continue but deletion is preview-only. Re-run verify after upgrades or changing keys. `notify-test` tests the optional notification mount without accessing Dropbox. For image-only deployment use compose.deploy.yaml as compose.yaml and run docker compose run --rm backup COMMAND. If using notifications, mount ./notifications/config.json:/run/notifications/config.json:ro under the backup service volumes. Keep the file private and readable by the container UID. Never put your bot token in a command line or commit. Recovery verifies archive bytes and SQLite integrity, not attachment/database atomicity or application login. Restore output must be a separate private directory; bind mount overlap checks are best effort (unusual mount aliases or submounts may evade them).
