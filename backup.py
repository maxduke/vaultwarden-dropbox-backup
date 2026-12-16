"""One-shot, SQLite-only Vaultwarden backup to Dropbox."""
import argparse
import getpass
import warnings
import sys
import shutil
import gzip
import json
import urllib.request
import urllib.parse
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


class ConfigError(ValueError):
    """Only controlled, non-secret diagnostic messages."""


def required(name):
    value = os.environ.get(name, '').strip()
    if not value:
        raise ConfigError(f'Missing {name}')
    return value


def secret(name):
    try:
        value = Path('/run/secrets', name).read_text().strip()
    except OSError:
        raise ConfigError(f'Cannot read secret {name}; check file and UID permissions') from None
    if not value:
        raise ConfigError(f'Empty secret {name}')
    return value


def config_folder():
    folder = os.getenv('DROPBOX_FOLDER', '/vaultwarden-v1')
    if not re.fullmatch(r'/[a-zA-Z0-9_-]+', folder):
        raise ConfigError('DROPBOX_FOLDER must be a dedicated non-root single-level folder')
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
    proc = subprocess.Popen(['age', '-r', recipient, '-o', str(output)], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    # The writer can block on a hung child, so a watchdog kills the process.
    import threading
    watchdog = threading.Timer(1800, proc.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        with proc.stdin as stream:
            write_archive(stream, data, snap)
        if proc.wait() != 0 or output.stat().st_size == 0:
            raise RuntimeError('age encryption failed')
    finally:
        watchdog.cancel()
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
        raise ConfigError('DROPBOX_ACCOUNT_ID mismatch; refusing operation')


def list_files(dbx, folder):
    from dropbox.files import FileMetadata
    page = dbx.files_list_folder(folder, recursive=False)
    cursors = set()
    for _ in range(10000):
        yield from (entry for entry in page.entries if isinstance(entry, FileMetadata))
        if not page.has_more:
            return
        if not page.cursor or page.cursor in cursors:
            raise RuntimeError('Invalid or repeated pagination cursor')
        cursors.add(page.cursor)
        page = dbx.files_list_folder_continue(page.cursor)
    raise RuntimeError('Pagination safety limit exceeded')


def upload(dbx, local, remote):
    from dropbox.files import CommitInfo, UploadSessionCursor, WriteMode
    size = local.stat().st_size
    expected = content_hash(local)
    with local.open('rb') as stream:
        first = stream.read(CHUNK)
        if size <= CHUNK:
            receipt = dbx.files_upload(first, remote, mode=WriteMode.add, autorename=False, strict_conflict=True)
        else:
            session = dbx.files_upload_session_start(first)
            offset = len(first)
            commit = CommitInfo(path=remote, mode=WriteMode.add, autorename=False, strict_conflict=True)
            while block := stream.read(CHUNK):
                cursor = UploadSessionCursor(session_id=session.session_id, offset=offset)
                if offset + len(block) == size:
                    receipt = dbx.files_upload_session_finish(block, cursor, commit)
                else:
                    dbx.files_upload_session_append_v2(block, cursor)
                offset += len(block)
            if offset != size:
                raise RuntimeError('Unexpected upload size')
    meta = dbx.files_get_metadata(remote)
    if (meta.size != size or meta.content_hash != expected or meta.path_lower != remote.lower()
            or not meta.id or not meta.rev or meta.id != receipt.id or meta.rev != receipt.rev):
        raise RuntimeError('Remote size/hash/path verification failed')
    return meta


def plan_retention(entries, folder, new_id, now, days=30, keep=7, weeks=0, months=0):
    if days < 14 or keep < 7 or not 0 <= weeks <= 104 or not 0 <= months <= 60:
        raise ValueError('Invalid retention: minimum 14 days/7 backups; weeks 0-104, months 0-60')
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
    if (len({e.id for _, e in valid}) != len(valid)
            or len({e.path_lower for _, e in valid}) != len(valid)):
        raise RuntimeError('Duplicate metadata during listing')
    if not any(e.id == new_id for _, e in valid):
        raise RuntimeError('Verified new backup not found in complete listing')
    valid.sort(key=lambda pair: (pair[0], pair[1].name), reverse=True)
    cutoff = now - dt.timedelta(days=days)
    protected = {e.id for _, e in valid[:keep]} | {new_id}
    week_start = now.date() - dt.timedelta(days=now.weekday())
    month_index = now.year * 12 + now.month
    seen_weeks, seen_months = set(), set()
    for stamp, entry in valid:
        if stamp >= cutoff:
            protected.add(entry.id)
        week = stamp.date() - dt.timedelta(days=stamp.weekday())
        month = stamp.year * 12 + stamp.month
        if weeks and 0 <= (week_start - week).days // 7 < weeks and week not in seen_weeks:
            protected.add(entry.id)
            seen_weeks.add(week)
        if months and 0 <= month_index - month < months and month not in seen_months:
            protected.add(entry.id)
            seen_months.add(month)
    return [e for _, e in valid if e.id not in protected]


def prune(dbx, folder, new, now, enabled, days, keep, weeks=0, months=0):
    entries = list(list_files(dbx, folder))
    verified = [e for e in entries if e.id == new.id]
    if (len(verified) != 1 or verified[0].rev != new.rev
            or verified[0].size != new.size
            or getattr(verified[0], 'content_hash', None) != getattr(new, 'content_hash', None)):
        raise RuntimeError('Verified upload changed before retention planning')
    candidates = plan_retention(entries, folder, new.id, now, days, keep, weeks, months)
    LOG.info('Retention candidates: %d; deletion enabled: %s', len(candidates), enabled)
    if not enabled:
        for item in candidates:
            LOG.info('Would delete %s', item.name)
        return
    if len(candidates) > 50:
        raise RuntimeError('Deletion safety cap exceeded (50); review manually')
    assert_account(dbx)
    current = dbx.files_get_metadata(new.path_lower)
    if current.id != new.id or current.rev != new.rev or current.size != new.size or current.content_hash != new.content_hash:
        raise RuntimeError('Verified upload changed before deletion')
    for item in candidates:
        dbx.files_delete_v2(item.path_lower, parent_rev=item.rev)
        LOG.info('Deleted %s', item.name)


def run(dbx, data, work, recipient, folder, enabled, days, keep, weeks=0, months=0):
    assert_account(dbx)
    now = dt.datetime.now(UTC)
    name = 'vw-v1-' + now.strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:12] + '.tar.gz.age'
    LOG.info('Stage: SQLite snapshot and encryption')
    local = encrypt_archive(data, work, recipient, name)
    LOG.info('Stage: Dropbox upload and verification')
    new = upload(dbx, local, folder + '/' + name)
    LOG.info('Verified backup %s (%d bytes)', name, new.size)
    LOG.info('Stage: retention planning')
    if enabled and not verified_for_prune(recipient, folder):
        LOG.warning('Pruning blocked: run verify with the current key (within 90 days); upload is safe')
        enabled = False
    prune(dbx, folder, new, dt.datetime.now(UTC), enabled, days, keep, weeks, months)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def notify_failure(test=False):
    """Optional JSON configuration, no credentials or exception details in payload/log."""
    path = Path('/run/notifications/config.json')
    if not path.is_file():
        if test:
            LOG.error('Notification config missing: mount /run/notifications/config.json')
        return False
    try:
        settings = json.loads(path.read_text())
        message = ('Vaultwarden backup: test notification successful.' if test else
                   'Vaultwarden backup job failed. Check local scheduler and container logs.')
        if settings.get('type') == 'telegram':
            token = settings['bot_token']
            if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
                raise ValueError('Invalid bot token format')
            url = 'https://api.telegram.org/bot' + token + '/sendMessage'
            payload = {'chat_id': str(settings['chat_id']), 'text': message}
        elif settings.get('type') == 'webhook':
            url = settings['url']
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
                raise ValueError('Use an HTTPS webhook URL without embedded credentials')
            payload = {'event': 'notification_test' if test else 'backup_failed', 'text': message}
        else:
            raise ValueError('Unknown notification type')
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                         headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
            if settings['type'] == 'telegram' and not json.loads(response.read(65536)).get('ok'):
                raise RuntimeError('Telegram rejected notification')
        LOG.info('Notification delivered')
        return True
    except Exception as exc:
        LOG.warning('Notification failed (%s)', type(exc).__name__)
        return False


def integer_setting(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise ConfigError(f'{name} must be an integer') from None
    if not minimum <= value <= maximum:
        raise ConfigError(f'{name} must be between {minimum} and {maximum}')
    return value


def retention_settings():
    enabled = os.getenv('ENABLE_PRUNE', 'false').lower()
    if enabled not in ('true', 'false'):
        raise ConfigError('ENABLE_PRUNE must be true or false')
    return (enabled == 'true', integer_setting('RETENTION_DAYS', 30, 14, 36500),
            integer_setting('MIN_BACKUPS', 7, 7, 100000),
            integer_setting('RETENTION_WEEKS', 12, 0, 104),
            integer_setting('RETENTION_MONTHS', 12, 0, 60))


def age_recipient():
    value = required('AGE_RECIPIENT')
    if not re.fullmatch(r'(?:age1[0-9a-z]{58}|age1pq1[0-9a-z]{60,3000})', value):
        raise ConfigError('AGE_RECIPIENT must contain exactly one native age public key, not an identity or keygen output')
    # Validate actual encoding and support before taking a database snapshot.
    result = subprocess.run(['age', '-r', value], input=b'', stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=15)
    if result.returncode:
        raise ConfigError('AGE_RECIPIENT rejected by installed age; check public key and age version')
    return value


def backup_entries(dbx, folder):
    result = []
    seen = set()
    for entry in list_files(dbx, folder):
        match = NAME.fullmatch(entry.name)
        if not match:
            continue
        try:
            stamp = dt.datetime.strptime(match[1], '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)
        except ValueError:
            continue
        if (entry.path_lower != (folder+'/'+entry.name).lower()
                or not entry.id or not entry.rev or entry.size <= 0
                or not re.fullmatch(r'[a-f0-9]{64}', entry.content_hash or '')):
            raise RuntimeError('Invalid metadata for recognized backup')
        if entry.name in seen:
            raise RuntimeError('Duplicate backup name')
        seen.add(entry.name)
        result.append((stamp, entry))
    return sorted(result, key=lambda pair: (pair[0], pair[1].name), reverse=True)


def choose_backup(entries, filename):
    if filename == 'latest':
        if entries:
            return entries[0][1]
    else:
        if not NAME.fullmatch(filename):
            raise ConfigError('Select latest or an exact vw-v1 backup filename, not a path')
        for _, entry in entries:
            if entry.name == filename:
                return entry
    raise ConfigError('No matching backup found in configured Dropbox folder')


def download_verified(dbx, entry, target):
    receipt = dbx.files_download_to_file(str(target), entry.path_lower, rev=entry.rev)
    if (receipt.id != entry.id or receipt.rev != entry.rev
            or receipt.size != entry.size or receipt.content_hash != entry.content_hash
            or target.stat().st_size != entry.size or content_hash(target) != entry.content_hash):
        raise RuntimeError('Downloaded backup did not match selected metadata/hash')
    LOG.info('Downloaded ciphertext verified (%d bytes)', entry.size)


ARCHIVE_FILES = {'db.sqlite3', 'config.json', 'rsa_key.pem', 'rsa_key.pub.pem', 'rsa_key.der'}
ARCHIVE_DIRS = {'attachments', 'sends'}


def unpack_archive(archive, target, full=False):
    """Validate all archive members and read their complete payload; never extract links."""
    seen = set()
    file_count = 0
    with gzip.open(archive, 'rb') as gz:
        with tarfile.open(fileobj=gz, mode='r|') as tar:
            for member in tar:
                name = member.name.rstrip('/')
                parts = name.split('/')
                if (not name or '\\' in name or any(p in ('', '.', '..') for p in parts)
                        or name in seen or not (member.isfile() or member.isdir())
                        or (parts[0] in ARCHIVE_FILES and (len(parts) != 1 or not member.isfile()))
                        or (parts[0] in ARCHIVE_DIRS and len(parts) == 1 and not member.isdir())
                        or parts[0] not in ARCHIVE_FILES | ARCHIVE_DIRS):
                    raise RuntimeError('Unsafe or unexpected archive member')
                seen.add(name)
                dest = target.joinpath(*parts)
                if member.isdir():
                    if full:
                        dest.mkdir(parents=True, exist_ok=True)
                    continue
                file_count += 1
                with tar.extractfile(member) as src:
                    if full or name == 'db.sqlite3':
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with dest.open('xb') as dst:
                            shutil.copyfileobj(src, dst, 1024 * 1024)
                    else:
                        while src.read(1024 * 1024):
                            pass
        # Force gzip trailer/CRC validation, even beyond the tar end marker.
        while gz.read(1024 * 1024):
            pass
    if 'db.sqlite3' not in seen:
        raise RuntimeError('Archive missing database')
    return file_count


def verify_database(path):
    # immutable is safe only for this private, freshly extracted offline snapshot.
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1', uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('Restored database failed integrity check')
        counts = {}
        for table in ('users', 'ciphers', 'attachments'):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                raise RuntimeError('Restored database missing expected Vaultwarden table')
            counts[table] = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    return counts


def read_identity(work):
    if not sys.stdin.isatty():
        raise ConfigError('Interactive TTY required for private key; never pass it as an argument or environment variable')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            value = getpass.getpass('Enter age private key (hidden): ').strip()
        except getpass.GetPassWarning:
            raise ConfigError('Cannot securely hide private key input; aborting') from None
    if not re.fullmatch(r'AGE-SECRET-KEY-(?:PQ-)?1[0-9A-Z]{50,3000}', value):
        raise ConfigError('Enter only a single native age private key line')
    key = work / 'identity.txt'
    key.write_text(value+'\n')
    return key


VERIFY_MARKER = Path('/state/recovery-verification.json')


def verification_context(recipient, folder):
    return {'recipient_sha256': hashlib.sha256(recipient.encode()).hexdigest(),
            'account_id': required('DROPBOX_ACCOUNT_ID'), 'folder': folder.lower()}


def verified_for_prune(recipient, folder, marker=None, now=None):
    marker = VERIFY_MARKER if marker is None else marker
    now = dt.datetime.now(UTC) if now is None else now
    try:
        if marker.is_symlink():
            return False
        proof = json.loads(marker.read_text())
        verified = dt.datetime.fromisoformat(proof['verified_at'])
        return (proof['context'] == verification_context(recipient, folder)
                and dt.timedelta(0) <= now-verified <= dt.timedelta(days=90))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def record_verification(recipient, folder, entry, marker=None):
    marker = VERIFY_MARKER if marker is None else marker
    info = {'context': verification_context(recipient, folder),
            'verified_at': dt.datetime.now(UTC).isoformat(),
            'backup': entry.name, 'rev': entry.rev}
    with tempfile.TemporaryDirectory(dir=marker.parent, prefix='.verified-') as tmp:
        temp = Path(tmp)/'proof'
        temp.write_text(json.dumps(info)+'\n')
        temp.chmod(0o600)
        os.replace(temp, marker)


def decrypt_verified(encrypted, archive, work):
    key = read_identity(work)
    try:
        result = subprocess.run(['age','-d','-i',str(key),'-o',str(archive),str(encrypted)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
        if result.returncode:
            raise RuntimeError('age decryption/authentication failed; check matching private key')
        return subprocess.check_output(['age-keygen','-y',str(key)],
                                       text=True, stderr=subprocess.DEVNULL, timeout=15).strip()
    finally:
        key.unlink(missing_ok=True)


def mount_source(mountinfo, mountpoint):
    def unescape(value):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
    matches = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) >= 6 and unescape(fields[4]) == mountpoint:
            matches.append((fields[2], unescape(fields[3])))
    if len(matches) != 1:
        raise ConfigError('Cannot establish isolated mount source')
    return matches[0]


def mounts_overlap(mountinfo, left, right):
    dev1, root1 = mount_source(mountinfo, left)
    dev2, root2 = mount_source(mountinfo, right)
    if dev1 != dev2:
        return False
    common = os.path.commonpath([root1, root2])
    return common in (root1, root2)


def restore_mount():
    target = Path('/restore')
    if not target.is_dir() or not os.path.ismount(target) or target.is_symlink():
        raise ConfigError('Mount a separate private host directory at /restore for download/restore')
    if Path('/data').exists():
        if (os.path.samefile(target, '/data')
                or mounts_overlap(Path('/proc/self/mountinfo').read_text(), '/data', '/restore')):
            raise ConfigError('Restore export must not overlap live data directory')
    if target.stat().st_mode & 0o077:
        raise ConfigError('Restore export directory must be private (chmod 700)')
    for forbidden in ('/state', '/run/secrets'):
        if Path(forbidden).exists() and os.path.samefile(target, forbidden):
            raise ConfigError('Restore export must not be state or secrets directory')
    return target


def recovery(dbx, entry, command, work):
    if command == 'download':
        target = restore_mount()
        with tempfile.TemporaryDirectory(dir=target, prefix='.download-') as tmp:
            encrypted = Path(tmp)/'ciphertext'
            download_verified(dbx, entry, encrypted)
            # Atomic, no overwrite even if a competing process creates this filename.
            os.link(encrypted, target/entry.name)
        print(f'Encrypted backup saved: /restore/{entry.name}')
        return
    encrypted, archive = work/'backup.age', work/'backup.tar.gz'
    download_verified(dbx, entry, encrypted)
    recipient = decrypt_verified(encrypted, archive, work)
    encrypted.unlink()
    if command == 'verify':
        target = work/'data'
        target.mkdir(mode=0o700)
        n = unpack_archive(archive, target)
        counts = verify_database(target/'db.sqlite3')
        if recipient == os.getenv('AGE_RECIPIENT', '').strip():
            record_verification(recipient, config_folder(), entry)
            print('Recovery verified for current key; retention safety marker updated.')
        else:
            LOG.warning('Historical key verified; pruning authorization unchanged')
    else:
        # Only write into a newly created private subdirectory of an explicit export mount.
        target = Path(tempfile.mkdtemp(prefix='restore-', dir=restore_mount()))
        try:
            n = unpack_archive(archive, target, full=True)
            counts = verify_database(target/'db.sqlite3')
        except BaseException:
            shutil.rmtree(target)
            raise
        print(f'Restored data: {target}')
    print(f'PASS: age authentication, {n} archive files, SQLite integrity; {json.dumps(counts)}')
    print('Application login and attachment usability require separate Vaultwarden rehearsal.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('account-id', 'check', 'backup', 'list', 'status', 'verify', 'download', 'restore', 'prune-plan', 'notify-test'), nargs='?', default='backup')
    parser.add_argument('filename', nargs='?', default='latest', help='latest or exact filename for verify/download/restore')
    args = parser.parse_args()
    if args.filename != 'latest' and args.command not in ('verify','download','restore'):
        parser.error('filename only supported for verify/download/restore')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('dropbox').setLevel(logging.CRITICAL)
    os.umask(0o077)
    if args.command == 'notify-test':
        return 0 if notify_failure(test=True) else 1
    stage = 'authentication'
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
            if args.command in ('list','status','verify','download','restore','prune-plan'):
                stage = 'listing'
                entries = backup_entries(dbx, folder)
                if args.command == 'list':
                    for stamp, entry in entries:
                        print(f'{stamp.isoformat()}  {entry.size:>12} bytes  {entry.name}')
                    print(f'{len(entries)} recognized backups')
                    return 0
                if args.command == 'status':
                    max_age = integer_setting('MAX_BACKUP_AGE_HOURS', 36, 1, 8760)
                    latest = choose_backup(entries, 'latest')
                    hours = (dt.datetime.now(UTC)-entries[0][0]).total_seconds()/3600
                    print(f'{len(entries)} backups; latest {latest.name}; {hours:.1f} hours old')
                    if not 0 <= hours <= max_age:
                        LOG.error('Latest backup outside freshness threshold (%d hours)', max_age)
                        return 1
                    print('PASS: freshness only (run verify for recovery validation)')
                    print('Pruning authorization:', 'verified' if verified_for_prune(os.getenv('AGE_RECIPIENT','').strip(), folder) else 'not verified or expired')
                    return 0
                if args.command == 'prune-plan':
                    _, days, keep, weeks, months = retention_settings()
                    latest = choose_backup(entries, 'latest')
                    candidates = plan_retention([e for _, e in entries], folder, latest.id, dt.datetime.now(UTC), days, keep, weeks, months)
                    for entry in candidates:
                        print(f'Would delete {entry.name}')
                    print(f'{len(candidates)} candidates; no files deleted')
                    return 0
                stage = 'recovery'
                entry = choose_backup(entries, args.filename)
                print(f'Selected backup: {entry.name}')
                with open('/state/backup.lock','a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with tempfile.TemporaryDirectory(dir='/work', prefix='recovery-') as temp:
                        recovery(dbx, entry, args.command, Path(temp))
                return 0
            stage = 'configuration'
            enabled, days, keep, weeks, months = retention_settings()
            recipient = age_recipient()
            if os.geteuid() == 0:
                LOG.warning('Running as UID 0; use a dedicated non-root UID when data permissions permit')
            stage = 'backup'
            dbx.files_list_folder(folder, limit=1)
            with open('/state/backup.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with tempfile.TemporaryDirectory(dir='/work', prefix='vw-') as temp:
                    run(dbx, Path('/data'), Path(temp), recipient, folder, enabled == 'true', days, keep, weeks, months)
        return 0
    except Exception as exc:
        if isinstance(exc, ConfigError):
            LOG.error('%s: %s', stage, exc)
        else:
            LOG.error('%s failed (%s); check previous stage, Dropbox scope, free tmpfs and permissions', stage, type(exc).__name__)
        if args.command == 'backup':
            notify_failure()
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
