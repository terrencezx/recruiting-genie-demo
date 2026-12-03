"""Reposts bring age-archived jobs back; re-imports keep the AI assessment (2026-12-01). Temp DBs, fake Claude."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, note_posted
from workflow import review

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import archive
import daily_scan
import hiringcafe
import screening
from test_screening import FakeClaude, job

DAY = '2026-11-30'
CFG = {'active_min_fit': 55, 'max_posted_days': 7}
LATER = '2099-01-01T00:00:00Z'   # an observation after everything else in the test


class Reposts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.db = connect(base / 'data' / 'q.sqlite3')
        (base / 'personal').mkdir()
        (base / 'personal' / 'candidate-profile.md').write_text('# Profile\nMBA, strategy.', encoding='utf-8')
        daily_scan.begin_run(self.db, DAY)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def add(self, n, posted, **kw):
        ingest(self.db, [job(n, original_posted_at=posted, **kw)])
        return self.db.execute("SELECT id FROM jobs WHERE json_extract(payload,'$.company')=?", (f'Co{n}',)).fetchone()[0]

    def row(self, job_id):
        r = self.db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return r, json.loads(r['payload'])

    def test_feed_repost_brings_an_aged_out_job_back_and_screening_reads_it(self):
        aged = self.add(1, '2026-11-12')                                # never read, archived as aged out
        archive.sweep(self.db, DAY, CFG)
        self.assertTrue(self.row(aged)[0]['archive_reason'].startswith('Aged out'))
        result = ingest(self.db, [job(1, original_posted_at='2026-11-30', observed_at=LATER)])   # the employer reposts it
        self.assertEqual(result.get('revived'), 1)
        r, p = self.row(aged)
        self.assertIsNone(r['archived_at'])
        self.assertEqual((p['original_posted_at'], p['first_posted_at'], p['reposted_at']), ('2026-11-30', '2026-11-12', ['2026-11-30']))
        self.assertTrue(p['revived'][0]['was'].startswith('Aged out'))
        self.assertIn(aged, [i for i, _ in screening.due_jobs(self.db, DAY, 7)])
        archive.sweep(self.db, DAY, CFG)
        self.assertIsNone(self.row(aged)[0]['archived_at'], 'fresh again: the next sweep keeps it')

    def test_content_verdicts_decisions_and_small_date_moves_do_not_revive(self):
        weak, small, decided = self.add(1, '2026-11-12', role='Bank Teller'), self.add(2, '2026-11-12'), self.add(3, '2026-11-12')
        self.db.execute("INSERT INTO screenings VALUES(?,1,'drop','wrong_function','teller','haiku','2026-11-13','{}')", (weak,))
        self.db.commit()
        archive.sweep(self.db, DAY, CFG)
        review(self.db, decided, 'skipped', '')                        # the user's decision
        ingest(self.db, [job(1, role='Bank Teller', original_posted_at='2026-11-30'),
                         job(2, original_posted_at='2026-11-15'),        # 3 days later: source jitter, not a repost
                         job(3, original_posted_at='2026-11-30')])
        self.assertTrue(self.row(weak)[0]['archive_reason'].startswith('AI quick screen'))
        r, p = self.row(small)
        self.assertTrue(r['archive_reason'].startswith('Aged out'))
        self.assertEqual(p['original_posted_at'], '2026-11-15')
        self.assertNotIn('reposted_at', p)
        self.assertEqual(self.row(decided)[0]['status'], 'skipped')

    def test_an_older_date_from_another_observation_never_re_ages_a_job(self):
        jid = self.add(1, '2026-11-12')
        ingest(self.db, [job(1, original_posted_at='2026-11-30', observed_at='2026-11-30T00:00:00Z')])
        ingest(self.db, [job(1, original_posted_at='2026-11-12', salary='$150K', observed_at=LATER)])   # a later observation, old date
        _, p = self.row(jid)
        self.assertEqual((p['original_posted_at'], p['first_posted_at'], p.get('salary')), ('2026-11-30', '2026-11-12', '$150K'))

    def test_a_changed_feed_posting_keeps_the_ai_full_read(self):
        jid = self.add(1, '2026-11-28')
        screening.run(self.db, DAY, call=FakeClaude())
        _, before = self.row(jid)
        self.assertEqual(before['evidence_level'], 'AI screened: full JD')
        ingest(self.db, [job(1, original_posted_at='2026-11-28', salary='$200K', observed_at=LATER)])   # the company feed changed it
        _, after = self.row(jid)
        self.assertEqual(after['evidence_level'], 'AI screened: full JD')
        self.assertEqual(after['ratings'], before['ratings'])
        self.assertEqual(after['screening'], before['screening'])
        self.assertEqual(after['recommendation'], before['recommendation'])
        self.assertEqual(after['salary'], '$200K')

    def test_hiringcafe_card_of_a_known_job_records_the_repost(self):
        rated = self.add(1, '2026-11-10')                               # rated, never opened: "Not reviewed"
        _, p = self.row(rated)
        p['screening'] = dict(points=80, assessed_weight=100)
        self.db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(p), rated)); self.db.commit()
        archive.sweep(self.db, DAY, dict(CFG, review_window_days=14))
        self.assertTrue(self.row(rated)[0]['archive_reason'].startswith('Not reviewed'))
        self.assertEqual(hiringcafe.same_job(self.db, 'Co1', 'Strategy Lead 1'), rated)
        self.assertFalse(note_posted(self.db, rated, 'not a date'))
        self.assertTrue(note_posted(self.db, rated, '2026-11-29'))
        r, p = self.row(rated)
        self.assertIsNone(r['archived_at'])
        self.assertEqual(p['screening'], dict(points=80, assessed_weight=100))
        self.assertFalse(note_posted(self.db, rated, '2026-11-29'), 'same date again: nothing new')

    def test_review_from_gives_a_rescued_job_a_fresh_grace_period(self):
        jid = self.add(1, '2026-11-12')                                 # 18 days old on DAY
        archive.sweep(self.db, DAY, CFG)
        r, p = self.row(jid)
        p['review_from'] = DAY                                          # the one-off rescue
        self.db.execute('UPDATE jobs SET payload=?,archived_at=NULL,archive_reason=NULL WHERE id=?', (json.dumps(p), jid)); self.db.commit()
        self.assertIn(jid, [i for i, _ in screening.due_jobs(self.db, DAY, 7)])
        archive.sweep(self.db, DAY, CFG)
        self.assertIsNone(self.row(jid)[0]['archived_at'])
        ingest(self.db, [job(1, original_posted_at='2026-11-12', observed_at=LATER)])   # feed re-import keeps the grace
        self.assertEqual(self.row(jid)[1]['review_from'], DAY)
        self.assertEqual(self.row(jid)[1]['original_posted_at'], '2026-11-12', 'the card keeps the real post date')
        archive.sweep(self.db, '2026-12-08', CFG)                       # 8 days after the rescue, never read
        self.assertTrue(self.row(jid)[0]['archive_reason'].startswith('Aged out: posted 8 days ago'))


if __name__ == '__main__':
    unittest.main()
