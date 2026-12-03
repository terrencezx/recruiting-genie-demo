"""Active vs archived jobs (archive.py), the archive view, and best-first full reads. Fake Claude; temp DBs only."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from review_queue import connect, ingest, records
from workflow import review

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import archive
import daily_scan
import screening
from test_screening import FakeClaude, job

DAY = '2026-11-30'


class Archive(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.db = connect(base / 'data' / 'q.sqlite3')
        (base / 'personal').mkdir()
        (base / 'personal' / 'candidate-profile.md').write_text('# Profile\nMBA, strategy.', encoding='utf-8')
        daily_scan.begin_run(self.db, DAY)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def add(self, n, **kw):
        ingest(self.db, [job(n, original_posted_at=kw.pop('posted', '2026-11-28'), **kw)])
        return self.db.execute('SELECT id FROM jobs WHERE json_extract(payload,"$.company")=?', (f'Co{n}',)).fetchone()[0]

    def archived(self):
        return {r['company']: r['archive_reason'] for r in self.db.execute(
            "SELECT json_extract(payload,'$.company') company,archive_reason FROM jobs WHERE archived_at IS NOT NULL")}

    def test_schema_v5_and_untouched_rules(self):
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 7)
        old = self.add(1, posted='2026-11-10')                     # never screened, posted 20 days ago
        self.add(2, location='Berlin, Germany')                      # recent, outside the US
        fresh = self.add(3)                                          # recent, unscreened: waits for the AI
        acted = self.add(4, posted='2026-11-01')
        review(self.db, acted, 'saved', 'looks good')                # acted on: never archived automatically
        noted = self.add(5, posted='2026-11-01')
        self.db.execute('UPDATE jobs SET notes=? WHERE id=?', ('ask Jane', noted)); self.db.commit()
        result = archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        got = self.archived()
        self.assertTrue(got['Co1'].startswith('Aged out: posted 20 days ago'))
        self.assertEqual(got['Co2'], 'Outside the US')
        self.assertEqual(set(got), {'Co1', 'Co2'})
        self.assertEqual(result['archive_new'], 2)
        self.assertEqual(result['archive_active_jobs'], 3)
        # The working list and the archive view
        active = {j['company'] for j in records(self.db)}
        self.assertEqual(active, {'Co3', 'Co4', 'Co5'})
        page = records(self.db, archived=True, term='co1')
        self.assertEqual([j['company'] for j in page], ['Co1'])
        self.assertTrue(page[0]['archive_reason'].startswith('Aged out'))
        # Archived jobs are not screened again
        self.assertNotIn(old, [i for i, _ in screening.due_jobs(self.db, DAY, 30)])
        self.assertIn(fresh, [i for i, _ in screening.due_jobs(self.db, DAY, 7)])
        # A decision on an archived job brings it back, and the next sweep leaves it alone
        review(self.db, old, 'saved', '')
        self.assertNotIn('Co1', self.archived())
        archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        self.assertNotIn('Co1', self.archived())

    def test_ai_verdicts_decide_and_a_reingested_job_stays_archived(self):
        for n in range(1, 4):
            self.add(n, role='Bank Teller' if n == 1 else f'Strategy Lead {n}')
        fake = FakeClaude(drop_titles=('Bank Teller',))
        screening.run(self.db, DAY, call=fake)
        weak = self.db.execute("SELECT id,payload FROM jobs WHERE json_extract(payload,'$.company')='Co3'").fetchone()
        payload = json.loads(weak['payload'])
        payload['screening'] = dict(points=40, assessed_weight=100)  # 40% fit: below the cutoff
        self.db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(payload), weak['id'])); self.db.commit()
        archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        got = self.archived()
        self.assertTrue(got['Co1'].startswith('AI quick screen: wrong function'))
        self.assertTrue(got['Co3'].startswith('AI full read: 40.0% fit, below the 55% cutoff'))
        self.assertNotIn('Co2', got)                                 # rated fit: stays in the working list
        ingest(self.db, [job(1, role='Bank Teller', original_posted_at='2026-11-28', salary='$50K')])   # seen again tomorrow
        self.assertIn('Co1', self.archived(), 'a job seen again does not come back on its own')

    def test_rated_but_never_opened_jobs_leave_after_14_days(self):
        old, fresh, kept = self.add(1, posted='2026-11-16'), self.add(2, posted='2026-11-17'), self.add(3, posted='2026-11-10')
        for jid in (old, fresh, kept):
            payload = json.loads(self.db.execute('SELECT payload FROM jobs WHERE id=?', (jid,)).fetchone()[0])
            payload['screening'] = dict(points=80, assessed_weight=100)
            self.db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(payload), jid))
        self.db.commit()
        review(self.db, kept, 'saved', '')                        # acted on: kept however old
        watch_new, watch_old = self.add(4, posted='2026-11-10'), self.add(5, posted='2026-11-09')   # 20 and 21 days
        for jid in (watch_new, watch_old):
            payload = json.loads(self.db.execute('SELECT payload FROM jobs WHERE id=?', (jid,)).fetchone()[0])
            payload['screening'] = dict(points=80, assessed_weight=100)
            self.db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(payload), jid))
            self.db.execute("INSERT OR IGNORE INTO job_channels VALUES(?,'watchlist')", (jid,))
        self.db.commit()
        archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7, 'review_window_days': 14, 'review_window_days_watchlist': 21})
        got = self.archived()
        self.assertEqual(got.get('Co1'), 'Not reviewed: rated 80.0%, posted 14 days ago')
        self.assertNotIn('Co2', got)                                # 13 days: still in the working list
        self.assertNotIn('Co3', got)
        self.assertNotIn('Co4', got)                                # watchlist company, 20 days: stays
        self.assertEqual(got.get('Co5'), 'Not reviewed: rated 80.0%, posted 21 days ago')

    def test_compaction_after_14_days_keeps_the_slim_record(self):
        jid = self.add(1, posted='2026-11-01')
        ingest(self.db, [job(1, original_posted_at='2026-11-01', salary='$120K')])   # a second observation
        archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        self.db.execute('UPDATE jobs SET archived_at=? WHERE id=?', (old, jid)); self.db.commit()
        result = archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        self.assertEqual(result['archive_compacted'], 1)
        row = self.db.execute('SELECT payload,compacted_at,archive_reason FROM jobs WHERE id=?', (jid,)).fetchone()
        p = json.loads(row['payload'])
        self.assertEqual(p['description'], '')
        self.assertEqual((p['company'], p['role'], p['original_posted_at']), ('Co1', 'Strategy Lead 1', '2026-11-01'))
        self.assertTrue(p['source_url'])
        self.assertTrue(row['compacted_at'] and row['archive_reason'])
        for (payload,) in self.db.execute('SELECT payload FROM observations WHERE job_id=?', (jid,)):
            self.assertEqual(json.loads(payload)['description'], '')
        self.assertEqual(archive.sweep(self.db, DAY)['archive_compacted'], 0, 'compacted once')

    def test_older_observations_drop_their_text_copies(self):
        jid = self.add(1)
        ingest(self.db, [job(1, original_posted_at='2026-11-28', salary='$120K')])
        obs = self.db.execute('SELECT payload FROM observations WHERE job_id=? ORDER BY observed_at', (jid,)).fetchall()
        self.assertEqual(len(obs), 2)
        self.assertEqual(archive.slim_old_observations(self.db), 1)
        first, last = [json.loads(r[0]) for r in self.db.execute('SELECT payload FROM observations WHERE job_id=? ORDER BY observed_at', (jid,))]
        self.assertEqual(first['description'], '')
        self.assertTrue(last['description'])                         # newest keeps its full copy
        self.assertEqual(archive.slim_old_observations(self.db), 0)

    def test_full_read_takes_clear_fits_first_then_newest(self):
        for n, posted in ((1, '2026-11-27'), (2, '2026-11-29'), (3, '2026-11-28')):
            self.add(n, posted=posted)
        due = screening.due_jobs(self.db, DAY, 7)
        fake = FakeClaude()
        orig = fake.__call__

        def quick_codes(system, prompt, schema, model, effort):
            out, cost = orig(system, prompt, schema, model, effort)
            if schema is screening.PASS1_SCHEMA:   # Co1 is a clear fit, the others possible fits
                cards = json.loads(prompt.split('\n', 1)[1])
                for a in out['jobs']:
                    a['code'] = 'fit' if cards[a['id']]['company'] == 'Co1' else 'possible_fit'
            return out, cost
        cfg = json.loads((ROOT / 'watchlist' / 'screening.json').read_text(encoding='utf-8'))
        cfg['pass2'] = dict(cfg['pass2'], max_jobs=2, batch=1)
        cfg['parallel'] = 1
        path = Path(self.temp.name) / 'screening.json'
        path.write_text(json.dumps(cfg), encoding='utf-8')
        screening.run(self.db, DAY, call=quick_codes, config_path=path, due=due)
        read = [p.split('Company: ')[1].split('\n')[0] for m, p in fake.calls if '### Job' in p]
        self.assertEqual(read, ['Co1', 'Co2'], 'clear fit first, then the newest possible fit; Co3 waits')

    def test_config_is_opus_350_with_a_55_cutoff(self):
        cfg = json.loads((ROOT / 'watchlist' / 'screening.json').read_text(encoding='utf-8'))
        self.assertEqual((cfg['pass2']['model'], cfg['pass2']['max_jobs'], cfg['active_min_fit']), ('opus', 350, 55))


    def test_note_log_on_job_and_company_and_never_archived(self):
        from workflow import add_job_note, companies
        old = self.add(1, posted='2026-11-01')                 # would age out
        add_job_note(self.db, old, '  Spoke with Jane (PM): team of 4, case study next.  ')
        add_job_note(self.db, old, 'Second note')
        with self.assertRaises(ValueError):
            add_job_note(self.db, old, '   ')
        card = next(j for j in records(self.db) if j['id'] == old)
        self.assertEqual([n['note'] for n in card['notes_log']], ['Second note', 'Spoke with Jane (PM): team of 4, case study next.'])
        co = next(c for c in companies(self.db) if c['name'] == 'Co1')
        self.assertEqual([(n['role'], n['note']) for n in co['notes_log']][0], ('Strategy Lead 1', 'Spoke with Jane (PM): team of 4, case study next.'))
        archive.sweep(self.db, DAY, {'active_min_fit': 55, 'max_posted_days': 7})
        self.assertNotIn('Co1', self.archived(), 'a job with notes is acted on')

if __name__ == '__main__':
    unittest.main()
