"""Newsletter job sources read from their public Substack feeds (no login, no inbox), 2026-12-02:
AI Operators (Evan Lee, every ~2 weeks) and Ali Rohde Jobs (weekly).

Each run reads both feeds. An issue published in the last 7 days (New York day) and not processed yet is parsed into
roles. Roles whose places are all outside the US are left out. Each remaining role's official job page is opened
once (JD, pay, post date via daily_scan.page_details) and the role is imported with review_from = the issue day:
newsletter picks are often posted 1-3 weeks before the issue, and the user decided (2026-12-02) that their 7 days
count from the issue day (the card still shows the real post date). A role another source already has is not copied:
the newsletter link is added to that job, and its 7 days restart from the issue day as long as the user hasn't acted on it.
The issue HTML is saved next to the DB (runs/<day>/newsletters/) as evidence; processed issues are never read twice.
"""
import email.utils
import hashlib
import html
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))
sys.path.insert(0, str(ROOT / 'watchlist'))
from review_queue import WEIGHTS, canonical, fresh_day, ingest, revive
from workflow import db_file, now, official_identity
from watchlist_check import region

MAX_ISSUE_DAYS = 7     # an issue older than this is not imported (same window as the 7-day rule)
MAX_PAGES = 120        # official job pages opened per run (both newsletters together); the rest: official-pages step
CONTENT = '{http://purl.org/rss/1.0/modules/content/}encoded'
# Links in a listing that are not job postings (events, sign-ups, social posts).
NOT_JOBS = re.compile(r'substack\.com|luma\.com|lu\.ma|eventbrite|calendly|x\.com/|twitter\.com|linkedin\.com/(in|posts|feed)/|mailto:', re.I)
TRACKING = ('gh_src', 'ref', 'source', 'src')
PLACES = {'NY': 'New York, NY', 'NYC': 'New York, NY', 'LA': 'Los Angeles, CA', 'DC': 'Washington, DC'}


def _text(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment or ''))).strip()


def _links(fragment):
    return [(html.unescape(url), _text(title)) for url, title in re.findall(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', fragment, re.S)
            if _text(title) and not NOT_JOBS.search(html.unescape(url))]


def _place(text):
    parts = [p.strip() for p in re.split(r'\s*/\s*', text or '') if p.strip()]
    return ' / '.join(PLACES.get(p, p) for p in parts)


def parse_ai_operators(page):
    """AI Operators: a numbered list, one company per line:
    <li><p><strong>Company</strong> (Stage, what it does, Location), <a href=job>Role</a>[, <a>Role 2</a>] - note</p></li>"""
    roles = []
    for li in re.findall(r'<li\b[^>]*>(.*?)</li>', page, re.S):
        head = re.match(r'\s*(?:<p\b[^>]*>)?\s*<strong>(.*?)</strong>(.*)', li, re.S)
        if not head:
            continue
        company = _text(head.group(1)).rstrip(' -')
        about = re.match(r'\s*\((.*?)\)', _text(re.split(r'<a\s', head.group(2), maxsplit=1)[0]))
        about = about.group(1) if about else ''
        place = about.rsplit(',', 1)[-1].strip() if ',' in about else ''
        for url, title in _links(head.group(2)):
            roles.append(dict(company=company, role=title, url=url, location=_place(place), about=about))
    return roles


def parse_ali_rohde(page):
    """Ali Rohde Jobs: sections (h3 "Chief of Staff roles:", "BizOps roles:", "VC roles:"), one paragraph per company:
    <p><a href=job>Role</a>[, <a>Role 2</a>], Company (Industry, Stage, backed by ...), Location</p>
    VC lines often have no "(...)": "Role, Company, Location"."""
    roles, section = [], ''
    for tag, body in re.findall(r'<(h\d|p)\b[^>]*>(.*?)</\1>', page, re.S):
        if tag.startswith('h'):
            section = _text(body).rstrip(':')
            continue
        links = _links(body)
        if not links or not section:
            continue
        tail = _text(body.rsplit('</a>', 1)[-1]).lstrip(', ').strip()
        m = re.match(r'(.+?)\s*\((.*)\)\s*,\s*(.+)$', tail) or re.match(r'([^,]+?)\s*,\s*(.+)$', tail)
        if not m:
            continue
        company, about, place = (m.group(1), m.group(2), m.group(3)) if m.lastindex == 3 else (m.group(1), '', m.group(2))
        for url, title in links:
            roles.append(dict(company=company.strip(), role=title, url=url, location=_place(place),
                              about=', '.join(x for x in (section, about) if x)))
    return roles


SOURCES = {
    'ai-operators': dict(name='AI Operators newsletter', feed='https://aioperators.substack.com/feed', parse=parse_ai_operators),
    'ali-rohde': dict(name='Ali Rohde Jobs newsletter', feed='https://alirohdejobs.substack.com/feed', parse=parse_ali_rohde),
}


def issues(feed_xml):
    """Feed items, newest first: dict(id=post URL, title, published_at=ISO UTC, day=New York day, html)."""
    import xml.etree.ElementTree as ET
    from daily_scan import eastern_day
    out = []
    for item in ET.fromstring(feed_xml).iter('item'):
        when = email.utils.parsedate_to_datetime(item.findtext('pubDate'))
        link = (item.findtext('link') or item.findtext('guid') or '').strip()
        out.append(dict(id=link, title=(item.findtext('title') or '').strip(), published_at=when.isoformat(),
                        day=eastern_day(when), html=item.findtext(CONTENT) or item.findtext('description') or ''))
    return sorted(out, key=lambda i: i['published_at'], reverse=True)


def job_url(url):
    """The official link without tracking parameters (gh_src, utm_..., ref), so it matches the same job from other sources."""
    p = urlsplit(canonical(url))
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in TRACKING]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(query), ''))


def known_job(db, company, role, url):
    """The id of a job another source already has: same official link, else same company + title. Else None."""
    from hiringcafe import same_job
    hit = db.execute('SELECT job_id FROM official_links WHERE url=?', (official_identity(url),)).fetchone()
    if hit:
        return db.execute('SELECT COALESCE((SELECT canonical_id FROM job_redirects WHERE duplicate_id=?),?)', (hit[0], hit[0])).fetchone()[0]
    return same_job(db, company, role, exclude_platform=None)


def _refresh(db, job_id, issue_day):
    """A job already known: its 7 days restart from the issue day unless the user acted on it (and an untouched job
    archived only for its age comes back). Returns 'revived', 'refreshed' or None (left alone)."""
    row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if not row or row['status'] != 'new' or (row['notes'] or '').strip():
        return None
    payload = json.loads(row['payload'])
    if issue_day <= fresh_day(payload, row['first_seen']):
        return None
    payload['review_from'] = issue_day
    back = revive(db, row, payload, issue_day)
    db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(payload, sort_keys=True, ensure_ascii=False), job_id))
    return 'revived' if back else 'refreshed'


def build_item(source, issue, role, url, details, stamp):
    name = SOURCES[source]['name']
    details = details or {}
    listed = f"{role['company']}" + (f" ({role['about']})" if role['about'] else '')
    item = dict(company=role['company'], role=role['role'], source_url=issue['id'], source_item_key=url, employer_url=url,
                platform=name, channel='opportunities', location=role['location'] or 'Location not listed',
                original_posted_at=details.get('original_posted_at') or None, description=details.get('description', ''),
                review_from=issue['day'], newsletter_issue=issue['title'], newsletter_about=role['about'],
                observed_at=stamp, ratings=dict.fromkeys(WEIGHTS, None), recommendation='Needs JD review',
                evidence_level='Newsletter listing + official job page; unassessed' if details.get('description') else 'Newsletter listing only; unassessed',
                lane='full-time watch',
                evidence=(f'Listed in {name} "{issue["title"]}" ({issue["day"]}): {listed}. '
                          + ('Job description from the official job page; candidate fit and prerequisites need JD review.'
                             if details.get('description') else 'Official job page not read yet; details missing.')))
    if details.get('salary'):
        item.update(salary=details['salary'], salary_source=details.get('salary_source', 'official page'))
    return item


def run_source(db, day, source, fetch_feed, fetch_page, sleep, budget):
    """Read one newsletter feed; import roles from its new issues. Returns stats (budget = pages left to open)."""
    from daily_scan import checkpoint, page_details, PAGES_SOURCE
    stats = dict(issues=[], roles=0, non_us=0, imported=0, already_known=0, refreshed=0, revived=0, closed=0, pages_opened=0,
                 page_errors=[], errors=[])
    found = issues(fetch_feed(SOURCES[source]['feed']))
    cutoff = (date.fromisoformat(day) - timedelta(days=MAX_ISSUE_DAYS)).isoformat()
    todo = [i for i in found if i['day'] >= cutoff and i['day'] <= day
            and not db.execute('SELECT 1 FROM processed_issues WHERE source=? AND issue_id=?', (source, i['id'])).fetchone()]
    stats['latest_issue'] = f"{found[0]['title']} ({found[0]['day']})" if found else 'feed empty'
    folder = db_file(db).parent / 'runs' / day / 'newsletters'
    for issue in reversed(todo):   # oldest first
        roles = SOURCES[source]['parse'](issue['html'])
        if not roles:
            stats['errors'].append(f"{issue['title']}: no roles found (layout changed?); not marked processed")
            continue
        folder.mkdir(parents=True, exist_ok=True)
        evidence = folder / (source + '-' + re.sub(r'[^a-z0-9]+', '-', urlsplit(issue['id']).path.lower()).strip('-')[-60:] + '.html')
        evidence.write_text(issue['html'], encoding='utf-8')
        seen, stamp = set(), now()
        counts = dict(roles=0, non_us=0, imported=0, already_known=0, closed=0)
        for role in roles:
            try:
                url = job_url(role['url'])
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            counts['roles'] += 1
            if region(role['location']) == 'International':
                counts['non_us'] += 1
                continue
            other = known_job(db, role['company'], role['role'], url)
            if other:
                counts['already_known'] += 1
                with db:
                    db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?)', (canonical(issue['id']) + '#item=' + url, canonical(issue['id']),
                               other, SOURCES[source]['name'], 'Newsletter listing of a job another source already has'))
                    done = _refresh(db, other, issue['day'])
                    if done:
                        stats[done] += 1
                continue
            details = None
            if budget[0] > 0:
                budget[0] -= 1
                try:
                    details = page_details(fetch_page(url))
                    stats['pages_opened'] += 1
                except Exception as error:
                    stats['page_errors'].append(dict(url=url, error=str(error)[:200]))
                    if getattr(error, 'code', None) in (404, 410):   # the posting is gone: nothing to review
                        counts['closed'] += 1
                        sleep(1.0)
                        continue
                sleep(1.0)
            item = build_item(source, issue, role, url, details, stamp)
            try:
                with db:
                    counts['imported'] += ingest(db, [item], commit=False)['created']
                    if details and details.get('description'):   # the official-pages step needn't open it again
                        db.execute('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',
                                   (PAGES_SOURCE, url, 'filled', stamp))
            except ValueError as error:
                stats['errors'].append(f"{role['company']} - {role['role']}: {str(error)[:150]}")
        with db:
            db.execute('INSERT INTO processed_issues VALUES(?,?,?,?,?)', (source, issue['id'], issue['published_at'], now(), str(evidence)))
        for k, v in counts.items():
            stats[k] += v
        stats['issues'].append(f"{issue['title']} ({issue['day']}): {counts['roles']} roles, {counts['non_us']} outside the US, "
                               f"{counts['imported']} new, {counts['already_known']} already known"
                               + (f", {counts['closed']} links already closed" if counts['closed'] else ''))
    with db:
        checkpoint(db, day, source, 'failed' if stats['errors'] and not stats['issues'] else 'complete',
                   dict(stats, page_errors=stats['page_errors'][:10], errors=stats['errors'][:10]))
    return stats


def run(db, day, fetch_feed=None, fetch_page=None, sleep=time.sleep):
    """Both newsletters. A failure in one never stops the other. Returns counts for the run report."""
    import progress
    import web
    fetch_feed = fetch_feed or (lambda url: web.get(url, 5_000_000, 'application/rss+xml')[0])
    fetch_page = fetch_page or (lambda url: web.get(url, 3_000_000, 'text/html', truncate=True)[0].decode('utf-8', 'replace'))
    counts, budget = dict(newsletters='complete'), [MAX_PAGES]
    progress.stage('newsletters', total=len(SOURCES))
    for index, source in enumerate(SOURCES):
        progress.update(index, note=SOURCES[source]['name'])
        step = db.execute('SELECT status FROM scan_steps WHERE day=? AND source=?', (day, source)).fetchone()
        if step and step['status'] == 'complete':
            counts[source] = 'already done today'
            continue
        try:
            s = run_source(db, day, source, fetch_feed, fetch_page, sleep, budget)
        except Exception as error:
            from daily_scan import checkpoint
            with db:
                checkpoint(db, day, source, 'failed', dict(error=str(error)[:500]))
            counts[source] = f'failed: {str(error)[:200]}'
            counts['newsletters'] = 'partial'
            continue
        counts[source] = ('; '.join(s['issues']) or f"no new issue (latest: {s['latest_issue']})") + (
            f"; {len(s['errors'])} problems: {s['errors'][0]}" if s['errors'] else '')
        for key in ('imported', 'already_known', 'revived', 'pages_opened', 'non_us'):
            counts['newsletter_' + key] = counts.get('newsletter_' + key, 0) + s[key]
    return counts
