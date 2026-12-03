"""HiringCafe official connector step (search_jobs + get_job_details). Canned replies, no network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, records, ingest
from test_review_queue import item

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import hiringcafe

SEARCH_TEXT = '''## HiringCafe job results (showing 3 of TOTAL matches)

### [Strategy and Operations Lead](https://hiringcafe.com/job/strategy-and-operations-lead-acme-new-york-aaa111?utm_source=claude&utm_medium=llm-app)
**Acme Pay**
- **Location:** New York, New York, United States
- **Workplace:** Hybrid
- **Compensation:** $150,000 – $180,000/yr
- **Employment type:** Full Time
- **Posted:** 2026-11-24
- **Job ID:** aaa111

Summary text.

---

### [Registered Nurse](https://hiringcafe.com/job/registered-nurse-x-bbb222?utm_source=claude)
**Clinic**
- **Location:** Austin, Texas, United States
- **Job ID:** bbb222

---

### [Chief of Staff](https://hiringcafe.com/job/chief-of-staff-lynx-united-states-ccc333?utm_source=claude)
**Norford**
- **Location:** United States
- **Workplace:** Remote
- **Posted:** 2026-11-23
- **Job ID:** ccc333
'''
META = {'hiringcafe.com/job-cards': {'jobs': [{'id': 'aaa111', 'logo': 'https://s2.googleusercontent.com/s2/favicons?domain=acmepay.com&sz=128'}]}}
DETAIL_TEXT = '''# [Strategy and Operations Lead](https://hiringcafe.com/job/strategy-and-operations-lead-acme-new-york-aaa111?utm_source=claude)
**Acme Pay**

- **Location:** New York, New York, United States
- **Workplace:** Hybrid
- **Compensation:** $150,000 – $180,000/yr
- **Employment type:** Full Time
- **Years of experience:** 4
- **Posted:** 2026-11-24
- **Job ID:** aaa111

## Requirements summary
4+ years in strategy; must be authorized to work in the United States.

## Full description
Lead strategy and operations for our payments business.
'''


CONFIG = dict(max_posted_days=7, max_calls=60, max_details=40,
              defaults=dict(location='United States', limit=25, max_per_company=5),
              lists=dict(fintech_title_terms=['strategy', 'chief of staff'], fintech_industries=['Financial Technology', 'Banking']),
              searches=[dict(name='FinTech - broad', source='hiringcafe-broad', keywords='fintech_title_terms', industries='fintech_industries', split=True),
                        dict(name='Fintech - broad - temp', source='hiringcafe-temporary', keywords=['strategies'], industries='fintech_industries',
                             args=dict(employment_types=['Part Time']), split=True),
                        dict(name='Semantic: S&O', source='hiringcafe-semantic', keywords=['chief of staff'], args=dict(employment_types=['Full Time']))])


class FakeConnector:
    def __init__(self, fail_searches=False, total=3):
        self.calls, self.fail, self.total = [], fail_searches, total

    def call(self, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == 'search_jobs':
            if self.fail:
                raise OSError('connector down')
            return {'content': [{'type': 'text', 'text': SEARCH_TEXT.replace('TOTAL', str(self.total))}], '_meta': META}
        return {'content': [{'type': 'text', 'text': DETAIL_TEXT}]}


class Parsing(unittest.TestCase):
    def test_cards_come_from_the_text_with_logo_domain_from_meta(self):
        cards = hiringcafe.cards_from_search({'content': [{'type': 'text', 'text': SEARCH_TEXT}], '_meta': META}, 'S&O')
        self.assertEqual([c['id'] for c in cards], ['aaa111', 'bbb222', 'ccc333'])
        a = cards[0]
        self.assertEqual((a['url'], a['company'], a['salary'], a['workplace'], a['employment_type'], a['posted'], a['company_domain']),
                         ('https://hiringcafe.com/job/strategy-and-operations-lead-acme-new-york-aaa111', 'Acme Pay', '$150,000 – $180,000/yr',
                          'Hybrid', 'Full-time', '2026-11-24', 'acmepay.com'))
        self.assertNotIn('company_domain', cards[2])

    def test_details_markdown(self):
        d = hiringcafe.details_from_markdown(DETAIL_TEXT)
        self.assertEqual((d['title'], d['company'], d['salary'], d['posted'], d['years']), ('Strategy and Operations Lead', 'Acme Pay', '$150,000 – $180,000/yr', '2026-11-24', '4'))
        self.assertIn('Requirements summary: 4+ years', d['description'])
        self.assertIn('payments business', d['description'])

    def test_searches_file_holds_users_saved_searches(self):
        config, searches = hiringcafe.load_searches()
        self.assertEqual((config['defaults']['location'], config['max_posted_days']), ('United States', 7))
        names = [s['name'] for s in searches]
        self.assertEqual(names[:2], ['FinTech - broad', 'Fintech - broad - temp'])
        self.assertEqual(sum(n.startswith('Semantic:') for n in names), 8)
        broad = searches[0]
        self.assertIn('forward deployed', broad['keywords']); self.assertIn('Financial Technology', broad['industries'])
        self.assertEqual(searches[1]['args']['employment_types'], ['Part Time', 'Internship', 'Contract'])
        for s in searches:
            if s.get('filter') == 'watchlist':
                self.assertTrue(s['source'].startswith('company:')); self.assertEqual(s['keywords'], [''])
                continue
            self.assertIn(s['source'], ('hiringcafe-broad', 'hiringcafe-temporary', 'hiringcafe-semantic'))
            self.assertTrue(s['keywords'])
        watch = {s['name'] for s in searches if s.get('filter') == 'watchlist'}
        self.assertIn('Watchlist: Pellmere', watch); self.assertNotIn('Watchlist: Cindermere', watch)

    def test_title_filter_is_whole_words_and_tolerates_hyphens(self):
        self.assertTrue(hiringcafe.title_matches('Sr. Manager, FP&A', ['FP&A']))
        self.assertTrue(hiringcafe.title_matches('Go-To-Market Lead', ['go to market']))
        self.assertTrue(hiringcafe.title_matches('Forward Deployed Engineer', ['forward-deployed']))
        self.assertFalse(hiringcafe.title_matches('Production Supervisor', ['product']))
        self.assertFalse(hiringcafe.title_matches('Registered Nurse', ['strategy', 'chief of staff']))

    def test_one_call_per_distinct_keyword(self):
        config, searches = hiringcafe.load_searches()
        calls = hiringcafe.plan_calls(searches[:1], config['defaults'], 7)
        keywords = [a['search'] for s, a, level in calls]
        self.assertIn('partnership', keywords); self.assertNotIn('partnerships', keywords)  # same connector search
        self.assertTrue(all(a['posted_within_days'] == 7 and a['industries'] for s, a, level in calls))


class Step(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'data' / 'q.sqlite3'
        self.db = connect(self.path)
        daily_scan.plan(self.db, '2026-11-25')
        self.config = Path(self.temp.name) / 'searches.json'
        self.config.write_text(json.dumps(CONFIG), encoding='utf-8')

    def run_step(self, day, fake, **kw):
        return hiringcafe.run_connector(self.db, day, fake, searches_path=self.config, **kw)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_all_hiringcafe_sources_are_automatic(self):
        steps = dict(self.db.execute("SELECT source,status FROM scan_steps WHERE source LIKE 'hiringcafe-%'").fetchall())
        self.assertEqual(steps, {'hiringcafe-broad': 'pending', 'hiringcafe-temporary': 'pending', 'hiringcafe-semantic': 'pending'})

    def test_imports_relevant_roles_reads_details_and_completes(self):
        ingest(self.db, [item('https://hiringcafe.com/job/chief-of-staff-lynx-united-states-ccc333', company='Norford', platform='HiringCafe',
                              evidence_level='full JD + official live check')])
        fake = FakeConnector()
        result = self.run_step('2026-11-25', fake)
        self.assertEqual((result['hiringcafe'], result['hiringcafe_found'], result['hiringcafe_imported'], result['hiringcafe_details']), ('complete', 3, 1, 1))
        details = [a for t, a in fake.calls if t == 'get_job_details']
        self.assertEqual(details, [{'job_id': 'aaa111'}])  # nurse filtered out by title; Norford already known
        acme = next(j for j in records(self.db) if j['company'] == 'Acme Pay')
        self.assertEqual((acme['salary'], acme['original_posted_at'], acme['company_domain'], acme['platform']),
                         ('$150,000 – $180,000/yr', '2026-11-24', 'acmepay.com', 'HiringCafe'))
        self.assertEqual(acme['work_authorization']['level'], 'us-authorization')
        self.assertIn('HiringCafe connector search', acme['evidence'])
        self.assertIn('Years of experience (HiringCafe): 4', acme['evidence'])
        steps = dict(self.db.execute("SELECT source,status FROM scan_steps WHERE source LIKE 'hiringcafe-%'").fetchall())
        self.assertEqual(set(steps.values()), {'complete'})
        self.assertEqual(sum(t == 'search_jobs' for t, a in fake.calls), 4)  # strategy, chief of staff, strategies, chief of staff (semantic)
        saved = json.loads(Path(json.loads(self.db.execute("SELECT detail FROM scan_steps WHERE source='hiringcafe-broad'").fetchone()[0])['evidence']).read_text(encoding='utf-8'))
        self.assertEqual(len(saved['jobs']), 3)  # everything found is kept in the inbox file, filtered or not
        # Same day again: skipped.
        self.assertIn('skipped', self.run_step('2026-11-25', FakeConnector())['hiringcafe'])

    def test_jobs_wait_off_the_dashboard_until_details_are_read(self):
        result = self.run_step('2026-11-25', FakeConnector(), limit=0)
        self.assertEqual((result['hiringcafe_imported'], result['hiringcafe_waiting']), (0, 2))
        self.assertFalse([j for j in records(self.db) if j['platform'] == 'HiringCafe'])
        daily_scan.plan(self.db, '2026-11-26')
        fake = FakeConnector(total=0)
        result = self.run_step('2026-11-26', fake)   # waiting jobs get their details and are imported
        self.assertEqual(sum(t == 'get_job_details' for t, a in fake.calls), 2)
        self.assertEqual(result['hiringcafe_imported'], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM feed_postings WHERE source='hiringcafe-waiting'").fetchone()[0], 0)

    def test_connector_down_marks_failed_without_stopping_the_scan(self):
        result = self.run_step('2026-11-25', FakeConnector(fail_searches=True))
        self.assertEqual(result['hiringcafe'], 'failed')
        self.assertEqual(self.db.execute("SELECT status FROM scan_steps WHERE source='hiringcafe-broad'").fetchone()[0], 'failed')
        counts = daily_scan.run(self.db, '2026-11-25', fetcher=lambda url: self.fail(url), only=None,
                                hiringcafe=lambda db, day: (_ for _ in ()).throw(RuntimeError('boom')))
        self.assertIn('failed', counts['hiringcafe'])

    def test_capped_calls_are_split_by_industry_then_workplace_then_seniority(self):
        fake = FakeConnector(total=500)
        result = self.run_step('2026-11-25', fake)
        searches = [a for t, a in fake.calls if t == 'search_jobs']
        self.assertEqual(len(searches), CONFIG['max_calls'])
        self.assertTrue(any(a.get('industries') == ['Banking'] for a in searches))
        self.assertTrue(any(a.get('workplace_types') == ['Remote'] for a in searches))
        self.assertTrue(any(a.get('seniority_levels') == ['Mid Level'] for a in searches))
        semantic = [a for a in searches if a.get('employment_types') == ['Full Time']]
        # semantic tracks split too since 2026-12-01: finance industries first, then one call for every other industry
        self.assertGreater(len(semantic), 1)
        self.assertEqual(semantic[1].get('industries'), ['Financial Technology'])
        self.assertTrue(any('Banking' in (a.get('exclude_industries') or []) for a in semantic))
        self.assertEqual(result['hiringcafe'], 'partial')
        self.assertGreater(result['hiringcafe_uncovered'], 0)

    def test_old_postings_and_cross_source_duplicates_are_not_imported(self):
        # Acme's role already came from its official feed; Norford's posting is older than 7 days on 2026-12-01.
        ingest(self.db, [item('https://boards.greenhouse.io/acme/jobs/1', company='Acme Pay', role='Strategy & Operations Lead',
                              platform='Official careers: greenhouse')])
        daily_scan.plan(self.db, '2026-12-01')
        fake = FakeConnector()
        result = self.run_step('2026-12-01', fake)
        self.assertEqual((result['hiringcafe_passed'], result['hiringcafe_imported'], result['hiringcafe_duplicates']), (1, 0, 1))
        self.assertFalse([a for t, a in fake.calls if t == 'get_job_details'])

    def test_window_is_days_since_last_run(self):
        self.run_step('2026-11-25', FakeConnector())
        daily_scan.plan(self.db, '2026-11-27')
        fake = FakeConnector()
        self.run_step('2026-11-27', fake)
        self.assertEqual({a['posted_within_days'] for t, a in fake.calls if t == 'search_jobs'}, {4})  # 2 days since + 2 overlap

    def test_existing_hiringcafe_copy_of_another_sources_job_is_hidden(self):
        ingest(self.db, [item('https://hiringcafe.com/job/x-zzz999', company='Ivyford', role='Senior Solution Consultant', platform='HiringCafe'),
                         item('https://boards.greenhouse.io/ivyford/jobs/9', company='Ivyford', role='Sr. Solution Consultant', platform='Official careers: greenhouse')])
        with self.db:
            self.assertEqual(hiringcafe.merge_duplicates(self.db), 1)
        self.assertEqual([j['platform'] for j in records(self.db) if j['company'] == 'Ivyford'], ['Official careers: greenhouse'])

    def test_watchlist_company_without_feed_is_read_through_hiringcafe(self):
        from workflow import company_id
        config = dict(CONFIG, searches=[], watchlist_companies={'Acme Pay': 'Acme Pay'})
        self.config.write_text(json.dumps(config), encoding='utf-8')
        source = 'company:' + company_id('Acme Pay')
        with self.db:
            daily_scan.checkpoint(self.db, '2026-11-25', source, 'manual', {'company': 'Acme Pay', 'reason': 'No configured public feed; browser check required'})
        fake = FakeConnector()
        result = self.run_step('2026-11-25', fake)
        search = [a for t, a in fake.calls if t == 'search_jobs'][0]
        self.assertEqual((search['company_names'], 'search' in search), (['Acme Pay'], False))
        self.assertEqual(result['hiringcafe_imported'], 2)  # feed title filter: S&O Lead + Chief of Staff in, nurse out
        acme = next(j for j in records(self.db) if j['company'] == 'Acme Pay')
        self.assertEqual(acme['channel'], 'watchlist')
        status, detail = self.db.execute('SELECT status,detail FROM scan_steps WHERE source=?', (source,)).fetchone()
        self.assertEqual((status, json.loads(detail)['company']), ('complete', 'Acme Pay'))


if __name__ == '__main__':
    unittest.main()
