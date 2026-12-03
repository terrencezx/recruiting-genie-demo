"""Company name variants (watchlist/company-aliases.json, 2026-11-30). Temp DBs only."""
import json
import tempfile
import unittest
from pathlib import Path

import workflow
from review_queue import connect, ingest, records
from workflow import apply_company_aliases, canonical_company, company_id, companies, update_company
from test_screening import job


class CompanyAliases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'q.sqlite3')
        self.saved = workflow._aliases

    def tearDown(self):
        workflow._aliases = self.saved
        self.db.close(); self.temp.cleanup()

    @unittest.skip('Reads private data that is not part of the public demo')
    def test_real_alias_file(self):
        workflow._aliases = None
        self.assertEqual(canonical_company(' j.p. morgan '), 'Quarrystead')
        self.assertEqual(canonical_company('JPMorgan'), 'Quarrystead')
        self.assertEqual(company_id('Chase'), company_id('Quarrystead'))
        self.assertEqual(canonical_company('Morgan Stanley'), 'Morgan Stanley')
        self.assertEqual(canonical_company('Latent Labs'), 'Latent Labs')

    def test_existing_jobs_move_and_new_ones_arrive_under_the_main_name(self):
        workflow._aliases = {}                     # before the alias existed
        ingest(self.db, [job(1, company='JPMorgan'), job(2, company='Quarrystead'), job(3, company='Watched Alias')])
        update_company(self.db, {'id': company_id('Watched Alias'), 'active': True}, allow_watchlist_change=True, approval_evidence='test')
        workflow._aliases = {'jpmorgan': 'Quarrystead', 'watched alias': 'Someone Else'}
        result = apply_company_aliases(self.db)
        self.assertEqual((result['company_aliases_jobs_moved'], result['company_aliases_merged'], result['company_aliases_skipped']),
                         (1, ['JPMorgan -> Quarrystead'], ['Watched Alias']))
        jobs = {j['role']: j for j in records(self.db)}
        moved = jobs['Strategy Lead 1']
        self.assertEqual((moved['company'], moved['company_as_listed'], moved['company_id']), ('Quarrystead', 'JPMorgan', company_id('Quarrystead')))
        self.assertEqual(jobs['Strategy Lead 3']['company'], 'Watched Alias', 'a watched alias is never merged automatically')
        old = next(c for c in companies(self.db) if c['name'] == 'JPMorgan')   # kept, not deleted
        self.assertEqual(old['merged_into'], company_id('Quarrystead'))
        self.assertEqual(apply_company_aliases(self.db)['company_aliases_jobs_moved'], 0, 'idempotent')
        # a new posting under the alias spelling
        ingest(self.db, [job(4, company='JPMORGAN')])
        new = next(j for j in records(self.db) if j['role'] == 'Strategy Lead 4')
        self.assertEqual((new['company'], new['company_as_listed'], new['company_id']), ('Quarrystead', 'JPMORGAN', company_id('Quarrystead')))
        self.assertEqual(sum(1 for c in companies(self.db) if c['name'] == 'Quarrystead'), 1)


if __name__ == '__main__':
    unittest.main()
