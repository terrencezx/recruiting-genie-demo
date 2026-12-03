"""Company logos for the dashboard: downloaded once into <data>/logos/ (synced with the DB), served locally.

Where a logo comes from, first match wins:
  1. NextPlay's own logo for the company (saved on its jobs as logo_url);
  2. the company's Ashby job board (square logo) or Greenhouse job board (logo image / company icon);
  3. the company's own site (apple-touch-icon, then the largest icon, then /favicon.ico).
Public pages only, a few requests per company, once. Failures are retried after RETRY_DAYS.
The dashboard falls back to an initials badge, so a missing logo never matters.
"""
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))
from workflow import db_file, now
import web

MAX_PER_RUN = 60   # 2026-12-01: was 30; working-list companies first (see refresh)
RETRY_DAYS = 14
MAX_BYTES = 1_500_000
PAGE_BYTES = 1_500_000
DELAY = 0.5
TYPES = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp',
         'image/svg+xml': '.svg', 'image/x-icon': '.ico', 'image/vnd.microsoft.icon': '.ico'}
MIME = {v: k for k, v in TYPES.items()}
# Job-board / aggregator hosts: their icon is the platform's, not the employer's.
PLATFORM_HOSTS = ('greenhouse.io', 'ashbyhq.com', 'ashbyprd.com', 'lever.co', 'gusto.com', 'myworkdayjobs.com',
                  'aldercroft.com', 'workable.com', 'wellfound.com', 'ycombinator.com', 'nextplay.so', 'hiringcafe.com',
                  'simplify.jobs', 'linkedin.com', 'indeed.com', 'smartrecruiters.com', 'bamboohr.com', 'jobvite.com',
                  'icims.com', 'breezy.hr', 'recruitee.com', 'teamtailor.com', 'dover.com', 'notion.site')


def logo_dir(db):
    return db_file(db).parent / 'logos'


def is_platform(url):
    host = (urlsplit(url).hostname or '').lower()
    return any(host == h or host.endswith('.' + h) for h in PLATFORM_HOSTS)


def get(url, limit=None):
    """Pages are read up to PAGE_BYTES (head + embedded board data); images over MAX_BYTES are refused."""
    return web.get(url, limit or PAGE_BYTES, truncate=not limit)


def board_logo(kind, page, base):
    """Logo URL from an Ashby or Greenhouse job board page."""
    if kind == 'ashby':
        m = re.search(r'"logoSquareImageUrl":"(https://[^"]+)"', page)
        return m.group(1) if m else None
    m = re.search(r'<img\b[^>]*class="[^"]*\blogo\b[^"]*"[^>]*>', page, re.I) or re.search(r'<img\b[^>]*alt="[^"]*logo"[^>]*>', page, re.I)
    if m:
        src = re.search(r'\bsrc="([^"]+)"', m.group(0))
        if src:
            return urljoin(base, html.unescape(src.group(1)))
    icon = site_icon(page, base)
    return icon if icon and not is_platform(icon) else None


def site_icon(page, base):
    """Best icon declared in a page head: apple-touch-icon, else the largest/vector icon, else /favicon.ico."""
    best, score = None, -1
    for tag in re.findall(r'<link\b[^>]*>', page, re.I):
        rel = (re.search(r'\brel=["\']([^"\']+)', tag, re.I) or [None, ''])[1].lower()
        href = re.search(r'\bhref=["\']([^"\']+)', tag, re.I)
        if not href or 'icon' not in rel or 'mask-icon' in rel:
            continue
        sizes = re.search(r'\bsizes=["\'](\d+)', tag)
        value = (1000 if 'apple-touch-icon' in rel else 0) + (int(sizes.group(1)) if sizes else 0) \
            + (500 if 'svg' in tag.lower() else 0)
        if value > score:
            best, score = urljoin(base, html.unescape(href.group(1))), value
    return best or urljoin(base, '/favicon.ico')


def candidates(company, jobs):
    """(kind, url) pages or images to try, in order."""
    out = []
    for job in jobs:
        if job.get('logo_url'):
            out.append(('image', job['logo_url']))
            break
    slug, provider = company.get('slug'), company.get('provider')
    if provider == 'ashby' and slug:
        out.append(('ashby', f'https://jobs.ashbyhq.com/{slug}'))
    if provider == 'greenhouse' and slug:
        out.append(('greenhouse', f'https://job-boards.greenhouse.io/{slug}'))
    for job in jobs:
        url = job.get('employer_url') or ''
        m = re.match(r'https://jobs\.ashbyhq\.com/([^/?#]+)', url)
        if m: out.append(('ashby', f'https://jobs.ashbyhq.com/{m.group(1)}'))
        m = re.match(r'https://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/([^/?#]+)', url)
        if m: out.append(('greenhouse', f'https://job-boards.greenhouse.io/{m.group(1)}'))
    sites = ([company.get('website'), company.get('careers_url')] + [j.get('company_website') for j in jobs]
             + [j.get('company_domain') and 'https://' + j['company_domain'] for j in jobs] + [j.get('employer_url') for j in jobs])
    for url in sites:
        if url and url.startswith('http') and not is_platform(url):
            out.append(('site', f'https://{urlsplit(url).hostname}/'))
    # Last resort: <name>.com, accepted only if that site's title names the company (see find_logo).
    # Skipped for short one-word names ("Light", "Harper"), where another company's site is likely.
    key = name_key(company.get('name'))
    if key and (len(key) >= 7 or len(name_words(company.get('name'))) >= 2):
        out.append(('guess', f'https://www.{key}.com/'))
    seen, unique = set(), []
    for item in out:
        if item not in seen:
            seen.add(item); unique.append(item)
    return unique


SUFFIXES = {'inc', 'pbc', 'llc', 'ltd', 'corp', 'corporation', 'co', 'company', 'technologies', 'the'}


def name_words(name):
    return [w for w in re.sub(r'[^a-z0-9 ]', '', (name or '').lower().replace('&', ' ')).split() if w not in SUFFIXES]


def name_key(name):
    return ''.join(name_words(name))


def find_logo(company, jobs, fetch=get, sleep=time.sleep):
    """(bytes, extension, source_url) or raises ValueError with the reasons tried."""
    tried = []
    for kind, url in candidates(company, jobs)[:6]:
        try:
            image_url = url
            if kind != 'image':
                page, _, final = fetch(url)
                sleep(DELAY)
                page = page.decode('utf-8', 'replace')
                if kind == 'guess':
                    title = re.search(r'<title[^>]*>(.*?)</title>', page, re.S | re.I)
                    if not title or name_key(company.get('name')) not in re.sub(r'[^a-z0-9]', '', html.unescape(title.group(1)).lower()):
                        tried.append(f'{url}: site title does not name the company'); continue
                image_url = board_logo(kind, page, final) if kind in ('ashby', 'greenhouse') else site_icon(page, final)
                if not image_url:
                    tried.append(f'{url}: no logo on page'); continue
            body, ctype, final = fetch(image_url, MAX_BYTES)
            sleep(DELAY)
            ext = TYPES.get(ctype) or Path(urlsplit(final).path).suffix.lower()
            generic = ctype in ('', 'application/octet-stream', 'binary/octet-stream')
            if ext not in MIME or not body or not (ctype.startswith('image/') or generic):
                tried.append(f'{image_url}: not an image ({ctype})'); continue
            if ext == '.svg' and b'<svg' not in body[:2000].lower():
                tried.append(f'{image_url}: invalid svg'); continue
            return body, ext, image_url
        except Exception as error:
            tried.append(f'{url}: {str(error)[:80]}')
    raise ValueError('; '.join(tried) or 'no logo source known')


def refresh(db, fetch=get, sleep=time.sleep, limit=MAX_PER_RUN):
    """Download logos for companies that have jobs or are monitored. Returns counts for the run report."""
    folder = logo_dir(db); folder.mkdir(parents=True, exist_ok=True)
    index_path = folder / 'index.json'
    index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.exists() else {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETRY_DAYS)).isoformat()
    jobs = {}
    for row in db.execute('SELECT company_id,payload FROM jobs WHERE company_id IS NOT NULL'):
        jobs.setdefault(row['company_id'], []).append(json.loads(row['payload']))
    added = failed = 0
    # Order (2026-12-01): watchlist companies, then companies with jobs in the working list (best-rated job first),
    # then the rest; companies whose jobs are all archived wait until nothing else is left.
    order = {}
    for r in db.execute("SELECT company_id,MAX(COALESCE(json_extract(payload,'$.screening.points')*100.0/NULLIF(json_extract(payload,'$.screening.assessed_weight'),0),0)) fit "
                        "FROM jobs WHERE archived_at IS NULL AND company_id IS NOT NULL GROUP BY company_id"):
        order[r['company_id']] = r['fit']
    rows = sorted(db.execute('SELECT id,name,payload,active FROM companies').fetchall(),
                  key=lambda r: (not r['active'], r['id'] not in order, -(order.get(r['id']) or 0), r['name'].casefold()))
    for row in rows:
        if added + failed >= limit:
            break
        entry = index.get(row['id'], {})
        company = dict(json.loads(row['payload'] or '{}'), name=row['name'])
        # Retried after RETRY_DAYS, or right away when a (new) Website is entered for the company in the dashboard.
        retry_now = bool(company.get('website')) and company['website'] != entry.get('website')
        if entry.get('file') and (folder / entry['file']).exists() and not retry_now:
            continue
        if (entry.get('failed_at', '') > cutoff and not retry_now) or not (row['active'] or row['id'] in jobs):
            continue
        try:
            body, ext, source = find_logo(company, jobs.get(row['id'], []), fetch, sleep)
            for old in folder.glob(row['id'] + '.*'):
                old.unlink()  # a replaced logo (another file type); index.json keeps the history of sources
            (folder / (row['id'] + ext)).write_bytes(body)
            index[row['id']] = dict(company=row['name'], file=row['id'] + ext, source=source, fetched_at=now(), website=company.get('website'))
            added += 1
        except ValueError as error:
            index[row['id']] = dict(entry, company=row['name'], failed_at=now(), error=str(error)[:500], website=company.get('website'))
            failed += 1
    index_path.write_text(json.dumps(index, indent=1, ensure_ascii=False, sort_keys=True), encoding='utf-8')
    return dict(logos=f'{added} added, {failed} not found', logos_added=added)

