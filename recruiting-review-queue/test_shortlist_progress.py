"""Fixed daily shortlist batch in two sections (shortlist_batch, "Load more") and the progress strip counts. Temp DBs only."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review_queue import connect, ingest, WEIGHTS
from workflow import (ensure_shortlist, load_more_shortlist, shortlist_state, progress_counts, review,
                      _shortlist_size, _load_more_size, state)
from test_screening import job

DAY = '2026-12-01'


def ids(s, section='other'):
    return s['sections'][section]['job_ids']


def avail(s, section='other'):
    return s['sections'][section]['available']


def at(stamp):
    """Freeze workflow.now() (the click time saved in review_history)."""
    return mock.patch('workflow.now', return_value=stamp)


class Batch(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        self.ids = self.add(range(100), posted='2026-11-29')   # 100 eligible, fit 90.0 .. 40.5 (job 0 best)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def add(self, numbers, posted='2026-11-29', **kw):
        found = []
        for n in numbers:
            fields = dict(dict(original_posted_at=posted, evidence_level='AI screened: full JD', recommendation='Good match: test',
                               ratings={**dict.fromkeys(WEIGHTS), 'alignment': 4}), **kw)
            ingest(self.db, [job(n, **fields)])
            ident = self.db.execute("SELECT id FROM jobs WHERE json_extract(payload,'$.company')=?", (f'Co{n}',)).fetchone()[0]
            self.db.execute("UPDATE jobs SET payload=json_set(payload,'$.screening.points',?,'$.screening.assessed_weight',100) WHERE id=?",
                            (90 - n * 0.5, ident))
            found.append(ident)
        self.db.commit()
        return found

    def watch(self, *numbers):
        self.db.executemany('UPDATE companies SET active=1 WHERE name=?', [(f'Co{n}',) for n in numbers]); self.db.commit()

    def status(self, ident):
        return self.db.execute('SELECT status FROM jobs WHERE id=?', (ident,)).fetchone()[0]

    def test_settings(self):
        self.assertEqual((_shortlist_size(), _load_more_size()), (60, 30))

    def test_first_load_locks_60_and_second_load_reuses_them(self):
        first = ensure_shortlist(self.db, DAY)
        self.assertTrue(first['created'])
        self.assertEqual(ids(first), self.ids[:60])                  # best fit first
        self.assertEqual(avail(first), 40)
        self.add(range(200, 203))                                   # a mid-day scan finds roles, one rated best of all
        self.db.execute("UPDATE jobs SET payload=json_set(payload,'$.screening.points',99) WHERE json_extract(payload,'$.company')='Co200'")
        self.db.commit()
        again = ensure_shortlist(self.db, DAY)                       # second load / other device
        self.assertEqual(ids(again), ids(first))
        self.assertEqual(avail(again), 43)                           # the new ones wait for "Load more"

    def test_restart_reuses_batch(self):
        ensure_shortlist(self.db, DAY)
        self.db.close(); self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        self.assertEqual(ids(ensure_shortlist(self.db, DAY)), self.ids[:60])

    def test_clearing_doesnt_refill_and_undo_comes_back(self):
        ensure_shortlist(self.db, DAY)
        review(self.db, self.ids[0], 'skipped', '', action='skip', skip_reason='timing')
        review(self.db, self.ids[1], 'saved', '', action='save')
        s = ensure_shortlist(self.db, DAY)
        self.assertEqual(len(ids(s)), 60)                            # membership is fixed; nothing replaces them
        self.assertNotIn(self.ids[60], ids(s))
        self.assertEqual(len([j for j in ids(s) if self.status(j) == 'new']), 58)
        review(self.db, self.ids[0], 'new', '', skip_reason='')      # Undo skip
        left = [j for j in ids(shortlist_state(self.db, DAY)) if self.status(j) == 'new']
        self.assertIn(self.ids[0], left)
        self.assertEqual(len(left), 59)

    def test_load_more_adds_next_30_then_the_rest_then_nothing(self):
        ensure_shortlist(self.db, DAY)
        review(self.db, self.ids[70], 'skipped', '', action='skip', skip_reason='too_senior')   # not eligible any more
        more = load_more_shortlist(self.db, day=DAY)
        self.assertEqual(more['added'], 30)
        self.assertEqual(ids(more)[60:], self.ids[60:70] + self.ids[71:91])
        self.assertEqual(avail(more), 9)
        last = load_more_shortlist(self.db, day=DAY)
        self.assertEqual((last['added'], avail(last)), (9, 0))
        self.assertEqual(len(set(ids(last))), 99)                    # no job twice
        self.assertEqual(load_more_shortlist(self.db, day=DAY)['added'], 0)
        rounds = dict(self.db.execute('SELECT round,COUNT(*) FROM shortlist_batch WHERE day=? GROUP BY round', (DAY,)).fetchall())
        self.assertEqual(rounds, {0: 60, 1: 30, 2: 9})

    def test_watchlist_section_holds_every_watchlist_role_and_other_still_gets_60(self):
        self.watch(0, 3, 75, 99)                                     # the user's watchlist companies (any source)
        s = ensure_shortlist(self.db, DAY)
        self.assertEqual(ids(s, 'watchlist'), [self.ids[n] for n in (0, 3, 75, 99)])   # all of them, best fit first
        self.assertEqual(ids(s), [i for n, i in enumerate(self.ids) if n not in (0, 3, 75, 99)][:60])
        self.assertFalse(set(ids(s, 'watchlist')) & set(ids(s)))     # one job, one section
        self.assertEqual((avail(s, 'watchlist'), avail(s)), (0, 36))
        review(self.db, self.ids[3], 'skipped', '', action='skip', skip_reason='too_senior')
        self.assertEqual(len(ids(ensure_shortlist(self.db, DAY), 'watchlist')), 4)     # no refill
        new = self.add([500])                                        # mid-day scan: a new role at a watched company
        self.watch(500)
        self.assertEqual(avail(shortlist_state(self.db, DAY), 'watchlist'), 1)
        more = load_more_shortlist(self.db, 'watchlist', DAY)
        self.assertEqual((more['added'], ids(more, 'watchlist')[-1]), (1, new[0]))
        self.watch(10)                                               # watched after it was locked in 'other': stays there
        self.assertIn(self.ids[10], ids(shortlist_state(self.db, DAY)))
        with self.assertRaises(ValueError):
            load_more_shortlist(self.db, 'nope', DAY)

    def test_new_day_new_batch_and_ageing_out_keeps_today(self):
        ensure_shortlist(self.db, DAY)
        # 2026-12-07: everything posted 2026-11-29 is now 8 days old -> stays in 12-01's batch, not picked for 12-07
        fresh = self.add(range(300, 305), posted='2026-12-06')
        later = ensure_shortlist(self.db, '2026-12-07')
        self.assertEqual(set(ids(later)), set(fresh))
        self.assertEqual(len(ids(shortlist_state(self.db, DAY))), 60)   # old days' rows are kept

    def test_ineligible_jobs_left_out(self):
        bad = self.add([400], recommendation='Deprioritize: weak')
        bad += self.add([401], description='We do not sponsor visas for this role. ' * 3)
        bad += self.add([402], posted='2026-11-20')
        bad += self.add([403], evidence_level='official feed; unassessed')
        s = ensure_shortlist(self.db, DAY)
        self.assertFalse(set(bad) & set(ids(s)))
        self.assertEqual(avail(s), 40)

    def test_empty_first_batch_is_still_created_once(self):
        self.db.execute("UPDATE jobs SET status='skipped'"); self.db.commit()
        s = ensure_shortlist(self.db, DAY)
        self.assertTrue(s['created']); self.assertEqual(ids(s), [])
        self.db.execute("UPDATE jobs SET status='new' WHERE id=?", (self.ids[0],)); self.db.commit()
        self.assertEqual(ids(ensure_shortlist(self.db, DAY)), [])    # a restart doesn't make a new batch
        self.assertEqual(ids(load_more_shortlist(self.db, day=DAY)), [self.ids[0]])

    def test_state_is_read_only(self):
        self.assertFalse(state(self.db)['shortlist']['created'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM shortlist_days').fetchone()[0], 0)


class Progress(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        ingest(self.db, [job(n) for n in range(10)])
        self.ids = [r[0] for r in self.db.execute("SELECT id FROM jobs ORDER BY json_extract(payload,'$.company')")]

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def test_undone_skip_and_save_then_apply_count_once(self):
        a, b, c, d, e = self.ids[:5]
        with at('2026-12-01T15:00:00+00:00'):
            review(self.db, a, 'skipped', '', action='skip', skip_reason='timing')
            review(self.db, a, 'new', '', skip_reason='')                         # undone: not counted
            review(self.db, b, 'saved', '', action='save')
            review(self.db, b, 'applied', '', confirmed_submission=True, happened_on='2026-12-01')   # counts once, as applied
            review(self.db, c, 'skipped', '', action='skip', skip_reason='timing: Foxfield limit')
            review(self.db, d, 'new', '', action='network')                         # "To network" isn't tracked
            review(self.db, e, 'saved', '', action='save')
        today = progress_counts(self.db, '2026-12-01')['today']
        self.assertEqual(today, dict(applied=1, skipped=1, timing=1, saved=1, reviewed=3))

    def test_backdated_application_counts_on_click_day(self):
        with at('2026-12-01T15:00:00+00:00'):
            review(self.db, self.ids[0], 'applied', '', confirmed_submission=True, happened_on='2026-11-20')
        self.assertEqual(progress_counts(self.db, '2026-12-01')['today']['applied'], 1)
        self.assertEqual(progress_counts(self.db, '2026-11-20')['today']['applied'], 0)

    def test_week_and_month_boundaries_in_eastern_time(self):
        clicks = [('2026-11-30T04:30:00+00:00', 0),   # Sun 29 Nov 11:30 pm ET: last week, November
                  ('2026-11-30T05:30:00+00:00', 1),   # Mon 30 Nov 0:30 am ET: this week, November
                  ('2026-12-01T04:59:00+00:00', 2),   # Mon 30 Nov 11:59 pm ET: this week, November
                  ('2026-12-01T05:00:00+00:00', 3),   # Tue 1 Dec 0:00 ET: this week, December, today
                  ('2026-12-02T03:00:00+00:00', 4)]   # Tue 1 Dec 10 pm ET (UTC already 2 Dec): today
        for stamp, n in clicks:
            with at(stamp):
                review(self.db, self.ids[n], 'skipped', '', action='skip', skip_reason='too_senior')
        p = progress_counts(self.db, '2026-12-01')
        self.assertEqual((p['today']['skipped'], p['week']['skipped'], p['month']['skipped'], p['total']['skipped']), (2, 4, 2, 5))
        self.assertEqual(p['month_name'], 'December')
        self.assertEqual(p['since'], '2026-11-29')
        nov = progress_counts(self.db, '2026-11-30')
        self.assertEqual((nov['today']['skipped'], nov['week']['skipped'], nov['month']['skipped']), (2, 2, 3))

    def test_counts_per_period_use_latest_status_in_that_period(self):
        with at('2026-11-30T15:00:00+00:00'):
            review(self.db, self.ids[0], 'saved', '', action='save')                # Mon: saved
        with at('2026-12-01T15:00:00+00:00'):
            review(self.db, self.ids[0], 'applied', '', confirmed_submission=True, happened_on='2026-12-01')
        p = progress_counts(self.db, '2026-12-01')
        self.assertEqual((p['week']['applied'], p['week']['saved'], p['week']['reviewed']), (1, 0, 1))
        self.assertEqual(progress_counts(self.db, '2026-11-30')['today']['saved'], 1)


if __name__ == '__main__':
    unittest.main()
