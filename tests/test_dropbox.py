import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import backup as b
from dropbox.files import FileMetadata


class DropboxTests(unittest.TestCase):
    def test_pagination_and_repeat(self):
        db=mock.Mock()
        a,bfile=mock.Mock(spec=FileMetadata),mock.Mock(spec=FileMetadata)
        db.files_list_folder.return_value=SimpleNamespace(entries=[a,object()],has_more=True,cursor='c1')
        db.files_list_folder_continue.return_value=SimpleNamespace(entries=[bfile],has_more=False,cursor='c2')
        self.assertEqual(list(b.list_files(db,'/v')), [a,bfile])
        db.files_list_folder_continue.return_value=SimpleNamespace(entries=[],has_more=True,cursor='c1')
        with self.assertRaises(RuntimeError): list(b.list_files(db,'/v'))

    def check_upload(self, data):
        db=mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            local=Path(directory)/'file'; local.write_bytes(data)
            remote='/v/test'
            meta=SimpleNamespace(id='id:test',rev='abcdef123',size=len(data),content_hash=b.content_hash(local),path_lower=remote)
            db.files_upload.return_value=meta
            db.files_upload_session_start.return_value.session_id='test-session'
            db.files_upload_session_finish.return_value=meta
            db.files_get_metadata.return_value=meta
            with mock.patch.object(b,'CHUNK',8):
                self.assertEqual(b.upload(db,local,remote),meta)
                if len(data)<=8:
                    db.files_upload.assert_called_once()
                    db.files_upload_session_start.assert_not_called()
                else:
                    db.files_upload_session_start.assert_called_once_with(data[:8])
                    args=db.files_upload_session_finish.call_args.args
                    self.assertEqual(args[1].offset+len(args[0]),len(data))
                    self.assertEqual(args[2].path,remote)
                db.files_get_metadata.return_value=SimpleNamespace(**{**vars(meta),'content_hash':'wrong'})
                with self.assertRaises(RuntimeError): b.upload(db,local,remote)

    def test_small_upload(self):
        self.check_upload(b'12345')

    def test_chunked_exact_multiple(self):
        self.check_upload(b'x'*24)

    def test_chunked_partial_tail(self):
        self.check_upload(b'x'*21)
