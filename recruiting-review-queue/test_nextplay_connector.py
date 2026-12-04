"""NextPlay connector discovery (2026-12-04): headless Claude Code calls are faked as stream-json events (no network,
no Claude). Checks: approved filters only, paging, incremental addedAfter, job pages still read, fallback to the
public pages when the connector can't be used."""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from review_queue import connect, records

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import nextplay_connector as nc
import nextplay_scan as np
from test_nextplay import A, E, fake_site

CONFIG = dict(common=dict(locations=['United States'], sort='added_desc', limit=20),
              searches=[dict(name='Strategy & ops', filters=dict(titleIncludes=['strategy']))])
NOW = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 4)


def job(job_id, title, company, places=('New York',), remote=False, published='2026-12-02T10:00:00Z'):
    return dict(id=job_id, title=title, company=company, locations=list(places), remote=remote, publishedAt=published,
                addedAt='2026-12-03T10:00:00Z', url=f'https://nextplay.so/jobs/{job_id}?utm_source=mcp')


class FakeClaude:
    """Answers like `claude -p --output-format stream-json`: init event, then one tool_use + tool_result per page."""
    def __init__(self, pages, status='connected', change_args=None):
        self.pages, self.status, self.change_args, self.prompts = pages, status, change_args, []

    def __call__(self, prompt, model='haiku'):
        self.prompts.append(prompt)
        args = json.loads(prompt.split('these arguments: ', 1)[1].split('. First with offset', 1)[0])
        events = [dict(type='system', subtype='init', mcp_servers=[dict(name='nextplay', status=self.status)])]
        if self.status != 'connected':
            return events
        for n, items in enumerate(self.pages):
            given = dict(args, offset=20 * n, **(self.change_args or {}))
            events.append(dict(type='assistant', message=dict(content=[dict(type='tool_use', id=f't{n}', name=nc.TOOL, input=given)])))
            page = dict(items=items, nextOffset=None if len(items) < 20 else 20 * (n + 1), discoveryBudget=dict(limit=2000, remaining=1900))
            events.append(dict(type='user', message=dict(content=[dict(type='tool_result', tool_use_id=f't{n}', content=[dict(type='text', text=json.dumps(page))])])))
        events.append(dict(type='result', total_cost_usd=0.01, is_error=False))
        return events


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_found_jobs_are_read_from_their_job_pages_and_imported(self):
        fake = FakeClaude([[job(A, 'Strategy & Operations Manager - Brokerage', 'Savvy Wealth', ('Remote - US',)),
                            job(E, 'Founding Strategy & Operations Lead', 'AgentMail', ('San Francisco',)),
                            job('66666666-6666-6666-6666-666666666666', 'Strategy Lead', 'Euro Co', ('Berlin, Germany',))]])
        fetch, calls = fake_site()
        scanner = lambda seen: nc.scan(seen, self.db, run=fake, config=CONFIG, today=TODAY,
                                       page_scan=lambda s, **kw: np.scan(s, fetch, sleep=lambda _: None, **kw))
        result = daily_scan.run(self.db, '2026-12-04', lambda _: {'jobs': []}, nextplay=scanner)
        self.assertEqual((result['nextplay'], result['nextplay_via'], result['nextplay_created']), ('complete', 'connector', 1))
        self.assertFalse([u for u in calls if '/jobs/role/' in u or '/jobs/in/' in u], 'no listing pages when the connector answers')
        self.assertEqual(sorted(u.rsplit('/', 1)[-1] for u in calls), sorted([A, E]), 'Berlin left out before any page read')
        self.assertIn('"addedAfter": "', fake.prompts[0])
        jobs = {j['company']: j for j in records(self.db)}
        self.assertIn('NextPlay connector search (Strategy & ops)', jobs['Savvy Wealth']['evidence'])
        self.assertEqual(jobs['Savvy Wealth']['employer_url'], 'https://jobs.ashbyhq.com/savvy/abc', 'official link from the job page')
        detail = json.loads(self.db.execute("SELECT detail FROM scan_steps WHERE source='nextplay-website'").fetchone()[0])
        self.assertEqual((detail['via'], detail['connector_found'], detail['connector_slots_left']), ('connector', 3, 1900))
        self.assertEqual(detail['left_out_older_than_7_days'], 1, 'AgentMail page says posted 11-20: the usual 7-day rule')
        # next run asks only for jobs added since this run (minus a day of overlap)
        self.assertEqual(nc.since(self.db), (datetime.fromisoformat(detail['searched_at']) - nc.OVERLAP).isoformat(timespec='seconds'))

    def test_first_run_looks_back_seven_days(self):
        self.assertEqual(nc.since(self.db, NOW), '2026-11-27')

    def test_a_backlog_keeps_the_search_window_open(self):
        daily_scan.plan(self.db, '2026-12-03')

        def step(day, **detail):
            self.db.execute("INSERT OR REPLACE INTO scan_steps(day,source,status,updated_at,detail) VALUES(?,?,?,?,?)",
                            (day, 'nextplay-website', 'complete', day, json.dumps(dict(via='connector', **detail))))
        step('2026-12-03', searched_at='2026-12-03T13:00:00+00:00', added_after='2026-11-29', deferred=48)
        self.assertEqual(nc.since(self.db, NOW), '2026-11-29', 'deferred jobs are asked for again')
        step('2026-12-03', searched_at='2026-12-03T13:00:00+00:00', added_after='2026-11-20', deferred=5)
        self.assertEqual(nc.since(self.db, NOW), '2026-11-27', 'never more than 7 days back')
        step('2026-12-03', searched_at='2026-12-03T13:00:00+00:00', added_after='2026-11-29', deferred=0)
        self.assertEqual(nc.since(self.db, NOW), '2026-12-02T13:00:00+00:00')

    def test_all_pages_are_read(self):
        page1 = [job(f'{n:08d}-0000-0000-0000-000000000000', f'Strategy Lead {n}', f'Co{n}') for n in range(20)]
        page2 = [job('99999999-0000-0000-0000-000000000000', 'Strategy Lead X', 'CoX')]
        listing, found_on, stats = nc.discover(self.db, run=FakeClaude([page1, page2]), config=CONFIG, today=TODAY, now=NOW)
        self.assertEqual((len(listing), stats['connector_searches']['Strategy & ops']['pages']), (21, 2))
        self.assertEqual(listing['99999999-0000-0000-0000-000000000000']['age_days'], 2)

    def test_a_call_with_other_filters_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'unexpected connector call'):
            nc.discover(self.db, run=FakeClaude([[job(A, 'x', 'y')]], change_args=dict(titleIncludes=['anything'])), config=CONFIG, today=TODAY)

    def test_not_signed_in_falls_back_to_the_public_pages(self):
        fetch, calls = fake_site()
        result = nc.scan({}, self.db, run=FakeClaude([], status='needs-auth'), config=CONFIG, today=TODAY,
                         page_scan=lambda s, **kw: np.scan(s, fetch, sleep=lambda _: None, **kw))
        self.assertEqual(result['stats']['via'], 'public pages')
        self.assertIn('not signed in', result['stats']['connector_problem'])
        self.assertTrue([u for u in calls if '/jobs/role/' in u], 'listing pages read instead')
        self.assertTrue(result['items'])

    def test_remote_and_locations_make_the_place(self):
        self.assertEqual(nc.location(dict(locations=['United States'], remote=True)), 'United States (Remote)')
        self.assertEqual(nc.location(dict(locations=[], remote=True)), 'Remote')


if __name__ == '__main__':
    unittest.main()
