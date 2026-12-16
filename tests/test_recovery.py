import datetime as dt
import gzip
import io
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
from types import SimpleNamespace
from unittest import TestCase, mock
import backup as b


def make_tar(path, entries):
    with tarfile.open(path, 'w:gz') as tar:
        for name, content in entries:
            info=tarfile.TarInfo(name)
            info.size=len(content)
            tar.addfile(info,io.BytesIO(content))


class RecoveryTests(TestCase):
    def test_download_hash_and_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'file'
            data=b'fixture'
            import hashlib
            digest=hashlib.sha256(hashlib.sha256(data).digest()).hexdigest()
            meta=SimpleNamespace(id='id:x',rev='abcd',size=len(data),content_hash=digest,path_lower='/v/x')
            db=mock.Mock()
            def download(path, remote, rev):
                self.assertEqual(rev,meta.rev)
                Path(path).write_bytes(data)
                return meta
            db.files_download_to_file.side_effect=download
            b.download_verified(db,meta,target)
            meta.content_hash='wrong'
            with self.assertRaises(RuntimeError): b.download_verified(db,meta,target)

    def test_unpack_safe_and_full(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); src=root/'fixture'; archive=root/'backup.tar.gz'
            with sqlite3.connect(src) as db:
                for table in ('users','ciphers','attachments'):
                    db.execute(f'CREATE TABLE {table}(id INTEGER)')
                db.execute('INSERT INTO users VALUES (1)')
            make_tar(archive,[('db.sqlite3',src.read_bytes()),('attachments/cipher/item',b'fixture')])
            target=root/'verify'; target.mkdir()
            self.assertEqual(b.unpack_archive(archive,target),2)
            self.assertFalse((target/'attachments').exists())
            self.assertEqual(b.verify_database(target/'db.sqlite3')['users'],1)
            full=root/'full'; full.mkdir()
            b.unpack_archive(archive,full,True)
            self.assertEqual((full/'attachments/cipher/item').read_bytes(),b'fixture')

    def test_reject_bad_members(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            for i,name in enumerate(('../escape','/absolute','attachments/../evil','attachments\\evil','unknown')):
                archive=root/f'{i}.tar.gz'; dest=root/f'dest{i}'; dest.mkdir()
                make_tar(archive,[(name,b'x')])
                with self.assertRaises(RuntimeError): b.unpack_archive(archive,dest,True)
            archive=root/'link.tar.gz'; dest=root/'link'; dest.mkdir()
            with tarfile.open(archive,'w:gz') as tar:
                info=tarfile.TarInfo('attachments/link'); info.type=tarfile.SYMTYPE; info.linkname='/etc/passwd'; tar.addfile(info)
            with self.assertRaises(RuntimeError): b.unpack_archive(archive,dest,True)

    def test_corrupt_gzip_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); dest=root/'dest'; dest.mkdir(); archive=root/'archive'
            make_tar(archive,[('db.sqlite3',b'x')])
            data=bytearray(archive.read_bytes()); data[-8]^=1; archive.write_bytes(data)
            with self.assertRaises((OSError,EOFError)): b.unpack_archive(archive,dest)

    def test_selection_and_config(self):
        with self.assertRaises(b.ConfigError): b.choose_backup([], 'latest')
        with self.assertRaises(b.ConfigError): b.choose_backup([], '../bad')
        with mock.patch.dict(os.environ,{'RETENTION_DAYS':'nope'}):
            with self.assertRaisesRegex(b.ConfigError,'RETENTION_DAYS'): b.retention_settings()
        with mock.patch.dict(os.environ,{'AGE_RECIPIENT':'AGE-SECRET-KEY-1FAKE'}):
            with self.assertRaisesRegex(b.ConfigError,'public key'): b.age_recipient()

    def test_no_tty_refuses_key(self):
        with mock.patch.object(b.sys.stdin,'isatty',return_value=False):
            with self.assertRaises(b.ConfigError): b.read_identity(Path('/work'))


    def test_verification_guard_key_scope_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ,{'DROPBOX_ACCOUNT_ID':'account-a'}):
            marker=Path(tmp)/'proof.json'
            entry=SimpleNamespace(name='test',rev='r')
            self.assertFalse(b.verified_for_prune('age1a','/v',marker))
            b.record_verification('age1a','/v',entry,marker)
            self.assertTrue(b.verified_for_prune('age1a','/v',marker))
            self.assertFalse(b.verified_for_prune('age1b','/v',marker))
            self.assertFalse(b.verified_for_prune('age1a','/other',marker))
            self.assertFalse(b.verified_for_prune('age1a','/v',marker,dt.datetime.now(b.UTC)+dt.timedelta(days=91)))
            with mock.patch.dict(os.environ,{'DROPBOX_ACCOUNT_ID':'account-b'}):
                self.assertFalse(b.verified_for_prune('age1a','/v',marker))
            marker.write_text('invalid')
            self.assertFalse(b.verified_for_prune('age1a','/v',marker))

    def test_mount_overlap(self):
        info='1 0 8:1 /srv/vault /data ro - ext4 /dev/sda ro\n2 0 8:1 /srv/vault/export /restore rw - ext4 /dev/sda rw'
        self.assertTrue(b.mounts_overlap(info,'/data','/restore'))
        self.assertFalse(b.mounts_overlap(info.replace('/srv/vault/export','/srv/export'),'/data','/restore'))
        self.assertTrue(b.mounts_overlap(info.replace('/srv/vault/export','/srv'),'/data','/restore'))

    def test_missing_notification_config(self):
        with mock.patch.object(b.Path,'is_file',return_value=False):
            self.assertFalse(b.notify_failure(test=True))
