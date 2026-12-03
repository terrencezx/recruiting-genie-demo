"""Local recruiting review queue. Manual discovery launcher; no submissions or recurring scheduling."""
import argparse
from contextlib import nullcontext
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import tempfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

WEIGHTS = dict(alignment=30, qualifications=25, company=20, visa=10,
               scope=5, compensation=5, geography=5)
from workflow import STATUSES, migrate, link_imports, enrich, state, logo_files, lease, check_lease, db_file, backup, export_csv, official_identity, default_db, LOCAL_ARCHIVE


def canonical(value):
    p = urlsplit(value)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Expected a public HTTP(S) source URL without credentials')
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('gclid', 'fbclid')]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip('/'),
                       urlencode(sorted(query)), ''))


def score(ratings):
    if set(ratings) != set(WEIGHTS):
        raise ValueError('Provide all seven ratings, using null for unknown')
    points = covered = 0
    for key, weight in WEIGHTS.items():
        value = ratings[key]
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 5:
                raise ValueError('Ratings must be 0–5 or null')
            points += weight * value / 5
            covered += weight
    return dict(points=round(points, 1), assessed_weight=covered,
                possible_total=[round(points, 1), round(points + 100 - covered, 1)])


def connect(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY, employer_key TEXT UNIQUE, payload TEXT NOT NULL,
      evidence_at TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'new', notes TEXT NOT NULL DEFAULT '',
      review_updated TEXT);
    CREATE TABLE IF NOT EXISTS sources (
      source_key TEXT PRIMARY KEY, url TEXT NOT NULL, job_id TEXT NOT NULL REFERENCES jobs(id),
      platform TEXT NOT NULL, mapping_method TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS observations (
      fingerprint TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
      source_url TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS review_history (
      id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
      changed_at TEXT NOT NULL, old_status TEXT NOT NULL, new_status TEXT NOT NULL,
      old_notes TEXT NOT NULL, new_notes TEXT NOT NULL);
    ''')
    migrate(db, path)
    # Per-job lookups (dashboard cards): without these every card scanned the whole observations table
    # (~24 MB on 2026-11-30), so a page load took ~100 s. Indexes only; no data or schema-version change.
    db.executescript('''
    CREATE INDEX IF NOT EXISTS observations_job ON observations(job_id, observed_at);
    CREATE INDEX IF NOT EXISTS sources_job ON sources(job_id);
    CREATE INDEX IF NOT EXISTS review_history_job ON review_history(job_id);
    ''')
    return db


def validate(item):
    item = dict(item)
    for key in ('company', 'role', 'source_url', 'platform', 'observed_at', 'evidence', 'recommendation'):
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise ValueError('Missing field: ' + key)
    from workflow import canonical_company   # one employer, one name (watchlist/company-aliases.json)
    main = canonical_company(item['company'])
    if main != item['company'].strip():
        item.setdefault('company_as_listed', item['company'])
        item['company'] = main
    item['source_url'] = canonical(item['source_url'])
    if item.get('employer_url'): item['employer_url'] = canonical(item['employer_url'])
    if item.get('source_item_key') and not isinstance(item['source_item_key'], str):
        raise ValueError('Source item key must be text')
    parsed = datetime.fromisoformat(item['observed_at'].replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Observed date requires timezone')
    item['observed_at'] = parsed.astimezone(timezone.utc).isoformat()
    item['screening'] = score(item['ratings'])
    if item.get('employer_key') and not item.get('mapping_method'):
        raise ValueError('Employer identity requires its mapping evidence')
    return item


def ingest(db, items, *, commit=True):
    items = [validate(item) for item in items]  # Validate the whole batch before mutation.
    result = dict(created=0, observations_added=0, records_received=len(items))
    with (db if commit else nullcontext()):
        for item in items:
            source_key = item['source_url'] + ('#item=' + item['source_item_key'] if item.get('source_item_key') else '')
            source = db.execute('SELECT job_id FROM sources WHERE source_key=?', (source_key,)).fetchone()
            employer = db.execute('SELECT id FROM jobs WHERE employer_key=?', (item.get('employer_key'),)).fetchone()
            official = db.execute('SELECT job_id FROM official_links WHERE url=?',(official_identity(item.get('employer_url')),)).fetchone()
            if official:
                if (source and source['job_id']!=official[0]) or (employer and employer['id']!=official[0]):
                    raise ValueError('Official URL identity conflict; manual reconciliation required')
                employer = db.execute('SELECT id FROM jobs WHERE id=?',(official[0],)).fetchone()
            if source and employer and source['job_id'] != employer['id']:
                raise ValueError('Identity conflict; manual reconciliation required, no automatic status merge')
            job_id = source['job_id'] if source else employer['id'] if employer else None
            raw = json.dumps(item, sort_keys=True, ensure_ascii=False)
            when = item['observed_at']
            if job_id is None:
                identity = item.get('employer_key') or source_key
                job_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
                db.execute('INSERT INTO jobs(id,employer_key,payload,evidence_at,first_seen,last_seen) VALUES(?,?,?,?,?,?)',
                           (job_id, item.get('employer_key'), raw, when, when, when))
                result['created'] += 1
            else:
                old = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
                if old['employer_key'] and item.get('employer_key') and old['employer_key'] != item['employer_key']:
                    raise ValueError('Source URL changed requisition identity; manual review required')
                # Preserve status/notes. Equal-date observations do not replace the chosen assessment.
                previous = json.loads(old['payload'])
                replaced = when > old['evidence_at']
                fields, repost = posted_update(previous, _posted(item))   # compared with the date we had
                if replaced:
                    merged = keep_assessment(previous, item)
                    for key in ('first_posted_at', 'reposted_at', 'revived', 'review_from'):
                        if previous.get(key) and not merged.get(key):
                            merged[key] = previous[key]
                    if _posted(previous) > _posted(merged):    # an older date from another source never re-ages a job
                        merged['original_posted_at'] = previous['original_posted_at']
                else:
                    merged = previous
                merged = dict(merged, **fields)
                if repost and revive(db, old, merged, _posted(item)):
                    result['revived'] = result.get('revived', 0) + 1
                payload = json.dumps(merged, sort_keys=True, ensure_ascii=False) if replaced or fields else old['payload']
                db.execute('UPDATE jobs SET employer_key=COALESCE(employer_key,?),payload=?,evidence_at=?,first_seen=?,last_seen=? WHERE id=?',
                           (item.get('employer_key'), payload, max(when, old['evidence_at']),
                            min(when, old['first_seen']), max(when, old['last_seen']), job_id))
            db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?)',
                       (source_key, item['source_url'], job_id, item['platform'], item.get('mapping_method',
                        'Historical card reference; direct job URL not retained' if item.get('source_item_key') else 'source URL only')))
            fingerprint = hashlib.sha256(raw.encode()).hexdigest()
            cursor = db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?)',
                                (fingerprint, job_id, item['source_url'], when, raw))
            result['observations_added'] += cursor.rowcount
            link_imports(db,[item])
    return result


# AI assessment fields (screening.py). A scanner re-importing a changed posting must not wipe them: before 2026-12-01
# 25 fully read jobs fell back to "official feed; unassessed" when their company feed changed the posting.
AI_FIELDS = ('ratings', 'recommendation', 'evidence_level', 'evidence', 'ai_screened_at', 'ai_model', 'strongest_fit', 'gaps',
             'constraints', 'rating_evidence', 'industry', 'industry_detail', 'function', 'function_detail', 'labels_by')


def keep_assessment(previous, item):
    """The newer observation `item`, carrying over the AI's assessment from `previous` when `item` has none."""
    rated = lambda p: any(v is not None for v in (p.get('ratings') or {}).values())
    if rated(item) or not (rated(previous) or str(previous.get('evidence_level') or '').startswith('AI screened')):
        return dict(item)
    merged = dict(item, **{k: previous[k] for k in AI_FIELDS if previous.get(k) not in (None, '', [], {})})
    merged['screening'] = score(merged['ratings'])
    return merged


# Reposts (the user, 2026-12-01): HR reposts a job every few days/weeks to reach more people (a Chief of Staff role,
# first posted 2026-11-12, reposted 2026-11-30). A newer post date from any source = fresh again; a job archived only
# for its age (never read, or rated but never opened) comes back to the working list. Content verdicts stay archived.
REPOST_MIN_DAYS = 5          # smaller moves are source jitter (HiringCafe lists a day or two late; NextPlay ages are rounded)
REVIVE_REASONS = ('Aged out', 'Not reviewed')


def fresh_day(payload, first_seen=''):
    """The day a job's age is counted from for the date rules (screening gate, archive, dashboard 'Posted' filter and
    shortlist): its post date (else first seen), or `review_from` when later. review_from = the day the user's one-off
    rescue put a still-listed job back for review (2026-12-01); the card still shows the real post date."""
    day = _posted(payload) or (first_seen or '')[:10]
    extra = str(payload.get('review_from') or '')[:10]
    return extra if re.fullmatch(r'\d{4}-\d{2}-\d{2}', extra) and extra > day else day


def _posted(payload):
    posted = str(payload.get('original_posted_at') or '')[:10]
    return posted if re.fullmatch(r'\d{4}-\d{2}-\d{2}', posted) else ''


def posted_update(payload, new_posted):
    """(fields to set, is_repost) after a source shows `new_posted` for a job stored as `payload`."""
    from datetime import date
    old = _posted(payload)
    if not new_posted or not old or new_posted <= old:
        return {}, False
    if (date.fromisoformat(new_posted) - date.fromisoformat(old)).days < REPOST_MIN_DAYS:
        return dict(original_posted_at=new_posted), False
    return dict(original_posted_at=new_posted, first_posted_at=payload.get('first_posted_at') or old,
                reposted_at=list(dict.fromkeys(list(payload.get('reposted_at') or []) + [new_posted]))), True


def revive(db, row, payload, new_posted):
    """Bring a reposted job back from the archive when it left only for its age and the user never acted on it.
    Records why in the payload ('revived'). Returns True when revived."""
    if not row['archived_at'] or row['status'] != 'new' or (row['notes'] or '').strip():
        return False
    if not str(row['archive_reason'] or '').startswith(REVIVE_REASONS):
        return False
    db.execute('UPDATE jobs SET archived_at=NULL,archive_reason=NULL WHERE id=?', (row['id'],))
    payload['revived'] = list(payload.get('revived') or []) + [dict(
        at=datetime.now(timezone.utc).isoformat(), reposted=new_posted, was=row['archive_reason'])]
    return True


def note_posted(db, job_id, new_posted):
    """A source saw an already-known job (e.g. a HiringCafe card of a NextPlay job) with this post date: record a
    newer date and revive the job if it is a repost. Returns True when the job was revived."""
    row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if not row or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', new_posted or ''):
        return False
    payload = json.loads(row['payload'])
    fields, repost = posted_update(payload, new_posted)
    if not fields:
        return False
    payload.update(fields)
    revived = repost and revive(db, row, payload, new_posted)
    db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(payload, sort_keys=True, ensure_ascii=False), job_id))
    return revived


MAX_POSTED_DAYS = 7  # the user, 2026-11-26: older postings rarely get a resume read, so they aren't imported or screened.


def posted_too_long_ago(item, day, days=MAX_POSTED_DAYS):
    """True only when the post date is known and more than `days` before `day` (unknown dates stay in)."""
    from datetime import date
    posted = str(item.get('original_posted_at') or '')[:10]
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', posted):
        return False
    return (date.fromisoformat(day) - date.fromisoformat(posted)).days > days


def fresh_or_known(db, items, day, days=MAX_POSTED_DAYS):
    """7-day gate for scanners: NEW jobs posted too long ago are left out; jobs already in the queue still update.
    Returns (items to ingest, number left out)."""
    keep, dropped = [], 0
    for item in items:
        if posted_too_long_ago(item, day, days):
            key = item['source_url'] + ('#item=' + item['source_item_key'] if item.get('source_item_key') else '')
            known = db.execute('SELECT 1 FROM sources WHERE source_key=?', (key,)).fetchone() or (
                item.get('employer_url') and db.execute('SELECT 1 FROM official_links WHERE url=?', (official_identity(item['employer_url']),)).fetchone())
            if not known:
                dropped += 1
                continue
        keep.append(item)
    return keep, dropped


ARCHIVE_PAGE = 200   # archived jobs sent per request (newest archived first)


def records(db, archived=False, offset=0, term=''):
    """Jobs for the dashboard: the working list (not archived), or one page of the archive (archive.py)."""
    output = []
    if archived:
        like = '%' + term.strip().lower() + '%'
        rows = db.execute("SELECT * FROM jobs WHERE archived_at IS NOT NULL AND id NOT IN (SELECT duplicate_id FROM job_redirects) "
                          "AND lower(json_extract(payload,'$.company')||' '||json_extract(payload,'$.role')||' '||coalesce(archive_reason,'')) LIKE ? "
                          "ORDER BY archived_at DESC,id LIMIT ? OFFSET ?", (like, ARCHIVE_PAGE, max(0, int(offset)))).fetchall()
    else:
        rows = db.execute('SELECT * FROM jobs WHERE archived_at IS NULL AND id NOT IN (SELECT duplicate_id FROM job_redirects) ORDER BY first_seen,id').fetchall()
    for row in rows:
        job = json.loads(row['payload'])
        job.update(id=row['id'], first_seen=row['first_seen'], last_seen=row['last_seen'],
                   status=row['status'], notes=row['notes'], review_updated=row['review_updated'],
                   archived_at=row['archived_at'], archive_reason=row['archive_reason'], compacted_at=row['compacted_at'])
        job['sources'] = [dict(x) for x in db.execute('SELECT url,platform,mapping_method FROM sources WHERE job_id=? ORDER BY platform,url', (row['id'],))]
        job['observation_count'] = db.execute('SELECT COUNT(*) FROM observations WHERE job_id=?', (row['id'],)).fetchone()[0]
        output.append(job)
    return enrich(db, output)


def review(db, job_id, status, notes, **options):
    from workflow import review as save_review
    return save_review(db,job_id,status,notes,**options)


def render(data, token=None, extra=None):
    template = Path(__file__).with_name('dashboard.html').read_text(encoding='utf-8')
    extra = dict(extra or {})   # the ChatGPT-for-Chrome prompt is no longer embedded (paste-import panel removed 2026-11-30)
    bootstrap = json.dumps(dict(jobs=data, token=token, weights=WEIGHTS, **extra), ensure_ascii=False).replace('<', '\\u003c')
    script = Path(__file__).with_name('dashboard.js').read_text(encoding='utf-8')
    return template.replace('/*DASHBOARD*/', script, 1).replace('/*BOOTSTRAP*/', 'window.QUEUE=' + bootstrap + ';', 1)


def import_jobs(db, payload):
    """Dashboard "Import jobs" box: a browser-assistant paste of HiringCafe saved-search results."""
    import sys
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    import hiringcafe, web
    from daily_scan import eastern_day
    if payload.get('source') != 'hiringcafe':
        raise ValueError('Only HiringCafe imports are supported so far')
    fetch = lambda url: web.get(url, 3_000_000, 'text/html', truncate=True)[0].decode('utf-8', 'replace')
    return hiringcafe.import_paste(db, payload.get('text', ''), eastern_day(), fetch)


LOGO_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.gif': 'image/gif', '.webp': 'image/webp',
              '.svg': 'image/svg+xml', '.ico': 'image/x-icon'}


def serve(db, port, open_browser=False, demo=False):
    token = secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, value, mime='application/json; charset=utf-8'):
            data = value if isinstance(value, bytes) else value.encode('utf-8') if isinstance(value, str) else json.dumps(value).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

        def do_GET(self):
            if not self.valid_host():
                return self.reply(403, {'error': 'Invalid host'})
            if self.path == '/':
                page = state(db)
                return self.reply(200, render(page.pop('jobs'), token, dict(page, demo=demo)), 'text/html; charset=utf-8')
            if self.path.startswith('/logo/'):
                name = logo_files(db).get(self.path[6:])  # only files listed in the logo index
                if name:
                    return self.reply(200, (db_file(db).parent / 'logos' / name).read_bytes(), LOGO_TYPES[Path(name).suffix])
            return self.reply(404, {'error': 'Not found'})

        def do_POST(self):
            if not self.valid_host() or self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}' or not hmac.compare_digest(self.headers.get('X-Queue-Token', ''), token):
                return self.reply(403, {'error': 'Open this page locally before saving'})
            if self.path not in ('/review','/company','/import','/rule','/archive','/watchlist','/note','/company_note','/note_edit','/note_delete','/shortlist','/shortlist_more'):
                return self.reply(404, {'error': 'Not found'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= (2_100_000 if self.path=='/import' else 20000):
                    raise ValueError('Invalid request length')
                payload = json.loads(self.rfile.read(length))
                if self.path=='/archive':   # read-only: one page of archived jobs
                    total = db.execute('SELECT COUNT(*) FROM jobs WHERE archived_at IS NOT NULL').fetchone()[0]
                    return self.reply(200, dict(archived=records(db, True, payload.get('offset', 0), str(payload.get('term', ''))[:200]),
                                                archived_total=total, page=ARCHIVE_PAGE))
                check_lease(db_file(db))
                if self.path in ('/shortlist','/shortlist_more'):   # today's fixed batch: get or create / load more
                    from workflow import ensure_shortlist, load_more_shortlist
                    return self.reply(200, dict(shortlist=load_more_shortlist(db, str(payload.get('section', 'other'))) if self.path=='/shortlist_more' else ensure_shortlist(db)))
                if self.path=='/import':
                    summary = import_jobs(db, payload)
                    return self.reply(200, dict(state(db), import_summary=summary))
                if self.path=='/rule':
                    from workflow import update_rule
                    update_rule(db,payload)
                elif self.path=='/note_edit':
                    from workflow import edit_note
                    edit_note(db, int(payload['id']), payload.get('note'), payload.get('day'), payload['status'] if 'status' in payload else False)
                elif self.path=='/note_delete':
                    from workflow import delete_note
                    delete_note(db, int(payload['id']))
                elif self.path=='/company_note':
                    from workflow import add_company_note
                    add_company_note(db, payload['company_id'], payload.get('note'), payload.get('day'), payload.get('status'))
                elif self.path=='/note':
                    from workflow import add_job_note
                    add_job_note(db, payload['job_id'], payload.get('note'))
                elif self.path=='/watchlist':   # "Add to watchlist" on a job card: the user's click is the approval
                    from workflow import add_to_watchlist
                    message = add_to_watchlist(db, payload['job_id'])
                    return self.reply(200, dict(state(db), watchlist_message=message))
                elif self.path=='/company':
                    from workflow import update_company, setup_feed
                    was=db.execute('SELECT active FROM companies WHERE id=?',(payload.get('id'),)).fetchone()
                    ident=update_company(db,payload,allow_watchlist_change=True,approval_evidence='Explicit Monitor careers selection in the local dashboard')
                    if payload.get('active') is True and was is not None and not was['active']:   # switched on: make it checkable
                        return self.reply(200, dict(state(db), watchlist_message=setup_feed(db, ident)))
                else:
                    review(db,payload.pop('id'),**payload)
                return self.reply(200, state(db))
            except (ValueError, KeyError, TypeError) as error:
                return self.reply(400, {'error': str(error)})
    server = HTTPServer(('127.0.0.1', port), Handler)
    print(f'Open http://127.0.0.1:{server.server_port}/ — Ctrl+C to stop. No applications can be submitted.', flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(f'http://127.0.0.1:{server.server_port}/')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='Database (default: the OneDrive data folder)')
    parser.add_argument('--import-file', type=Path)
    parser.add_argument('--export', type=Path, help='Write a read-only HTML snapshot')
    parser.add_argument('--export-csv',type=Path,help='New folder for analytical CSV snapshots')
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--open-browser', action='store_true', help='Open the local queue when serving')
    parser.add_argument('--demo', action='store_true', help='Label a separate test database clearly in the dashboard')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    args.db = args.db or default_db()
    if args.demo and args.db.resolve()==default_db().resolve():
        parser.error('--demo requires a separate --db test copy')
    with lease(args.db):
        db = connect(args.db)
        try:
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                raise ValueError('Database integrity check failed; restore a verified backup')
            watchlist=Path(__file__).parent.parent/'watchlist'/'watchlist.csv'
            if watchlist.exists():
                from workflow import import_watchlist
                import_watchlist(db,watchlist)
            if args.import_file:
                backup(db,args.db,'before-import',overflow=LOCAL_ARCHIVE/'db-backups')
                print(json.dumps(ingest(db,json.loads(args.import_file.read_text(encoding='utf-8-sig')))))
            if args.export_csv:
                print(json.dumps(export_csv(db,args.export_csv)))
            if args.export:
                if args.export.suffix.lower()!='.html' or args.export.resolve() in (args.db.resolve(),Path(__file__).resolve(),Path(__file__).with_name('queue.html').resolve(),Path(__file__).with_name('dashboard.html').resolve()) or (args.import_file and args.export.resolve()==args.import_file.resolve()):
                    raise ValueError('Export must be a separate .html file')
                args.export.write_text(render(records(db),extra={k:v for k,v in state(db).items() if k!='jobs'}),encoding='utf-8')
            if args.serve:
                backup(db,args.db,'startup',overflow=LOCAL_ARCHIVE/'db-backups')
                serve(db,args.port,args.open_browser,args.demo)
            if not args.serve:
                print(json.dumps({'roles':len(records(db)),'submission_enabled':False,'scheduling_enabled':False}))
        finally:
            db.close()


if __name__ == '__main__':
    main()
