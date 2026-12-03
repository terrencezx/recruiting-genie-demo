"""Offline tests for the NextPlay public-page step. Fixtures are synthetic; real-page
parsing must still be confirmed once with `py -3 -B nextplay_scan.py --probe`."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, records

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import nextplay_scan as np

A = '11111111-1111-1111-1111-111111111111'
B = '22222222-2222-2222-2222-222222222222'
C = '33333333-3333-3333-3333-333333333333'
D = '44444444-4444-4444-4444-444444444444'
E = '55555555-5555-5555-5555-555555555555'


def card(job_id, title, company, age, *rest):
    spans = ''.join(f'<span>{x}</span><span>·</span>' for x in (company, age) + rest)
    return (f'<a class="card" href="/jobs/{job_id}"><img alt="{company} logo" src="x.png">'
            f'<span>{company}</span><h3>{title}</h3><div>{spans}</div></a>'
            f'<a href="https://nextplay.so/jobs/{job_id}">View role</a>')


ROLE_PAGE = '<html><body><h1>Strategy Jobs</h1>' + ''.join([
    card(A, 'Strategy &amp; Operations Manager - Brokerage', 'Savvy Wealth', '3d ago', 'Remote', 'Remote - US', '$100M', 'Series C'),
    card(B, 'Strategy Intern (f/m/d)', 'Upvest', '1w ago', 'Berlin', '$90M', 'Series B'),
    card(C, 'Strategy Analyst', 'OldCo', '1mo ago', 'NYC'),
    card(D, 'Senior Recruiter', 'HireCo', 'Today', 'NYC'),
    card(E, 'Founding Strategy &amp; Operations Lead', 'AgentMail', '5d ago', 'SF'),
]) + '</body></html>'

DETAIL_TEXT = '''<html><head><title>Strategy &amp; Operations Manager - Brokerage at Savvy Wealth | Next Play</title></head>
<body><h2>Strategy &amp; Operations Manager - Brokerage</h2><a href="/companies/x">Savvy Wealth</a>
<span>Remote - US</span><span>Fintech</span><span>Full-time</span><span>$117K-$131K/yr</span><span>Series C</span>
<h3>About the role</h3><p>Own brokerage operations.</p><p>3-5 years in investment banking.</p>
<h3>Similar jobs</h3><a href="https://jobs.ashbyhq.com/savvy/abc">Apply</a></body></html>'''

DETAIL_LD = '''<html><head><title>x</title><script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",
"title":"Founding Strategy & Operations Lead","hiringOrganization":{"@type":"Organization","name":"AgentMail"},
"datePosted":"2026-11-20","employmentType":["PART_TIME"],"jobLocation":{"@type":"Place","address":{"addressLocality":"San Francisco","addressRegion":"CA","addressCountry":"US"}},
"baseSalary":{"currency":"USD","value":{"minValue":60,"maxValue":80,"unitText":"HOUR"}},"description":"<p>Build ops from zero.</p>"}</script></head><body></body></html>'''


def fake_site(pages=None, details=None):
    calls = []
    def fetch(url):
        calls.append(url)
        if '/jobs/role/' in url or '/jobs/in/' in url:
            return (pages or {}).get(url.rsplit('/', 1)[-1], ROLE_PAGE)
        return (details or {A: DETAIL_TEXT, E: DETAIL_LD}).get(url.rsplit('/', 1)[-1], DETAIL_TEXT)
    return fetch, calls


class ParseTests(unittest.TestCase):
    def test_listing_card_fields_and_dedup(self):
        jobs = np.parse_listing(ROLE_PAGE)
        self.assertEqual(len(jobs), 5)
        self.assertEqual(jobs[A], dict(title='Strategy & Operations Manager - Brokerage', company='Savvy Wealth',
                                       location='Remote, Remote - US', age_days=3))
        self.assertEqual(jobs[C]['age_days'], 30)
        self.assertEqual(jobs[D]['age_days'], 0)

    def test_detail_text_fallback(self):
        d = np.parse_detail(DETAIL_TEXT)
        self.assertEqual((d['title'], d['company'], d['employment_type'], d['salary']),
                         ('Strategy & Operations Manager - Brokerage', 'Savvy Wealth', 'Full-time', '$117K-$131K/yr'))
        self.assertEqual(d['location'], 'Remote - US')
        self.assertIn('Own brokerage operations.', d['description'])
        self.assertNotIn('Similar jobs', d['description'])
        self.assertEqual(d['apply_url'], 'https://jobs.ashbyhq.com/savvy/abc')

    def test_detail_json_ld(self):
        d = np.parse_detail(DETAIL_LD)
        self.assertEqual(d['parse_method'], 'json-ld')
        self.assertEqual((d['company'], d['employment_type'], d['posted']), ('AgentMail', 'Part-time', '2026-11-20'))
        self.assertIn('San Francisco', d['location'])
        self.assertIn('60', d['salary'])
        self.assertEqual(np.lane_for(d['employment_type']), 'temporary / clarify hours')


class ScanTests(unittest.TestCase):
    def test_filters_match_search_profile(self):
        fetch, calls = fake_site()
        out = np.scan({}, fetch, sleep=lambda _: None)
        urls = sorted(i['source_url'] for i in out['items'])
        # B non-US (Berlin), C older than 7 days, D unrelated title -> only A and E.
        self.assertEqual(urls, sorted([f'{np.BASE}/jobs/{A}', f'{np.BASE}/jobs/{E}']))
        self.assertEqual(out['stats']['pages_ok'], len(np.page_urls()))
        self.assertEqual(out['stats']['detail_fetched'], 2)
        self.assertFalse(out['errors'])
        self.assertTrue(all(i['platform'] == 'NextPlay' and i['channel'] == 'opportunities' for i in out['items']))

    def test_seen_jobs_are_not_reopened_and_detail_cap_defers(self):
        fetch, calls = fake_site()
        first = np.scan({}, fetch, sleep=lambda _: None, max_detail=1)
        self.assertEqual((len(first['items']), first['stats']['deferred']), (1, 1))
        seen = dict(first['fingerprints'])
        fetch2, calls2 = fake_site()
        second = np.scan(seen, fetch2, sleep=lambda _: None)
        self.assertEqual(len(second['items']), 1)
        self.assertEqual(second['stats']['already_seen'], 1)
        self.assertEqual(sum('/jobs/role/' not in u and '/jobs/in/' not in u for u in calls2), 1)

    def test_rate_limit_stops_immediately(self):
        calls = []
        def fetch(url):
            calls.append(url)
            raise np.RateLimited('429')
        out = np.scan({}, fetch, sleep=lambda _: None)
        self.assertTrue(out['rate_limited'])
        self.assertEqual(len(calls), 1)

    def test_format_change_is_a_failure_not_an_empty_success(self):
        out = np.scan({}, lambda url: '<html><body>new layout</body></html>', sleep=lambda _: None)
        self.assertEqual(out['stats']['pages_ok'], 0)
        self.assertEqual(len(out['errors']), len(np.page_urls()))


class DailyScanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def status(self, day='2026-11-25'):
        return self.db.execute("SELECT status,detail FROM scan_steps WHERE day=? AND source='nextplay-website'", (day,)).fetchone()

    def test_planned_as_pending_not_manual_without_scanner(self):
        daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []})
        self.assertEqual(self.status()[0], 'pending')

    def test_import_checkpoint_and_same_day_resume(self):
        fetch, _ = fake_site()
        scanner = lambda seen: np.scan(seen, fetch, sleep=lambda _: None)
        result = daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []}, nextplay=scanner)
        self.assertEqual((result['nextplay'], result['nextplay_created']), ('complete', 2))
        self.assertEqual(self.status()[0], 'complete')
        jobs = [j for j in records(self.db) if 'NextPlay' in json.dumps(j.get('sources', ''))] or records(self.db)
        self.assertEqual(len(jobs), 2)
        def boom(_): raise AssertionError('must not rescan a completed source the same day')
        again = daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []}, nextplay=boom)
        self.assertIn('skipped', again['nextplay'])
        nxt = daily_scan.run(self.db, '2026-11-26', lambda _: {'jobs': []}, nextplay=scanner)
        self.assertEqual(nxt['nextplay_created'], 0)
        self.assertEqual(json.loads(self.status('2026-11-26')[1])['already_seen'], 2)

    def test_failure_is_recorded_and_retried(self):
        def broken(_): raise OSError('network down')
        result = daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []}, nextplay=broken)
        self.assertEqual(result['nextplay'], 'failed')
        self.assertEqual(self.status()[0], 'failed')
        fetch, _ = fake_site()
        retry = daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []}, nextplay=lambda seen: np.scan(seen, fetch, sleep=lambda _: None))
        self.assertEqual(retry['nextplay'], 'complete')

    def test_partial_page_failure_keeps_results_but_not_complete(self):
        fetch, _ = fake_site(pages={'austin': '<html>changed</html>'})
        result = daily_scan.run(self.db, '2026-11-25', lambda _: {'jobs': []}, nextplay=lambda seen: np.scan(seen, fetch, sleep=lambda _: None))
        self.assertEqual(result['nextplay'], 'failed')
        self.assertEqual(result['nextplay_created'], 2)


if __name__ == '__main__':
    unittest.main()


PROBE = ROOT / 'implementation' / 'nextplay-probe'


@unittest.skipUnless((PROBE / 'job-detail.html').exists(), 'real probe pages not saved')
class RealProbePageTests(unittest.TestCase):
    """Real NextPlay pages saved by `nextplay_scan.py --probe` on 2026-11-25."""
    def test_real_listing_and_detail(self):
        listing = np.parse_listing((PROBE / 'role-strategy.html').read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(listing), 20)
        self.assertTrue(all(j['title'] and j['company'] and j['age_days'] is not None for j in listing.values()))
        d = np.parse_detail((PROBE / 'job-detail.html').read_text(encoding='utf-8'))
        self.assertEqual(d['parse_method'], 'json-ld')
        self.assertTrue(d['title'] and d['company'] and d['description'] and d['employment_type'])
        self.assertTrue(d['apply_url'].startswith('https://') and 'nextplay.so' not in d['apply_url'])
