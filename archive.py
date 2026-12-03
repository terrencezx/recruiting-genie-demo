"""Active vs archived jobs (the user, 2026-11-30).

The dashboard's working list should hold only jobs worth the user's time: those the AI's full read rated at or above
`active_min_fit` (watchlist/screening.json), plus anything the user has acted on. Everything else is ARCHIVED, not deleted:
it stays in the same database (one place for "have we seen this job?", so dedupe across sources keeps working and a
job archived today is not shown again tomorrow) and is browsable in the dashboard's "Archived" view.

sweep(db, day) runs after the daily AI screening:
1. Archive new, untouched jobs that are
   - assessed below the cutoff (AI full read, or an earlier pilot assessment);
   - dropped by the AI quick screen or one of the user's approved rules;
   - posted more than max_posted_days ago without a full AI read ("aged out");
   - outside the US without a full AI read;
   - rated at or above the cutoff but never opened, once posted `review_window_days` (14) or more days ago;
     `review_window_days_watchlist` (21) for roles at the approved watchlist companies.
   Jobs the user has acted on (any status change, notes, or review history) are never archived automatically, and any
   decision the user makes on an archived job brings it back (workflow.review).
2. Compact jobs archived more than COMPACT_AFTER_DAYS ago: drop the long texts (job description, rating evidence,
   observation copies); keep the slim record (company, title, links, dates, verdict, reason, ratings).
3. Slim older observations of every job: the latest one keeps its full copy, earlier ones drop the description texts
   (the current text is in the job record). This was over half of the database file.
"""
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))
sys.path.insert(0, str(ROOT / 'watchlist'))
from workflow import now

COMPACT_AFTER_DAYS = 14
HEAVY_FIELDS = ('description', 'raw_description', 'rating_evidence', 'previous_assessment')
OBSERVATION_HEAVY = ('description', 'raw_description')
EVIDENCE_KEEP = 600
DEFAULT_MIN_FIT = 55   # below this the AI's band is "Deprioritize"
DEFAULT_REVIEW_DAYS = 14   # rated jobs never opened leave the working list once posted this many days ago
DEFAULT_REVIEW_DAYS_WATCHLIST = 21   # ... roles at the approved watchlist companies get longer


def fit_of(payload):
    s = payload.get('screening') or {}
    weight = s.get('assessed_weight') or 0
    return round(100 * s.get('points', 0) / weight, 1) if weight else None


def posted_age(payload, first_seen, day):
    from review_queue import fresh_day
    posted = fresh_day(payload, first_seen)
    try:
        return (date.fromisoformat(day) - date.fromisoformat(posted)).days
    except ValueError:
        return None


def is_watchlist(db, row, payload):
    """A role at one of the approved watchlist companies: from its own job feed, or a HiringCafe search for it."""
    return (str(payload.get('platform') or '').startswith('Official careers')
            or bool(db.execute("SELECT 1 FROM job_channels WHERE job_id=? AND channel='watchlist'", (row['id'],)).fetchone()))


def reason_for(db, row, payload, day, min_fit, max_age, review_days=DEFAULT_REVIEW_DAYS, review_days_watchlist=DEFAULT_REVIEW_DAYS_WATCHLIST):
    """Why this new, untouched job should leave the working list, or None to keep it."""
    from watchlist_check import region
    full = db.execute('SELECT 1 FROM screenings WHERE job_id=? AND pass=2', (row['id'],)).fetchone()
    fit = fit_of(payload)
    if fit is not None:
        if fit < min_fit:
            who = 'AI full read' if full else 'Earlier assessment'
            return f'{who}: {fit}% fit, below the {min_fit}% cutoff'
        # Rated a fit but never opened: stale once posted 14+ days ago, 21+ for watchlist companies (the user, 2026-11-30).
        age = posted_age(payload, row['first_seen'], day)
        limit = review_days_watchlist if is_watchlist(db, row, payload) else review_days
        if age is not None and age >= limit:
            return f'Not reviewed: rated {fit}%, posted {age} days ago'
        return None
    quick = db.execute('SELECT verdict,reason_code,reason,model FROM screenings WHERE job_id=? AND pass=1', (row['id'],)).fetchone()
    if quick and quick['verdict'] == 'drop':
        who = 'Your rule' if quick['model'] == 'rule' else 'AI quick screen'
        return f"{who}: {quick['reason_code'].replace('_', ' ')}: {quick['reason']}"[:300]
    age = posted_age(payload, row['first_seen'], day)
    if age is not None and age > max_age:
        return f'Aged out: posted {age} days ago, no full AI read'
    if region(payload.get('location') or '') == 'International':
        return 'Outside the US'
    return None


def touched(db, row):
    return (row['status'] != 'new' or (row['notes'] or '').strip()
            or db.execute('SELECT 1 FROM review_history WHERE job_id=?', (row['id'],)).fetchone()
            or db.execute('SELECT 1 FROM outreach_notes WHERE job_id=?', (row['id'],)).fetchone())


def archive_due(db, day, min_fit=DEFAULT_MIN_FIT, max_age=7, review_days=DEFAULT_REVIEW_DAYS, review_days_watchlist=DEFAULT_REVIEW_DAYS_WATCHLIST):
    stamp = now()
    archived = {}
    rows = db.execute("SELECT id,payload,status,notes,first_seen FROM jobs WHERE archived_at IS NULL AND status='new' "
                      "AND id NOT IN (SELECT duplicate_id FROM job_redirects)").fetchall()
    with db:
        for row in rows:
            if touched(db, row):
                continue
            reason = reason_for(db, row, json.loads(row['payload']), day, min_fit, max_age, review_days, review_days_watchlist)
            if reason:
                db.execute('UPDATE jobs SET archived_at=?,archive_reason=? WHERE id=?', (stamp, reason, row['id']))
                kind = reason.split(':', 1)[0]
                archived[kind] = archived.get(kind, 0) + 1
    return archived


def _slim_observation(text, fields=HEAVY_FIELDS):
    try:
        obs = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obs, dict):
        return None
    drop = [k for k in fields if obs.get(k)]
    if not drop:
        return None
    for k in drop:
        obs[k] = ''
    obs['texts_dropped'] = 'long texts dropped to save space (archive.py)'
    return json.dumps(obs, ensure_ascii=False, sort_keys=True)


def compact(db, today=None, after_days=COMPACT_AFTER_DAYS):
    """Drop long texts of jobs archived more than after_days ago. Returns how many jobs were compacted."""
    cutoff = ((today or datetime.now(timezone.utc)) - timedelta(days=after_days)).isoformat()
    rows = db.execute('SELECT id,payload FROM jobs WHERE archived_at IS NOT NULL AND archived_at<? AND compacted_at IS NULL',
                      (cutoff,)).fetchall()
    with db:
        for row in rows:
            payload = json.loads(row['payload'])
            for k in HEAVY_FIELDS:
                if payload.get(k):
                    payload[k] = ''
            if len(payload.get('evidence') or '') > EVIDENCE_KEEP:
                payload['evidence'] = payload['evidence'][:EVIDENCE_KEEP] + '…'
            payload['texts_dropped'] = f'long texts dropped {now()[:10]}, {after_days} days after archiving'
            db.execute('UPDATE jobs SET payload=?,compacted_at=? WHERE id=?', (json.dumps(payload, ensure_ascii=False), now(), row['id']))
            for obs in db.execute('SELECT fingerprint,payload FROM observations WHERE job_id=?', (row['id'],)).fetchall():
                slim = _slim_observation(obs['payload'])
                if slim:
                    db.execute('UPDATE observations SET payload=? WHERE fingerprint=?', (slim, obs['fingerprint']))
    return len(rows)


def slim_old_observations(db):
    """Every job: keep the newest observation in full; earlier ones drop their description copies."""
    slimmed = 0
    rows = db.execute("SELECT o.fingerprint,o.payload FROM observations o WHERE o.payload NOT LIKE '%texts_dropped%' "
                      "AND o.rowid <> (SELECT x.rowid FROM observations x WHERE x.job_id=o.job_id ORDER BY x.observed_at DESC, x.rowid DESC LIMIT 1)").fetchall()
    with db:
        for row in rows:
            slim = _slim_observation(row['payload'], OBSERVATION_HEAVY)
            if slim:
                db.execute('UPDATE observations SET payload=? WHERE fingerprint=?', (slim, row['fingerprint']))
                slimmed += 1
    return slimmed


def sweep(db, day, config=None):
    """Daily: archive, compact, slim; reclaim the freed space. Returns counts for the run report."""
    cfg = config or _config()
    archived = archive_due(db, day, cfg.get('active_min_fit', DEFAULT_MIN_FIT), cfg.get('max_posted_days', 7),
                           cfg.get('review_window_days', DEFAULT_REVIEW_DAYS), cfg.get('review_window_days_watchlist', DEFAULT_REVIEW_DAYS_WATCHLIST))
    compacted = compact(db)
    slimmed = slim_old_observations(db)
    if compacted or slimmed:
        db.execute('VACUUM')   # SQLite only gives freed space back to the file on VACUUM
    active = db.execute("SELECT COUNT(*) FROM jobs WHERE archived_at IS NULL AND id NOT IN (SELECT duplicate_id FROM job_redirects)").fetchone()[0]
    return dict(archive='complete', archive_new=sum(archived.values()), archive_by_reason=archived,
                archive_compacted=compacted, archive_observations_slimmed=slimmed, archive_active_jobs=active)


def _config():
    try:
        return json.loads((ROOT / 'watchlist' / 'screening.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
