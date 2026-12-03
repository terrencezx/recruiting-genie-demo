"""7-day gate for new postings (all sources) and Greenhouse placeholder locations."""
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, posted_too_long_ago, fresh_or_known
from test_review_queue import item

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'watchlist'))
from watchlist_check import normalize


class SevenDayGate(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_only_known_old_dates_are_too_old(self):
        self.assertFalse(posted_too_long_ago(dict(original_posted_at='2026-11-19'), '2026-11-26'))  # exactly 7 days
        self.assertTrue(posted_too_long_ago(dict(original_posted_at='2026-11-18T09:00:00Z'), '2026-11-26'))
        self.assertFalse(posted_too_long_ago(dict(original_posted_at=None), '2026-11-26'))  # unknown stays in

    def test_new_old_postings_are_left_out_but_known_ones_still_update(self):
        known = item('https://boards.greenhouse.io/acme/jobs/1', original_posted_at='2026-10-01')
        ingest(self.db, [known])
        fresh = item('https://boards.greenhouse.io/acme/jobs/2', original_posted_at='2026-11-25')
        stale = item('https://boards.greenhouse.io/acme/jobs/3', original_posted_at='2026-10-01')
        keep, dropped = fresh_or_known(self.db, [known, fresh, stale], '2026-11-26')
        self.assertEqual(([i['source_url'] for i in keep], dropped),
                         (['https://boards.greenhouse.io/acme/jobs/1', 'https://boards.greenhouse.io/acme/jobs/2'], 1))


class GreenhouseLocation(unittest.TestCase):
    def test_placeholder_location_falls_back_to_offices(self):
        data = dict(jobs=[dict(title='Staff PM', absolute_url='https://stripe.com/jobs/search?gh_jid=1', location=dict(name='LOCATION'),
                               offices=[dict(name='US')]),
                          dict(title='SA, UK', absolute_url='https://stripe.com/jobs/search?gh_jid=2', location=dict(name='N/A'),
                               offices=[dict(name='London')]),
                          dict(title='Ops', absolute_url='https://x/3', location=dict(name='New York, NY'), offices=[dict(name='NYC')])])
        self.assertEqual([j['location'] for j in normalize('greenhouse', data)], ['US', 'London', 'New York, NY'])


if __name__ == '__main__':
    unittest.main()
