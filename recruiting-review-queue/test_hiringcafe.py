"""HiringCafe import (browser-assistant paste -> inbox file -> job pages -> queue). Synthetic pages, no network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from review_queue import connect, records, ingest, render, import_jobs
from test_review_queue import item

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import hiringcafe


def page(key, title='Chief of Staff', company='Norford', apply='https://jobs.gusto.com/postings/norford-chief-of-staff-1', salary=True):
    ld = {'@context': 'https://schema.org/', '@type': 'JobPosting', 'title': title, 'datePosted': '2026-11-23T20:12:55.977Z',
          'description': '<p>Work with the CEO.</p><p>Applicants must be legally authorized to work for any employer in the United States.</p>',
          'employmentType': ['FULL_TIME'], 'jobLocationType': 'TELECOMMUTE',
          'hiringOrganization': {'@type': 'Organization', 'name': company, 'sameAs': 'https://getlynx.com'},
          'jobLocation': {'@type': 'Place', 'address': {'@type': 'PostalAddress', 'addressCountry': 'US'}}}
    if salary:
        ld['baseSalary'] = {'@type': 'MonetaryAmount', 'currency': 'USD', 'value': {'@type': 'QuantitativeValue', 'unitText': 'YEAR', 'minValue': 140000, 'maxValue': 180000}}
    data = (f'{{"apply_url":"{apply}","x":"y","requisition":"{key}"}}'
            '{"apply_url":"https://jobs.ashbyhq.com/other/1","similar":"zzz"}')  # a "similar job" further down
    return f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body><script>{data}</script></body></html>'


URL = 'https://hiring.cafe/job/chief-of-staff-lynx-united-states-1oqfdlcdhsv9pk95'


class Parsing(unittest.TestCase):
    def test_paste_json_text_and_dedup(self):
        jobs = hiringcafe.parse_paste(json.dumps({'jobs': [
            {'url': URL, 'title': 'CoS', 'company': 'Norford', 'search': 'Fintech search – Semantic'},
            {'url': URL.replace('hiring.cafe', 'hiringcafe.com') + '?utm_source=x', 'title': 'dup'},
            {'url': 'https://hiring.cafe/applyclick/123', 'title': 'apply link, ignored'}]}))
        self.assertEqual([j['url'] for j in jobs], ['https://hiringcafe.com/job/chief-of-staff-lynx-united-states-1oqfdlcdhsv9pk95'])
        self.assertEqual(jobs[0]['search'], 'Fintech search – Semantic')
        text = hiringcafe.parse_paste('Found:\n- CoS https://hiring.cafe/job/a-1\n- Ops (https://hiringcafe.com/job/b-2)\n')
        self.assertEqual([j['url'] for j in text], ['https://hiringcafe.com/job/a-1', 'https://hiringcafe.com/job/b-2'])
        self.assertEqual(hiringcafe.parse_paste('no links here'), [])

    def test_search_names_map_to_checkpoints(self):
        self.assertEqual(hiringcafe.source_for('FinTech search – broad'), 'hiringcafe-broad')
        self.assertEqual(hiringcafe.source_for('Fintech – broad – temp'), 'hiringcafe-temporary')
        self.assertEqual(hiringcafe.source_for('Fintech search – Semantic'), 'hiringcafe-semantic')
        self.assertEqual(hiringcafe.source_for(''), 'hiringcafe-broad')

    def test_job_page_fields_and_this_jobs_apply_link(self):
        d = hiringcafe.job_details(page('1oqfdlcdhsv9pk95'), URL)
        self.assertEqual((d['title'], d['company'], d['posted'], d['salary']), ('Chief of Staff', 'Norford', '2026-11-23', '$140,000–$180,000/yr'))
        self.assertEqual((d['location'], d['workplace'], d['employment_type']), ('Remote; US', 'Remote', 'Full-time'))
        self.assertEqual((d['employer_url'], d['employer_url_verified']), ('https://jobs.gusto.com/postings/norford-chief-of-staff-1', True))
        self.assertIn('legally authorized', d['description'])
        # A link that does not name the company is kept as a note, never as the official link.
        d = hiringcafe.job_details(page('1oqfdlcdhsv9pk95', apply='https://ats.example/postings/123'), URL)
        self.assertFalse(d['employer_url_verified'])
        item = hiringcafe.build_item(dict(url=URL), d, '2026-11-25', '2026-11-25T12:00:00+00:00')
        self.assertNotIn('employer_url', item)
        self.assertIn('not linked', item['evidence'])


class Import(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'data' / 'q.sqlite3'
        self.db = connect(self.path)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def paste(self, *cards):
        return json.dumps({'jobs': list(cards)})

    def test_saves_inbox_imports_and_completes_checkpoints(self):
        cards = [dict(url=URL, title='CoS', company='Norford', search='FinTech search – broad'),
                 dict(url='https://hiring.cafe/job/ops-lead-acme-zz9', title='Ops Lead', company='Acme', search='Fintech search – Semantic'),
                 dict(url='https://hiring.cafe/job/no-details-qq1', search='Fintech search – Semantic')]
        pages = {cards[0]['url'].replace('hiring.cafe', 'hiringcafe.com'): page('1oqfdlcdhsv9pk95')}
        def fetch(url):
            if url not in pages: raise OSError('offline')
            return pages[url]
        result = hiringcafe.import_paste(self.db, self.paste(*cards), '2026-11-25', fetch, sleep=lambda s: None)
        self.assertEqual((result['links'], result['read'], result['imported'], len(result['errors'])), (3, 1, 2, 2))
        saved = Path(result['inbox_file'])
        self.assertEqual(saved.parent, self.path.parent / 'inbox' / '2026-11-25')
        self.assertEqual(json.loads(saved.read_text(encoding='utf-8'))['jobs'][1]['company'], 'Acme')
        jobs = {j['company']: j for j in records(self.db)}
        lynx, acme = jobs['Norford'], jobs['Acme']
        self.assertEqual((lynx['salary'], lynx['original_posted_at'], lynx['employer_url'], lynx['company_website']),
                         ('$140,000–$180,000/yr', '2026-11-23', 'https://jobs.gusto.com/postings/norford-chief-of-staff-1', 'https://getlynx.com'))
        self.assertEqual(lynx['work_authorization']['level'], 'us-authorization')
        self.assertEqual(set(lynx['ratings'].values()), {None})
        self.assertIn('not read yet', acme['evidence'])  # card-only record; the link without card fields is skipped
        steps = dict(self.db.execute("SELECT source,status FROM scan_steps WHERE source LIKE 'hiringcafe-%'").fetchall())
        self.assertEqual(steps, {'hiringcafe-broad': 'complete', 'hiringcafe-semantic': 'complete'})
        # Pasting again: fully read jobs are skipped; the card-only one (Acme) is read now and gets its details.
        opened = []
        def fetch2(url):
            opened.append(url); return page('zz9', title='Ops Lead', company='Acme', apply='https://jobs.ashbyhq.com/acme/1')
        again = hiringcafe.import_paste(self.db, self.paste(*cards[:2]), '2026-11-25', fetch2, sleep=lambda s: None)
        self.assertEqual((again['already_known'], opened, again['details_added'], again['imported']), (1, ['https://hiringcafe.com/job/ops-lead-acme-zz9'], 1, 0))
        acme = next(j for j in records(self.db) if j['company'] == 'Acme')
        self.assertEqual((acme['salary'], acme['employer_url']), ('$140,000–$180,000/yr', 'https://jobs.ashbyhq.com/acme/1'))

    def test_existing_job_with_same_employer_link_is_not_duplicated(self):
        ingest(self.db, [item('https://simplify.jobs/p/norford', company='Norford', platform='Simplify', employer_url='https://jobs.gusto.com/postings/norford-chief-of-staff-1')])
        result = hiringcafe.import_paste(self.db, self.paste(dict(url=URL, search='broad')), '2026-11-25', lambda u: page('1oqfdlcdhsv9pk95'), sleep=lambda s: None)
        self.assertEqual(result['imported'], 0)
        [job] = records(self.db)
        self.assertEqual({s['platform'] for s in job['sources']}, {'Simplify', 'HiringCafe'})

    def test_bot_check_stops_page_reads_and_cards_still_import(self):
        from urllib.error import HTTPError
        cards = [dict(url=f'https://hiring.cafe/job/role-{i}', title=f'Role {i}', company='Acme', salary='$120K–$140K',
                      workplace='Hybrid', posted='2d ago') for i in range(3)]
        calls = []
        def fetch(url):
            calls.append(url); raise HTTPError(url, 403, 'Forbidden', None, None)
        result = hiringcafe.import_paste(self.db, self.paste(*cards), '2026-11-25', fetch, sleep=lambda s: None)
        self.assertEqual((len(calls), result['imported'], result['waiting']), (1, 3, 3))
        self.assertIn('bot check', result['stopped'])
        job = records(self.db)[0]
        self.assertEqual((job['salary'], job['salary_source'], job['workplace_type'], job['posted_text']), ('$120K–$140K', 'HiringCafe search card', 'Hybrid', '2d ago'))

    def test_limit_caps_page_reads_and_the_rest_are_read_next_time(self):
        cards = [dict(url=f'https://hiring.cafe/job/role-acme-k{i}', title=f'Role {i}', company='Acme') for i in range(5)]
        fetch = lambda url: page(url.rsplit('-', 1)[-1], title=url, company='Acme', apply='https://jobs.ashbyhq.com/acme/' + url[-2:])
        result = hiringcafe.import_paste(self.db, self.paste(*cards), '2026-11-25', fetch, sleep=lambda s: None, limit=3)
        self.assertEqual((result['read'], result['imported'], result['waiting']), (3, 5, 2))
        result = hiringcafe.import_paste(self.db, self.paste(*cards), '2026-11-25', fetch, sleep=lambda s: None, limit=3)
        self.assertEqual((result['already_known'], result['read'], result['details_added'], result['imported'], result['waiting']), (3, 2, 2, 0, 0))

    def test_rejects_empty_or_linkless_paste(self):
        for text in ('', '   ', 'hello'):
            with self.subTest(text), self.assertRaises(ValueError):
                hiringcafe.import_paste(self.db, text, '2026-11-25', lambda u: '', sleep=lambda s: None)
        self.assertFalse((self.path.parent / 'inbox').exists())

    def test_dashboard_import_route_and_prompt(self):
        with patch('web.get', return_value=(page('1oqfdlcdhsv9pk95').encode(), 'text/html', URL)), patch('hiringcafe.DELAY', 0):
            summary = import_jobs(self.db, dict(source='hiringcafe', text=self.paste(dict(url=URL, search='broad'))))
        self.assertEqual(summary['imported'], 1)
        with self.assertRaisesRegex(ValueError, 'Only HiringCafe'):
            import_jobs(self.db, dict(source='simplify', text='x'))
        html = render(records(self.db), 'token')
        self.assertNotIn('Import jobs', html)   # panel removed 2026-11-30 (connector); the route stays as a fallback
        self.assertNotIn('<script>alert', html)


if __name__ == '__main__':
    unittest.main()
