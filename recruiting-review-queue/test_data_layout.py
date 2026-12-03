"""Code in the repo, data in the synced OneDrive folder: paths, backups, run reports and the launcher's code check."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import run_recruiting
import workflow
from review_queue import connect


def done(out='', code=0):
    return subprocess.CompletedProcess([], code, stdout=out, stderr='')


class DataLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / 'data'
        self.data.mkdir()
        self.path = self.data / 'review-queue.sqlite3'

    def tearDown(self):
        self.temp.cleanup()

    def test_default_db_is_the_data_folder(self):
        with patch.dict(os.environ, {'RECRUITING_DATA_DIR': str(self.data)}):
            self.assertEqual(workflow.default_db(), self.data / 'review-queue.sqlite3')
        with patch.dict(os.environ, {'OneDrive': r'C:\Users\X\OneDrive'}, clear=True):
            self.assertEqual(workflow.data_dir(), Path(r'C:\Users\X\OneDrive') / 'Recruiting Genie' / 'data')
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                workflow.data_dir()

    def test_backups_and_run_reports_sit_next_to_the_database(self):
        db = connect(self.path)
        try:
            copy = workflow.backup(db, self.path, 'check')
            self.assertEqual(copy.parent, self.data / 'backups')
            daily_scan.begin_run(db, '2026-11-26')
            report = daily_scan.report(db, '2026-11-26', {})
            self.assertEqual(report.parent, self.data / 'runs' / '2026-11-26')
        finally:
            db.close()

    def test_backup_rotation_keeps_newest_and_moves_the_rest(self):
        folder, overflow = self.data / 'backups', Path(self.temp.name) / 'archive' / 'db-backups'
        folder.mkdir()
        for i in range(13):
            p = folder / f'old-{i:02}.sqlite3'
            p.write_bytes(b'x')
            stamp = time.time() - 1000 + i
            os.utime(p, (stamp, stamp))
        moved = workflow.rotate_backups(folder, overflow, keep=10)
        # All but the newest 2 are zipped (2026-11-30); the oldest 3 move to the local overflow, never deleted.
        self.assertEqual(sorted(p.name for p in moved), ['old-00.sqlite3.zip', 'old-01.sqlite3.zip', 'old-02.sqlite3.zip'])
        self.assertEqual(sorted(p.name for p in folder.glob('*.sqlite3')), ['old-11.sqlite3', 'old-12.sqlite3'])
        self.assertEqual(len(list(folder.glob('*.sqlite3.zip'))), 8)
        self.assertEqual(len(list(overflow.glob('*.sqlite3.zip'))), 3, 'older backups are moved, never deleted')
        import zipfile
        with zipfile.ZipFile(overflow / 'old-00.sqlite3.zip') as z:
            self.assertEqual(z.read('old-00.sqlite3'), b'x')

    def test_launcher_refuses_unmerged_or_uncommitted_code(self):
        with patch.object(run_recruiting, 'git', side_effect=lambda *a, **k: done('feature-x') if a[0] == 'rev-parse' else done()):
            with self.assertRaisesRegex(ValueError, 'not main'):
                run_recruiting.release_code()

        def dirty(*a, **k):
            return done('main') if a[0] == 'rev-parse' else done(' M daily_scan.py') if a[0] == 'status' else done()
        with patch.object(run_recruiting, 'git', side_effect=dirty):
            with self.assertRaisesRegex(ValueError, 'Uncommitted'):
                run_recruiting.release_code()

    def test_launcher_pulls_main_and_reports_new_code(self):
        heads = iter(['main', 'aaa1111', 'bbb2222'])
        def fake(*a, **k):
            if a[0] == 'rev-parse':
                return done(next(heads))
            return done()
        with patch.object(run_recruiting, 'git', side_effect=fake), patch('builtins.print'):
            self.assertTrue(run_recruiting.release_code())
        heads = iter(['main', 'aaa1111'])
        offline = lambda *a, **k: done(next(heads)) if a[0] == 'rev-parse' else done(code=1) if a[0] == 'pull' else done()
        with patch.object(run_recruiting, 'git', side_effect=offline), patch('builtins.print') as shown:
            self.assertFalse(run_recruiting.release_code())
        self.assertIn('offline', shown.call_args[0][0])


if __name__ == '__main__':
    unittest.main()
