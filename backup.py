"""One-shot, SQLite-only Vaultwarden backup to Dropbox."""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import uuid

UTC = dt.timezone.utc
BLOCK = 4 * 1024 * 1024
CHUNK = 8 * 1024 * 1024
NAME = re.compile(r"vw-v1-(\d{8}T\d{6}Z)-[a-f0-9]{12}\.tar\.gz\.age\Z")
LOG = logging.getLogger('vw-backup')


def required(name):
    value = os.environ.get(name, '').strip()
    if not value:
        raise ValueError(f'Missing {name}')
    return value


def secret(name):
    value = Path('/run/secrets', name).read_text().strip()
    if not value:
        raise ValueError(f'Empty secret {name}')
    return value


def config_folder():
    folder = os.getenv('DROPBOX_FOLDER', '/vaultwarden-v1')
    if not re.fullmatch(r'/[a-zA-Z0-9_-]+', folder):
        raise ValueError('Use a dedicated, non-root, single-level Dropbox folder')
    return folder


def db_snapshot(source, target):
    if not source.is_file() or source.is_symlink():
        raise ValueError('SQLite database missing or symlinked')
    deadline = time.monotonic() + 300
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('SQLite snapshot timed out')
    with contextlib.closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=15)) as src:
        with contextlib.closing(sqlite3.connect(target)) as dest:
            src.backup(dest, pages=256, progress=progress, sleep=.25)
            if dest.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('SQLite integrity check failed')
            if not dest.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
                raise ValueError('Not a recognizable Vaultwarden database')


def safe_member(member):
    if not (member.isfile() or member.isdir()):
        raise ValueError('Refusing symlinks, hardlinks and special archive entries')
    return member


def write_archive(stream, data, snapshot):
    with tarfile.open(fileobj=stream, mode='w|gz', dereference=False) as archive:
        archive.add(snapshot, arcname='db.sqlite3', filter=safe_member)
        for name in ('attachments', 'sends', 'config.json', 'rsa_key.pem', 'rsa_key.pub.pem', 'rsa_key.der'):
            item = data / name
            if item.exists() or item.is_symlink():
                archive.add(item, arcname=name, filter=safe_member)


def encrypt_archive(data, work, recipient, name):
    snap = work / 'db.sqlite3'
    output = work / name
    db_snapshot(data / 'db.sqlite3', snap)
    proc = subprocess.Popen(['age', '-r', recipient, '-o', str(output)], stdin=subprocess.PIPE)
    try:
        with proc.stdin as stream:
            write_archive(stream, data, snap)
        if proc.wait() != 0 or output.stat().st_size == 0:
            raise RuntimeError('age encryption failed')
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    snap.unlink()
    return output


def hash_stream(stream):
    outer = hashlib.sha256()
    while block := stream.read(BLOCK):
        outer.update(hashlib.sha256(block).digest())
    return outer.hexdigest()


def content_hash(path):
    with path.open('rb') as stream:
        return hash_stream(stream)


def connect():
    import dropbox
    return dropbox.Dropbox(app_key=secret('dropbox_app_key'),
                           app_secret=secret('dropbox_app_secret'),
                           oauth2_refresh_token=secret('dropbox_refresh_token'),
                           timeout=60, max_retries_on_error=3, max_retries_on_rate_limit=3)


def assert_account(dbx):
    if dbx.users_get_current_account().account_id != required('DROPBOX_ACCOUNT_ID'):
        raise ValueError('Dropbox account ID mismatch; refusing all writes')


def list_files(dbx, folder):
    from dropbox.files import FileMetadata
    page = dbx.files_list_folder(folder, recursive=False)
    while True:
        yield from (entry for entry in page.entries if isinstance(entry, FileMetadata))
        if not page.has_more:
            break
        page = dbx.files_list_folder_continue(page.cursor)


def upload(dbx, local, remote):
    from dropbox.files import CommitInfo, UploadSessionCursor, WriteMode
    size = local.stat().st_size
    expected = content_hash(local)
    with local.open('rb') as stream:
        first = stream.read(CHUNK)
        if size <= CHUNK:
            dbx.files_upload(first, remote, mode=WriteMode.add, autorename=False, strict_conflict=True)
        else:
            session = dbx.files_upload_session_start(first)
            offset = len(first)
            commit = CommitInfo(path=remote, mode=WriteMode.add, autorename=False, strict_conflict=True)
            while block := stream.read(CHUNK):
                cursor = UploadSessionCursor(session_id=session.session_id, offset=offset)
                if offset + len(block) == size:
                    dbx.files_upload_session_finish(block, cursor, commit)
                else:
                    dbx.files_upload_session_append_v2(block, cursor)
                offset += len(block)
            if offset != size:
                raise RuntimeError('Unexpected upload size')
    meta = dbx.files_get_metadata(remote)
    if meta.size != size or meta.content_hash != expected or meta.path_lower != remote.lower():
        raise RuntimeError('Remote size/hash/path verification failed')
    return meta


def plan_retention(entries, folder, new_id, now, days=30, keep=7):
    if days < 14 or keep < 7:
        raise ValueError('Minimum retention is 14 days and 7 files')
    valid = []
    for entry in entries:
        match = NAME.fullmatch(entry.name)
        if not match or entry.path_lower != (folder + '/' + entry.name).lower():
            continue
        try:
            stamp = dt.datetime.strptime(match[1], '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)
        except ValueError:
            continue
        if stamp > now or not entry.rev or not entry.id or entry.size <= 0:
            continue
        valid.append((stamp, entry))
    if len({e.id for _, e in valid}) != len(valid):
        raise RuntimeError('Duplicate metadata during listing')
    if not any(e.id == new_id for _, e in valid):
        raise RuntimeError('Verified new backup not found in complete listing')
    valid.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    cutoff = now - dt.timedelta(days=days)
    return [e for stamp, e in valid[keep:] if stamp < cutoff and e.id != new_id]


def prune(dbx, folder, new, now, enabled, days, keep):
    candidates = plan_retention(list(list_files(dbx, folder)), folder, new.id, now, days, keep)
    LOG.info('Retention candidates: %d; deletion enabled: %s', len(candidates), enabled)
    if not enabled:
        for item in candidates:
            LOG.info('Would delete %s', item.name)
        return
    if len(candidates) > 50:
        raise RuntimeError('Deletion safety cap exceeded (50); review manually')
    assert_account(dbx)
    for item in candidates:
        dbx.files_delete_v2(item.path_lower, parent_rev=item.rev)
        LOG.info('Deleted %s', item.name)


def run(dbx, data, work, recipient, folder, enabled, days, keep):
    assert_account(dbx)
    now = dt.datetime.now(UTC)
    name = 'vw-v1-' + now.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:12] + '.tar.gz.age'
    local = encrypt_archive(data, work, recipient, name)
    new = upload(dbx, local, folder + '/' + name)
    LOG.info('Verified backup %s (%d bytes)', name, new.size)
    prune(dbx, folder, new, dt.datetime.now(UTC), enabled, days, keep)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('account-id', 'check', 'backup'), nargs='?', default='backup')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('dropbox').setLevel(logging.CRITICAL)
    os.umask(0o077)
    try:
        with contextlib.closing(connect()) as dbx:
            if args.command == 'account-id':
                print(dbx.users_get_current_account().account_id)
                return 0
            folder = config_folder()
            assert_account(dbx)
            if args.command == 'check':
                LOG.info('Account verified; %d files in destination', sum(1 for _ in list_files(dbx, folder)))
                return 0
            enabled = os.getenv('ENABLE_PRUNE', 'false').lower()
            if enabled not in ('true', 'false'):
                raise ValueError('ENABLE_PRUNE must be true or false')
            days, keep = int(os.getenv('RETENTION_DAYS', '30')), int(os.getenv('MIN_BACKUPS', '7'))
            if days < 14 or keep < 7:
                raise ValueError('Unsafe retention settings')
            recipient = required('AGE_RECIPIENT')
            if not re.fullmatch(r'age1[0-9a-z]+', recipient):
                raise ValueError('Use a native age public recipient')
            dbx.files_list_folder(folder, limit=1)
            with open('/state/backup.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with tempfile.TemporaryDirectory(dir='/work', prefix='vw-') as temp:
                    run(dbx, Path('/data'), Path(temp), recipient, folder, enabled == 'true', days, keep)
        return 0
    except Exception as exc:
        LOG.error('Backup/check failed (%s); review configuration or API permissions', type(exc).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
