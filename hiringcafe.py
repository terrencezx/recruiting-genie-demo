"""HiringCafe saved-search results -> local inbox file -> job queue.

The user's browser assistant (ChatGPT for Chrome, started by the user) opens the user's HiringCafe saved searches and pastes
the job links into the dashboard's "Import jobs" box (prompt: browser-assistant/hiringcafe-prompt.md). This module
  1. saves the paste unchanged to <data>/inbox/<day>/hiringcafe-<time>.txt (the local record of what was found);
  2. reads each new job's public HiringCafe job page (/job/... is allowed by hiring.cafe/robots.txt; filtered search
     pages are not, which is why the searches themselves are run in the user's browser);
  3. imports the roles as unassessed candidates (pay, post date and JD copied as posted) and completes today's
     HiringCafe checkpoints.
Never clicks apply links (/applyclick is disallowed) and never submits anything.
"""
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))
from review_queue import ingest, canonical, note_posted, WEIGHTS
from workflow import db_file, now
import progress

MAX_PAGES = 60      # job pages tried per import (stops early on a bot check); the rest stay in the inbox file
DELAY = 3.0         # HiringCafe challenges quick successive reads (Cloudflare bot check)
JOB_URL = re.compile(r'https?://(?:www\.)?(?:hiring\.cafe|hiringcafe\.com)/job/[A-Za-z0-9_-]+', re.I)
CARD_FIELDS = ('url', 'title', 'company', 'location', 'posted', 'salary', 'workplace', 'employment_type', 'search')
SEARCH_SOURCES = (('semantic', 'hiringcafe-semantic'), ('temp', 'hiringcafe-temporary'), ('', 'hiringcafe-broad'))


def job_key(url):
    """Stable HiringCafe job id: the last slug segment ('...-united-states-1oqfdlcdhsv9pk95' -> '1oqfdlcdhsv9pk95')."""
    return urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1].rsplit('-', 1)[-1]


def normalize_url(url):
    return canonical('https://hiringcafe.com' + urlsplit(url).path)


def parse_paste(text):
    """Jobs from the assistant's JSON (list, or {"jobs": [...]}) or, failing that, every HiringCafe job link in
    the text. Each: url plus whatever card fields were given (title, company, location, posted, search)."""
    jobs = []
    try:
        data = json.loads(text)
        data = data.get('jobs', []) if isinstance(data, dict) else data
        for entry in data if isinstance(data, list) else []:
            if isinstance(entry, dict) and JOB_URL.match(str(entry.get('url', '')).strip()):
                jobs.append({k: str(entry.get(k) or '').strip() for k in CARD_FIELDS})
    except ValueError:
        pass
    if not jobs:
        jobs = [dict(url=m.group(0)) for m in JOB_URL.finditer(text or '')]
    unique, seen = [], set()
    for job in jobs:
        key = normalize_url(job['url'])
        if key not in seen:
            seen.add(key); unique.append(dict(job, url=key))
    return unique


def source_for(search):
    s = (search or '').lower()
    return next(key for word, key in SEARCH_SOURCES if word in s)


def _apply_url(page, key, company):
    """The employer posting for THIS job: the apply_url just before the job id in the page data, accepted only
    if the link also names the company (a wrong link would merge two different jobs)."""
    words = [w for w in re.findall(r'[a-z0-9]+', (company or '').lower()) if len(w) > 2]
    for m in re.finditer(r'"apply_url":"(https?://[^"]+)"', page):
        if key not in page[m.end():m.end() + 2500]:
            continue
        url = m.group(1).replace('\\u0026', '&').replace('\\/', '/')
        if words and any(w in url.lower() for w in words):
            return url, True
        return url, False
    return '', False


def job_details(page, url):
    """Fields from a HiringCafe job page: JSON-LD JobPosting (copied as posted) + the employer apply link."""
    from nextplay_scan import _jsonld_jobposting, _salary_from_ld, text_parts
    ld = _jsonld_jobposting(page)
    if not ld:
        raise ValueError('no job data on the page (blocked or changed format)')
    org =ld.get('hiringOrganization') if isinstance(ld.get('hiringOrganization'), dict) else {}
    out = dict(title=str(ld.get('title') or ''), company=str(org.get('name') or ''), company_website=str(org.get('sameAs') or ''),
               posted=str(ld.get('datePosted') or '')[:10], salary='', description='', location='', employment_type='', workplace='')
    if isinstance(ld.get('baseSalary'), dict):
        out['salary'] = _salary_from_ld(ld['baseSalary'])
    desc = str(ld.get('description') or '')
    out['description'] = '\n'.join(text_parts(desc)) if '<' in desc else desc.strip()
    places = ld.get('jobLocation') or []
    places = places if isinstance(places, list) else [places]
    names = []
    for place in places:
        addr = place.get('address', {}) if isinstance(place, dict) else {}
        if isinstance(addr, dict):
            names.append(', '.join(str(addr[k]) for k in ('addressLocality', 'addressRegion', 'addressCountry') if isinstance(addr.get(k), str) and addr[k]))
    if str(ld.get('jobLocationType', '')).upper() == 'TELECOMMUTE':
        out['workplace'] = 'Remote'
        names.insert(0, 'Remote')
    out['location'] = '; '.join(dict.fromkeys(n for n in names if n))
    from nextplay_scan import _norm_type
    out['employment_type'] = _norm_type(ld.get('employmentType'))
    out['employer_url'], out['employer_url_verified'] = _apply_url(page, job_key(url), out['company'])
    return out


def build_item(card, detail, day, observed_at):
    detail = detail or {}
    company = detail.get('company') or card.get('company') or 'Unknown company'
    role = detail.get('title') or card.get('title') or 'Untitled role'
    search = card.get('search') or 'saved search'
    employment = detail.get('employment_type') or card.get('employment_type', '')
    item = dict(company=company, role=role, source_url=card['url'], platform='HiringCafe', channel='opportunities',
                location=detail.get('location') or card.get('location') or 'Location not listed', employment_type=employment,
                original_posted_at=detail.get('posted') or None, description=detail.get('description', ''),
                observed_at=observed_at, ratings=dict.fromkeys(WEIGHTS, None), recommendation='Needs JD review',
                evidence_level='HiringCafe job page; unassessed' if detail else 'HiringCafe search card only; unassessed',
                lane='temporary / clarify hours' if re.search(r'part.?time|contract|intern|temporary', employment, re.I) else 'full-time watch',
                hiringcafe_search=search,
                hiringcafe_category=detail.get('category', ''),
                evidence=(f'HiringCafe saved search "{search}" (collected in the user\'s browser {day}); candidate fit and prerequisites need JD review.'
                          + ('' if detail else ' Job page not read yet; details missing.')))
    if detail.get('salary'):
        item.update(salary=detail['salary'], salary_source='HiringCafe job page (structured data)')
    elif card.get('salary'):
        item.update(salary=card['salary'], salary_source='HiringCafe search card')
    if detail.get('workplace') or card.get('workplace'):
        item['workplace_type'] = detail.get('workplace') or card['workplace']
    if not detail.get('posted') and card.get('posted'):
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', card['posted']):
            item['original_posted_at'] = card['posted']
        else:
            item['posted_text'] = card['posted']
    if detail.get('company_website'):
        item['company_website'] = detail['company_website']
    if detail.get('employer_url') and detail.get('employer_url_verified'):
        item['employer_url'] = detail['employer_url']
    elif detail.get('employer_url'):
        item['evidence'] += f" Employer link on HiringCafe (not matched to the company name, so not linked): {detail['employer_url']}"
    return item


def save_inbox(db, text, day):
    folder = db_file(db).parent / 'inbox' / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"hiringcafe-{datetime.now(timezone.utc).strftime('%H%M%S')}.txt"
    path.write_text(text, encoding='utf-8')
    return path


def import_paste(db, text, day, fetch_html, sleep=time.sleep, limit=MAX_PAGES):
    """Save the paste, read new job pages, import, and complete the HiringCafe checkpoints. Returns a summary."""
    import daily_scan
    if not (text or '').strip():
        raise ValueError('Nothing to import: paste the browser assistant\'s job list first')
    if len(text) > 2_000_000:
        raise ValueError('Paste too large (over 2 MB)')
    cards = parse_paste(text)
    if not cards:
        raise ValueError('No HiringCafe job links found in the paste')
    evidence = save_inbox(db, text, day)
    # Known = already in the queue with its job page read; card-only records are read again when possible.
    known = {r[0] for r in db.execute("SELECT s.url FROM sources s JOIN jobs j ON j.id=s.job_id WHERE s.platform='HiringCafe' "
                                      "AND json_extract(j.payload,'$.evidence_level') NOT LIKE '%card only%'")}
    new = [c for c in cards if c['url'] not in known]
    retry = {r[0] for r in db.execute("SELECT url FROM sources WHERE platform='HiringCafe'")} - known
    stats = dict(links=len(cards), already_known=len(cards) - len(new), read=0, imported=0, details_added=0,
                 waiting=0, stopped='', errors=[])
    stamp = now()
    # Every card is imported; job pages are read for at most `limit` of them (fewer if HiringCafe pushes back).
    for index, card in enumerate(new):
        detail = None
        if index < limit and not stats['stopped']:
            try:
                detail = job_details(fetch_html(card['url']), card['url']); stats['read'] += 1
            except HTTPError as error:
                stats['errors'].append(dict(url=card['url'], error=str(error)[:200]))
                if error.code in (403, 429):  # bot check / rate limit: stop reading pages; cards still import
                    stats['stopped'] = f'HiringCafe answered {error.code} (bot check); remaining job pages left for a later import'
            except Exception as error:
                stats['errors'].append(dict(url=card['url'], error=str(error)[:200]))
            sleep(DELAY)
        stats['waiting'] += detail is None  # page still to read on a later import
        stats['details_added'] += bool(detail) and card['url'] in retry
        if not detail and not (card.get('title') and card.get('company')):
            continue  # nothing usable yet; the link stays in the inbox file
        item = build_item(card, detail, day, stamp)
        with db:
            try:
                try:
                    stats['imported'] += ingest(db, [item], commit=False)['created']
                except ValueError:
                    if not item.get('employer_url'): raise
                    stats['imported'] += ingest(db, [dict(item, employer_url=None)], commit=False)['created']
            except ValueError as error:
                stats['errors'].append(dict(url=card['url'], error=str(error)[:200]))
    daily_scan.begin_run(db, day)
    searches = {source_for(c.get('search')) for c in cards}
    with db:
        for source in sorted(searches):
            n = sum(1 for c in cards if source_for(c.get('search')) == source)
            daily_scan.checkpoint(db, day, source, 'complete', dict(evidence=str(evidence), links_from_this_search=n, imported_by='browser assistant paste',
                                                                    **{k: v for k, v in stats.items() if k != 'errors'}, errors=stats['errors'][:10]))
    daily_scan.finish(db, day)
    stats['errors'] = stats['errors'][:10]
    return dict(stats, inbox_file=str(evidence), sources=sorted(searches))


# ---------------------------------------------------------------------------------------------------------
# HiringCafe's official connector (MCP server, https://hiringcafe.com/api/mcp). Public, read-only job search;
# no account. The user approved the launcher calling it directly (2026-11-25). Searches: watchlist/hiringcafe-searches.json.
# ---------------------------------------------------------------------------------------------------------
MCP_URL = 'https://hiringcafe.com/api/mcp'
SEARCHES = ROOT / 'watchlist' / 'hiringcafe-searches.json'
MAX_DETAILS = 40     # get_job_details calls per run; the rest are filled on later runs
CALL_DELAY = 0.5   # a first run makes ~300-450 search calls; later daily runs far fewer


def mcp_post(body, timeout=60):
    """One JSON-RPC message to the connector; returns the parsed reply (plain JSON or a single SSE event)."""
    from urllib.request import Request, urlopen
    request = Request(MCP_URL, data=json.dumps(body).encode(), method='POST', headers={
        'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
        'User-Agent': 'personal-recruiting-agent/2.0 (MCP client; single job seeker)'})
    with urlopen(request, timeout=timeout) as response:
        text = response.read().decode('utf-8', 'replace')
    if not text.strip():
        return {}
    events = [line[5:].strip() for line in text.splitlines() if line.startswith('data:')]
    return json.loads(events[-1] if events else text)


class Connector:
    def __init__(self, post=mcp_post, sleep=time.sleep):
        self.post, self.sleep, self.next_id, self.ready = post, sleep, 1, False

    def call(self, tool, arguments):
        if not self.ready:
            self.post(dict(jsonrpc='2.0', id=0, method='initialize', params=dict(
                protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='recruiting-agent', version='2.0'))))
            self.post(dict(jsonrpc='2.0', method='notifications/initialized'))
            self.ready = True
        self.next_id += 1
        reply = self.post(dict(jsonrpc='2.0', id=self.next_id, method='tools/call', params=dict(name=tool, arguments=arguments)))
        self.sleep(CALL_DELAY)
        if 'error' in reply:
            raise ValueError(f"HiringCafe connector error: {reply['error'].get('message', reply['error'])}")
        result = reply.get('result') or {}
        if result.get('isError'):
            raise ValueError('HiringCafe connector error: ' + ' '.join(c.get('text', '') for c in result.get('content', []))[:300])
        return result


def _strip_tracking(url):
    return normalize_url(url.split('?', 1)[0])


def cards_from_search(result, search_name):
    """Every job in a search_jobs reply. The text lists all results (the structured _meta cards hold only the
    first few, for display), so jobs come from the text; _meta adds the company domain for logos."""
    text = ' '.join(c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text')
    domains = {}
    for job in ((result.get('_meta') or {}).get('hiringcafe.com/job-cards') or {}).get('jobs') or []:
        m = re.search(r'[?&]domain=([a-z0-9.-]+\.[a-z]{2,})', str(job.get('logo') or ''), re.I)
        if m and job.get('id'):
            domains[str(job['id'])] = m.group(1).lower()
    cards = []
    for block in re.split(r'^###\s+', text, flags=re.M)[1:]:
        head = re.match(r'\[(.+?)\]\((https?://[^)\s]+)\)', block)
        if not head:
            continue
        def field(name):
            m = re.search(r'^\s*-\s*\*\*' + re.escape(name) + r':\*\*\s*(.+?)\s*$', block, re.M)
            return m.group(1).strip() if m else ''
        company = re.search(r'^\*\*(.+?)\*\*\s*$', block, re.M)
        job_id = field('Job ID') or job_key(head.group(2).split('?', 1)[0])
        card = dict(url=_strip_tracking(head.group(2)), id=job_id, title=head.group(1).strip(),
                    company=company.group(1).strip() if company else '', location=field('Location'), workplace=field('Workplace'),
                    salary=field('Compensation'), employment_type=field('Employment type').replace('Full Time', 'Full-time').replace('Part Time', 'Part-time'),
                    posted=field('Posted')[:10], search=search_name)
        if job_id in domains:
            card['company_domain'] = domains[job_id]
        cards.append(card)
    return cards


def details_from_markdown(text):
    """get_job_details markdown -> fields, copied as written (pay, post date, location, JD)."""
    def field(name):
        m = re.search(r'^\s*-\s*\*\*' + re.escape(name) + r':\*\*\s*(.+?)\s*$', text, re.M)
        return m.group(1).strip() if m else ''
    company = re.search(r'^\*\*(.+?)\*\*\s*$', text, re.M)
    title = re.search(r'^#\s*\[(.+?)\]\(', text, re.M)
    sections = re.split(r'^##\s+', text, flags=re.M)
    body = {s.split('\n', 1)[0].strip().lower(): s.split('\n', 1)[1].strip() if '\n' in s else '' for s in sections[1:]}
    description = '\n\n'.join(x for x in (('Requirements summary: ' + body['requirements summary']) if body.get('requirements summary') else '',
                                          body.get('full description', '')) if x)
    salary = field('Compensation')
    return dict(title=title.group(1) if title else '', company=company.group(1) if company else '',
                location=field('Location'), workplace=field('Workplace'), salary=salary,
                employment_type=field('Employment type').replace('Full Time', 'Full-time').replace('Part Time', 'Part-time'),
                posted=field('Posted')[:10], years=field('Years of experience'), seniority=field('Seniority'), category=field('Category'), description=description,
                company_website='', employer_url='', employer_url_verified=False)


# the user's saved searches, run one keyword at a time (the connector has no OR and caps replies at 25 jobs).
SPLITS = (('industries', None),
          ('workplace_types', [['Remote'], ['Hybrid'], ['Onsite']]),
          ('seniority_levels', [['No Prior Experience Required', 'Entry Level'], ['Mid Level'], ['Senior Level']]))
# A search without its own industries that hits the 25-job cap (2026-12-01: semantic tracks and department searches)
# splits finance-first, as HiringCafe's website ranks the user's semantic tabs, plus one call for every other industry, so
# the split loses nothing.
FINANCE_FIRST = [['Financial Technology'], ['Banking'], ['Insurance'], ['AI/ML', 'Computer Software'], ['Consulting'], ['Blockchain']]


def split_options(key, options, args):
    """Argument changes for the next split level of a capped call."""
    if key != 'industries':
        return [{key: o} for o in options]
    if args.get('industries'):
        return [{key: [x]} for x in args['industries']]
    listed = [x for group in FINANCE_FIRST for x in group]
    return [{key: group} for group in FINANCE_FIRST] + [{'exclude_industries': listed}]
SEARCHES_VERSION = 2   # checkpoints written by this planner; older ones don't count for the date window
TOTAL = re.compile(r'showing\s+(\d+)\s+of\s+([\d,]+)', re.I)


def load_searches(path=None):
    """(config, searches) with named lists resolved: each search gets keywords, industries, args, title_terms."""
    config = json.loads(Path(path or SEARCHES).read_text(encoding='utf-8'))
    lists = config.get('lists', {})
    resolve = lambda v: list(lists[v]) if isinstance(v, str) else list(v or [])
    base_terms = list(lists.get('fintech_title_terms', []))
    searches = []
    for s in config['searches']:
        keywords = resolve(s['keywords'])
        searches.append(dict(s, keywords=keywords, industries=resolve(s.get('industries')), args=dict(s.get('args') or {}),
                             title_terms=[t for t in dict.fromkeys(base_terms + keywords) if t.strip()]))
    # Approved watchlist companies without a Greenhouse/Ashby/Lever feed: all their recent US jobs, same title
    # filter as the company feeds. Completes that company's checkpoint (otherwise a manual browser check).
    for name, hc_name in (config.get('watchlist_companies') or {}).items():
        if name.startswith('_'):
            continue
        searches.append(company_search(name, hc_name))
    return config, searches


def company_search(name, hc_name):
    """All recent US jobs of one watchlist company on HiringCafe; completes that company's checkpoint."""
    from workflow import company_id
    return dict(name='Watchlist: ' + name, source='company:' + company_id(name), keywords=[''], industries=[],
                args=dict(company_names=[hc_name]), split=True, filter='watchlist', title_terms=[])


def added_company_searches(db, searches):
    """Companies the user added from a job card ("Add to watchlist", 2026-11-30) without a public feed: searched by the
    HiringCafe name stored on the company. The ones listed in the searches file are already covered."""
    from workflow import companies
    covered = {s['source'] for s in searches}
    return [company_search(c['name'], c['hiringcafe_name']) for c in companies(db)
            if c['active'] and c.get('hiringcafe_name') and 'company:' + c['id'] not in covered]


def _term_pattern(term):
    t = re.escape(term.lower()).replace(r'\-', '[- ]?').replace(r'\ ', '[- ]')
    return re.compile(r'(?<![a-z0-9])' + t + r'(?![a-z0-9])')


def title_matches(title, terms):
    """HiringCafe 'Title:' search: one of the phrases appears in the title as whole words."""
    t = (title or '').lower()
    return any(_term_pattern(term).search(t) for term in terms)


def _call_key(keyword):
    """Keywords the connector treats alike (plural, hyphen) are searched once; titles still use every phrase."""
    k = re.sub(r'[-\s]+', ' ', keyword.lower()).strip()
    return re.sub(r's$', '', k)


def match_total(result, returned):
    text = ' '.join(c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text')
    m = TOTAL.search(text)
    return int(m.group(2).replace(',', '')) if m else returned


OVERLAP_DAYS = 2      # HiringCafe often lists a job a day or two after its post date; re-searching is free and
                      # jobs already saved are skipped (no detail call, no re-screening)
WAITING = 'hiringcafe-waiting'   # feed_postings rows: jobs that passed the filter, waiting for their details


def window_days(db, day, cap):
    """Days to search back: since the last complete run of these searches plus OVERLAP_DAYS, at most `cap`."""
    from datetime import date
    last = db.execute("SELECT MAX(day) FROM scan_steps WHERE source LIKE 'hiringcafe-%' AND status='complete' AND day<? "
                      "AND json_extract(detail,'$.searches_version')=?", (day, SEARCHES_VERSION)).fetchone()[0]
    if not last:
        return cap
    return max(1, min(cap, (date.fromisoformat(day) - date.fromisoformat(last)).days + OVERLAP_DAYS))


def posted_age(posted, day):
    from datetime import date
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', posted or ''):
        return None
    return (date.fromisoformat(day) - date.fromisoformat(posted)).days


def plan_calls(searches, defaults, days):
    """Top-level calls: one per distinct keyword per search."""
    calls = []
    for s in searches:
        seen = set()
        for keyword in s['keywords']:
            key = _call_key(keyword)
            if key in seen:
                continue
            seen.add(key)
            args = dict(defaults, **s['args'], search=keyword, posted_within_days=days)
            if not keyword:
                del args['search']   # browse by filters (company), newest first
            if s['industries']:
                args['industries'] = s['industries']
            calls.append((s, args, 0 if s.get('split', True) else len(SPLITS)))
    return calls


def run_searches(connector, searches, defaults, days, max_calls):
    """Breadth-first: every keyword once, then splits of calls that hit the 25-job cap, within max_calls.
    Returns (cards by url, stats, errors)."""
    from collections import deque
    queue = deque(plan_calls(searches, defaults, days))
    found, errors, stats = {}, [], dict(calls=0, capped=0, uncovered=[])
    while queue:
        search, args, level = queue.popleft()
        if stats['calls'] >= max_calls:
            stats['uncovered'].append(dict(search=search['name'], keyword=args.get('search', ''), reason='call budget used up'))
            continue
        stats['calls'] += 1
        progress.update(stats['calls'] - 1, total=min(max_calls, stats['calls'] + len(queue)), note=args.get('search', ''))
        try:
            result = connector.call('search_jobs', args)
        except Exception as error:
            errors.append(dict(search=search['name'], keyword=args.get('search', ''), error=str(error)[:300]))
            if re.search(r'429|rate.?limit', str(error), re.I):
                break   # rate limited: stop searching, keep what we have
            continue
        cards = cards_from_search(result, search['name'])
        for card in cards:
            if card['url'] not in found:
                found[card['url']] = dict(card, source=search['source'], title_terms=search['title_terms'], filter=search.get('filter', 'title'))
        if match_total(result, len(cards)) <= len(cards):
            continue
        stats['capped'] += 1
        while level < len(SPLITS):
            key, options = SPLITS[level]
            changes = split_options(key, options, args)
            level += 1
            if len(changes) > 1:
                queue.extend((search, dict(args, **change), level) for change in changes)
                break
        else:
            if search.get('split', True):
                stats['uncovered'].append(dict(search=search['name'], keyword=args.get('search', ''), reason='more than 25 matches after all splits',
                                               filters={k: v for k, v in args.items() if k in ('industries', 'exclude_industries', 'workplace_types', 'seniority_levels')}))
    return found, stats, errors


def _norm_title(title):
    t = (title or '').lower().replace('&', ' and ')
    t = re.sub(r'\bsr\b\.?', 'senior', t)
    return ' '.join(re.findall(r'[a-z0-9]+', t))


def same_job(db, company, title, exclude_platform='HiringCafe'):
    """The id of an existing job at the same company with the same title from another source (cross-source
    duplicate), or None."""
    from workflow import company_id
    cid, norm = company_id(company), _norm_title(title)
    for job_id, payload in db.execute('SELECT id,payload FROM jobs WHERE company_id=? AND id NOT IN (SELECT duplicate_id FROM job_redirects)', (cid,)):
        p = json.loads(payload)
        if p.get('platform') != exclude_platform and _norm_title(p.get('role')) == norm:
            return job_id
    return None


def merge_duplicates(db):
    """Hide HiringCafe copies of jobs another source already has (same company + title) when the user hasn't
    touched the copy. Uses job_redirects: both rows are kept, the copy is just not shown twice."""
    from workflow import company_id
    merged = 0
    rows = db.execute("SELECT id,payload,status,notes FROM jobs WHERE json_extract(payload,'$.platform')='HiringCafe' "
                      "AND id NOT IN (SELECT duplicate_id FROM job_redirects)").fetchall()
    for job_id, payload, status, notes in rows:
        if status != 'new' or notes or db.execute('SELECT 1 FROM job_redirects WHERE canonical_id=?', (job_id,)).fetchone():
            continue
        p = json.loads(payload)
        norm = _norm_title(p.get('role'))
        for other_id, other in db.execute('SELECT id,payload FROM jobs WHERE company_id=? AND id<>? AND id NOT IN (SELECT duplicate_id FROM job_redirects)',
                                          (company_id(p.get('company')), job_id)).fetchall():
            o = json.loads(other)
            if o.get('platform') != 'HiringCafe' and _norm_title(o.get('role')) == norm:
                db.execute('INSERT OR IGNORE INTO job_redirects VALUES(?,?,?,?)', (job_id, other_id, now(),
                           'Same company and title as a job from another source; HiringCafe copy had no review activity'))
                merged += 1
                break
    return merged


CARDS = 'hiringcafe-cards'   # feed_postings rows: the card check's verdict per HiringCafe job URL (kept 30 days)


def default_triage(db):
    """The card check on the user's screening account (screening.card_triage), or None when AI screening is off
    (watchlist/screening.json, or the launcher's --no-screen); then the old title-phrase rule applies."""
    import os
    import screening
    if os.environ.get('RECRUITING_NO_SCREEN') or not screening.load_config().get('enabled', True):
        return None
    return lambda cards: screening.card_triage(cards, db=db)


def run_connector(db, day, connector=None, limit=None, searches_path=None, triage=None):
    """Launcher step. 1) run the user's searches (one keyword per call, splitting capped calls); 2) filter locally,
    free: title keyword, not unrelated, US, posted within max_posted_days, not already known; 3) read full details
    only for jobs that pass (up to max_details; the rest next run); 4) import, hide cross-source duplicates.
    Everything found is saved to the inbox file, filtered or not."""
    import daily_scan
    from nextplay_scan import UNRELATED
    from watchlist_check import has, region, relevant as watchlist_relevant
    connector = connector or Connector()
    config, all_searches = load_searches(searches_path)
    all_searches += added_company_searches(db, all_searches)
    limit = config.get('max_details', MAX_DETAILS) if limit is None else limit
    max_age = config.get('max_posted_days', 7)
    pending = {r['source'] for r in db.execute("SELECT source FROM scan_steps WHERE day=? AND ((source LIKE 'hiringcafe-%' AND status IN ('pending','failed')) "
                                               "OR (source LIKE 'company:%' AND status IN ('manual','failed')))", (day,))}
    searches = [s for s in all_searches if s['source'] in pending]
    if not searches:
        return dict(hiringcafe='skipped (not due or already complete today)')
    days = window_days(db, day, max_age)
    found, search_stats, errors = run_searches(connector, searches, config['defaults'], days, config.get('max_calls', 450))
    per_source = {}
    for s in searches:
        per_source.setdefault(s['source'], []).append(s['name'])
    companies = {s['source']: s['name'][len('Watchlist: '):] for s in searches if s.get('filter') == 'watchlist'}
    evidence = save_inbox(db, json.dumps(dict(day=day, via='HiringCafe connector', window_days=days, searches=per_source,
                                              search_stats=search_stats, jobs=[{k: v for k, v in c.items() if k != 'title_terms'} for c in found.values()]),
                                         ensure_ascii=False, indent=1), day)
    funnel = dict(found=len(found), title_match=0, us=0, fresh=0, new=0)
    passed = []
    for card in found.values():
        title = card['title']
        if card['filter'] == 'watchlist':
            if not watchlist_relevant(title):   # same title filter as the company feeds
                continue
        elif has(UNRELATED, title.lower()):
            continue
        elif triage is None and not title_matches(title, card['title_terms']):
            continue   # card check off: the old title-phrase rule (with it on, haiku sorts the cards below)
        funnel['title_match'] += 1
        if region(card.get('location') or '') == 'International':
            continue
        funnel['us'] += 1
        age = posted_age(card.get('posted'), day)
        if age is not None and age > max_age:
            continue
        funnel['fresh'] += 1
        passed.append(card)
    known = {r[0]: r[1] for r in db.execute("SELECT s.url,j.id FROM sources s JOIN jobs j ON j.id=s.job_id WHERE s.platform='HiringCafe' "
                                            "AND json_extract(j.payload,'$.evidence_level') NOT LIKE '%card only%'")}
    todo = {c['url']: c for c in passed if c['url'] not in known}
    stats = dict(details=0, imported=0, waiting=0, duplicates=0, backfilled=0, reposts_revived=0)
    with db:   # jobs we already have, seen again: a newer post date = a repost (may bring the job back from the archive)
        for c in passed:
            if c['url'] in known and note_posted(db, known[c['url']], c.get('posted')):
                stats['reposts_revived'] += 1
    funnel['new'] = len(todo)
    for card in todo.values():
        card.setdefault('first_seen', day)
    # Jobs that passed on earlier runs but whose details weren't read yet. They keep their place for max_age days from
    # the day we first saw them (2026-12-01; before, the post date counted, so a job found on day 6 and queued aged out).
    for url, card_json in db.execute('SELECT url,fingerprint FROM feed_postings WHERE source=?', (WAITING,)).fetchall():
        card = json.loads(card_json)
        age = posted_age(card.get('first_seen') or card.get('posted'), day)
        if url not in todo and url not in known and not (age is not None and age > max_age):
            todo[url] = card
    stamp = now()
    stats.update(card_checked=0, card_fit=0, card_possible=0, card_dropped=0, card_cost_usd=0.0, card_error='')
    verdicts = dict(db.execute('SELECT url,fingerprint FROM feed_postings WHERE source=?', (CARDS,)).fetchall())
    if triage:
        unchecked = [c for c in todo.values() if c['filter'] != 'watchlist' and c['url'] not in verdicts]
        try:
            got, card_stats = triage(unchecked) if unchecked else ({}, dict(sent=0, cost_usd=0.0, errors=[]))
        except Exception as error:   # login / usage limit / CLI missing: the title rule decides this run
            got, card_stats = {}, dict(sent=0, cost_usd=0.0, errors=[str(error)[:300]])
        stats['card_checked'], stats['card_cost_usd'] = card_stats['sent'], card_stats['cost_usd']
        stats['card_error'] = '; '.join(card_stats['errors'])[:300]
        with db:
            db.executemany('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET '
                           'fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',
                           [(CARDS, unchecked[i]['url'], v, stamp) for i, v in got.items()])
            db.execute('DELETE FROM feed_postings WHERE source=? AND last_seen<?',
                       (CARDS, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()))
        verdicts.update({unchecked[i]['url']: v for i, v in got.items()})
        for v in got.values():
            stats['card_' + {'fit': 'fit', 'possible': 'possible', 'drop': 'dropped'}[v]] += 1
    terms_all = list(dict.fromkeys(t for s in all_searches for t in s['title_terms']))

    def rank(card):
        """Reading order, 0 first: watchlist companies, the card check's fits, its possibles, then unchecked cards the
        title rule accepts. None = not read (dropped by the card check, or failing the title rule with the card check
        off). 9 = unchecked because the card check failed or hit its cap: waits for the next run's card check."""
        if card['filter'] == 'watchlist':
            return 0
        v = verdicts.get(card['url'])
        if v == 'drop':
            return None
        if v in ('fit', 'possible'):
            return 1 if v == 'fit' else 2
        if title_matches(card['title'], card.get('title_terms') or terms_all):
            return 3
        return None if triage is None else 9

    ranked = [(rank(c), c) for c in todo.values()]
    newest_first = lambda c: -int(re.sub(r'\D', '', c.get('posted') or '') or 0)
    todo = sorted((c for r, c in ranked if r is not None and r < 9), key=lambda c: (rank(c), newest_first(c)))
    waiting = [(WAITING, c['url'], json.dumps({k: v for k, v in c.items() if k != 'title_terms'}, ensure_ascii=False), stamp)
               for r, c in ranked if r == 9]
    stats['waiting'] = len(waiting)

    def details(job_id):
        result = connector.call('get_job_details', dict(job_id=job_id))
        stats['details'] += 1
        return details_from_markdown(' '.join(c.get('text', '') for c in result.get('content', [])))

    # Count detail lookups (the slow part): past the budget the rest are only queued for the next run.
    progress.stage('hc_details', total=min(len(todo), limit))
    for card in todo:
        progress.update(stats['details'], note=card.get('company') or '')
        other = same_job(db, card['company'], card['title'])
        if other:
            stats['duplicates'] += 1   # another source (official feed / NextPlay) has it: no detail call, no copy
            with db:                   # ... but its post date counts (a Chief of Staff role, reposted 2026-11-30)
                if note_posted(db, other, card.get('posted')):
                    stats['reposts_revived'] += 1
            continue
        detail = None
        if stats['details'] < limit:
            try:
                detail = details(card['id'])
            except Exception as error:
                errors.append(dict(url=card['url'], error=str(error)[:200]))
        if detail is None:
            # Not shown on the dashboard until its full description is in (the user, 2026-11-26).
            stats['waiting'] += 1
            waiting.append((WAITING, card['url'], json.dumps({k: v for k, v in card.items() if k != 'title_terms'}, ensure_ascii=False), stamp))
            continue
        item = build_item(card, detail, day, stamp)
        item['evidence'] = item['evidence'].replace("(collected in the user's browser", '(HiringCafe connector search')
        posted = str(item.get('original_posted_at') or '')[:10]
        if card.get('first_seen') and card['first_seen'] > posted:
            item['review_from'] = card['first_seen']   # found while fresh, read later: the date rules count from first seen
        if card.get('company_domain'):
            item['company_domain'] = card['company_domain']
        if card['filter'] == 'watchlist':
            item['channel'] = 'watchlist'
            item['evidence'] = item['evidence'].replace('saved search "', 'search of approved watchlist company "')
        if detail and detail.get('years'):
            item['evidence'] += f" Years of experience (HiringCafe): {detail['years']}."
        with db:
            try:
                stats['imported'] += ingest(db, [item], commit=False)['created']
            except ValueError as error:
                errors.append(dict(url=card['url'], error=str(error)[:200]))
    # Card-only jobs from earlier runs that still pass the filter and the date gate: read their details too (same budget).
    terms = list(dict.fromkeys(t for s in all_searches for t in s['title_terms']))
    backlog = []
    for (payload,) in db.execute("SELECT payload FROM jobs WHERE json_extract(payload,'$.platform')='HiringCafe' AND "
                                 "json_extract(payload,'$.evidence_level') LIKE '%card only%' AND id NOT IN (SELECT duplicate_id FROM job_redirects)").fetchall():
        p = json.loads(payload)
        age = posted_age((p.get('original_posted_at') or '')[:10], day)
        if p['source_url'] in found or age is None or age > max_age or region(p.get('location') or '') == 'International':
            continue
        if title_matches(p.get('role'), terms) and not has(UNRELATED, (p.get('role') or '').lower()):
            backlog.append(p)
    for p in sorted(backlog, key=lambda p: p.get('original_posted_at') or '', reverse=True):
        if stats['details'] >= limit:
            break
        try:
            detail = details(job_key(p['source_url']))
        except Exception as error:
            errors.append(dict(url=p['source_url'], error=str(error)[:200])); continue
        card = dict(url=p['source_url'], title=p.get('role'), company=p.get('company'), location=p.get('location'),
                    search=p.get('hiringcafe_search') or 'saved search')
        item = build_item(card, detail, day, now())
        item['evidence'] = item['evidence'].replace("(collected in the user's browser", '(HiringCafe connector details')
        for key in ('company_domain', 'logo_url'):
            if p.get(key):
                item[key] = p[key]
        with db:
            try:
                ingest(db, [item], commit=False); stats['backfilled'] += 1
            except ValueError as error:
                errors.append(dict(url=p['source_url'], error=str(error)[:200]))
    with db:
        db.execute('DELETE FROM feed_postings WHERE source=?', (WAITING,))
        db.executemany('INSERT INTO feed_postings VALUES(?,?,?,?)', waiting)
        stats['duplicates_hidden'] = merge_duplicates(db)
    search_errors = [e for e in errors if 'search' in e]
    ok = search_stats['calls'] > len(search_errors)
    with db:
        for source in sorted(per_source):
            company = dict(company=companies[source]) if source in companies else {}
            daily_scan.checkpoint(db, day, source, 'complete' if ok else 'failed', dict(**company,
                via="HiringCafe connector (official MCP); the user's saved searches run keyword by keyword", searches_version=SEARCHES_VERSION,
                searches=per_source[source], window_days=days, evidence=str(evidence), funnel=funnel, **stats,
                calls=search_stats['calls'], capped_calls=search_stats['capped'], uncovered=search_stats['uncovered'][:20],
                errors=errors[:10]))
    return dict(hiringcafe='complete' if ok and not search_errors and not search_stats['uncovered'] else 'partial' if ok else 'failed',
                hiringcafe_found=funnel['found'], hiringcafe_passed=funnel['fresh'], hiringcafe_imported=stats['imported'],
                hiringcafe_details=stats['details'], hiringcafe_waiting=stats['waiting'], hiringcafe_calls=search_stats['calls'],
                hiringcafe_duplicates=stats['duplicates'] + stats['duplicates_hidden'], hiringcafe_backfilled=stats['backfilled'],
                hiringcafe_reposts_revived=stats['reposts_revived'],
                hiringcafe_card_checked=stats['card_checked'], hiringcafe_card_fit=stats['card_fit'],
                hiringcafe_card_possible=stats['card_possible'], hiringcafe_card_dropped=stats['card_dropped'],
                hiringcafe_card_cost_usd=stats['card_cost_usd'], hiringcafe_card_error=stats['card_error'],
                hiringcafe_uncovered=len(search_stats['uncovered']))
