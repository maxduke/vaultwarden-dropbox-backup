import datetime as dt
import hashlib
import io
from pathlib import Path
import sqlite3
import tarfile
from types import SimpleNamespace
from unittest import TestCase, mock
import tempfile
import backup as b

NOW = dt.datetime(2026, 12, 16, tzinfo=b.UTC)
FOLDER = '/vaultwarden-v1'

def entry(days, prefix=FOLDER):
    stamp = (NOW-dt.timedelta(days=days)).strftime('%Y%m%dT%H%M%SZ')
    name = f'vw-v1-{stamp}-0123456789ab.tar.gz.age'
    return SimpleNamespace(name=name, path_lower=(prefix+'/'+name).lower(), id=str(days), rev='rev', size=100, content_hash='hash')

class Tests(TestCase):
    def test_hash(self):
        a=b'x'*b.BLOCK; c=b'y'*7
        expected=hashlib.sha256(hashlib.sha256(a).digest()+hashlib.sha256(c).digest()).hexdigest()
        self.assertEqual(b.hash_stream(io.BytesIO(a+c)), expected)
        self.assertEqual(b.hash_stream(io.BytesIO()),hashlib.sha256().hexdigest())

    def test_retention_scope_and_minimum(self):
        entries=[entry(i) for i in range(40)]+[entry(80,'/other')]
        old=SimpleNamespace(name='bitwardenrs_2025-01-01-010000.tar.gz',path_lower=FOLDER+'/old',id='old',rev='rev',size=10)
        result=b.plan_retention(entries+[old],FOLDER,'0',NOW)
        self.assertEqual({int(e.id) for e in result},set(range(31,40)))
        self.assertEqual(b.plan_retention([entry(0)]+[entry(i) for i in range(40,46)],FOLDER,'0',NOW),[])

    def test_missing_new_fails(self):
        with self.assertRaises(RuntimeError):
            b.plan_retention([entry(31)],FOLDER,'0',NOW)

    def test_dry_run_and_revision(self):
        dbx=mock.Mock(); entries=[entry(i) for i in range(32)]
        dbx.files_get_metadata.return_value = entries[0]
        with mock.patch.object(b,'list_files',return_value=entries), mock.patch.object(b,'assert_account'):
            b.prune(dbx,FOLDER,entries[0],NOW,False,30,7)
            dbx.files_delete_v2.assert_not_called()
            b.prune(dbx,FOLDER,entries[0],NOW,True,30,7)
            dbx.files_delete_v2.assert_called_once_with(entries[31].path_lower,parent_rev='rev')

    def test_account_mismatch(self):
        dbx=mock.Mock(); dbx.users_get_current_account.return_value.account_id='wrong'
        with mock.patch.dict('os.environ',{'DROPBOX_ACCOUNT_ID':'expected'}):
            with self.assertRaises(ValueError): b.assert_account(dbx)

    def test_failed_upload_never_prunes(self):
        with mock.patch.object(b,'assert_account'), mock.patch.object(b,'encrypt_archive'), mock.patch.object(b,'upload',side_effect=RuntimeError), mock.patch.object(b,'prune') as prune:
            with self.assertRaises(RuntimeError): b.run(mock.Mock(),Path('/data'),Path('/work'),'age1x',FOLDER,True,30,7)
            prune.assert_not_called()

    def test_sqlite_online_snapshot_and_archive(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); data=root/'data'; data.mkdir(); source=data/'db.sqlite3'; dest=root/'snapshot.db'
            with sqlite3.connect(source) as conn:
                conn.execute('PRAGMA journal_mode=WAL'); conn.execute('CREATE TABLE users (id INTEGER)'); conn.execute('INSERT INTO users VALUES (1)'); conn.commit()
                b.db_snapshot(source,dest)
            with sqlite3.connect(dest) as conn: self.assertEqual(conn.execute('SELECT * FROM users').fetchall(),[(1,)])
            (data/'attachments').mkdir(); (data/'attachments'/'item').write_bytes(b'test'); (data/'rsa_key.pem').write_text('fixture')
            stream=io.BytesIO(); b.write_archive(stream,data,dest); stream.seek(0)
            with tarfile.open(fileobj=stream,mode='r:gz') as tar:
                self.assertEqual(tar.extractfile('attachments/item').read(),b'test')
                self.assertIn('rsa_key.pem',tar.getnames()); self.assertNotIn('db.sqlite3-wal',tar.getnames())
            (data/'config.json').symlink_to('/etc/passwd')
            with self.assertRaises(ValueError): b.write_archive(io.BytesIO(),data,dest)

    def test_deletion_cap(self):
        dbx=mock.Mock(); entries=[entry(i) for i in range(90)]
        with mock.patch.object(b,'list_files',return_value=entries),mock.patch.object(b,'assert_account'):
            with self.assertRaises(RuntimeError): b.prune(dbx,FOLDER,entries[0],NOW,True,30,7)
            dbx.files_delete_v2.assert_not_called()


    def test_tiered_retention(self):
        entries=[entry(i) for i in range(400)]
        deleted=b.plan_retention(entries,FOLDER,'0',NOW,30,7,12,12)
        remaining={e.id for e in entries}-{e.id for e in deleted}
        self.assertTrue({str(i) for i in range(31)} <= remaining)
        self.assertTrue('399' not in remaining)
        for month in range(12):
            in_month=[e for e in entries if (NOW.year*12+NOW.month)-(NOW-dt.timedelta(days=int(e.id))).year*12-(NOW-dt.timedelta(days=int(e.id))).month==month]
            self.assertTrue(any(e.id in remaining for e in in_month))
        for week in range(12):
            in_week=[e for e in entries if (NOW.date()-dt.timedelta(days=NOW.weekday())-((NOW-dt.timedelta(days=int(e.id))).date()-dt.timedelta(days=(NOW-dt.timedelta(days=int(e.id))).weekday()))).days//7==week]
            self.assertTrue(any(e.id in remaining for e in in_week))

    def test_changed_verified_file_blocks_delete(self):
        dbx=mock.Mock(); entries=[entry(i) for i in range(32)]
        changed=entry(0); changed.rev='changed'
        dbx.files_get_metadata.return_value=changed
        with mock.patch.object(b,'list_files',return_value=entries),mock.patch.object(b,'assert_account'):
            with self.assertRaises(RuntimeError): b.prune(dbx,FOLDER,entries[0],NOW,True,30,7)
        dbx.files_delete_v2.assert_not_called()

    def test_partial_listing_never_deletes(self):
        def pages():
            yield entry(0)
            raise RuntimeError('page failure')
        dbx=mock.Mock()
        with mock.patch.object(b,'list_files',return_value=pages()):
            with self.assertRaises(RuntimeError): b.prune(dbx,FOLDER,entry(0),NOW,True,30,7)
        dbx.files_delete_v2.assert_not_called()

    def test_notification_no_secrets_in_payload(self):
        response=mock.MagicMock(); response.__enter__.return_value=response
        response.read.return_value=b'{"ok": true}'
        opener=mock.Mock(); opener.open.return_value=response
        with mock.patch.object(b.Path,'is_file',return_value=True),mock.patch.object(b.Path,'read_text',return_value='{"type":"telegram","bot_token":"123:fake_secret","chat_id":"42"}'),mock.patch.object(b.urllib.request,'build_opener',return_value=opener):
            b.notify_failure()
        req=opener.open.call_args.args[0]
        self.assertNotIn(b'fake_secret',req.data)
        self.assertIn(b'backup job failed',req.data)
