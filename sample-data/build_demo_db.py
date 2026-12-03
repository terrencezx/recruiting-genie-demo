"""Build the demo database from sample-data/demo-jobs.json (all fictional), dated relative to today.

Rebuilt from scratch on every demo launch so the 7-day shortlist window always has fresh postings.
Used by Run-Demo.cmd; never touches any other database.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))

from review_queue import connect, ingest  # noqa: E402
from workflow import import_watchlist, review  # noqa: E402

DB = HERE / 'data' / 'review-queue.sqlite3'
KEYS = ('alignment', 'qualifications', 'company', 'visa', 'scope', 'compensation', 'geography')


def slug(text):
    return ''.join(c if c.isalnum() else '-' for c in text.lower()).strip('-')


def job_item(job, now):
    posted = (now - timedelta(days=job['posted_days_ago'])).date().isoformat()
    item = {k: v for k, v in job.items() if k not in ('posted_days_ago', 'ratings')}
    item.update(
        ratings=dict(zip(KEYS, job['ratings'])),
        source_url=f"https://example.com/jobs/{slug(job['company'])}/{slug(job['role'])}",
        observed_at=now.isoformat(),
        original_posted_at=posted,
        review_from=posted,
        evidence_level='AI screened: full JD',
        evidence=f"Sample data (fictional). Found via {job['platform']}; AI screen (demo): {job['recommendation']}",
        channel='opportunities',
        ai_model='opus',
        ai_screened_at=now.isoformat(),
    )
    item.setdefault('lane', 'full-time apply')
    return item


STEPS = {   # a sample morning run, so the dashboard's source strip shows a finished scan
    'company-feeds': dict(candidates=212, created=6),
    'hiringcafe-broad': dict(cards=6900, card_check='fit 1700 / possible 2900 / drop 2300', details_read=800),
    'nextplay-website': dict(pages_ok=11, listed=533, relevant=203, detail_fetched=42),
    'newsletters': dict(issues=1, roles=42, new=22),
    'ai-screening': dict(pass1_sent=800, pass1_kept=612, pass2_scored=350),
}


def record_run(db, now):
    from workflow import _et_day
    day, stamp = _et_day(now.isoformat(), as_text=False), now.isoformat()
    with db:
        db.execute('INSERT OR REPLACE INTO scan_runs VALUES(?,?,?,?)', (day, stamp, stamp, 'complete'))
        db.executemany('INSERT OR REPLACE INTO scan_steps VALUES(?,?,?,?,?)',
                       [(day, source, 'complete', stamp, json.dumps(dict(detail, sample=True))) for source, detail in STEPS.items()])


def build(db_path=DB):
    data = json.loads((HERE / 'demo-jobs.json').read_text(encoding='utf-8'))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for old in db_path.parent.glob(db_path.name + '*'):
        old.unlink()
    now = datetime.now(timezone.utc)
    db = connect(db_path)
    try:
        import_watchlist(db, ROOT / 'watchlist' / 'watchlist.csv')
        ingest(db, [job_item(j, now) for j in data['jobs']])
        ids = {r['company']: r['id'] for r in (
            dict(company=json.loads(p)['company'], id=i) for i, p in db.execute('SELECT id,payload FROM jobs ORDER BY first_seen'))}
        for d in data['decisions']:
            extra = {}
            if d['status'] == 'applied':
                extra = dict(confirmed_submission=True, applied_at=(now - timedelta(days=d['days_ago'])).date().isoformat())
            if d.get('skip_reason'):
                extra['skip_reason'] = d['skip_reason']
            with db:
                review(db, ids[d['company']], d['status'], d.get('note', ''), **extra)
        record_run(db, now)
        return db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
    finally:
        db.close()


if __name__ == '__main__':
    print(f'Demo database ready: {build()} sample jobs in {DB}')
