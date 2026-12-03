"""Newsletter job sources (newsletters.py, 2026-12-02): AI Operators + Ali Rohde Jobs from their public feeds.
Parsers run on real saved issues (implementation/newsletter-samples/); the run uses a fake feed and fake job pages."""
import json
import sys
import tempfile
import unittest
from email.utils import format_datetime
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from review_queue import connect, ingest, WEIGHTS

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'watchlist')]
import daily_scan
import newsletters

SAMPLES = ROOT / 'implementation' / 'newsletter-samples'
DAY = '2026-12-03'
ISSUE = 'https://aioperators.substack.com/p/vol-041'

AIOP = ('<p>Intro <a href="https://luma.com/x">RSVP</a></p><ol>'
        '<li><p><strong>Norford</strong> (Series A, AI for payments, NY), <a href="https://jobs.ashbyhq.com/norford/1?utm_source=x">Chief of Staff</a> - DM if interested</p></li>'
        '<li><p><strong><span>Orca</span></strong><span> (Seed, Robotics, SF), </span><a href="https://jobs.ashbyhq.com/orca/2"><span>Business Operations</span></a></p></li>'
        '<li><p><strong>Fjord</strong> (Series B, AI for law, London), <a href="https://jobs.ashbyhq.com/fjord/3">Strategy Lead</a></p></li>'
        '<li><p><strong>Gone</strong> (Seed, AI, SF), <a href="https://jobs.ashbyhq.com/gone/4">BizOps</a></p></li>'
        '<li><p><strong>Known</strong> (Series C, Fintech, NY), <a href="https://job-boards.greenhouse.io/known/jobs/5?gh_src=abc">Strategy &amp; Operations</a></p></li>'
        '</ol>')
PAGE = ('<html><head><script type="application/ld+json">{"@type":"JobPosting","title":"x","datePosted":"2026-11-15",'
        '"description":"<p>Own the operating cadence for the CEO.</p>"}</script></head><body>x</body></html>')


def feed(*items):
    entries = ''.join(f'<item><title>{t}</title><link>{link}</link><pubDate>{format_datetime(when)}</pubDate>'
                      f'<content:encoded><![CDATA[{body}]]></content:encoded></item>' for t, link, when, body in items)
    return ('<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/" version="2.0"><channel>'
            + entries + '</channel></rss>').encode()


class Parsers(unittest.TestCase):
    @unittest.skip('Reads private data that is not part of the public demo')
    def test_ai_operators_real_issue(self):
        roles = newsletters.parse_ai_operators((SAMPLES / 'ai-operators-vol-040.html').read_text(encoding='utf-8'))
        self.assertEqual(len(roles), 42, 'the issue title says 42 roles')
        self.assertEqual((roles[1]['company'], roles[1]['role'], roles[1]['location']),
                         ('AgentMail', 'Founding Strategy & Operations Lead', 'SF'))
        self.assertEqual(roles[0]['location'], 'New York, NY')
        self.assertEqual(roles[0]['about'], 'Series F, AI for housing & healthcare, NY')

    def test_ai_operators_older_layout_with_spans(self):
        roles = newsletters.parse_ai_operators(AIOP)
        self.assertEqual([r['company'] for r in roles], ['Norford', 'Orca', 'Fjord', 'Gone', 'Known'], 'event links are not roles')
        self.assertEqual((roles[1]['role'], roles[1]['location']), ('Business Operations', 'SF'))

    @unittest.skip('Reads private data that is not part of the public demo')
    def test_ali_rohde_real_issue_and_variants(self):
        roles = newsletters.parse_ali_rohde((SAMPLES / 'ali-rohde-edition-279.html').read_text(encoding='utf-8'))
        self.assertEqual(len(roles), 53, 'incl. VC lines without "(...)"')
        self.assertEqual((roles[0]['company'], roles[0]['role'], roles[0]['location']), ('Abnormal AI', 'Chief of Staff, CFO', 'Remote'))
        self.assertTrue(roles[0]['about'].startswith('Chief of Staff roles, Cybersecurity'))
        odd = ('<h3>VC roles:</h3><p><a href="https://a.example/1">Investor</a>, Inspired Capital, NYC</p>'
               '<p><a href="https://a.example/2">Head of Growth</a> Varick Agents (AI, Seed), SF</p>')
        self.assertEqual([(r['company'], r['location']) for r in newsletters.parse_ali_rohde(odd)],
                         [('Inspired Capital', 'New York, NY'), ('Varick Agents', 'SF')])


class Run(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'data' / 'q.sqlite3')
        self.pages = []

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def page(self, url):
        self.pages.append(url)
        if '/gone/' in url:
            raise HTTPError(url, 404, 'Not Found', None, None)
        return PAGE

    def run_day(self, day, feeds):
        daily_scan.plan(self.db, day)
        return newsletters.run(self.db, day, fetch_feed=lambda url: feeds.get(url, feed()), fetch_page=self.page, sleep=lambda s: None)

    def job(self, company):
        row = self.db.execute("SELECT * FROM jobs WHERE json_extract(payload,'$.company')=?", (company,)).fetchone()
        return row, json.loads(row['payload'])

    def test_planned_as_automated_every_day(self):
        daily_scan.plan(self.db, DAY)
        steps = dict(self.db.execute("SELECT source,status FROM scan_steps WHERE source IN ('ai-operators','ali-rohde')").fetchall())
        self.assertEqual(steps, {'ai-operators': 'pending', 'ali-rohde': 'pending'})

    def test_new_issue_imported_counting_from_the_issue_day(self):
        # A job another source already has, archived for its age: gets the newsletter link and a fresh 7 days.
        ingest(self.db, [dict(company='Known', role='Strategy & Operations', source_url='https://job-boards.greenhouse.io/known/jobs/5',
                              employer_url='https://job-boards.greenhouse.io/known/jobs/5', platform='Official careers: greenhouse',
                              original_posted_at='2026-11-20', observed_at='2026-11-21T12:00:00+00:00', evidence='feed',
                              recommendation='Needs JD review', ratings=dict.fromkeys(WEIGHTS, None))])
        self.db.execute("UPDATE jobs SET archived_at='2026-11-29T00:00:00+00:00',archive_reason='Aged out: posted 9 days ago, no full AI read'")
        self.db.commit()
        when = datetime(2026, 12, 2, 16, 34, tzinfo=timezone.utc)
        old = datetime(2026, 11, 12, 16, 0, tzinfo=timezone.utc)
        counts = self.run_day(DAY, {newsletters.SOURCES['ai-operators']['feed']: feed(
            ('Vol. 041', ISSUE, when, AIOP), ('Vol. 040', 'https://aioperators.substack.com/p/vol-040', old, AIOP.replace('Norford', 'OldCo')))})
        self.assertEqual((counts['newsletter_imported'], counts['newsletter_already_known'], counts['newsletter_non_us'], counts['newsletter_revived']),
                         (2, 1, 1, 1))
        self.assertIn('1 links already closed', counts['ai-operators'])
        self.assertIn('no new issue', counts['ali-rohde'])
        row, p = self.job('Norford')
        self.assertEqual((p['review_from'], p['original_posted_at'], p['location']), ('2026-12-02', '2026-11-15', 'New York, NY'))
        self.assertEqual(p['employer_url'], 'https://jobs.ashbyhq.com/norford/1', 'tracking parameters dropped')
        self.assertIn('Own the operating cadence', p['description'])
        self.assertIn('Vol. 041', p['evidence'])
        self.assertIsNone(self.db.execute("SELECT 1 FROM jobs WHERE json_extract(payload,'$.company') IN ('Gone','Fjord','OldCo')").fetchone(),
                          'closed link, non-US role and the 3-week-old issue are left out')
        row, p = self.job('Known')
        self.assertEqual((row['archived_at'], p['review_from'], p['platform']), (None, '2026-12-02', 'Official careers: greenhouse'))
        self.assertTrue(self.db.execute("SELECT 1 FROM sources WHERE job_id=? AND platform='AI Operators newsletter'", (row['id'],)).fetchone())
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 3, 'no copy of the known job')
        self.assertEqual(self.db.execute('SELECT issue_id FROM processed_issues').fetchall()[0][0], ISSUE)
        self.assertTrue(list((Path(self.temp.name) / 'data' / 'runs' / DAY / 'newsletters').glob('ai-operators-*.html')), 'evidence saved')
        # Same day again: done. Next day: the issue was processed, nothing is read twice.
        self.assertEqual(self.run_day(DAY, {})['ai-operators'], 'already done today')
        opened = len(self.pages)
        again = self.run_day('2026-12-04', {newsletters.SOURCES['ai-operators']['feed']: feed(('Vol. 041', ISSUE, when, AIOP))})
        self.assertIn('no new issue', again['ai-operators'])
        self.assertEqual(len(self.pages), opened)

    def test_acted_on_job_is_left_alone(self):
        ingest(self.db, [dict(company='Norford', role='Chief of Staff', source_url='https://jobs.ashbyhq.com/norford/1',
                              employer_url='https://jobs.ashbyhq.com/norford/1', platform='NextPlay', original_posted_at='2026-11-20',
                              observed_at='2026-11-21T12:00:00+00:00', evidence='np', recommendation='Needs JD review',
                              ratings=dict.fromkeys(WEIGHTS, None))])
        self.db.execute("UPDATE jobs SET status='skipped'"); self.db.commit()
        self.run_day(DAY, {newsletters.SOURCES['ai-operators']['feed']: feed(('Vol. 041', ISSUE, datetime(2026, 12, 2, 16, tzinfo=timezone.utc), AIOP))})
        row, p = self.job('Norford')
        self.assertEqual((row['status'], p.get('review_from')), ('skipped', None))

    def test_unparseable_issue_is_not_marked_processed(self):
        counts = self.run_day(DAY, {newsletters.SOURCES['ali-rohde']['feed']: feed(
            ('Edition 280', 'https://alirohdejobs.substack.com/p/edition-280', datetime(2026, 12, 2, 16, tzinfo=timezone.utc), '<p>No jobs this week</p>'))})
        self.assertIn('no roles found', counts['ali-rohde'])
        self.assertIsNone(self.db.execute('SELECT 1 FROM processed_issues').fetchone())

    def test_feed_failure_does_not_stop_the_other_newsletter(self):
        def broken(url):
            if 'aioperators' in url:
                raise OSError('timed out')
            return feed()
        daily_scan.plan(self.db, DAY)
        counts = newsletters.run(self.db, DAY, fetch_feed=broken, fetch_page=self.page, sleep=lambda s: None)
        self.assertTrue(counts['ai-operators'].startswith('failed'))
        self.assertIn('no new issue', counts['ali-rohde'])
        self.assertEqual(self.db.execute("SELECT status FROM scan_steps WHERE source='ai-operators'").fetchone()[0], 'failed')


if __name__ == '__main__':
    unittest.main()
