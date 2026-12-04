"""Workday careers sites (2026-12-04): public JSON list + posting, US filter, 7-day gate, and a Workday posting of a job
HiringCafe already gave us updates that job instead of adding a copy. Temp DBs and a fake site only (no network)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, records
from test_review_queue import item
from workflow import companies, company_id, update_company, setup_missing_feeds, review

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import daily_scan
import workday

DAY = '2026-12-04'
SITE = 'https://acmepay.wd5.myworkdayjobs.com/Careers'
API = 'https://acmepay.wd5.myworkdayjobs.com/wday/cxs/acmepay/Careers'
US_ID = 'bc33aa3152ec42d4995f4791a106ed09'
FACETS = [dict(facetParameter='locationMainGroup', values=[
    dict(facetParameter='locationCountry', descriptor='Location Country', values=[
        dict(descriptor='Poland', id='pl', count=40), dict(descriptor='United States of America', id=US_ID, count=3)])])]


def posting(title, path, posted='Posted 2 Days Ago', where='US - San Francisco, CA'):
    return dict(title=title, externalPath=path, locationsText=where, postedOn=posted, bulletFields=[path[-6:]])


class FakeSite:
    """Answers like a Workday site: unfiltered call -> facets; US-filtered pages of 20; postings by path."""
    def __init__(self, listing, details):
        self.listing, self.details, self.calls = listing, details, []

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        if url == API + '/jobs':
            if not body['appliedFacets']:
                return dict(total=500, facets=FACETS, jobPostings=self.listing[:1])
            assert body['appliedFacets'] == {'locationCountry': [US_ID]}, body
            page = self.listing[body['offset']:body['offset'] + body['limit']]
            return dict(total=len(self.listing) if body['offset'] == 0 else 0, jobPostings=page)
        return dict(jobPostingInfo=self.details[url[len(API):]])


def info(title, start='2026-12-02', where='US - San Francisco, CA', extra=(), pay=''):
    return dict(title=title, jobDescription=f'<p>Lead strategic initiatives.</p><p>{pay}</p>', location=where,
                additionalLocations=list(extra), startDate=start, timeType='Full time', jobReqId='REF1', remoteType='Hybrid')


class WorkdayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        update_company(self.db, dict(name='Acme Pay', active=True, provider='workday', slug=SITE, hiringcafe_name='Acme Pay'),
                       allow_watchlist_change=True, approval_evidence='test')
        self.source = 'company:' + company_id('Acme Pay')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def scan(self, site, day=DAY):
        return daily_scan.run(self.db, day, fetcher=lambda url: self.fail(url), workday_call=site, sleep=lambda s: None)

    def acme(self):
        return sorted((j for j in records(self.db) if j['company'] == 'Acme Pay'), key=lambda j: j['role'])

    def test_board_links(self):
        self.assertEqual(workday.board('https://acmepay.wd5.myworkdayjobs.com/en-US/Careers/job/US---Austin-TX/PM_REF1')['api'], API)
        self.assertEqual(workday.board('https://BetaBank.wd5.myworkdayjobs.com/Jobs')['url'], 'https://betabank.wd5.myworkdayjobs.com/Jobs')
        self.assertIsNone(workday.board('https://careers.example.com/search-jobs'))
        self.assertEqual(workday.posted_on('Posted 30+ Days Ago', DAY), '2026-11-04')
        self.assertEqual(workday.posted_on('Posted Yesterday', DAY), '2026-12-03')

    def test_relevant_recent_us_roles_are_imported_with_the_posting_details(self):
        listing = [posting('Manager, Agentic Strategic Initiatives', '/job/SF/Manager_REF1'),
                   posting('Software Engineer', '/job/SF/SWE_REF2'),                                   # title filter
                   posting('Director, Product Strategy', '/job/SF/Dir_REF3', posted='Posted 30+ Days Ago'),  # older than 7 days
                   posting('Strategy Manager', '/job/W/Strat_REF4', where='PL - Warsaw, Poland'),     # outside the US
                   posting('Product Manager, Consumer Credit', '/job/X/PM_REF5', where='2 Locations')]
        details = {'/job/SF/Manager_REF1': info('Manager, Agentic Strategic Initiatives', pay='The base salary range is $150,000 to $200,000 per year.'),
                   '/job/X/PM_REF5': info('Product Manager, Consumer Credit', where='US - Austin, TX', extra=['US - New York, NY'])}
        site = FakeSite(listing, details)
        counts = self.scan(site)
        self.assertEqual((counts['feeds_checked'], counts['created'], counts['failed']), (1, 2, 0))
        detail_calls = [u for u, b in site.calls if b is None]
        self.assertEqual(detail_calls, [API + '/job/SF/Manager_REF1', API + '/job/X/PM_REF5'], 'no posting read for filtered/old roles')
        manager, pm = self.acme()
        self.assertEqual(manager['employer_url'], SITE + '/job/SF/Manager_REF1')
        self.assertEqual((manager['platform'], manager['original_posted_at'], manager['workplace_type']), ('Official careers: workday', '2026-12-02', 'Hybrid'))
        self.assertIn('$150,000 to $200,000', manager['salary'])
        self.assertEqual(pm['location'], 'US - Austin, TX; US - New York, NY')
        status, detail = self.db.execute('SELECT status,detail FROM scan_steps WHERE source=?', (self.source,)).fetchone()
        detail = json.loads(detail)
        self.assertEqual(status, 'complete')
        self.assertEqual((detail['relevant'], detail['outside_us'], detail['left_out_older_than_7_days']), (3, 1, 1))
        # next run: nothing changed -> list only, no posting read, no new job
        site.calls.clear()
        counts = self.scan(site, '2026-12-05')
        self.assertEqual(counts['created'], 0)
        self.assertFalse([u for u, b in site.calls if b is None])

    def test_workday_posting_updates_the_hiringcafe_job_in_the_same_city_only(self):
        ingest(self.db, [item('https://hiringcafe.com/job/acme-na-strategy-sf', company='Acme Pay', role='Senior Manager, North America Strategy',
                              platform='HiringCafe', location='San Francisco, California, United States', original_posted_at='2026-12-02'),
                         item('https://hiringcafe.com/job/acme-pm-miami', company='Acme Pay', role='Sr. Product Manager',
                              platform='HiringCafe', location='Miami, Florida, United States', original_posted_at='2026-12-02')])
        hc = {j['role']: j['id'] for j in records(self.db)}
        review(self.db, hc['Senior Manager, North America Strategy'], 'skipped', '', skip_reason='timing')
        listing = [posting('Senior Manager, North America Strategy', '/job/SF/NAS_REF1'),
                   posting('Sr. Product Manager', '/job/DEN/SPM_REF2', where='US - Denver, CO')]
        details = {'/job/SF/NAS_REF1': info('Senior Manager, North America Strategy'),
                   '/job/DEN/SPM_REF2': info('Sr. Product Manager', where='US - Denver, CO')}
        counts = self.scan(FakeSite(listing, details))
        self.assertEqual(counts['created'], 1, 'only the Denver role is new; SF attaches to the HiringCafe job')
        jobs = {(j['role'], j['location']): j for j in records(self.db) if j['company'] == 'Acme Pay'}
        skipped = jobs[('Senior Manager, North America Strategy', 'US - San Francisco, CA')]
        self.assertEqual((skipped['id'], skipped['status']), (hc['Senior Manager, North America Strategy'], 'skipped'))
        self.assertEqual(skipped['employer_url'], SITE + '/job/SF/NAS_REF1')
        self.assertIn(('Sr. Product Manager', 'Miami, Florida, United States'), jobs)
        self.assertIn(('Sr. Product Manager', 'US - Denver, CO'), jobs)
        detail = json.loads(self.db.execute('SELECT detail FROM scan_steps WHERE source=?', (self.source,)).fetchone()[0])
        self.assertEqual(detail['matched_existing_job'], 1)

    def test_workday_failure_marks_the_company_failed_so_hiringcafe_searches_it(self):
        def down(url, body=None):
            raise OSError('HTTP Error 429: Too Many Requests')
        counts = self.scan(down)
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(self.db.execute('SELECT status FROM scan_steps WHERE source=?', (self.source,)).fetchone()[0], 'failed')

    def test_rate_limit_is_waited_out_then_reported(self):
        answers, waits = [(429, b''), (200, b'{"total": 1}')], []
        workday.retries = 0
        self.assertEqual(workday.http(API + '/jobs', {}, sleep=waits.append, send=lambda url, data: answers.pop(0)), {'total': 1})
        self.assertEqual((waits, workday.retries), ([workday.RETRY_WAITS[0]], 1))
        with self.assertRaises(OSError):
            workday.http(API + '/jobs', {}, sleep=waits.append, send=lambda url, data: (429, b''))

    def test_feed_name_that_is_not_a_link_falls_back_to_the_careers_link(self):
        update_company(self.db, dict(name='Acme Pay', slug='acmepay', careers_url=SITE), allow_watchlist_change=True, approval_evidence='test')
        counts = self.scan(FakeSite([posting('Manager, Agentic Strategic Initiatives', '/job/SF/Manager_REF1')],
                                    {'/job/SF/Manager_REF1': info('Manager, Agentic Strategic Initiatives')}))
        self.assertEqual((counts['feeds_checked'], counts['created']), (1, 1))

    def test_launcher_switches_a_hiringcafe_company_with_a_workday_careers_link(self):
        update_company(self.db, dict(name='Beta Bank', active=True, hiringcafe_name='Beta Bank',
                                     careers_url='https://betabank.wd5.myworkdayjobs.com/Jobs'),
                       allow_watchlist_change=True, approval_evidence='test')
        update_company(self.db, dict(name='Gamma', active=True, hiringcafe_name='Gamma Rewards', careers_url='https://www.gamma.example/careers'),
                       allow_watchlist_change=True, approval_evidence='test')
        calls = []
        def site(url, body=None):
            calls.append(url)
            return dict(total=3, jobPostings=[])
        self.assertEqual(setup_missing_feeds(self.db, workday_call=site), ['Beta Bank'])
        c = {x['name']: x for x in companies(self.db)}
        self.assertEqual((c['Beta Bank']['provider'], c['Beta Bank']['slug']), ('workday', 'https://betabank.wd5.myworkdayjobs.com/Jobs'))
        self.assertEqual(c['Beta Bank']['hiringcafe_name'], 'Beta Bank', 'kept as the fallback search')
        self.assertNotIn('provider', c['Gamma'])
        self.assertEqual(calls, ['https://betabank.wd5.myworkdayjobs.com/wday/cxs/betabank/Jobs/jobs'])


if __name__ == '__main__':
    unittest.main()
