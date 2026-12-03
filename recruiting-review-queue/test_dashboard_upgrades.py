"""2026-11-25 dashboard upgrades: post dates, official-page pay fill-in, US-work-authorization flag,
company logos, NextPlay re-planning. Offline: every network call is faked."""
import json
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from review_queue import connect, ingest, records, WEIGHTS
from test_review_queue import item
from workflow import work_authorization, logo_files, state

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import logos
import nextplay_scan
import web

GUSTO_PAGE = '''<html><head><title>Chief of Staff - Norford</title></head><body><nav>Gusto</nav>
<div><p>We are seeking a Chief of Staff.</p><p><strong>Requirements</strong></p>
<p>Applicants must be legally authorized to work for any employer in the United States.</p></div>
<div class="mt-8"><h4 class="mb-4 text-3xl">Salary</h4>
<p class="mt-4">$140,000 - $180,000 per year</p></div></body></html>'''
LD_PAGE = '''<html><head><script type="application/ld+json">{"@type":"JobPosting","title":"Ops Lead","datePosted":"2026-11-20T10:00:00Z",
"description":"<p>Lead operations.</p>","baseSalary":{"currency":"USD","value":{"minValue":150000,"maxValue":170000,"unitText":"YEAR"}}}</script></head><body>x</body></html>'''


class WorkAuthorization(unittest.TestCase):
    def test_flags_employer_wording_and_quotes_it(self):
        cases = {
            'We are unable to sponsor visas for this role.': 'no-sponsorship',
            'Visa sponsorship is not available for this position': 'no-sponsorship',
            'Applicants must be legally authorized to work in the United States for any employer without requiring current or future visa sponsorship (for example H-1B).': 'no-sponsorship',
            'Hollstead will not sponsorship to work in the United States for this role': 'no-sponsorship',
            'Candidates must be authorized to work in the United States.': 'us-authorization',
            'Applicants must be legally authorized to work for any employer in the United States.': 'us-authorization',
            'You must be authorized to work in the U.S.': 'us-authorization',
        }
        for text, level in cases.items():
            with self.subTest(text):
                flag = work_authorization({'description': text})
                self.assertEqual(flag['level'], level)
                self.assertEqual(flag['source'], 'job description')
                self.assertIn(flag['quote'].rstrip('.'), text.rstrip('.') + '.')

    def test_ignores_unrelated_sponsor_wording(self):
        for text in ('Be the executive sponsor and owner of the Partner Program.',
                     'Exposure to 401(k) plan sponsor lines of business.',
                     'Global: Applicants must have legal authorization to work in the country where this role is based.',
                     'sponsorship remains unconfirmed; future sponsorship not established',
                     'We do sponsor H-1B visas for this role.'):
            with self.subTest(text):
                self.assertIsNone(work_authorization({'description': text, 'evidence': text}))

    def test_html_escaped_descriptions_and_notes(self):
        flag = work_authorization({'description': '&lt;p&gt;Visa sponsorship is &lt;strong&gt;not available&lt;/strong&gt;&lt;/p&gt;'})
        self.assertEqual(flag['level'], 'no-sponsorship')
        flag = work_authorization({'evidence': 'Full JD: NOT eligible for visa sponsorship; 2+ years presales.'})
        self.assertEqual((flag['level'], flag['source']), ('no-sponsorship', 'screening notes'))


class OfficialPages(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        self.ratings = dict.fromkeys(WEIGHTS, None, ) | {'alignment': 5, 'scope': 4}

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_page_details_salary_section_json_ld_and_sentence(self):
        d = daily_scan.page_details(GUSTO_PAGE)
        self.assertEqual(d['salary'], '$140,000 - $180,000 per year')
        self.assertEqual(d['salary_source'], 'official page (Salary section)')
        self.assertIn('legally authorized to work', d['description'])
        self.assertNotIn('Gusto', d['description'])  # nav removed
        d = daily_scan.page_details(LD_PAGE)
        self.assertEqual((d['salary'], d['original_posted_at']), ('$150,000–$170,000/yr', '2026-11-20'))
        d = daily_scan.page_details('<body><p>The base salary range for this role is $120,000 - $140,000.</p></body>')
        self.assertTrue(d['salary'].startswith('From job description: "'))
        self.assertNotIn('salary', daily_scan.page_details('<body><p>Great team.</p></body>'))

    def add(self, url, **extra):
        ingest(self.db, [item(url, platform='HiringCafe', employer_url='https://jobs.gusto.com/postings/' + url[-1], ratings=self.ratings, **extra)])
        return next(j for j in records(self.db) if j['source_url'] == url)

    def test_fills_missing_fields_once_and_keeps_ratings_and_existing_pay(self):
        filled = self.add('https://hiring.cafe/job/a')
        kept = self.add('https://hiring.cafe/job/b', salary='$99K (card)')
        self.db.execute("UPDATE jobs SET status='saved',notes='mine' WHERE id=?", (filled['id'],)); self.db.commit()
        fetched = []
        result = daily_scan.run_official_pages(self.db, '2026-11-25', lambda url: fetched.append(url) or GUSTO_PAGE, sleep=lambda s: None)
        self.assertEqual((result['official_pages_opened'], result['official_pages_filled']), (2, 2))
        jobs = {j['source_url']: j for j in records(self.db)}
        a, b = jobs['https://hiring.cafe/job/a'], jobs['https://hiring.cafe/job/b']
        self.assertEqual(a['salary'], '$140,000 - $180,000 per year')
        self.assertEqual((a['status'], a['notes'], a['ratings']), ('saved', 'mine', self.ratings))
        self.assertEqual(a['work_authorization']['level'], 'us-authorization')
        self.assertEqual(b['salary'], '$99K (card)')  # never overwritten
        self.assertNotIn('salary_source', b)
        self.assertIn('Chief of Staff', b['description'])
        # Same day: skipped. Another day: pages already filled are not opened again.
        self.assertIn('skipped', daily_scan.run_official_pages(self.db, '2026-11-25', lambda url: self.fail(url))['official_pages'])
        result = daily_scan.run_official_pages(self.db, '2026-11-26', lambda url: self.fail(url), sleep=lambda s: None)
        self.assertEqual(result['official_pages_opened'], 0)

    def test_errors_are_recorded_and_not_retried_within_a_week(self):
        self.add('https://hiring.cafe/job/c')
        def boom(url): raise HTTPError(url, 403, 'Forbidden', None, None)
        daily_scan.run_official_pages(self.db, '2026-11-25', boom, sleep=lambda s: None)
        detail = json.loads(self.db.execute("SELECT detail FROM scan_steps WHERE source='official-pages'").fetchone()[0])
        self.assertEqual(len(detail['errors']), 1)
        result = daily_scan.run_official_pages(self.db, '2026-11-26', lambda url: self.fail(url), sleep=lambda s: None)
        self.assertEqual(result['official_pages_opened'], 0)

    def test_feed_and_nextplay_jobs_are_left_alone(self):
        ingest(self.db, [item('https://boards.greenhouse.io/x/jobs/1', platform='Official careers: greenhouse', employer_url='https://boards.greenhouse.io/x/jobs/1'),
                         item('https://nextplay.so/jobs/1', platform='NextPlay', employer_url='https://jobs.ashbyhq.com/x/1')])
        result = daily_scan.run_official_pages(self.db, '2026-11-25', lambda url: self.fail(url), sleep=lambda s: None)
        self.assertEqual(result['official_pages_opened'], 0)


class Planning(unittest.TestCase):
    def test_automated_source_premarked_manual_is_planned_again(self):
        with tempfile.TemporaryDirectory() as folder:
            db = connect(Path(folder) / 'q.sqlite3')
            daily_scan.begin_run(db, '2026-11-25')
            with db: daily_scan.checkpoint(db, '2026-11-25', 'nextplay-website', 'manual', {'reason': 'connector unavailable'})
            daily_scan.plan(db, '2026-11-25')
            self.assertEqual(db.execute("SELECT status FROM scan_steps WHERE source='nextplay-website'").fetchone()[0], 'pending')
            self.assertIsNone(db.execute("SELECT status FROM scan_steps WHERE source='simplify'").fetchone())  # Simplify no longer a daily source
            db.close()

    def test_lever_post_date_comes_from_created_at(self):
        data = [dict(text='Strategy Lead', hostedUrl='https://jobs.lever.co/x/1', createdAt=1763856000000,
                     categories=dict(location='New York, NY', commitment='Full-time'), description='d')]
        [job] = daily_scan.feed_items(dict(name='X', provider='lever'), data)
        self.assertEqual(job['original_posted_at'], '2025-11-23')


class Region(unittest.TestCase):
    def test_international_grouping_without_changing_the_scan_filter(self):
        sys.path.insert(0, str(ROOT / 'watchlist'))
        from watchlist_check import region, us_location
        for loc in ('Copenhagen', 'Espoo', 'London', 'Remote - Canada', 'Seoul, South Korea'):
            with self.subTest(loc): self.assertEqual(region(loc), 'International')
        for loc in ('Remote', 'SF, NYC', 'Toronto, Palo Alto +1', 'New York / London', 'Paris, TX', 'Cambridge, MA', ''):
            with self.subTest(loc): self.assertEqual(region(loc), 'US')
        self.assertIsNone(us_location('Copenhagen'))  # still kept by the scan, only grouped for display

    def test_records_carry_region_and_nextplay_cap_is_100(self):
        with tempfile.TemporaryDirectory() as folder:
            db = connect(Path(folder) / 'q.sqlite3')
            ingest(db, [item('https://x.test/1', location='Copenhagen'), item('https://x.test/2', location='New York, NY')])
            self.assertEqual(sorted(j['region'] for j in records(db)), ['International', 'US'])
            db.close()
        self.assertEqual(nextplay_scan.MAX_DETAIL, 100)


class NextPlayExtras(unittest.TestCase):
    def test_pay_is_reformatted_not_converted(self):
        self.assertEqual(nextplay_scan.format_pay(235000, 235000, 'USD', 'annual'), '$235,000/yr')
        self.assertEqual(nextplay_scan.format_pay(25, 30.5, 'USD', 'HOURLY'), '$25–$30.50/hr')
        self.assertEqual(nextplay_scan.format_pay('117K', '131K'), '$117K–$131K')
        self.assertEqual(nextplay_scan.format_pay(90000, 110000, 'EUR', 'year'), 'EUR 90,000–EUR 110,000/yr')
        self.assertEqual(nextplay_scan.format_pay(None, None), '')

    def test_listing_age_fills_a_missing_post_date(self):
        from datetime import date
        self.assertEqual(nextplay_scan.listed_on(3, date(2026, 11, 25)), '2026-11-22')
        self.assertIsNone(nextplay_scan.listed_on(None, date(2026, 11, 25)))

    def test_logo_only_from_the_image_labelled_with_the_company(self):
        bucket = 'https://pub.example.r2.dev/company-logos/v1/'
        page = ('<html><head><title>Ops at Sierra | Next Play</title></head><body>'
                f'<img alt="Other Co" src="{bucket}other.com.png"><img alt="Sierra" src="{bucket}sierra.ai.png"></body></html>')
        d = nextplay_scan.parse_detail(page)
        self.assertEqual((d['logo_url'], d['company_domain']), (bucket + 'sierra.ai.png', 'sierra.ai'))
        self.assertEqual(nextplay_scan.parse_detail(page.replace('alt="Sierra"', 'alt="Similar"'))['logo_url'], '')


PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64


class Logos(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'data' / 'q.sqlite3'
        self.db = connect(self.path)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def fake(self, pages):
        calls = []
        def fetch(url, limit=None):
            calls.append(url)
            if url not in pages: raise URLError('offline')
            body, ctype = pages[url]
            return body, ctype, url
        return fetch, calls

    def test_sources_in_order(self):
        ashby = dict(name='Sedgemere', provider='ashby', slug='sedgemere')
        self.assertEqual(logos.candidates(ashby, [])[0], ('ashby', 'https://jobs.ashbyhq.com/sedgemere'))
        np = logos.candidates(dict(name='Sierra'), [dict(logo_url='https://x/sierra.png', company_domain='sierra.ai')])
        self.assertEqual(np[:2], [('image', 'https://x/sierra.png'), ('site', 'https://sierra.ai/')])
        # Platform hosts are never used as the company's site; short one-word names get no guess.
        self.assertEqual(logos.candidates(dict(name='Light'), [dict(employer_url='https://jobs.gusto.com/p/1')]), [])
        self.assertEqual(logos.candidates(dict(name='Goldman Sachs'), []), [('guess', 'https://www.goldmansachs.com/')])

    def test_find_logo_ashby_board_and_guess_title_check(self):
        fetch, _ = self.fake({'https://jobs.ashbyhq.com/sedgemere': (b'..."logoSquareImageUrl":"https://cdn/sedgemere.png"...', 'text/html'),
                              'https://cdn/sedgemere.png': (PNG, 'image/png')})
        body, ext, source = logos.find_logo(dict(name='Sedgemere', provider='ashby', slug='sedgemere'), [], fetch, lambda s: None)
        self.assertEqual((body, ext, source), (PNG, '.png', 'https://cdn/sedgemere.png'))
        fetch, calls = self.fake({'https://www.goldmansachs.com/': (b'<title>Parked domain</title>', 'text/html')})
        with self.assertRaisesRegex(ValueError, 'does not name the company'):
            logos.find_logo(dict(name='Goldman Sachs'), [], fetch, lambda s: None)
        fetch, _ = self.fake({'https://www.goldmansachs.com/': (b'<title>Goldman Sachs | Home</title><link rel="apple-touch-icon" href="/i.png">', 'text/html'),
                              'https://www.goldmansachs.com/i.png': (PNG, 'image/png')})
        self.assertEqual(logos.find_logo(dict(name='Goldman Sachs'), [], fetch, lambda s: None)[2], 'https://www.goldmansachs.com/i.png')

    def test_refresh_saves_index_skips_failures_and_retries_when_website_added(self):
        ingest(self.db, [item('https://nextplay.so/jobs/1', company='Sierra', platform='NextPlay', logo_url='https://cdn/sierra.png'),
                         item('https://hiring.cafe/job/9', company='Light', platform='HiringCafe')])
        fetch, _ = self.fake({'https://cdn/sierra.png': (PNG, 'image/png')})
        result = logos.refresh(self.db, fetch, lambda s: None)
        self.assertEqual(result['logos_added'], 1)
        files = logo_files(self.db)
        self.assertEqual(len(files), 1)
        self.assertEqual(state(self.db)['logos'], sorted(files))
        fetch, calls = self.fake({})
        logos.refresh(self.db, fetch, lambda s: None)
        self.assertEqual(calls, [])  # saved logo kept, failed company not retried yet
        from workflow import update_company, company_id
        update_company(self.db, dict(id=company_id('Light'), website='https://light.example'))
        fetch, calls = self.fake({'https://light.example/': (b'<title>Light</title><link rel="icon" href="/f.png">', 'text/html'),
                                  'https://light.example/f.png': (PNG, 'image/png')})
        self.assertEqual(logos.refresh(self.db, fetch, lambda s: None)['logos_added'], 1)
        self.assertEqual(len(logo_files(self.db)), 2)

    def test_refuses_non_images(self):
        fetch, _ = self.fake({'https://cdn/x.png': (b'<html>login</html>', 'text/html')})
        with self.assertRaisesRegex(ValueError, 'not an image'):
            logos.find_logo(dict(name='X'), [dict(logo_url='https://cdn/x.png')], fetch, lambda s: None)

    def test_dashboard_serves_only_indexed_logos(self):
        folder = self.path.parent / 'logos'; folder.mkdir()
        (folder / 'abc123.png').write_bytes(PNG); (folder / 'secret.png').write_bytes(PNG)
        (folder / 'index.json').write_text(json.dumps({'abc123': {'file': 'abc123.png'}}), encoding='utf-8')
        self.db.close()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, '-B', str(ROOT / 'recruiting-review-queue' / 'review_queue.py'), '--db', str(self.path), '--serve', '--port', str(port)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        url = f'http://127.0.0.1:{port}'
        try:
            for _ in range(100):
                try:
                    with urlopen(url + '/', timeout=1) as page:
                        self.assertIn("img-src 'self'", page.headers['Content-Security-Policy'])
                    break
                except (URLError, ConnectionError):
                    time.sleep(.05)
            with urlopen(url + '/logo/abc123', timeout=2) as response:
                self.assertEqual((response.read(), response.headers.get_content_type()), (PNG, 'image/png'))
            for bad in ('/logo/secret', '/logo/..%2Findex', '/logo/'):
                with self.assertRaises(HTTPError) as error:
                    urlopen(url + bad, timeout=2)
                self.assertEqual(error.exception.code, 404); error.exception.close()
        finally:
            process.terminate(); process.communicate(timeout=10)
        self.db = connect(self.path)


class Web(unittest.TestCase):
    def test_403_falls_back_to_curl_and_parses_metadata(self):
        out = b'<html>page</html>\n--curl-meta--200\ttext/html; charset=utf-8\thttps://final.example/p'
        with patch('web.urlopen', side_effect=HTTPError('https://x', 403, 'Forbidden', None, None)), \
             patch('web.shutil.which', return_value='curl'), \
             patch('web.subprocess.run', return_value=subprocess.CompletedProcess([], 0, out, b'')) as run:
            body, ctype, final = web.get('https://x', 1000, 'text/html')
        self.assertEqual((body, ctype, final), (b'<html>page</html>', 'text/html', 'https://final.example/p'))
        self.assertNotIn('shell', run.call_args.kwargs)

    def test_bot_check_challenge_is_never_retried_with_curl(self):
        from email.message import Message
        headers = Message(); headers['cf-mitigated'] = 'challenge'
        with patch('web.urlopen', side_effect=HTTPError('https://x', 403, 'Forbidden', headers, None)), \
             patch('web.shutil.which', return_value='curl'), patch('web.subprocess.run') as run:
            with self.assertRaises(HTTPError):
                web.get('https://x')
            run.assert_not_called()

    def test_429_is_not_retried(self):
        with patch('web.urlopen', side_effect=HTTPError('https://x', 429, 'Too Many', None, None)), \
             patch('web.subprocess.run') as run:
            with self.assertRaises(HTTPError):
                web.get('https://x')
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
