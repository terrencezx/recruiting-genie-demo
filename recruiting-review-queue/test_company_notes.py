"""Company notes with a date and an optional contact status; the company's status follows its notes (2026-12-01).
Temp DBs only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest
from workflow import (add_company_note, companies, update_company, _et_day, edit_note, delete_note, add_job_note)
from test_screening import job


class CompanyNotes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        self.cid = update_company(self.db, {'name': 'Foxstead'})

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def co(self):
        return next(c for c in companies(self.db) if c['id'] == self.cid)

    def notes(self):
        return [(n['note'], n['status']) for n in self.co()['notes_log']]

    def test_schema_v6(self):
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 7)

    def test_status_follows_the_latest_note_that_set_one(self):
        add_company_note(self.db, self.cid, 'Emailed the recruiter, waiting for a reply', '2026-11-27', 'Reached out')
        add_company_note(self.db, self.cid, 'Spoke to Jane: no headcount right now', None, None)
        self.assertEqual(self.co()['outreach_status'], 'Reached out', 'a note without a status keeps the status')
        self.assertEqual(self.notes(), [('Emailed the recruiter, waiting for a reply', 'Reached out'), ('Spoke to Jane: no headcount right now', None)])
        self.assertEqual(_et_day(self.co()['notes_log'][0]['created_at'], as_text=False), '2026-11-27')
        add_company_note(self.db, self.cid, '', '2026-11-25', 'Replied')   # older date: the latest dated status still wins
        self.assertEqual(self.co()['outreach_status'], 'Reached out')
        hist = self.db.execute("SELECT old_value,new_value FROM company_history WHERE company_id=? AND json_extract(old_value,'$.kind') IS NULL ORDER BY id DESC LIMIT 1", (self.cid,)).fetchone()
        self.assertIn('"Not contacted"', hist[0]); self.assertIn('"Reached out"', hist[1])   # status changes are in the history

    def test_interviewed_status(self):
        add_company_note(self.db, self.cid, 'Final round, no offer', '2026-10-15', 'Interviewed')
        self.assertEqual(self.co()['outreach_status'], 'Interviewed')

    def test_delete_and_edit_recompute_the_status(self):
        add_company_note(self.db, self.cid, 'Test', '2026-11-28', 'Reached out')
        add_company_note(self.db, self.cid, 'no headcount', None, 'Replied')
        by = {n['note']: n for n in self.co()['notes_log']}
        self.assertEqual(self.co()['outreach_status'], 'Replied')
        delete_note(self.db, by['no headcount']['id'])
        self.assertEqual(self.co()['outreach_status'], 'Reached out')
        edit_note(self.db, by['Test']['id'], 'Test', None, 'Spoke with someone')
        self.assertEqual(self.co()['outreach_status'], 'Spoke with someone')
        edit_note(self.db, by['Test']['id'], 'Real note now', '2026-11-27')   # status not given: unchanged
        self.assertEqual(self.notes(), [('Real note now', 'Spoke with someone')])
        delete_note(self.db, by['Test']['id'])
        self.assertEqual((self.co()['outreach_status'], self.notes()), ('Not contacted', []), 'no notes: Not contacted')
        kinds = [r[0] for r in self.db.execute("SELECT json_extract(old_value,'$.kind') FROM company_history WHERE json_extract(old_value,'$.kind') IS NOT NULL ORDER BY id")]
        self.assertEqual(kinds, ['note_deleted', 'note_edited', 'note_edited', 'note_deleted'])

    def test_job_notes_do_not_touch_the_status(self):
        ingest(self.db, [job(1, company='Foxstead')])
        add_company_note(self.db, self.cid, 'x', None, 'Replied')
        add_job_note(self.db, self.db.execute('SELECT id FROM jobs').fetchone()[0], 'Interview booked')
        self.assertEqual(self.co()['outreach_status'], 'Replied')

    def test_checks(self):
        for args in (('', None, None), ('x', '2999-01-01', None), ('x', None, 'Bogus')):
            with self.assertRaises(ValueError, msg=args):
                add_company_note(self.db, self.cid, *args)
        with self.assertRaises(ValueError):
            add_company_note(self.db, 'unknown', 'x')
        add_company_note(self.db, self.cid, 'x', None, 'Replied')
        nid = self.co()['notes_log'][0]['id']
        for bad in (lambda: edit_note(self.db, nid, '   ', None, None), lambda: edit_note(self.db, 999, 'x'), lambda: delete_note(self.db, 999),
                    lambda: edit_note(self.db, nid, 'x', '2999-01-01'), lambda: edit_note(self.db, nid, 'x', None, 'Bogus')):
            with self.assertRaises(ValueError):
                bad()
        before = self.db.execute('SELECT COUNT(*) FROM company_history').fetchone()[0]
        edit_note(self.db, nid, 'x')   # unchanged: nothing logged
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM company_history').fetchone()[0], before)

    def test_old_status_names_still_accepted(self):
        update_company(self.db, {'id': self.cid, 'outreach_status': 'Contacted'})
        self.assertEqual(self.co()['outreach_status'], 'Reached out')


class MigrateV6(unittest.TestCase):
    def test_v5_notes_move_their_status_into_the_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'q.sqlite3'
            db = connect(path)
            cid = update_company(db, {'name': 'Foxstead'})
            other = update_company(db, {'name': 'Kellfield'})   # a status left behind by deleted notes
            ingest(db, [job(1)])            # a job, so the migration takes its backup
            db.close()
            raw = sqlite3.connect(path)      # turn it back into a v5 database with old-style notes
            raw.execute('DROP TABLE outreach_notes')
            raw.execute('CREATE TABLE outreach_notes(id INTEGER PRIMARY KEY,company_id TEXT NOT NULL REFERENCES companies(id),job_id TEXT REFERENCES jobs(id),created_at TEXT NOT NULL,note TEXT NOT NULL)')
            raw.executemany('INSERT INTO outreach_notes(company_id,job_id,created_at,note) VALUES(?,?,?,?)',
                            [(cid, None, '2026-11-27T17:00:00+00:00', 'Emailed (status: Contacted)'),
                             (cid, None, '2026-11-28T17:00:00+00:00', 'Status: Replied'),
                             (cid, None, '2026-11-29T17:00:00+00:00', 'Plain note (not a status)')])
            raw.execute("UPDATE companies SET outreach_status='Not contacted'")
            raw.execute("UPDATE companies SET outreach_status='Replied' WHERE name='Kellfield'")
            raw.execute('PRAGMA user_version=5'); raw.commit(); raw.close()
            db = connect(path)
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 7)
            co = next(c for c in companies(db) if c['id'] == cid)
            self.assertEqual([(n['note'], n['status']) for n in co['notes_log']],
                             [('Emailed', 'Reached out'), ('', 'Replied'), ('Plain note (not a status)', None)])
            self.assertEqual(co['outreach_status'], 'Replied')
            self.assertEqual(next(c for c in companies(db) if c['id'] == other)['outreach_status'], 'Not contacted', 'no notes: Not contacted')
            self.assertTrue(list(path.parent.rglob('*before-v6-note-status*')), 'backed up first')
            db.close()


if __name__ == '__main__':
    unittest.main()
