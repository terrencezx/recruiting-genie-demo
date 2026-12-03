"""'Add to watchlist' on a job card (2026-11-30). Temp DBs only; feeds are stubbed (no network)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest
from workflow import add_to_watchlist, ats_candidates, companies, company_id, update_company, setup_feed, setup_missing_feeds
from test_screening import job

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hiringcafe


class WatchlistButton(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        ingest(self.db, [job(1), job(2, source_url='https://hiring.cafe/job/abc', platform='HiringCafe')])
        self.ids = {json.loads(r[1])['company']: r[0] for r in self.db.execute('SELECT id,payload FROM jobs')}
        self.fetched = []

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def company(self, name):
        return next(c for c in companies(self.db) if c['id'] == company_id(name))

    def feed(self, url):
        self.fetched.append(url)
        if 'co1' in url:
            return {'jobs': []}
        raise OSError('404')

    def test_feed_found_from_job_link(self):
        message = add_to_watchlist(self.db, self.ids['Co1'], fetch=self.feed)
        self.assertIn('Greenhouse job feed', message)
        c = self.company('Co1')
        self.assertEqual((c['active'], c['provider'], c['slug']), (1, 'greenhouse', 'co1'))
        self.assertEqual(c['watchlist_approval']['by'], 'the user')
        self.assertIn('Add to watchlist', c['watchlist_approval']['basis'])
        self.assertEqual(add_to_watchlist(self.db, self.ids['Co1'], fetch=self.feed), 'Co1 is already on your watchlist.')

    def test_no_feed_falls_back_to_hiringcafe_search(self):
        message = add_to_watchlist(self.db, self.ids['Co2'], fetch=self.feed)
        self.assertIn('searches HiringCafe for "Co2"', message)
        c = self.company('Co2')
        self.assertEqual((c['active'], c['hiringcafe_name']), (1, 'Co2'))
        searches = hiringcafe.added_company_searches(self.db, [])
        self.assertEqual([(s['source'], s['args']) for s in searches], [('company:' + c['id'], {'company_names': ['Co2']})])
        self.assertEqual(hiringcafe.added_company_searches(self.db, searches), [], 'already covered by the searches file')
        # turned off again under Company Watchlist -> no longer searched
        update_company(self.db, {'id': c['id'], 'active': False}, allow_watchlist_change=True, approval_evidence='test')
        self.assertEqual(hiringcafe.added_company_searches(self.db, []), [])

    def test_link_patterns(self):
        self.assertEqual(ats_candidates(['https://job-boards.greenhouse.io/ivyford/jobs/5041141101', None,
                                         'https://jobs.ashbyhq.com/Rookvale%20AI/abc', 'https://jobs.lever.co/zip/123/apply',
                                         'https://boards.greenhouse.io/ivyford/jobs/5041141101?gh_src=x', 'https://hiring.cafe/job/1']),
                         [('greenhouse', 'ivyford'), ('ashby', 'Rookvale AI'), ('lever', 'zip')])

    def test_unknown_job_or_company_refused(self):
        with self.assertRaises(ValueError):
            add_to_watchlist(self.db, 'nope', fetch=self.feed)
        self.assertEqual(sum(c['active'] for c in companies(self.db)), 0)

    def test_switch_on_and_launcher_set_up_checking(self):
        for name in ('Co1', 'Co2', 'Cindermere'):
            update_company(self.db, {'name': name})
        update_company(self.db, {'id': company_id('Co1'), 'active': True}, allow_watchlist_change=True, approval_evidence='test')
        self.assertIn('Greenhouse job feed', setup_feed(self.db, company_id('Co1'), fetch=self.feed))
        self.assertEqual((self.company('Co1')['provider'], self.company('Co1')['slug']), ('greenhouse', 'co1'))
        for name in ('Co2', 'Cindermere'):
            update_company(self.db, {'id': company_id(name), 'active': True}, allow_watchlist_change=True, approval_evidence='test')
        self.assertEqual(setup_missing_feeds(self.db, fetch=self.feed), ['Co2'], 'Cindermere is manual_only')
        self.assertEqual(self.company('Co2')['hiringcafe_name'], 'Co2')
        self.assertNotIn('hiringcafe_name', self.company('Cindermere'))
        self.assertEqual(setup_missing_feeds(self.db, fetch=self.feed), [], 'nothing left to set up')


if __name__ == '__main__':
    unittest.main()
