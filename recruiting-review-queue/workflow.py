"""Local v2 persistence, migrations and safe single-device operation (standard library)."""
import csv
import hashlib
import html
import json
import os
import re
import socket
import sqlite3
from contextlib import contextmanager, closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

STATUSES = ('new', 'saved', 'applied', 'interviewing', 'offer', 'rejected', 'closed', 'skipped')   # rejected: 2026-11-30
OUTREACH = ('Not contacted', 'Reached out', 'Replied', 'Spoke with someone', 'Referral', 'Interviewed', 'Closed')   # Interviewed: 2026-12-02
OUTREACH_OLD = {'Contacted': 'Reached out', 'Call': 'Spoke with someone'}   # names before 2026-12-01
LEGACY = {'reviewed':'saved', 'shortlist':'saved', 'hold':'saved', 'dismissed':'skipped'}
TRACKING = ('skip_reason','applied_at','resume_version','interview_stage','outcome','application_method')


REPO = Path(__file__).resolve().parent.parent
LOCAL_ARCHIVE = REPO / 'archive'  # git-ignored, this device only
KEEP_BACKUPS = 10


def now():
    return datetime.now(timezone.utc).isoformat()


def data_dir():
    """Synced data folder (DB, backups, runs). Code lives in the repo; data lives in OneDrive."""
    if os.environ.get('RECRUITING_DATA_DIR'):
        return Path(os.environ['RECRUITING_DATA_DIR'])
    if os.environ.get('OneDrive'):
        return Path(os.environ['OneDrive']) / 'Recruiting Genie' / 'data'
    raise ValueError('Set RECRUITING_DATA_DIR to the OneDrive data folder')


def default_db():
    return data_dir() / 'review-queue.sqlite3'


def db_file(db):
    """Path of the main database file behind a connection (data folders sit next to it)."""
    return Path(db.execute('PRAGMA database_list').fetchone()[2])


def backup(db, path, label='backup', overflow=None):
    """Verified copy in backups/ next to the DB. With overflow, keep the newest KEEP_BACKUPS there and move
    older ones to overflow (never deleted)."""
    folder = Path(path).parent / 'backups'
    folder.mkdir(exist_ok=True)
    dest = folder / (Path(path).stem + '-' + label + '-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.sqlite3')
    with closing(sqlite3.connect(dest)) as copy:
        db.backup(copy)
        if copy.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Backup integrity check failed')
    if overflow:
        rotate_backups(folder, Path(overflow))
    return dest


PLAIN_BACKUPS = 2   # newest backups kept as plain .sqlite3 (open directly); older ones are zipped


def rotate_backups(folder, overflow, keep=KEEP_BACKUPS):
    """Keep the newest `keep` backups in OneDrive (newest PLAIN_BACKUPS plain, the rest zipped, ~5x smaller);
    move older ones to `overflow` on this computer. Nothing is deleted."""
    newest = lambda: sorted([*folder.glob('*.sqlite3'), *folder.glob('*.sqlite3.zip')], key=lambda p: p.stat().st_mtime, reverse=True)
    for p in newest()[PLAIN_BACKUPS:]:
        if p.suffix == '.sqlite3':
            compress_backup(p)
    older = newest()[keep:]
    if older:
        overflow.mkdir(parents=True, exist_ok=True)
        for p in older:
            os.replace(p, overflow / p.name)
    return older


def compress_backup(path):
    """backup.sqlite3 -> backup.sqlite3.zip, verified by reading it back before the plain copy is removed.
    Restore: unzip it (Explorer: Extract all) and open the .sqlite3 inside."""
    import zipfile
    path = Path(path)
    target = path.with_name(path.name + '.zip')
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.write(path, path.name)
    with zipfile.ZipFile(target) as z:
        if z.testzip() is not None or z.getinfo(path.name).file_size != path.stat().st_size:
            raise ValueError('Compressed backup failed verification: ' + target.name)
    stamp = path.stat().st_mtime
    os.utime(target, (stamp, stamp))   # keep its place in the rotation order
    path.unlink()
    return target


def pid_alive(pid):
    """True unless the process is confirmed gone. Uncertain answers count as alive (never clear a live lease).
    Windows: never use os.kill(pid, 0) there; it terminates the process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _stale_owner(lock):
    """Lock owner dict if the lock was written on this host by a process that no longer exists, else None."""
    try:
        owner = json.loads(lock.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(owner, dict) or owner.get('host') != socket.gethostname():
        return None
    return None if pid_alive(owner.get('pid')) else owner


def _recover_stale(lock, owner):
    """Atomically move the stale lock aside, confirm it is the one judged stale, then remove it."""
    aside = lock.with_name(f'{lock.name}.stale-{os.getpid()}')
    try:
        os.replace(lock, aside)
    except FileNotFoundError:
        return  # another process already recovered it; the retry below decides
    try:
        if json.loads(aside.read_text(encoding='utf-8')) != owner:
            # A new owner took the lock between the check and the move: put it back.
            try:
                os.rename(aside, lock)
            except FileExistsError:
                pass
            raise ValueError('Database lock changed while recovering it; try again.')
    except (OSError, ValueError):
        if aside.exists() and not lock.exists():
            os.rename(aside, lock)
        raise
    aside.unlink(missing_ok=True)
    print(f"Recovered stale database lock from PID {owner.get('pid')} on {owner.get('host')} "
          f"(started {owner.get('started_at')}); that process no longer exists.", flush=True)


def _lock_path(path):
    path = Path(path).resolve()
    return path, path.with_suffix(path.suffix + '.lock')


def _sync_conflicts(path, lock):
    """OneDrive conflict copies of the DB (`queue-HOST.sqlite3`) or of its lock (`queue.sqlite3-HOST.lock`).
    A lock copy means two devices held the database at once: the lock file cannot stop that inside the sync delay."""
    dbs = [p.name for p in path.parent.glob(path.stem + '*.sqlite3') if p.resolve() != path]
    locks = [p.name for p in path.parent.glob(lock.stem + '*.lock') if p.resolve() != lock]
    return dbs, locks


def _conflict_message(dbs, locks):
    parts = []
    if dbs:
        parts.append('Possible OneDrive database conflicts; reconcile before continuing: ' + ', '.join(dbs))
    if locks:
        parts.append('OneDrive lock conflict (two devices opened the database at the same time): ' + ', '.join(locks)
                     + '. Stop the agent on every device, let OneDrive sync, compare any database copies, then move '
                       'the extra lock file to archive/.')
    return ' '.join(parts)


def _read_owner(lock):
    try:
        owner = json.loads(lock.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return owner if isinstance(owner, dict) else None


def check_lease(path):
    """Raise unless this process still holds the database lock and OneDrive shows no conflict copies.
    The dashboard calls this before every save, so a second device that slipped past the lock is caught
    before edits diverge."""
    path, lock = _lock_path(path)
    dbs, locks = _sync_conflicts(path, lock)
    if dbs or locks:
        raise ValueError('Not saved. ' + _conflict_message(dbs, locks))
    owner = _read_owner(lock)
    if not owner or owner.get('host') != socket.gethostname() or owner.get('pid') != os.getpid():
        held = json.dumps(owner) if owner else 'missing or unreadable'
        raise ValueError('Not saved: this dashboard no longer holds the database lock (lock now: ' + held
                         + '). Another device may be running. Stop this dashboard with Ctrl+C.')


@contextmanager
def lease(path):
    path, lock = _lock_path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    dbs, locks = _sync_conflicts(path, lock)
    if dbs or locks:
        raise ValueError(_conflict_message(dbs, locks))
    owner = dict(host=socket.gethostname(), pid=os.getpid(), started_at=now())
    for attempt in (1, 2):
        try:
            with lock.open('x', encoding='utf-8') as f:
                json.dump(owner, f)
            break
        except FileExistsError:
            stale = _stale_owner(lock) if attempt == 1 else None
            if stale is None:
                try:
                    held = lock.read_text(encoding='utf-8').strip()
                except OSError:
                    held = 'unreadable'
                raise ValueError('Database is already in use (lock held by ' + held + '). If that is another device or a running '
                                 'dashboard, close it first (Ctrl+C). Otherwise inspect ' + str(lock) + ' before removing it.') from None
            _recover_stale(lock, stale)
    try:
        yield
    finally:
        # Only remove our own lock: after a sync conflict the file may now belong to another device.
        if _read_owner(lock) == owner:
            lock.unlink(missing_ok=True)


# Company name variants of one employer (2026-11-30), e.g. "JPMorgan" -> "Quarrystead": watchlist/company-aliases.json.
# company_id() and ensure_company() use the main name, so the watchlist, rules, duplicate check and logos see one company.
ALIASES_FILE = REPO / 'watchlist' / 'company-aliases.json'
_aliases = None


def company_aliases():
    """{alias, case-folded: main name}. Loaded once per process."""
    global _aliases
    if _aliases is None:
        _aliases = {}
        if ALIASES_FILE.exists():
            for main, variants in json.loads(ALIASES_FILE.read_text(encoding='utf-8')).items():
                if not main.startswith('_'):
                    for v in variants:
                        _aliases[v.strip().casefold()] = main.strip()
    return _aliases


def canonical_company(name):
    name = (name or '').strip()
    return company_aliases().get(name.casefold(), name)


def company_id(name):
    return hashlib.sha256(canonical_company(name).casefold().encode()).hexdigest()[:20]


def apply_company_aliases(db):
    """Move jobs saved under an alias to the main company (idempotent; run by the launcher after its backup). The alias's
    company row is kept and marked merged_into. An alias that is on the watchlist or in outreach is skipped and reported:
    merging those needs the user."""
    moved, merged, skipped = 0, [], []
    with db:
        for row in db.execute('SELECT * FROM companies').fetchall():
            main = canonical_company(row['name'])
            if main == row['name'].strip():
                continue
            payload = json.loads(row['payload'] or '{}')
            if row['active'] or row['outreach_active'] or db.execute('SELECT 1 FROM outreach_notes WHERE company_id=?', (row['id'],)).fetchone():
                skipped.append(row['name'])
                continue
            main_id = ensure_company(db, main)
            for job_id, job_payload in db.execute('SELECT id,payload FROM jobs WHERE company_id=?', (row['id'],)).fetchall():
                p = json.loads(job_payload)
                p.setdefault('company_as_listed', p.get('company'))
                p['company'] = main
                db.execute('UPDATE jobs SET payload=?,company_id=? WHERE id=?', (json.dumps(p, sort_keys=True, ensure_ascii=False), main_id, job_id))
                moved += 1
            if payload.get('merged_into') != main_id:
                payload['merged_into'] = main_id
                db.execute('UPDATE companies SET payload=?,updated_at=? WHERE id=?', (json.dumps(payload), now(), row['id']))
                merged.append(f"{row['name']} -> {main}")
    return dict(company_aliases_jobs_moved=moved, company_aliases_merged=merged, company_aliases_skipped=skipped)


def official_identity(url):
    if not url: return url
    from review_queue import canonical
    p=urlsplit(canonical(url))
    # Same board + requisition across the documented Greenhouse hosting regions.
    # Only the identity changes; the actual source/application URL is retained.
    hosts=('boards.greenhouse.io','job-boards.greenhouse.io','boards.eu.greenhouse.io','job-boards.eu.greenhouse.io')
    if p.hostname in hosts:
        return urlunsplit(('https','job-boards.greenhouse.io',p.path,p.query,''))
    return canonical(url)


def migrate_identity(db,path):
    version=db.execute('PRAGMA user_version').fetchone()[0]
    if version>=3:return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:backup(db,path,'before-v2-identity')
    with db:
        db.execute('BEGIN')
        db.execute('CREATE TABLE job_redirects(duplicate_id TEXT PRIMARY KEY REFERENCES jobs(id),canonical_id TEXT NOT NULL REFERENCES jobs(id),created_at TEXT NOT NULL,reason TEXT NOT NULL)')
        links=db.execute('SELECT l.url,l.job_id,j.first_seen FROM official_links l JOIN jobs j ON j.id=l.job_id ORDER BY j.first_seen,j.id').fetchall()
        seen={}
        for link in links:
            identity=official_identity(link['url']);winner=seen.setdefault(identity,link['job_id']);loser=link['job_id']
            if winner==loser:continue
            old=db.execute('SELECT * FROM jobs WHERE id=?',(loser,)).fetchone()
            target=db.execute('SELECT * FROM jobs WHERE id=?',(winner,)).fetchone()
            if old['company_id']!=target['company_id'] or old['status']!='new' or old['notes'] or any(old[k] for k in TRACKING) or db.execute('SELECT 1 FROM review_history WHERE job_id=?',(loser,)).fetchone() or db.execute('SELECT 1 FROM outreach_jobs WHERE job_id=?',(loser,)).fetchone() or db.execute('SELECT 1 FROM application_requests WHERE job_id=?',(loser,)).fetchone():
                raise ValueError('Duplicate provider identity has user activity; reconcile manually before migration')
            db.execute('UPDATE sources SET job_id=? WHERE job_id=?',(winner,loser))
            db.execute('UPDATE observations SET job_id=? WHERE job_id=?',(winner,loser))
            db.execute('INSERT OR IGNORE INTO job_channels SELECT ?,channel FROM job_channels WHERE job_id=?',(winner,loser))
            db.execute('INSERT OR IGNORE INTO job_redirects VALUES(?,?,?,?)',(loser,winner,now(),'Exact Greenhouse board and requisition across regional hostnames; no user activity on duplicate'))
            # Preserve both raw job rows. Redirects hide only the duplicate view, never delete evidence.
            db.execute('UPDATE jobs SET first_seen=MIN(first_seen,?),last_seen=MAX(last_seen,?) WHERE id=?',(old['first_seen'],old['last_seen'],winner))
        db.execute('DELETE FROM official_links')
        db.executemany('INSERT INTO official_links VALUES(?,?)',seen.items())
        db.execute('PRAGMA user_version=3')


def ensure_company(db, name):
    ident = company_id(name)
    db.execute('INSERT OR IGNORE INTO companies(id,name,payload) VALUES(?,?,?)', (ident,canonical_company(name),'{}'))
    return ident


def migrate(db, path):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version > 7:
        raise ValueError('Database was written by a newer application; do not downgrade')
    if version in (2,3,4,5,6,7):
        migrate_identity(db,path)
        migrate_screening(db,path)
        migrate_archive(db,path)
        migrate_note_status(db,path)
        migrate_shortlist(db,path)
        return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:
        backup(db,path,'before-v2')
    # Every schema/data change is in one transaction. History and observations are retained.
    with db:
        db.execute('BEGIN')
        for statement in [
          'CREATE TABLE official_links(url TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES jobs(id))',
          'CREATE TABLE companies(id TEXT PRIMARY KEY,name TEXT NOT NULL,payload TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 0,outreach_active INTEGER NOT NULL DEFAULT 0,outreach_status TEXT NOT NULL DEFAULT "Not contacted",updated_at TEXT)',
          'CREATE TABLE outreach_notes(id INTEGER PRIMARY KEY,company_id TEXT NOT NULL REFERENCES companies(id),job_id TEXT REFERENCES jobs(id),created_at TEXT NOT NULL,note TEXT NOT NULL)',
          'CREATE TABLE company_history(id INTEGER PRIMARY KEY,company_id TEXT NOT NULL REFERENCES companies(id),changed_at TEXT NOT NULL,old_value TEXT NOT NULL,new_value TEXT NOT NULL)',
          'CREATE TABLE outreach_jobs(job_id TEXT PRIMARY KEY REFERENCES jobs(id),created_at TEXT NOT NULL)',
          'CREATE TABLE job_channels(job_id TEXT REFERENCES jobs(id),channel TEXT NOT NULL,PRIMARY KEY(job_id,channel))',
          'CREATE TABLE application_requests(job_id TEXT PRIMARY KEY REFERENCES jobs(id),requested_at TEXT NOT NULL)',
          'CREATE TABLE imports(import_key TEXT PRIMARY KEY,imported_at TEXT NOT NULL)',
          'CREATE TABLE scan_runs(day TEXT PRIMARY KEY,started_at TEXT NOT NULL,updated_at TEXT NOT NULL,status TEXT NOT NULL)',
          'CREATE TABLE scan_steps(day TEXT REFERENCES scan_runs(day),source TEXT NOT NULL,status TEXT NOT NULL,updated_at TEXT NOT NULL,detail TEXT NOT NULL,PRIMARY KEY(day,source))',
          'CREATE TABLE feed_postings(source TEXT NOT NULL,url TEXT NOT NULL,fingerprint TEXT NOT NULL,last_seen TEXT NOT NULL,PRIMARY KEY(source,url))',
          'CREATE TABLE processed_issues(source TEXT NOT NULL,issue_id TEXT NOT NULL,published_at TEXT NOT NULL,processed_at TEXT NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(source,issue_id))',
        ]:
            db.execute(statement)
        db.execute('ALTER TABLE jobs ADD COLUMN company_id TEXT REFERENCES companies(id)')
        db.execute('ALTER TABLE jobs ADD COLUMN decision_at TEXT')
        for field in TRACKING:
            db.execute('ALTER TABLE jobs ADD COLUMN '+field+' TEXT NOT NULL DEFAULT ""')
        db.execute('ALTER TABLE review_history ADD COLUMN old_metadata TEXT NOT NULL DEFAULT "{}"')
        db.execute('ALTER TABLE review_history ADD COLUMN new_metadata TEXT NOT NULL DEFAULT "{}"')
        db.execute('ALTER TABLE review_history ADD COLUMN action TEXT NOT NULL DEFAULT "review"')
        for row in db.execute('SELECT * FROM jobs').fetchall():
            item = json.loads(row['payload'])
            if item.get('employer_url'):
                from review_queue import canonical
                db.execute('INSERT INTO official_links VALUES(?,?)',(canonical(item['employer_url']),row['id']))
            ident = ensure_company(db,item['company'])
            db.execute('UPDATE jobs SET company_id=? WHERE id=?',(ident,row['id']))
            db.execute('INSERT OR IGNORE INTO job_channels VALUES(?,?)',(row['id'],'opportunities'))
            if row['status'] in LEGACY:
                new = LEGACY[row['status']]
                db.execute('INSERT INTO review_history(job_id,changed_at,old_status,new_status,old_notes,new_notes,action) VALUES(?,?,?,?,?,?,?)',
                    (row['id'],now(),row['status'],new,row['notes'],row['notes'],'v2 status migration'))
                db.execute('UPDATE jobs SET status=? WHERE id=?',(new,row['id']))
            elif row['status'] not in STATUSES:
                raise ValueError('Unrecognized legacy status; migration stopped: '+row['status'])
        db.execute('PRAGMA user_version=2')
    migrate_identity(db,path)
    migrate_screening(db,path)
    migrate_archive(db,path)
    migrate_note_status(db,path)
    migrate_shortlist(db,path)


def migrate_shortlist(db,path):
    """v7 (2026-12-01): a fixed daily shortlist batch. shortlist_days = the day's first batch was made (even when nothing
    qualified, so a restart never makes a second one); shortlist_batch = which jobs were in it, in which section
    ('watchlist' = the user's watchlist companies, 'other' = the rest) and round (0 = first batch, 1 = first "Load more", ...). In the DB, not the browser, so laptop and desktop see the same batch.
    Old days stay (tiny; useful for "how many batches a day"). Additive; backed up first."""
    if db.execute('PRAGMA user_version').fetchone()[0]>=7:return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:backup(db,path,'before-v7-shortlist')
    with db:
        db.execute('BEGIN')
        db.execute('CREATE TABLE IF NOT EXISTS shortlist_days(day TEXT PRIMARY KEY,created_at TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS shortlist_batch(day TEXT NOT NULL REFERENCES shortlist_days(day),job_id TEXT NOT NULL REFERENCES jobs(id),'
                   'added_at TEXT NOT NULL,round INTEGER NOT NULL,section TEXT NOT NULL,PRIMARY KEY(day,job_id))')
        db.execute('PRAGMA user_version=7')


def migrate_note_status(db,path):
    """v6 (2026-12-01): each note keeps the contact status it set (outreach_notes.status), so a company's status can be
    worked out from its notes: the latest note that set one, else Not contacted. Backed up first. Notes written before
    carried it in the text ("... (status: Replied)" / "Status: Replied"): moved into the column."""
    if db.execute('PRAGMA user_version').fetchone()[0]>=6:return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:backup(db,path,'before-v6-note-status')
    with db:
        db.execute('BEGIN')
        db.execute('ALTER TABLE outreach_notes ADD COLUMN status TEXT')
        for row in db.execute('SELECT id,note FROM outreach_notes').fetchall():
            note, status = _split_status(row['note'])
            if status:
                db.execute('UPDATE outreach_notes SET note=?,status=? WHERE id=?', (note, status, row['id']))
        # every company with notes or a status set: no notes left means Not contacted
        for (ident,) in db.execute("SELECT company_id FROM outreach_notes UNION SELECT id FROM companies WHERE outreach_status<>'Not contacted'").fetchall():
            _sync_status(db, ident)
        db.execute('PRAGMA user_version=6')


def _split_status(text):
    """'no headcount (status: Replied)' -> ('no headcount', 'Replied'); 'Status: Replied' -> ('', 'Replied')."""
    m = re.fullmatch(r'(?s)(.*?)\s*\(status: ([^()]+)\)', text or '') or re.fullmatch(r'()Status: (.+)', text or '')
    if m and OUTREACH_OLD.get(m.group(2).strip(), m.group(2).strip()) in OUTREACH:
        return m.group(1).strip(), OUTREACH_OLD.get(m.group(2).strip(), m.group(2).strip())
    return text, None


def _sync_status(db, company_id):
    """Contact status = the status of the latest-dated note that set one; Not contacted if there is none (2026-12-01).
    A change is logged in company_history. Returns the status."""
    row = db.execute('SELECT * FROM companies WHERE id=?', (company_id,)).fetchone()
    if row is None:
        return None
    latest = db.execute("SELECT status FROM outreach_notes WHERE company_id=? AND status IS NOT NULL AND status<>'' "
                        "ORDER BY created_at DESC,id DESC LIMIT 1", (company_id,)).fetchone()
    status = latest['status'] if latest else OUTREACH[0]
    if status != row['outreach_status']:
        db.execute('UPDATE companies SET outreach_status=?,updated_at=? WHERE id=?', (status, now(), company_id))
        new = db.execute('SELECT * FROM companies WHERE id=?', (company_id,)).fetchone()
        db.execute('INSERT INTO company_history(company_id,changed_at,old_value,new_value) VALUES(?,?,?,?)',
                   (company_id, now(), json.dumps(dict(row)), json.dumps(dict(new))))
    return status


def migrate_archive(db,path):
    """v5 (2026-11-30): active vs archived jobs. Additive columns; backed up first.
    archived_at: when the daily sweep (archive.py) moved the job out of the working list, with archive_reason.
    compacted_at: when its long texts were dropped (14 days after archiving); the slim record stays for dedupe."""
    if db.execute('PRAGMA user_version').fetchone()[0]>=5:return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:backup(db,path,'before-v5-archive')
    with db:
        db.execute('BEGIN')
        for column in ('archived_at','archive_reason','compacted_at'):
            db.execute(f'ALTER TABLE jobs ADD COLUMN {column} TEXT')
        db.execute('CREATE INDEX IF NOT EXISTS jobs_archived ON jobs(archived_at)')
        db.execute('PRAGMA user_version=5')


def migrate_screening(db,path):
    """v4 (2026-11-26): AI screening results and the user's screening rules. Additive; backed up first."""
    if db.execute('PRAGMA user_version').fetchone()[0]>=4:return
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]:backup(db,path,'before-v4-screening')
    with db:
        db.execute('BEGIN')
        # One row per job and pass: what the screen decided and why (pass 2 ratings also go into the job payload).
        db.execute('CREATE TABLE screenings(job_id TEXT NOT NULL REFERENCES jobs(id),pass INTEGER NOT NULL,verdict TEXT NOT NULL,'
                   'reason_code TEXT NOT NULL DEFAULT "",reason TEXT NOT NULL DEFAULT "",model TEXT NOT NULL,screened_at TEXT NOT NULL,'
                   'detail TEXT NOT NULL DEFAULT "{}",PRIMARY KEY(job_id,pass))')
        # Rules come from the user's feedback; they only act once the user approves them (status 'active').
        db.execute('CREATE TABLE screening_rules(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,value TEXT NOT NULL,reason TEXT NOT NULL,'
                   'status TEXT NOT NULL,source_job_id TEXT REFERENCES jobs(id),created_at TEXT NOT NULL,decided_at TEXT)')
        db.execute('PRAGMA user_version=4')


def link_imports(db, items):
    # Called INSIDE ingest's transaction, never commits the parent's transaction.
    for item in items:
        from review_queue import canonical
        key = canonical(item['source_url']) + ('#item='+item['source_item_key'] if item.get('source_item_key') else '')
        job = db.execute('SELECT job_id FROM sources WHERE source_key=?',(key,)).fetchone()
        if not job:
            continue
        if item.get('employer_url'):
            db.execute('INSERT OR IGNORE INTO official_links VALUES(?,?)',(official_identity(item['employer_url']),job[0]))
            mapped=db.execute('SELECT job_id FROM official_links WHERE url=?',(official_identity(item['employer_url']),)).fetchone()[0]
            if mapped != job[0]: raise ValueError('Conflicting official requisition mapping')
        payload = json.loads(db.execute('SELECT payload FROM jobs WHERE id=?',(job[0],)).fetchone()[0])
        ident = ensure_company(db,payload['company'])
        db.execute('UPDATE jobs SET company_id=? WHERE id=?',(ident,job[0]))
        channel = item.get('channel','opportunities')
        if channel not in ('opportunities','watchlist'):
            raise ValueError('Invalid discovery channel')
        db.execute('INSERT OR IGNORE INTO job_channels VALUES(?,?)',(job[0],channel))


def import_watchlist(db, path, approved_names=None):
    key='watchlist-v2-initial'
    if db.execute('SELECT 1 FROM imports WHERE import_key=?',(key,)).fetchone():
        return 0
    with Path(path).open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    if approved_names is None:
        policy=Path(path).with_name('approved-watchlist.json')
        approved_names=json.loads(policy.read_text(encoding='utf-8'))['approved_names'] if policy.exists() else []
    approved_names={name.strip().casefold() for name in approved_names}
    with db:
        for row in rows:
            ident=ensure_company(db,row['company'])
            old=db.execute('SELECT payload FROM companies WHERE id=?',(ident,)).fetchone()
            payload=json.loads(old[0]); payload.update({**row,'provider':row['ats'],'import_provenance':str(path)})
            approved=row['company'].strip().casefold() in approved_names
            if approved:
                payload['watchlist_approval']={'by':'the user','basis':'Original Companies to watch worksheet','recorded_at':now()}
            else:
                payload['watchlist_review_status']='awaiting_approval'
            db.execute('UPDATE companies SET payload=?,active=?,updated_at=? WHERE id=?',(json.dumps(payload),int(approved),now(),ident))
        db.execute('INSERT INTO imports VALUES(?,?)',(key,now()))
    return len(rows)


def display_links(job):
    """One official action plus distinct discovery links; full provenance stays in sources."""
    sources=job.get('sources',[])
    official=job.get('employer_url') or next((s['url'] for s in sources if s['platform'].lower().startswith('official careers:')),None)
    output=[];seen=set()
    if official:
        output.append({'url':official,'label':'Official application'})
        seen.add(official_identity(official))
    for source in sources:
        identity=official_identity(source['url'])
        if identity in seen or (official and source['platform'].lower().startswith('official careers:')):
            continue
        seen.add(identity)
        output.append({'url':source['url'],'label':source['platform']})
    return output


# Employer wording that rules out sponsorship (the user, 2026-11-25: an explicit US work-authorization
# requirement is treated like "no sponsorship"). Flagged and listed last; ratings are never changed.
_US = r'(?:the\s+)?(?:United\s+States|U\.\s?S\.?(?:\s?A\.?)?|USA?)\b'
NO_SPONSORSHIP = [re.compile(p, re.I) for p in (
    r'without\s+(?:the\s+)?(?:need\s+(?:for|of)\s+|needing\s+|requiring\s+|requirement\s+(?:for|of)\s+)?(?:\w+\s+){0,4}(?:visa\s+|immigration\s+|employment\s+)?sponsorship',
    r'(?:will\s+not|won[\'’]?t|cannot|can[\'’]?t|can\s+not|does\s+not|do\s+not|doesn[\'’]?t|is\s+unable\s+to|are\s+unable\s+to|unable\s+to|not\s+able\s+to)\s+(?:\w+\s+){0,3}sponsor',
    r'(?:visa\s+|immigration\s+|work\s+|employment\s+)?sponsorship\s+(?:is\s+|will\s+)?(?:not\s+(?:be\s+)?(?:available|offered|provided|possible|supported)|unavailable)\b',
    r'\bno\s+(?:visa\s+|immigration\s+|work\s+)?sponsorship',
    r'\bnot\s+(?:eligible\s+for|offering|provide|providing)\s+(?:visa\s+|immigration\s+)?sponsorship',
)]
US_AUTHORIZATION = [re.compile(p, re.I) for p in (
    r'(?:must|required\s+to|need\s+to|should)\s+(?:be\s+)?(?:legally\s+)?(?:authori[sz]ed|eligible)\s+to\s+work\s+(?:for\s+any\s+employer\s+)?in\s+' + _US,
    r'(?:legal\s+)?authori[sz]ation\s+to\s+work\s+(?:for\s+any\s+(?:U\.?S\.?\s+|US\s+)?employer|in\s+' + _US + r')',
    _US + r'\s+work\s+authori[sz]ation\s+(?:is\s+)?(?:required|needed)',
    r'(?:must\s+be\s+(?:a\s+)?' + _US + r'\s+citizen|' + _US + r'\s+citizenship\s+(?:is\s+)?required)',
)]


def _region(location):
    """'US' or 'International' (dashboard grouping; shared location rules in watchlist/watchlist_check.py)."""
    import sys
    if str(REPO / 'watchlist') not in sys.path:
        sys.path.insert(0, str(REPO / 'watchlist'))
    from watchlist_check import region
    return region(location)


def _plain(text):
    text = html.unescape(html.unescape(text or ''))
    text = re.sub(r'(?i)<br\s*/?>|</?(p|li|ul|ol|div|h\d|tr)\b[^>]*>', '\n', text)
    return re.sub(r'[ \t\r\f\v\xa0]+', ' ', re.sub(r'<[^>]+>', ' ', text))


def _quote(text, m):
    """The employer's sentence around a match, verbatim."""
    start = max(text.rfind('\n', 0, m.start()), text.rfind('. ', 0, m.start()) + 1, m.start() - 220)
    end = min([i for i in (text.find('\n', m.end()), text.find('. ', m.end())) if i != -1] + [m.end() + 220, len(text)])
    return text[start:end + (1 if text[end:end + 1] == '.' else 0)].strip(' .\n') + '.'


_AUTH_CACHE = {}


def work_authorization(job):
    """{'level': 'no-sponsorship'|'us-authorization', 'quote': ...} when the JD/evidence rules out sponsorship, else None.
    Cached by the exact texts (the regex scan is the slowest part of a dashboard page load); a changed JD is rescanned."""
    key = tuple(job.get(k) or '' for k in ('description', 'raw_description', 'evidence', 'sponsorship'))
    if key not in _AUTH_CACHE:
        if len(_AUTH_CACHE) > 20000:
            _AUTH_CACHE.clear()
        _AUTH_CACHE[key] = _work_authorization(job)
    found = _AUTH_CACHE[key]
    return dict(found) if found else None


def _work_authorization(job):
    texts = [('job description', _plain(job.get('description')) + '\n' + _plain(job.get('raw_description'))),
             ('screening notes', _plain(job.get('evidence')) + '\n' + _plain(job.get('sponsorship')))]
    for level, patterns in (('no-sponsorship', NO_SPONSORSHIP), ('us-authorization', US_AUTHORIZATION)):
        for source, text in texts:
            for pattern in patterns:
                m = pattern.search(text)
                if m:
                    return dict(level=level, quote=_quote(text, m), source=source)
    return None


STATUS_WORDS = {'new': 'Skip undone', 'saved': 'Saved', 'applied': 'Applied', 'interviewing': 'Interviewing', 'offer': 'Offer',
                'rejected': 'Rejected', 'closed': 'Posting closed', 'skipped': 'Skipped'}


def _et_day(stamp, as_text=True):
    """'2026-12-01T00:30:00+00:00' -> '30 Nov 2026': the day in New York (US Eastern rules since 2007; Windows Python
    has no time-zone database, so no zoneinfo)."""
    from datetime import date, timedelta
    try:
        utc = datetime.fromisoformat(stamp).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return str(stamp)[:10]
    def sunday(month, n):
        first = date(utc.year, month, 1)
        return 1 + (6 - first.weekday()) % 7 + 7 * (n - 1)
    begin = datetime(utc.year, 3, sunday(3, 2), 7, tzinfo=timezone.utc)
    end = datetime(utc.year, 11, sunday(11, 1), 6, tzinfo=timezone.utc)
    local = utc + timedelta(hours=-4 if begin <= utc < end else -5)
    return f'{local.day} {local:%b %Y}' if as_text else local.date().isoformat()


def _day_text(day):
    """'2026-11-27' -> '27 Nov 2026' (a date the user entered, no time zone involved)."""
    from datetime import date
    d = date.fromisoformat(day)
    return f'{d.day} {d:%b %Y}'


# Statuses that ask the user when it happened (2026-11-30): the user often records them days later.
DATED_STATUSES = ('applied', 'interviewing', 'offer', 'rejected')


def check_happened_on(day):
    """A date the user entered for a status change: YYYY-MM-DD, not in the future (New York), not before 2025."""
    from datetime import date
    try:
        d = date.fromisoformat(day) if isinstance(day, str) and len(day) == 10 else None
    except ValueError:
        d = None
    if d is None:
        raise ValueError('Date must look like 2026-11-27')
    today = date.fromisoformat(_et_day(now(), as_text=False))
    if d > today:
        raise ValueError('That date is in the future')
    if d.year < 2025:
        raise ValueError('That date is too far back')
    return d.isoformat()


def status_trail(history):
    """Spreadsheet-style remark of status changes, latest first:
    'Rejected on 30 Nov 2026 (without interview) · Applied on 29 Nov 2026 · Skipped on 28 Nov 2026, reason: Too junior'."""
    return ' · '.join(status_steps(history))


def status_steps(history):
    """The status changes as separate lines, latest first. Uses the date the user entered ("happened_on")
    when there is one, else the day the user clicked (New York)."""
    parts = []
    for h in history:
        if h['new_status'] == h['old_status'] or h['new_status'] not in STATUS_WORDS:
            continue
        if h['new_status'] == 'new' and h['old_status'] != 'skipped':   # e.g. old data migrations: not a decision
            continue
        try:
            meta = json.loads(h.get('new_metadata') or '{}')
        except ValueError:
            meta = {}
        try:
            day = _day_text(meta['happened_on']) if meta.get('happened_on') else _et_day(h['changed_at'])
        except ValueError:
            day = _et_day(h['changed_at'])
        text = f"{STATUS_WORDS[h['new_status']]} on {day}"
        if h['new_status'] == 'skipped' and meta.get('skip_reason'):
            reason = skip_label(meta['skip_reason'])
            text += ', reason: ' + (reason if len(reason) <= 80 else reason[:79].rstrip() + '…')
            if meta.get('skip_comment'):
                comment = meta['skip_comment']
                text += ' — comments: ' + (comment if len(comment) <= 80 else comment[:79].rstrip() + '…')
        if h['new_status'] == 'rejected' and meta.get('outcome'):
            text += f" ({meta['outcome']})"
        parts.append(text)
    return list(reversed(parts))


def skip_label(skip_reason):
    """'too_junior' -> 'Too junior'; 'other: role is sales' -> 'Other: role is sales'; free text stays as written."""
    code = skip_code(skip_reason)
    if not code:
        return skip_reason or ''
    note = skip_reason.split(':', 1)[1].strip() if ':' in skip_reason else ''
    return SKIP_CODES[code] + (': ' + note if note else '')


def enrich(db, jobs):
    for job in jobs:
        row=db.execute('SELECT * FROM jobs WHERE id=?',(job['id'],)).fetchone()
        job.update({k:row[k] for k in ('company_id','decision_at',*TRACKING)})
        job['channels']=[r[0] for r in db.execute('SELECT channel FROM job_channels WHERE job_id=?',(job['id'],))]
        job['networking']=bool(db.execute('SELECT 1 FROM outreach_jobs WHERE job_id=?',(job['id'],)).fetchone())
        job['application_requested']=bool(db.execute('SELECT 1 FROM application_requests WHERE job_id=?',(job['id'],)).fetchone())
        job['history']=[dict(r) for r in db.execute('SELECT * FROM review_history WHERE job_id=? ORDER BY id',(job['id'],))]
        job['status_steps']=status_steps(job['history'])
        job['notes_log']=[dict(n) for n in db.execute('SELECT id,created_at,note,status FROM outreach_notes WHERE job_id=? ORDER BY created_at DESC,id DESC',(job['id'],))]
        if row['status']=='skipped':   # the comments given with the current skip
            last=next((h for h in reversed(job['history']) if h['new_status']=='skipped'),None)
            try: job['skip_comment']=json.loads(last['new_metadata'] or '{}').get('skip_comment','') if last else ''
            except ValueError: job['skip_comment']=''
        job['status_trail']=' · '.join(job['status_steps'])
        job['display_links']=display_links(job)
        job['work_authorization']=work_authorization(job)
        job['region']=_region(job.get('location'))
        s=job['screening']; weight=s['assessed_weight']
        fit=round(100*s['points']/weight,1) if weight else None
        job['assessed_fit']=fit
        job['fit_band']=('Unassessed' if fit is None else 'Strong match' if fit>=85 else 'Good match' if fit>=70 else 'Stretch opportunity' if fit>=55 else 'Deprioritize')
        if fit is None:
            for historic in db.execute('SELECT payload,observed_at FROM observations WHERE job_id=? ORDER BY observed_at DESC',(job['id'],)):
                previous=json.loads(historic['payload'])
                if previous.get('screening',{}).get('assessed_weight',0):
                    job['previous_assessment']={k:previous.get(k) for k in ('ratings','screening','recommendation','evidence')}
                    job['previous_assessment']['observed_at']=historic['observed_at']
                    break
    return jobs


def companies(db):
    result=[]
    for r in db.execute('SELECT * FROM companies ORDER BY name COLLATE NOCASE'):
        c=json.loads(r['payload']);c.update(dict(r));c.pop('payload');c['outreach_status']=OUTREACH_OLD.get(c['outreach_status'],c['outreach_status'])
        c['notes_log']=[dict(n) for n in db.execute("SELECT n.*,json_extract(j.payload,'$.role') AS role FROM outreach_notes n "
                                                     "LEFT JOIN jobs j ON j.id=n.job_id WHERE n.company_id=? ORDER BY n.created_at,n.id",(c['id'],))]
        result.append(c)
    return result


def update_company(db, item, *, commit=True, allow_watchlist_change=False, approval_evidence=None):
    if not isinstance(item,dict): raise ValueError('Expected a company object')
    ident=item.get('id')
    if ident:
        old=db.execute('SELECT * FROM companies WHERE id=?',(ident,)).fetchone()
        if not old: raise ValueError('Unknown company')
        name=old['name']
    else:
        name=item.get('name','')
        if not isinstance(name,str): raise ValueError('Company name must be text')
        name=name.strip()
        if not name or len(name)>200: raise ValueError('Company name required')
        ident=company_id(name)
        old=db.execute('SELECT * FROM companies WHERE id=?',(ident,)).fetchone()
    for flag in ('active','outreach_active'):
        if flag in item and item[flag] not in (True,False,0,1): raise ValueError('Invalid company flag')
    status=item.get('outreach_status',old['outreach_status'] if old else OUTREACH[0])
    status=OUTREACH_OLD.get(status,status)
    if status not in OUTREACH: raise ValueError('Invalid outreach status')
    note=item.get('note','')
    if not isinstance(note,str) or len(note)>10000: raise ValueError('Invalid note')
    payload=json.loads(old['payload']) if old else {}
    for field in ('website','careers_url','provider','slug','hiringcafe_name','industry','business_model','customer_segment','funding','stability','sponsorship','research_date','interest','relevance','outreach_angle','evidence_url','priority','watchlist_review_status','watchlist_review_reason'):
        if field in item:
            value=item[field]
            if not isinstance(value,str) or len(value)>10000: raise ValueError('Invalid '+field)
            if field.endswith('url') or field=='website':
                if value:
                    from review_queue import canonical
                    value=canonical(value)
            payload[field]=value
    active=int(item.get('active',old['active'] if old else False))
    if bool(active) != bool(old and old['active']):
        if allow_watchlist_change is not True or not isinstance(approval_evidence,str) or not approval_evidence.strip():
            raise ValueError('The user must explicitly approve changes to active monitoring membership')
        payload['watchlist_last_membership_decision']={'by':'the user','active':bool(active),'basis':approval_evidence.strip(),'recorded_at':now()}
        if active:
            payload['watchlist_approval']=payload['watchlist_last_membership_decision']
            payload.pop('watchlist_review_status',None)
    outreach=int(item.get('outreach_active',old['outreach_active'] if old else True))
    with (db if commit else nullcontext()):
        ensure_company(db,name)
        new=dict(name=name,payload=payload,active=active,outreach_active=outreach,outreach_status=status)
        db.execute('UPDATE companies SET payload=?,active=?,outreach_active=?,outreach_status=?,updated_at=? WHERE id=?',(json.dumps(payload),active,outreach,status,now(),ident))
        db.execute('INSERT INTO company_history(company_id,changed_at,old_value,new_value) VALUES(?,?,?,?)',(ident,now(),json.dumps(dict(old) if old else {}),json.dumps(new)))
        if note.strip():
            db.execute('INSERT INTO outreach_notes(company_id,created_at,note) VALUES(?,?,?)',(ident,now(),note.strip()))
    return ident


# "Add to watchlist" on a job card (2026-11-30). The user's click is the explicit approval; the job it came from is recorded.
ATS_LINKS = (('greenhouse', re.compile(r'^https?://(?:boards|job-boards)\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/', re.I)),
             ('greenhouse', re.compile(r'^https?://boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)/', re.I)),
             ('ashby', re.compile(r'^https?://jobs\.ashbyhq\.com/([^/?#]+)', re.I)),
             ('lever', re.compile(r'^https?://jobs\.lever\.co/([^/?#]+)', re.I)))


def ats_candidates(urls):
    """(provider, slug) pairs found in job links, in order, without repeats."""
    from urllib.parse import unquote
    found = []
    for url in urls:
        for provider, pattern in ATS_LINKS:
            m = pattern.match(url or '')
            if m and (provider, unquote(m.group(1))) not in found:
                found.append((provider, unquote(m.group(1))))
    return found


def _fetch_json(url):
    from urllib.request import Request, urlopen
    with urlopen(Request(url, headers={'User-Agent': 'personal-recruiting-watchlist/2.0'}), timeout=15) as r:
        return json.loads(r.read())


def feed_works(provider, slug, fetch=None):
    """True if the public job feed answers with a job list (an empty board counts)."""
    import sys
    if str(REPO / 'watchlist') not in sys.path:
        sys.path.insert(0, str(REPO / 'watchlist'))
    from watchlist_check import FEEDS
    try:
        data = (fetch or _fetch_json)(FEEDS[provider].format(slug=slug))
    except Exception:
        return False
    return isinstance(data, list) if provider == 'lever' else isinstance(data, dict) and isinstance(data.get('jobs'), list)


FEED_PROVIDERS = ('greenhouse', 'ashby', 'lever', 'workday')


def has_feed(payload):
    provider = str(payload.get('provider') or '').lower()
    if provider == 'workday':   # the slug or the careers link must be a Workday site
        return bool(_workday().board(payload.get('slug') or '') or _workday().board(payload.get('careers_url') or ''))
    return provider in FEED_PROVIDERS and bool(payload.get('slug'))


def _workday():
    import sys
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    import workday
    return workday


def workday_works(board, call=None):
    """True if the Workday careers site answers with a job list (2026-12-04)."""
    try:
        data = (call or _workday().http)(board['api'] + '/jobs', dict(appliedFacets={}, limit=1, offset=0, searchText=''))
    except Exception:
        return False
    return isinstance(data, dict) and isinstance(data.get('jobPostings'), list)


def _feed_for(db, ident, payload, urls, fetch=None, workday_call=None):
    """(changes, message) to make a monitored company checkable: its existing Greenhouse/Ashby/Lever/Workday feed, else
    one found in its careers link or job links (checked live), else a HiringCafe search by name. Companies listed as
    manual_only in watchlist/hiringcafe-searches.json (Cindermere) or already searched there are left as they are."""
    name = payload.get('name') or ''
    if has_feed(payload):
        return {}, f"{name}: its {payload['provider'].capitalize()} job feed is checked on every run."
    for provider, slug in ats_candidates(urls):
        if feed_works(provider, slug, fetch):
            return dict(provider=provider, slug=slug), f'{name}: its {provider.capitalize()} job feed is checked on every run.'
    seen = set()
    for url in [payload.get('careers_url')] + list(urls):
        board = _workday().board(url or '')
        if board and board['url'] not in seen:
            seen.add(board['url'])
            if workday_works(board, workday_call):
                return dict(provider='workday', slug=board['url']), f'{name}: its Workday careers site is checked on every run.'
    searches = json.loads((REPO / 'watchlist' / 'hiringcafe-searches.json').read_text(encoding='utf-8')) if (REPO / 'watchlist' / 'hiringcafe-searches.json').exists() else {}
    listed = {k.casefold() for k in (searches.get('watchlist_companies') or {}) if not k.startswith('_')}
    manual = {k.casefold() for k in (searches.get('manual_only') or {}) if not k.startswith('_')}
    if name.casefold() in manual:
        return {}, f'{name}: no job feed; stays a check by hand (see Today\'s sources).'
    if name.casefold() in listed or payload.get('hiringcafe_name'):
        return {}, f'{name}: no public job feed; every run searches HiringCafe for it.'
    return dict(hiringcafe_name=name), f'{name}: no public job feed found, so every run searches HiringCafe for "{name}".'


def _company_urls(db, ident):
    urls = []
    for (p,) in db.execute('SELECT payload FROM jobs WHERE company_id=?', (ident,)):
        j = json.loads(p)
        urls += [j.get('employer_url'), j.get('source_url')]
    return urls + [r[0] for r in db.execute('SELECT s.url FROM sources s JOIN jobs j ON j.id=s.job_id WHERE j.company_id=?', (ident,))]


def setup_feed(db, ident, fetch=None, workday_call=None):
    """After monitoring is switched on (dashboard switch), make sure the scan can check the company. Returns a message."""
    row = db.execute('SELECT * FROM companies WHERE id=?', (ident,)).fetchone()
    if row is None or not row['active']:
        return ''
    payload = dict(json.loads(row['payload'] or '{}'), name=row['name'])
    changes, message = _feed_for(db, ident, payload, _company_urls(db, ident), fetch, workday_call)
    if changes:
        update_company(db, dict(id=ident, **changes))
    return message


def setup_missing_feeds(db, fetch=None, workday_call=None):
    """Launcher step (2026-12-01): monitored companies with neither a job feed nor a HiringCafe search get one, so they
    don't sit on the "check by hand" list. Since 2026-12-04 a company searched on HiringCafe whose careers link is a
    Workday site also gets its Workday feed (HiringCafe then searches it only when Workday fails). Returns the names."""
    done = []
    for row in db.execute('SELECT id,name,payload FROM companies WHERE active=1').fetchall():
        p = json.loads(row['payload'] or '{}')
        if has_feed(p) or (p.get('hiringcafe_name') and not _workday().board(p.get('careers_url') or '')):
            continue
        before = dict(p)
        setup_feed(db, row['id'], fetch, workday_call)
        after = json.loads(db.execute('SELECT payload FROM companies WHERE id=?', (row['id'],)).fetchone()[0])
        if after != before:
            done.append(row['name'])
    return done


def add_to_watchlist(db, job_id, *, fetch=None):
    """Turn on monitoring for the job's company. Uses the company's Greenhouse/Ashby/Lever feed when one of the job's
    links points to a working one; otherwise each run searches HiringCafe for the company by name. Returns a message."""
    row = db.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown job')
    job = json.loads(row['payload'])
    name = (job.get('company') or '').strip()
    if not name or name.casefold() == 'unknown company':
        raise ValueError('This job has no company name')
    ident = company_id(name)
    old = db.execute('SELECT * FROM companies WHERE id=?', (ident,)).fetchone()
    if old and old['active']:
        return f'{name} is already on your watchlist.'
    payload = dict(json.loads(old['payload']) if old else {}, name=canonical_company(name))
    item = {'id': ident} if old else {'name': name}
    item['active'] = True
    urls = [job.get('employer_url'), job.get('source_url')] + [r[0] for r in db.execute('SELECT url FROM sources WHERE job_id=?', (job_id,))]
    changes, message = _feed_for(db, ident, payload, urls, fetch)
    item.update(changes)
    update_company(db, item, allow_watchlist_change=True,
                   approval_evidence=f'"Add to watchlist" on the job card "{job.get("role", "")}" ({job_id}) in the local dashboard')
    rest = message.split(': ', 1)[1]
    return f'{canonical_company(name)} added to your watchlist. ' + rest[:1].upper() + rest[1:]


def add_company_note(db, company_id, note, day=None, status=None):
    """A dated note on a company (2026-12-01), e.g. "Reached out to the recruiter, waiting" or "Spoke to Jane: no headcount".
    day = when it happened (YYYY-MM-DD, default today; stored as noon New York that day). status = the contact status this
    note records (optional). The company's status follows its notes (_sync_status). Append-only; shown in both tabs."""
    row = db.execute('SELECT * FROM companies WHERE id=?', (company_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown company')
    note = (note or '').strip() if isinstance(note, str) else ''
    if len(note) > 5000:
        raise ValueError('Note too long (up to 5,000 characters)')
    status = OUTREACH_OLD.get(status, status) if status else None
    if status is not None and status not in OUTREACH:
        raise ValueError('Invalid outreach status')
    if not note and not status:
        raise ValueError('Type a note or pick a status')
    with db:
        db.execute('INSERT INTO outreach_notes(company_id,job_id,created_at,note,status) VALUES(?,?,?,?,?)',
                   (company_id, None, _note_day_stamp(day), note, status))
        _sync_status(db, company_id)


def _note_day_stamp(day, keep=None):
    """created_at for a note dated `day` (YYYY-MM-DD): now if today, noon New York otherwise; `keep` if the day is unchanged."""
    today = _et_day(now(), as_text=False)
    day = check_happened_on(day) if day else today
    if keep and _et_day(keep, as_text=False) == day:
        return keep
    return now() if day == today else f'{day}T17:00:00+00:00'


def edit_note(db, note_id, note, day=None, status=False):
    """Fix a note's text, date or status (2026-12-01; status=False = leave as is, None/'' = none). The previous version
    goes into company_history (kind note_edited); the company's status is worked out again from its notes."""
    row = db.execute('SELECT * FROM outreach_notes WHERE id=?', (note_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown note')
    note = note.strip() if isinstance(note, str) else ''
    if len(note) > 5000:
        raise ValueError('Note too long (up to 5,000 characters)')
    status = row['status'] if status is False else (OUTREACH_OLD.get(status, status) or None)
    if status is not None and status not in OUTREACH:
        raise ValueError('Invalid outreach status')
    if not note and not status:
        raise ValueError('Type a note or pick a status, or use Delete')
    new = dict(row, note=note, status=status, created_at=_note_day_stamp(day, keep=row['created_at']))
    if (new['note'], new['created_at'], new['status']) == (row['note'], row['created_at'], row['status']):
        return
    with db:
        db.execute('UPDATE outreach_notes SET note=?,created_at=?,status=? WHERE id=?', (new['note'], new['created_at'], status, note_id))
        db.execute('INSERT INTO company_history(company_id,changed_at,old_value,new_value) VALUES(?,?,?,?)',
                   (row['company_id'], now(), json.dumps(dict(kind='note_edited', **dict(row))), json.dumps(dict(kind='note_edited', **new))))
        _sync_status(db, row['company_id'])


def delete_note(db, note_id):
    """Take a note off the cards (2026-12-01). A full copy stays in company_history (kind note_deleted), so it can be
    restored. The contact status is worked out again from the remaining notes (none left: Not contacted)."""
    row = db.execute('SELECT * FROM outreach_notes WHERE id=?', (note_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown note')
    with db:
        db.execute('INSERT INTO company_history(company_id,changed_at,old_value,new_value) VALUES(?,?,?,?)',
                   (row['company_id'], now(), json.dumps(dict(kind='note_deleted', **dict(row))), json.dumps(dict(kind='note_deleted', deleted_by='the user'))))
        db.execute('DELETE FROM outreach_notes WHERE id=?', (note_id,))
        _sync_status(db, row['company_id'])


def add_job_note(db, job_id, note):
    """A dated note on a job (2026-11-30), e.g. what an insider said before an interview. Append-only; kept with the
    company too (outreach_notes.job_id), so it also shows under Networking & Outreach. Brings an archived job back."""
    if not isinstance(note, str) or not note.strip() or len(note) > 5000:
        raise ValueError('Type a note (up to 5,000 characters)')
    row = db.execute('SELECT company_id,payload FROM jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown job')
    with db:
        ident = row['company_id'] or ensure_company(db, json.loads(row['payload'])['company'])
        db.execute('INSERT INTO outreach_notes(company_id,job_id,created_at,note) VALUES(?,?,?,?)', (ident, job_id, now(), note.strip()))
        db.execute('UPDATE jobs SET archived_at=NULL,archive_reason=NULL WHERE id=?', (job_id,))


def review(db, job_id, status, notes, *, action='review', confirmed_submission=False, happened_on=None, skip_comment='', **metadata):
    if status not in STATUSES or not isinstance(notes,str) or len(notes)>10000:
        raise ValueError('Invalid status or notes')
    if action not in ('review','save','skip','network','apply'):
        raise ValueError('Invalid action')
    old=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
    if old is None: raise ValueError('Unknown job')
    redirect=db.execute('SELECT canonical_id FROM job_redirects WHERE duplicate_id=?',(job_id,)).fetchone()
    if redirect:raise ValueError('This job has a preserved duplicate alias; refresh the dashboard to review its canonical record')
    if status=='applied' and old['status']!='applied' and confirmed_submission is not True:
        raise ValueError('Applied requires the user to confirm actual submission')
    unknown=set(metadata)-set(TRACKING)
    if unknown: raise ValueError('Unknown tracking fields')
    values={k:metadata.get(k,old[k]) for k in TRACKING}
    if not all(isinstance(v,str) and len(v)<=10000 for v in values.values()): raise ValueError('Invalid tracking value')
    if values['applied_at']!=old['applied_at'] and confirmed_submission is not True:
        raise ValueError('Application date requires confirmed submission')
    # The day it actually happened (e.g. a rejection email read days later). Only for a change into a dated status.
    if happened_on not in (None,''):
        if status not in DATED_STATUSES or status==old['status']:
            raise ValueError('A date can only be given when moving a job to applied, interviewing, offer or rejected')
        happened_on=check_happened_on(happened_on)
        if status=='applied': values['applied_at']=happened_on
    else:
        happened_on=None
    # Optional comments on a skip (2026-11-30), e.g. what the skip should NOT be read as. Kept in the history row.
    if not isinstance(skip_comment,str) or len(skip_comment)>1000: raise ValueError('Invalid skip comment')
    skip_comment=skip_comment.strip()
    if skip_comment and status!='skipped': raise ValueError('Comments can only be given when skipping a job')
    if status=='applied' and not values['applied_at']: values['applied_at']=now()
    before={k:old[k] for k in TRACKING}
    with db:
        if (old['status'],old['notes'],before)!=(status,notes,values):
            db.execute('INSERT INTO review_history(job_id,changed_at,old_status,new_status,old_notes,new_notes,old_metadata,new_metadata,action) VALUES(?,?,?,?,?,?,?,?,?)',
                (job_id,now(),old['status'],status,old['notes'],notes,json.dumps(before),json.dumps(dict(values,**({'happened_on':happened_on} if happened_on else {}),**({'skip_comment':skip_comment} if skip_comment else {}))),action))
            fields=','.join(k+'=?' for k in TRACKING)
            # Any decision of the user's brings an archived job back into the working list.
            db.execute('UPDATE jobs SET archived_at=NULL,archive_reason=NULL,status=?,notes=?,review_updated=?,decision_at=?,'+fields+' WHERE id=?',
                (status,notes,now(),happened_on or now(),*values.values(),job_id))
        if action=='network':
            db.execute('INSERT OR IGNORE INTO outreach_jobs VALUES(?,?)',(job_id,now()))
        code=skip_code(values['skip_reason'])
        if status=='skipped' and code in COMPANY_RULE_CODES:
            # Feedback -> proposed rule (e.g. "IBM: states no sponsorship -> exclude IBM"). Acts only after approval.
            company=json.loads(old['payload']).get('company','')
            detail=values['skip_reason'].split(':',1)[1].strip() if ':' in values['skip_reason'] else ''
            propose_rule(db,'company',company,(SKIP_CODES[code]+(': '+detail if detail else '')),job_id,commit=False)
        if action=='apply':
            db.execute('INSERT INTO application_requests VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET requested_at=excluded.requested_at',(job_id,now()))


SKIP_CODES = {
    'no_sponsorship': 'No sponsorship / requires US work authorization',
    'company': 'Not interested in this company',
    'too_senior': 'Too senior', 'too_junior': 'Too junior', 'wrong_function': 'Wrong function / not my kind of role',
    'skills': 'Missing core experience / skills',
    'industry': 'Industry not a fit', 'location': 'Location / on-site requirement', 'pay': 'Pay too low',
    'timing': 'Not the right time (my timing, not the role)', 'already_applied': 'Already applied elsewhere / duplicate', 'closed': 'Posting closed',
    'other': 'Other',
}
RULE_KINDS = ('company', 'title', 'note')   # company: exclude by company; title: exclude titles containing a phrase; note: guidance for the AI screen
COMPANY_RULE_CODES = ('no_sponsorship', 'company')
# 'timing' (2026-11-30): a clean-up skip for roles the user can't pursue at this point of the user's search (e.g. Foxfield's limit on
# applications per 60-90 days, before spring core recruiting from late Feb). It says nothing about the role, so it never
# proposes a rule and must be left out of any skip-pattern review. Otherwise an ordinary skip.
# 'already_applied' (2026-12-01, the user): used on roles the user likes (the user applied to it or a duplicate), so it must not
# read as a dislike. 'closed' left alone: closed postings are archived anyway.
# 'skills' (2026-12-02, the user): the role is the right kind, but its core requirement is experience the user lacks or doesn't
# want to build on (e.g. X years of management consulting, technical PM). Ordinary feedback for the AI screen; the detail
# (which experience) is what makes it useful. Never a company rule: other roles at the same company stay wanted.
NOT_FEEDBACK_CODES = ('timing', 'already_applied')


def skip_code(skip_reason):
    code = (skip_reason or '').split(':', 1)[0].strip()
    return code if code in SKIP_CODES else ''


def screening_rules(db, status=None):
    sql = 'SELECT * FROM screening_rules' + (' WHERE status=?' if status else '') + ' ORDER BY status<>"proposed",id DESC'
    return [dict(r) for r in db.execute(sql, (status,) if status else ())]


def propose_rule(db, kind, value, reason, source_job_id=None, *, commit=True):
    """A suggested rule from the user's feedback. Inactive until the user approves it on the dashboard."""
    if kind not in RULE_KINDS or not isinstance(value, str) or not value.strip() or len(value) > 300 or len(reason or '') > 1000:
        raise ValueError('Invalid rule')
    value = value.strip()
    if db.execute('SELECT 1 FROM screening_rules WHERE kind=? AND lower(value)=lower(?)', (kind, value)).fetchone():
        return None
    with (db if commit else nullcontext()):
        cur = db.execute('INSERT INTO screening_rules(kind,value,reason,status,source_job_id,created_at) VALUES(?,?,?,?,?,?)',
                         (kind, value, reason or '', 'proposed', source_job_id, now()))
    return cur.lastrowid


def update_rule(db, payload):
    """Dashboard: approve / turn off / re-activate a rule, or add one directly (the user's own rule is active at once)."""
    if payload.get('id') is not None:
        if payload.get('status') not in ('active', 'off'):
            raise ValueError('Rules can be made active or turned off')
        with db:
            if not db.execute('UPDATE screening_rules SET status=?,decided_at=? WHERE id=?', (payload['status'], now(), int(payload['id']))).rowcount:
                raise ValueError('Unknown rule')
        return
    rule = propose_rule(db, payload.get('kind'), payload.get('value'), payload.get('reason', ''))
    if rule:
        update_rule(db, dict(id=rule, status='active'))


def logo_files(db):
    """{company_id: file} for logos downloaded by logos.py into <data>/logos/."""
    folder=db_file(db).parent/'logos'
    try:
        index=json.loads((folder/'index.json').read_text(encoding='utf-8'))
    except (OSError,ValueError):
        return {}
    return {cid:e['file'] for cid,e in index.items() if isinstance(e,dict) and e.get('file') and (folder/e['file']).is_file()}


def state(db):
    from review_queue import records
    latest=db.execute('SELECT * FROM scan_runs ORDER BY day DESC LIMIT 1').fetchone()
    steps=[dict(r) for r in db.execute('SELECT * FROM scan_steps WHERE day=? ORDER BY source',(latest['day'],))] if latest else []
    return dict(jobs=records(db),companies=companies(db),statuses=STATUSES,outreach_statuses=OUTREACH,
                scan=dict(latest) if latest else None,steps=steps,logos=sorted(logo_files(db)),
                rules=screening_rules(db),skip_codes=SKIP_CODES,shortlist_size=_shortlist_size(),
                shortlist=shortlist_state(db),progress=progress_counts(db),
                active_min_fit=_screening_setting('active_min_fit',55),
                archived_total=db.execute('SELECT COUNT(*) FROM jobs WHERE archived_at IS NOT NULL').fetchone()[0])


def _screening_setting(key, default):
    try:
        return json.loads((Path(__file__).resolve().parent.parent/'watchlist'/'screening.json').read_text(encoding='utf-8')).get(key, default)
    except (OSError,ValueError,TypeError):
        return default


def _shortlist_size():
    try:
        return int(json.loads((Path(__file__).resolve().parent.parent/'watchlist'/'screening.json').read_text(encoding='utf-8')).get('shortlist_size',35))
    except (OSError,ValueError,TypeError):
        return 35


# Fixed daily shortlist (2026-12-01, the user), in two sections. The day's first dashboard load (New York day) locks
# today's batch: section 'watchlist' = every eligible job at a company on the user's watchlist (from any source: its own feed,
# HiringCafe or NextPlay); section 'other' = the top shortlist_size of the rest. The shortlist shows the batch's jobs
# that are still New, so clearing one doesn't pull in a replacement. A job is one record whatever its sources and sits in
# one section only, so acting on it is the same everywhere. "Load more": 'other' adds the next load_more_size eligible
# jobs not yet in today's batch; 'watchlist' adds the watchlist jobs that became eligible since (e.g. a mid-day scan).
# Eligible = the rule the dashboard used before: New, fully read (AI screened + a fit score), no sponsorship red flag,
# not Deprioritize, posted within max_posted_days. Section is fixed when the job enters the batch.
SHORTLIST_SECTIONS = ('watchlist', 'other')


def _today():
    return _et_day(now(), as_text=False)


def _shortlist_eligible(db, day):
    """[(job id, section)] eligible for the shortlist on `day`, best fit first."""
    from datetime import date
    from review_queue import fresh_day
    today, window, picks = date.fromisoformat(day), int(_screening_setting('max_posted_days', 7)), []
    watched = {r[0] for r in db.execute('SELECT id FROM companies WHERE active=1')}
    for row in db.execute("SELECT id,company_id,payload,first_seen FROM jobs WHERE status='new' AND archived_at IS NULL "
                          "AND id NOT IN (SELECT duplicate_id FROM job_redirects) ORDER BY first_seen,id"):
        job = json.loads(row['payload'])
        s = job.get('screening') or {}
        if not str(job.get('evidence_level') or '').startswith('AI screened') or not s.get('assessed_weight'):
            continue
        if str(job.get('recommendation') or '').lower().startswith('deprioritize') or work_authorization(job):
            continue
        try:
            age = (today - date.fromisoformat(fresh_day(job, row['first_seen'])[:10])).days
        except ValueError:
            continue
        if age <= window:
            picks.append((round(100 * s['points'] / s['assessed_weight'], 1), row['id'],
                          'watchlist' if row['company_id'] in watched else 'other'))
    picks.sort(key=lambda p: -p[0])   # stable: equal fits keep first-seen order
    return [(ident, section) for _, ident, section in picks]


def shortlist_state(db, day=None):
    """Today's batch for the dashboard (read-only): created, and per section the job ids (all rounds, in order) and how
    many more jobs a "Load more" could add."""
    day = day or _today()
    created = bool(db.execute('SELECT 1 FROM shortlist_days WHERE day=?', (day,)).fetchone())
    rows = db.execute('SELECT job_id,section FROM shortlist_batch WHERE day=? ORDER BY round,rowid', (day,)).fetchall()
    taken = {r['job_id'] for r in rows}
    waiting = [s for j, s in _shortlist_eligible(db, day) if j not in taken]
    sections = {name: dict(job_ids=[r['job_id'] for r in rows if r['section'] == name], available=waiting.count(name))
                for name in SHORTLIST_SECTIONS}
    sections['other']['size'] = _shortlist_size()
    sections['other']['load_more_size'] = _load_more_size()
    return dict(day=day, created=created, sections=sections)


def _add_to_batch(db, day, section, count=None):
    taken = {r[0] for r in db.execute('SELECT job_id FROM shortlist_batch WHERE day=?', (day,))}
    picks = [j for j, s in _shortlist_eligible(db, day) if s == section and j not in taken]
    picks = picks if count is None else picks[:max(0, count)]
    round_no = 1 + db.execute('SELECT COALESCE(MAX(round),-1) FROM shortlist_batch WHERE day=? AND section=?', (day, section)).fetchone()[0]
    stamp = now()
    db.executemany('INSERT INTO shortlist_batch(day,job_id,added_at,round,section) VALUES(?,?,?,?,?)',
                   [(day, j, stamp, round_no, section) for j in picks])
    return len(picks)


def ensure_shortlist(db, day=None):
    """Get or create the day's batch: the first call of the day locks it; later calls (a second load, a restart, the
    other device) reuse it."""
    day = day or _today()
    with db:
        if db.execute('INSERT OR IGNORE INTO shortlist_days(day,created_at) VALUES(?,?)', (day, now())).rowcount:
            _add_to_batch(db, day, 'watchlist')
            _add_to_batch(db, day, 'other', _shortlist_size())
    return shortlist_state(db, day)


def load_more_shortlist(db, section='other', day=None):
    """'Load more' in one section: the next load_more_size jobs ('other') or all newly eligible ones ('watchlist')."""
    if section not in SHORTLIST_SECTIONS:
        raise ValueError('Unknown shortlist section')
    day = day or _today()
    ensure_shortlist(db, day)
    with db:
        added = _add_to_batch(db, day, section, _load_more_size() if section == 'other' else None)
    return dict(shortlist_state(db, day), added=added, section=section)


def _load_more_size():
    try:
        return int(_screening_setting('load_more_size', 30))
    except (ValueError, TypeError):
        return 30


# Progress strip (2026-12-01): review decisions per calendar period in New York time (today, the week from Monday, the
# month), dated by the click (review_history.changed_at), never by decision_at (a backdated "applied on" day). One job
# counts once per period, under its latest decision there: an undone skip/save (back to New) isn't counted; saved then
# applied counts as applied. Counted: applied, skipped (timing skips separately), saved. "To network" is left out
# (the user, same day). Interviewing / offer / rejected / closed are later steps on jobs reviewed earlier: not counted.
def progress_counts(db, today=None):
    from datetime import date, timedelta
    today = date.fromisoformat(today or _today())
    periods = dict(today=(today, today), week=(today - timedelta(days=today.weekday()), today),
                   month=(today.replace(day=1), today), total=(date(2000, 1, 1), today))
    events = []   # (ET day, UTC time, history id, job_id, status, timing)
    for h in db.execute('SELECT id,job_id,changed_at,old_status,new_status,new_metadata FROM review_history '
                        "WHERE new_status<>old_status AND new_status IN ('new','applied','skipped','saved') ORDER BY id"):
        if h['new_status'] == 'new' and h['old_status'] not in ('skipped', 'saved'):
            continue   # e.g. old data migrations: not an undo
        try:
            timing = skip_code(json.loads(h['new_metadata'] or '{}').get('skip_reason')) == 'timing'
        except (ValueError, AttributeError):
            timing = False
        events.append((date.fromisoformat(_et_day(h['changed_at'], as_text=False)), _utc(h['changed_at']), h['id'],
                       h['job_id'], h['new_status'], timing))
    events.sort(key=lambda e: (e[1], e[2]))
    result = {}
    for name, (start, end) in periods.items():
        latest = {e[3]: (e[4], e[5]) for e in events if start <= e[0] <= end}
        counts = dict(applied=0, skipped=0, timing=0, saved=0)
        for status, timing in latest.values():
            if status in counts:   # 'new' = undone: not counted
                counts[status] += 1
                counts['timing'] += timing
        counts['reviewed'] = counts['applied'] + counts['skipped'] + counts['saved']
        result[name] = counts
    result['month_name'] = f'{today:%B}'
    result['since'] = events[0][0].isoformat() if events else None
    return result


def _utc(stamp):
    try:
        return datetime.fromisoformat(stamp).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def export_csv(db, folder):
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    datasets={
      'Jobs': [dict(Company=j['company'], **{'Role / Program Title':j['role'],'Function':j.get('function',''),'Region':j.get('location',''),'Stage':j['status'],'Status Detail':j['notes'],'Priority':j['recommendation'],'Visa Friendly?':j.get('sponsorship',''),'Referral?':j['networking'],'Application Date':j['applied_at'],'Decision Date':j['decision_at'],'Outreach':j['networking'],'Status History':j.get('status_trail','')}, **{k:v for k,v in j.items() if k not in ('history',)}) for j in state(db)['jobs']],
      'Companies': companies(db),
      'Outreach Notes': [dict(r) for r in db.execute('SELECT * FROM outreach_notes ORDER BY id')],
      'Review History': [dict(r) for r in db.execute('SELECT * FROM review_history ORDER BY id')],
      'Sources': [dict(r) for r in db.execute('SELECT * FROM sources ORDER BY source_key')],
      'Shortlist Batches': [dict(r) for r in db.execute('SELECT * FROM shortlist_batch ORDER BY day,section,round,rowid')],
    }
    for name,rows in datasets.items():
        dest=folder/(name+'.csv')
        if dest.exists(): raise ValueError('Choose a new export folder; snapshots are never overwritten')
        keys=list(dict.fromkeys(k for row in rows for k in row)) or ['id']
        def cell(v):
            if isinstance(v,(dict,list)): v=json.dumps(v,ensure_ascii=False)
            if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')): return "'"+v
            return v
        with dest.open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=keys);writer.writeheader()
            writer.writerows({k:cell(v) for k,v in r.items()} for r in rows)
    return {k:len(v) for k,v in datasets.items()}
