"""Coverage changes of 2026-12-01: the HiringCafe card check replaces the title-phrase rule, details are read fits
first, the waiting queue counts from first seen, and multi-city locations are judged place by place. No network,
fake card check (no Claude)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, records

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'watchlist')]
import daily_scan
import hiringcafe
import screening
from test_hiringcafe_connector import CONFIG, FakeConnector, SEARCH_TEXT
from watchlist_check import region, us_location

# "Program Lead" contains none of the title phrases: before 2026-12-01 it was never read (BofA Program Lead was lost so).
PROGRAM_LEAD = SEARCH_TEXT.replace('[Chief of Staff]', '[Program Lead]').replace('chief-of-staff-lynx', 'program-lead-lynx')


class Cards(FakeConnector):
    def call(self, tool, arguments):
        reply = super().call(tool, arguments)
        if tool == 'search_jobs':
            reply['content'][0]['text'] = PROGRAM_LEAD.replace('TOTAL', str(self.total))
        return reply


class Triage:
    """Fake card check: verdict by title."""
    def __init__(self, verdicts, fail=None):
        self.verdicts, self.fail, self.seen = verdicts, fail, []

    def __call__(self, cards):
        if self.fail:
            raise self.fail
        self.seen += [c['title'] for c in cards]
        return {i: self.verdicts.get(c['title'], 'possible') for i, c in enumerate(cards)}, dict(sent=len(cards), cost_usd=0.01, errors=[])


class CardCheck(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'data' / 'q.sqlite3')
        daily_scan.plan(self.db, '2026-11-25')
        self.config = Path(self.temp.name) / 'searches.json'
        self.config.write_text(json.dumps(CONFIG), encoding='utf-8')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def run_step(self, day, fake, **kw):
        return hiringcafe.run_connector(self.db, day, fake, searches_path=self.config, **kw)

    def roles(self):
        return {j['role'] for j in records(self.db) if j['platform'] == 'HiringCafe'}

    def test_card_check_replaces_the_title_rule_and_fits_are_read_first(self):
        triage = Triage({'Program Lead': 'fit', 'Strategy and Operations Lead': 'possible', 'Registered Nurse': 'drop'})
        fake = Cards()
        result = self.run_step('2026-11-25', fake, triage=triage, limit=1)
        self.assertEqual(sorted(triage.seen), ['Program Lead', 'Registered Nurse', 'Strategy and Operations Lead'])
        self.assertEqual((result['hiringcafe_card_fit'], result['hiringcafe_card_possible'], result['hiringcafe_card_dropped']), (1, 1, 1))
        details = [a['job_id'] for t, a in fake.calls if t == 'get_job_details']
        self.assertEqual(details, ['ccc333'], 'the fit is read first')
        self.assertEqual(result['hiringcafe_waiting'], 1, 'the possible waits; the drop is never read')
        # Next day: verdicts are kept, so no card is checked twice; the waiting possible is read.
        daily_scan.plan(self.db, '2026-11-26')
        again = Triage({})
        self.run_step('2026-11-26', Cards(total=0), triage=again)
        self.assertEqual(again.seen, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM feed_postings WHERE source='hiringcafe-cards'").fetchone()[0], 3)

    def test_without_the_card_check_the_title_rule_still_applies(self):
        self.run_step('2026-11-25', Cards())
        self.assertNotIn('Program Lead', self.roles())

    def test_card_check_down_falls_back_to_titles_and_keeps_the_rest_waiting(self):
        result = self.run_step('2026-11-25', Cards(), triage=Triage({}, fail=screening.UsageLimited('limit')))
        self.assertIn('limit', result['hiringcafe_card_error'])
        waiting = {json.loads(r[0])['title'] for r in self.db.execute("SELECT fingerprint FROM feed_postings WHERE source='hiringcafe-waiting'")}
        self.assertEqual(waiting, {'Program Lead', 'Registered Nurse'}, 'checked on the next run instead of lost')
        self.assertIn('Strategy and Operations Lead', [j['role'] for j in records(self.db)])

    def test_waiting_jobs_keep_their_place_from_first_seen(self):
        self.run_step('2026-11-25', Cards(), triage=Triage({}), limit=0)    # found while fresh, nothing read
        daily_scan.plan(self.db, '2026-12-01')                               # posted 11-23/24: 7+ days old now
        result = self.run_step('2026-12-01', Cards(total=0), triage=Triage({}))
        self.assertEqual(result['hiringcafe_imported'], 3)
        job = [j for j in records(self.db) if 'program-lead' in j['source_url']][0]   # fake details share one title
        self.assertEqual(job['review_from'], '2026-11-25', 'the date rules count from the day we found it')
        import screening as s
        self.assertIn(job['id'], [i for i, _ in s.due_jobs(self.db, '2026-12-01', 7)])

    def test_capped_semantic_calls_split_finance_first_without_losing_any_industry(self):
        args = dict(search='chief of staff')
        changes = hiringcafe.split_options('industries', None, args)
        self.assertEqual(changes[0], {'industries': ['Financial Technology']})
        listed = [x for c in changes[:-1] for x in c['industries']]
        self.assertEqual(changes[-1], {'exclude_industries': listed})
        self.assertEqual(hiringcafe.split_options('industries', None, dict(industries=['Banking', 'Insurance'])),
                         [{'industries': ['Banking']}, {'industries': ['Insurance']}])

    def test_card_triage_batches_and_reads_answers(self):
        cards = [dict(title=f'Role {n}', company='Co', location='New York') for n in range(5)]
        calls = []

        def fake(system, prompt, schema, model, effort):
            calls.append(model)
            sent = json.loads(prompt.split('\n', 1)[1])
            return {'jobs': [{'id': c['id'], 'v': 'drop' if c['title'] == 'Role 3' else 'fit'} for c in sent]}, 0.002

        cfg = Path(self.temp.name) / 'screening.json'
        cfg.write_text(json.dumps({'card_check': {'batch': 2}, 'parallel': 1}), encoding='utf-8')
        verdicts, stats = screening.card_triage(cards, call=fake, config_path=cfg)
        self.assertEqual(verdicts, {0: 'fit', 1: 'fit', 2: 'fit', 3: 'drop', 4: 'fit'})
        self.assertEqual((len(calls), set(calls), stats['sent'], stats['cost_usd']), (3, {'haiku'}, 5, 0.006))


class Locations(unittest.TestCase):
    def test_multi_city_jobs_are_judged_place_by_place(self):
        for loc in ('Eagan or Frisco or Ann Arbor or Toronto', 'Rochester or Buffalo or Warsaw', 'New York City or London'):
            self.assertEqual(region(loc), 'US', loc)
            self.assertIsNot(us_location(loc), False, loc)
        for loc in ('London or Toronto', 'Toronto, Ontario, Canada', 'Berlin, Germany'):
            self.assertEqual(region(loc), 'International', loc)
        self.assertTrue(us_location('New York City, New York, United States'))


if __name__ == '__main__':
    unittest.main()
