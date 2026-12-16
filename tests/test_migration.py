from pathlib import Path
import tempfile
import unittest
from migrate_legacy import parse_config, migrate

FIXTURE='OAUTH_APP_KEY="fake_key"\nOAUTH_APP_SECRET=fake-secret\nOAUTH_REFRESH_TOKEN="fake.token-123"\n'

class MigrationTests(unittest.TestCase):
    def test_parse_and_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); source=root/'old'; dest=root/'secrets'
            source.write_text(FIXTURE)
            migrate(source,dest)
            self.assertEqual((dest/'dropbox_refresh_token').read_text(),'fake.token-123\n')
            self.assertEqual((dest/'dropbox_refresh_token').stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError): migrate(source,dest)

    def test_never_execute_shell(self):
        with self.assertRaises(ValueError):
            parse_config(FIXTURE.replace('fake-secret','$(touch /tmp/should-not-exist)'))
        with self.assertRaises(ValueError):
            parse_config(FIXTURE+'OAUTH_APP_KEY=duplicate')
