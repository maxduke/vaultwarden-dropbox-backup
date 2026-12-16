#!/usr/bin/env python3
"""Import old Dropbox-Uploader credentials without executing shell or printing secrets."""
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

KEYS = {
    'OAUTH_APP_KEY': 'dropbox_app_key',
    'OAUTH_APP_SECRET': 'dropbox_app_secret',
    'OAUTH_REFRESH_TOKEN': 'dropbox_refresh_token',
}

def parse_config(text):
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(r'\s*(?:export\s+)?(OAUTH_APP_KEY|OAUTH_APP_SECRET|OAUTH_REFRESH_TOKEN)\s*=\s*(.*?)\s*', line)
        if not match:
            continue
        key, raw = match.groups()
        words = shlex.split(raw, comments=True, posix=True)
        if key in values or len(words) != 1 or not re.fullmatch(r'[A-Za-z0-9._~+/\-=]+', words[0]):
            raise ValueError('Invalid or duplicate legacy credential assignment')
        values[key] = words[0]
    if set(values) != set(KEYS):
        raise ValueError('Legacy config missing required OAuth fields')
    return values

def migrate(source, destination):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Destination must not exist; no credentials overwritten')
    values = parse_config(source.read_text())
    stage = Path(tempfile.mkdtemp(prefix='.import-', dir=destination.parent))
    try:
        for key, name in KEYS.items():
            with (stage/name).open('x') as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(values[key]+'\n')
        # Create the final directory exclusively; never overwrite an existing destination.
        destination.mkdir(mode=0o700)
        for name in KEYS.values():
            os.link(stage/name,destination/name)
    finally:
        shutil.rmtree(stage)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('--destination',type=Path,default=Path('secrets'))
    args=parser.parse_args()
    os.umask(0o077)
    try:
        migrate(args.source,args.destination)
    except (OSError, ValueError):
        print('Import failed. Check local file permissions, credential format and destination; no secrets printed.',file=sys.stderr)
        return 1
    print('Credentials imported. Verify local ownership, then run account-id and check.')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
