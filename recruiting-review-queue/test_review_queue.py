import json
import tempfile
import unittest
from pathlib import Path
from review_queue import connect, ingest, records, review, render, WEIGHTS


def item(url='https://example.com/job/1', **changes):
    result=dict(company='Example',role='Operator',source_url=url,platform='Test',
                observed_at='2026-11-25T00:00:00Z',evidence='Test evidence',
                evidence_level='full JD',recommendation='Monitor',lane='full-time watch',
                ratings=dict.fromkeys(WEIGHTS,None))
    result.update(changes)
    return result


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'queue.sqlite3'
        self.db=connect(self.path)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_reimport_and_reopen_preserve_user_review_and_source_history(self):
        a=item(employer_key='ats:1',mapping_method='verified')
        ingest(self.db,[a])
        identifier=records(self.db)[0]['id']
        review(self.db,identifier,'saved','Discuss start date')
        self.db.close();self.db=connect(self.path)
        self.assertEqual(ingest(self.db,[a])['observations_added'],0)
        b=item('https://other.example/jobs/1',platform='Second',employer_key='ats:1',mapping_method='verified',
               observed_at='2026-11-26T00:00:00Z',evidence='New information')
        ingest(self.db,[b])
        rows=records(self.db)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['status'],'saved')
        self.assertEqual(rows[0]['notes'],'Discuss start date')
        self.assertEqual(len(rows[0]['sources']),2)
        self.assertEqual(rows[0]['observation_count'],2)
        self.assertEqual(rows[0]['evidence'],'New information')
        ingest(self.db,[a])
        self.assertEqual(records(self.db)[0]['evidence'],'New information')

    def test_same_title_different_requisitions_stay_separate(self):
        ingest(self.db,[item(),item('https://example.com/job/2')])
        self.assertEqual(len(records(self.db)),2)

    def test_historical_cards_on_same_search_page_stay_separate(self):
        ingest(self.db,[item('https://example.com/jobs',source_item_key='card1'),
                        item('https://example.com/jobs',source_item_key='card2')])
        self.assertEqual(len(records(self.db)),2)

    def test_identity_conflict_rolls_back_entire_batch(self):
        ingest(self.db,[item(employer_key='ats:1',mapping_method='verified'),
                        item('https://example.com/job/2',employer_key='ats:2',mapping_method='verified')])
        with self.assertRaises(ValueError):
            ingest(self.db,[item('https://example.com/job/3'),
                            item(employer_key='ats:2',mapping_method='verified')])
        self.assertEqual(len(records(self.db)),2)

    def test_invalid_batch_does_not_partially_import(self):
        with self.assertRaises(ValueError):
            ingest(self.db,[item(),item('javascript:alert(1)')])
        self.assertEqual(records(self.db),[])

    def test_scores_preserve_unknowns_and_bootstrap_escapes_script(self):
        ingest(self.db,[item(company='</script><script>alert(1)</script>')])
        row=records(self.db)[0]
        self.assertEqual(row['screening'],dict(points=0,assessed_weight=0,possible_total=[0,100]))
        output=render([row])
        self.assertNotIn('</script><script>alert(1)',output)
        self.assertIn('\\u003c/script>',output)

    @unittest.skip('Reads private data that is not part of the public demo')
    def test_production_seed_is_idempotent_and_cross_source_duco_merges(self):
        seed=json.loads(Path(__file__).with_name('queue-seed.json').read_text(encoding='utf-8'))
        self.assertEqual(ingest(self.db,seed)['created'],41)
        self.assertEqual(ingest(self.db,seed)['observations_added'],0)
        rows=records(self.db)
        self.assertEqual(len(rows),41)
        duco=next(x for x in rows if x['company']=='Ivyford')
        self.assertEqual(len(duco['sources']),2)
        self.assertEqual(duco['screening']['points'],64.5)
        self.assertTrue(all(x['status']=='new' for x in rows))


if __name__=='__main__':
    unittest.main()
