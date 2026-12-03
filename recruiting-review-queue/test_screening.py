"""Two-pass AI screening, approved rules and skip feedback. A fake Claude; no network, no account use."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, records, WEIGHTS
from workflow import review, update_rule, screening_rules
from test_review_queue import item

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import screening
import daily_scan

DESC = 'Own strategy and operations for our payments business. ' * 10


def job(n, **kw):
    base = dict(company=f'Co{n}', role=f'Strategy Lead {n}', original_posted_at='2026-11-25', location='New York, NY',
                description=DESC, recommendation='Needs JD review', evidence_level='official feed; unassessed')
    base.update(kw)
    return item(f'https://boards.greenhouse.io/co{n}/jobs/{n}', **base)


class FakeClaude:
    def __init__(self, drop_titles=(), fail=False):
        self.calls, self.drop, self.fail = [], drop_titles, fail

    def __call__(self, system, prompt, schema, model, effort):
        self.calls.append((model, prompt))
        if self.fail:
            raise RuntimeError('claude down')
        if schema is screening.LABEL_SCHEMA:
            cards = json.loads(prompt.split('\n', 1)[1])
            return dict(jobs=[dict(id=c['id'], industry='Insurance', industry_detail='backfilled', function='Other', function_detail='backfilled') for c in cards]), 0.001
        if schema is screening.PASS1_SCHEMA:
            cards = json.loads(prompt.split('\n', 1)[1])
            return dict(jobs=[dict(id=c['id'], keep=not any(d in c['title'] for d in self.drop),
                                   code='wrong_function' if any(d in c['title'] for d in self.drop) else 'fit', reason='test',
                                   industry='Fintech', industry_detail='payments', function='Strategy & operations', function_detail='')
                              for c in cards]), 0.001
        n = prompt.count('### Job ')
        ratings = dict(alignment=4.5, qualifications=4, company=None, visa=None, scope=4, compensation=None, geography=5)
        return dict(jobs=[dict(id=i, ratings=ratings, evidence={k: 'e' for k in WEIGHTS}, summary='Good S&O fit.',
                               strongest_fit='payments strategy', gaps='', constraints='',
                               industry='Fintech', industry_detail='B2B payments', function='Strategy & operations', function_detail='S&O') for i in range(n)]), 0.02


class Screening(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.db = connect(base / 'data' / 'q.sqlite3')
        (base / 'personal').mkdir()
        (base / 'personal' / 'candidate-profile.md').write_text('# Profile\nMBA, strategy.', encoding='utf-8')
        daily_scan.begin_run(self.db, '2026-11-26')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_schema_v4_has_screening_tables(self):
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 7)  # v5 = archive columns (2026-11-30)
        self.assertEqual(self.db.execute('SELECT count(*) FROM screenings').fetchone()[0], 0)

    def test_two_passes_score_once_and_drop_misfits(self):
        ingest(self.db, [job(1), job(2, role='Bank Teller'), job(3, original_posted_at='2026-11-10'),
                         job(4, location='London, United Kingdom'), job(5, description='short')])
        fake = FakeClaude(drop_titles=('Teller',))
        result = screening.run(self.db, '2026-11-26', fake)
        self.assertEqual((result['screening_pass1_kept'], result['screening_pass1_dropped'], result['screening_pass2_scored'],
                          result['screening_waiting_for_description']), (2, 1, 1, 1))
        jobs = {j['company']: j for j in records(self.db)}
        self.assertEqual(jobs['Co1']['assessed_fit'], 86.2)   # (27+20+4+5)/65 assessed weight
        self.assertTrue(jobs['Co1']['recommendation'].startswith('Strong match'))
        self.assertEqual(jobs['Co1']['evidence_level'], 'AI screened: full JD')
        self.assertIsNone(jobs['Co1']['ratings']['company'])          # unknown stays unknown
        self.assertTrue(jobs['Co2']['recommendation'].startswith('Deprioritize: quick screen'))
        self.assertEqual(jobs['Co3']['recommendation'], 'Needs JD review')   # older than 7 days: not sent
        self.assertEqual(jobs['Co4']['recommendation'], 'Needs JD review')   # not US
        calls = len(fake.calls)
        screening.run(self.db, '2026-11-26', fake)
        self.assertEqual(len(fake.calls), calls)   # screened once; nothing new to send
        self.assertEqual(self.db.execute("SELECT status FROM scan_steps WHERE source='ai-screening'").fetchone()[0], 'complete')

    def test_approved_company_rule_drops_without_ai(self):
        ingest(self.db, [job(1, company='IBM'), job(2)])
        update_rule(self.db, dict(kind='company', value='IBM', reason='Says no sponsorship'))
        fake = FakeClaude()
        result = screening.run(self.db, '2026-11-26', fake)
        self.assertEqual(result['screening_rule_dropped'], 1)
        self.assertNotIn('IBM', ''.join(p for m, p in fake.calls))
        ibm = next(j for j in records(self.db) if j['company'] == 'IBM')
        self.assertIn('screened out by your rule', ibm['recommendation'])

    def test_claude_failure_is_retried_next_run(self):
        ingest(self.db, [job(1)])
        result = screening.run(self.db, '2026-11-26', FakeClaude(fail=True))
        self.assertEqual((result['screening'], result['screening_errors']), ('partial', 1))
        self.assertEqual(self.db.execute('SELECT count(*) FROM screenings').fetchone()[0], 0)
        self.assertEqual(screening.run(self.db, '2026-11-26', FakeClaude())['screening_pass2_scored'], 1)

    def test_full_read_asks_for_job_specific_points(self):
        text = screening.pass2_system('profile', 'rubric', [])
        self.assertIn('strongest_fit: 2-3 distinct strengths', text)
        self.assertIn('leave out what is true of every job for the candidate', text)
        self.assertIn('Do mention CPT/OPT when the posting creates a specific conflict', text)

    def test_industry_and_function_labels(self):
        ingest(self.db, [job(1), job(2, role='Bank Teller'), job(3, original_posted_at='2026-11-10')])
        screening.run(self.db, '2026-11-26', FakeClaude(drop_titles=('Teller',)))
        jobs = {j['company']: j for j in records(self.db)}
        # the full read overwrites the quick screen's labels; a quick-screen drop keeps the quick screen's
        self.assertEqual((jobs['Co1']['industry'], jobs['Co1']['industry_detail'], jobs['Co1']['function_detail'], jobs['Co1']['labels_by']),
                         ('Fintech', 'B2B payments', 'S&O', 'opus'))
        self.assertEqual((jobs['Co2']['industry_detail'], jobs['Co2']['labels_by']), ('payments', 'haiku'))
        self.assertNotIn('function_detail', jobs['Co2'], 'empty values are not stored')
        self.assertIn('Healthcare & life sciences', screening.LABEL_SCHEMA['properties']['jobs']['items']['properties']['industry']['enum'])
        self.assertNotIn('industry', jobs['Co3'])   # never screened, not in the working list after the sweep: no call
        # a job the candidate acted on that was screened before labels existed gets one cheap label call
        co3 = jobs['Co3']['id']
        self.db.execute("UPDATE jobs SET status='saved' WHERE id=?", (co3,)); self.db.commit()
        fake = FakeClaude()
        result = screening.run(self.db, '2026-11-26', fake)
        self.assertEqual(result['screening_labels_sent'], 1)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(next(j for j in records(self.db) if j['id'] == co3)['industry'], 'Insurance')
        screening.run(self.db, '2026-11-26', fake)
        self.assertEqual(len(fake.calls), 1, 'labelled once')

    def test_missing_or_expired_login_skips_screening_cleanly(self):
        ingest(self.db, [job(1), job(2)])
        with self.assertRaises(screening.LoginNeeded):
            screening.ClaudeCLI(exe=__file__, config_dir=self.temp.name)   # folder without a Claude login
        def expired(*args):
            raise screening.LoginNeeded('Claude login needed')
        result = screening.run(self.db, '2026-11-26', expired)
        self.assertTrue(result['screening'].startswith('skipped: Claude login needed'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM screenings').fetchone()[0], 0)

    def test_account_folder_setting(self):
        self.assertEqual(screening.account_dir({'claude_config_dir': ''}), '')
        self.assertTrue(screening.account_dir({'claude_config_dir': '~/.claude-screening'}).endswith('.claude-screening'))
        self.assertEqual(screening.claude_env('X')['CLAUDE_CONFIG_DIR'], 'X')
        self.assertEqual(screening.load_config()['claude_config_dir'], '~/.claude-screening')


class Feedback(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        ingest(self.db, [job(1, company='IBM')])
        self.id = records(self.db)[0]['id']

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_skip_for_no_sponsorship_proposes_a_company_rule_that_needs_approval(self):
        review(self.db, self.id, 'skipped', '', action='skip', skip_reason='no_sponsorship: JD says no sponsorship')
        rules = screening_rules(self.db)
        self.assertEqual([(r['kind'], r['value'], r['status']) for r in rules], [('company', 'IBM', 'proposed')])
        self.assertIn('JD says no sponsorship', rules[0]['reason'])
        self.assertEqual(screening_rules(self.db, 'active'), [])
        update_rule(self.db, dict(id=rules[0]['id'], status='active'))
        self.assertEqual(len(screening_rules(self.db, 'active')), 1)
        review(self.db, self.id, 'skipped', 'again', action='skip', skip_reason='no_sponsorship')
        self.assertEqual(len(screening_rules(self.db)), 1)   # no duplicate proposal

    def test_other_skip_reasons_propose_nothing(self):
        review(self.db, self.id, 'skipped', '', action='skip', skip_reason='too_senior: VP level')
        self.assertEqual(screening_rules(self.db), [])

    def test_rule_validation(self):
        with self.assertRaises(ValueError):
            update_rule(self.db, dict(kind='company', value=' '))
        with self.assertRaises(ValueError):
            update_rule(self.db, dict(id=999, status='active'))


if __name__ == '__main__':
    unittest.main()
