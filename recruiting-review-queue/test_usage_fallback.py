"""Usage-limit fallback for the full read (2026-11-30). Fake Claude; temp DBs only."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from review_queue import connect, ingest, WEIGHTS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import daily_scan
import screening
from test_screening import job


class Fake:
    """Quick screen keeps everything. Full read: `limit_on` model raises UsageLimited; otherwise ratings by model."""
    def __init__(self, limit_on=None, rating=None):
        self.calls, self.limit_on = [], limit_on
        self.rating = rating or {'opus': 4.0, 'sonnet': 2.5}   # 4.0 -> 80% fit, 2.5 -> 50% fit (borderline)

    def __call__(self, system, prompt, schema, model, effort):
        self.calls.append(model)
        if schema is screening.PASS1_SCHEMA:
            cards = json.loads(prompt.split('\n', 1)[1])
            return dict(jobs=[dict(id=c['id'], keep=True, code='fit', reason='t', industry='Fintech', industry_detail='', function='Strategy & operations', function_detail='') for c in cards]), 0.001
        if model == self.limit_on:
            raise screening.UsageLimited('usage limit reached on the screening account: Claude AI usage limit reached')
        v = self.rating[model]
        return dict(jobs=[dict(id=i, ratings={k: v for k in WEIGHTS}, evidence={k: 'e' for k in WEIGHTS}, summary=f'{model} read',
                               strongest_fit='', gaps='', constraints='', industry='Fintech', industry_detail='', function='Strategy & operations', function_detail='') for i in range(prompt.count('### Job '))]), 0.02


class UsageFallback(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.db = connect(base / 'data' / 'q.sqlite3')
        (base / 'personal').mkdir()
        (base / 'personal' / 'candidate-profile.md').write_text('# Profile\nMBA, strategy.', encoding='utf-8')
        cfg = json.loads((ROOT / 'watchlist' / 'screening.json').read_text(encoding='utf-8'))
        cfg['parallel'] = 1
        cfg['pass2'] = dict(cfg['pass2'], batch=2)
        self.cfg = base / 'screening.json'
        self.cfg.write_text(json.dumps(cfg), encoding='utf-8')

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def run_day(self, day, fake, jobs=()):
        daily_scan.begin_run(self.db, day)
        for n in jobs:
            ingest(self.db, [job(n, original_posted_at=day)])
        return screening.run(self.db, day, call=fake, config_path=self.cfg)

    def models(self):
        return {json.loads(p)['company']: (m, json.loads(d)) for p, m, d in self.db.execute(
            'SELECT j.payload,s.model,s.detail FROM screenings s JOIN jobs j ON j.id=s.job_id WHERE s.pass=2')}

    def test_limit_stops_the_run_and_the_next_runs_use_the_cheaper_mode(self):
        # Day 1: Opus hits the limit. Nothing more is sent; the quick-screen results are kept.
        fake = Fake(limit_on='opus')
        result = self.run_day('2026-12-01', fake, jobs=(1, 2, 3))
        self.assertTrue(result['screening'].startswith('stopped: usage limit'))
        self.assertTrue(result['screening_usage_limited'])
        self.assertEqual(fake.calls.count('opus'), 1, 'stops at the first limit error')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM screenings WHERE pass=1').fetchone()[0], 3)
        step = json.loads(self.db.execute("SELECT detail FROM scan_steps WHERE source='ai-screening'").fetchone()[0])
        self.assertTrue(step['usage_limited'])
        # Day 2: cheaper mode. Sonnet reads everything (50% = borderline), then Opus re-reads and has the final word.
        fake = Fake()
        result = self.run_day('2026-12-02', fake)
        self.assertIn('cheaper mode after the usage limit on 2026-12-01', result['screening_mode'])
        self.assertEqual((result['screening_pass2_scored'], result['screening_reread_sent'], result['screening_reread_scored']), (3, 3, 3))
        self.assertEqual(fake.calls, ['sonnet', 'sonnet', 'opus', 'opus'])
        for company, (model, detail) in self.models().items():
            self.assertEqual(model, 'opus')
            self.assertEqual(detail['fit'], 80.0)
            self.assertEqual((detail['previous']['model'], detail['previous']['fit']), ('sonnet', 50.0))
        # Days 3-4 still cheaper; day 5 is the 4th run after the limit: back to normal.
        for day in ('2026-12-03', '2026-12-04'):
            self.assertIn('cheaper mode', self.run_day(day, Fake(), jobs=(int(day[-1]) * 10,))['screening_mode'])
        self.assertEqual(self.run_day('2026-12-05', Fake(), jobs=(50,))['screening_mode'], 'normal (opus)')

    def test_cheaper_mode_rereads_only_borderline_scores(self):
        self.run_day('2026-12-01', Fake(limit_on='opus'), jobs=(1,))
        fake = Fake(rating={'sonnet': 4.0, 'opus': 2.0})   # Sonnet 80%: clear, no re-read
        result = self.run_day('2026-12-02', fake, jobs=(2,))
        self.assertEqual(result['screening_reread_sent'], 0)
        self.assertNotIn('opus', fake.calls)

    def test_limit_messages_are_recognized(self):
        for text in ('Claude AI usage limit reached|1764567600', "You've hit your limit · resets 11pm (America/New_York)",
                     'API Error: 429 Too Many Requests', 'rate_limit_error: Number of request tokens has exceeded your rate limit'):
            self.assertTrue(screening.USAGE_LIMIT.search(text), text)
        for text in ('Invalid API key · Please run /login', 'Claude CLI error: overloaded'):
            self.assertFalse(screening.USAGE_LIMIT.search(text), text)


if __name__ == '__main__':
    unittest.main()
