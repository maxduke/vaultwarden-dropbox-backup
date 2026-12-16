import io
import os
from unittest import mock
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
import backup

@unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), 'age executable unavailable')
class AgeRoundtrip(unittest.TestCase):
    def test_real_encryption_restore(self):
        self.roundtrip('-pq=false')
        self.roundtrip('-pq')

    def roundtrip(self, key_mode):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            data=root/'data'; data.mkdir(); work=root/'work'; work.mkdir()
            key=root/'identity.txt'
            subprocess.run(['age-keygen',key_mode,'-o',str(key)],check=True,capture_output=True)
            recipient=subprocess.check_output(['age-keygen','-y',str(key)],text=True).strip()
            with mock.patch.dict(os.environ,{'AGE_RECIPIENT':recipient}):
                self.assertEqual(backup.age_recipient(),recipient)
            private=next(line for line in key.read_text().splitlines() if line.startswith('AGE-SECRET-KEY-'))
            with mock.patch.object(backup.sys.stdin,'isatty',return_value=True), mock.patch.object(backup.getpass,'getpass',return_value=private):
                self.assertEqual(backup.read_identity(work).read_text().strip(),private)
            (work/'identity.txt').unlink()
            with sqlite3.connect(data/'db.sqlite3') as db:
                db.execute('CREATE TABLE users(id INTEGER)'); db.execute('INSERT INTO users VALUES (42)')
            (data/'config.json').write_text('{"fixture":true}')
            encrypted=backup.encrypt_archive(data,work,recipient,'test.tar.gz.age')
            plaintext=subprocess.check_output(['age','-d','-i',str(key),str(encrypted)])
            with tarfile.open(fileobj=io.BytesIO(plaintext),mode='r:gz') as tar:
                self.assertIn('config.json',tar.getnames())
                restored=root/'restored.db'; restored.write_bytes(tar.extractfile('db.sqlite3').read())
            with sqlite3.connect(restored) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(),('ok',))
                self.assertEqual(db.execute('SELECT id FROM users').fetchone(),(42,))
            self.assertFalse((work/'db.sqlite3').exists())
