"""NextPlay public job pages -> unassessed job candidates.

No login, no MCP connector, no NextPlay account access. Reads a handful of public
role/city pages (allowed by nextplay.so/robots.txt), filters locally with the same
rules as the other sources (search-profile.md), then opens the public job page only
for new likely matches. Light by design: NextPlay asks agents not to bulk-scrape.

Diagnostic:  py -3 -B nextplay_scan.py --probe
  Saves raw HTML of one role page + one job page to implementation/nextplay-probe/
  and prints what the parser extracted. No database access.
"""
import argparse
import hashlib
import html as htmllib
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'watchlist'))
from watchlist_check import INCLUDE, has, us_location
import progress

BASE = 'https://nextplay.so'
SOURCE = 'nextplay-website'
# Same scope as search-profile.md. NextPlay only offers these role slugs; BD/partnerships
# and solutions roles are caught by the city pages + title filter.
ROLE_PAGES = ['strategy', 'operations', 'chief-of-staff', 'forward-deployed',
              'product-manager', 'finance', 'growth', 'customer-success']
CITY_PAGES = ['new-york', 'san-francisco', 'austin']
MAX_AGE_DAYS = 7          # "past week", same as HiringCafe/Simplify
MAX_DETAIL = 100          # job pages opened per run (the user raised 40 -> 100 on 2026-11-25); the rest wait for the next run
DELAY = 1.5               # seconds between requests
USER_AGENT = 'personal-recruiting-agent/2.0 (single job seeker; light daily read of public pages)'

# Deployment/solutions terms used in the HiringCafe classic searches, on top of INCLUDE.
EXTRA_INCLUDE = [r'technical consultant', r'professional services', r'integration (consultant|engineer)',
                 r'solutions? architect', r'deployment', r'customer engineering']
UNRELATED = [r'\brecruiter\b', r'\bpayroll\b', r'\bwarehouse\b', r'\bdriver\b', r'\bretail associate\b',
             r'\bparalegal\b', r'\bsales development representative\b']

UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
JOB_LINK = re.compile(r'<a\b[^>]*?href=["\'](?:https?://(?:www\.)?nextplay\.so)?/jobs/(' + UUID + r')(?:[?#][^"\']*)?["\'][^>]*>(.*?)</a>', re.S | re.I)
AGE = re.compile(r'^(today|yesterday|just now|(\d+)\s*(h|hr|hrs|hours?|m|min|mins|d|days?|w|wk|wks|weeks?|mo|mos|months?|y|yr|yrs|years?)\s*ago)$', re.I)
MONEY_OR_STAGE = re.compile(r'^(\$|seed\b|pre-seed\b|series\b|growth\b|ipo\b|public\b)', re.I)
SALARY = re.compile(r'^\$[\d.,]+\s*[KkMm]?\s*[-–]\s*\$?[\d.,]+\s*[KkMm]?\s*(/\s*\w+)?$')
TYPES = {'full-time': 'Full-time', 'full time': 'Full-time', 'part-time': 'Part-time', 'part time': 'Part-time',
         'contract': 'Contract', 'contractor': 'Contract', 'internship': 'Internship', 'intern': 'Internship',
         'temporary': 'Temporary', 'freelance': 'Contract', 'full_time': 'Full-time', 'part_time': 'Part-time'}


class RateLimited(Exception):
    pass


def get_html(url):
    request = Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'})
    try:
        with urlopen(request, timeout=25) as response:
            return response.read().decode('utf-8', 'replace')
    except HTTPError as error:
        if error.code == 429:
            raise RateLimited('NextPlay returned 429 Too Many Requests; stop and retry another day') from None
        raise


def text_parts(fragment):
    fragment = re.sub(r'<(script|style|svg)\b.*?</\1>', ' ', fragment, flags=re.S | re.I)
    fragment = re.sub(r'<[^>]+>', '\n', fragment)
    parts = []
    for line in htmllib.unescape(fragment).replace('·', '\n').splitlines():
        line = re.sub(r'\s+', ' ', line).strip()
        if len(line) > 1:
            parts.append(line)
    return parts


def age_days(text):
    m = AGE.match(text.strip())
    if not m:
        return None
    word = m.group(1).lower()
    if word in ('today', 'just now'):
        return 0
    if word == 'yesterday':
        return 1
    n, unit = int(m.group(2)), m.group(3).lower()
    if unit.startswith(('h', 'm')) and not unit.startswith('mo'):
        return 0
    if unit.startswith('d'):
        return n
    if unit.startswith('w'):
        return 7 * n
    if unit.startswith('mo'):
        return 30 * n
    return 365 * n


def parse_listing(page_html):
    """Return {job_id: dict(title, company, location, age_days)} from a role/city/jobs page."""
    jobs = {}
    for job_id, inner in JOB_LINK.findall(page_html):
        parts = [p for p in text_parts(inner) if p.lower() not in ('view role', 'apply', 'save')]
        if not parts:
            continue
        index = next((i for i, p in enumerate(parts) if age_days(p) is not None), None)
        if index is not None and index >= 2:
            title, company, days = parts[index - 2], parts[index - 1], age_days(parts[index])
            rest = parts[index + 1:]
        elif index == 1:
            title, company, days, rest = parts[0], '', age_days(parts[1]), parts[2:]
        else:
            title, company, days, rest = parts[0], (parts[1] if len(parts) > 1 else ''), None, parts[2:]
        location = []
        for p in rest:
            if MONEY_OR_STAGE.match(p):
                break
            location.append(p)
        found = dict(title=title, company=company, location=', '.join(location), age_days=days)
        if job_id not in jobs or len(found['title']) > len(jobs[job_id]['title']):
            jobs[job_id] = found
    return jobs


def _jsonld_jobposting(page_html):
    for block in re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', page_html, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                kind = node.get('@type')
                if kind == 'JobPosting' or (isinstance(kind, list) and 'JobPosting' in kind):
                    return node
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                stack.extend(node)
    return None


def _norm_type(value):
    values = value if isinstance(value, list) else [value]
    out = [TYPES.get(str(v).strip().lower(), str(v).strip()) for v in values if v]
    return ', '.join(dict.fromkeys(out))


UNITS = {'year': '/yr', 'annual': '/yr', 'yearly': '/yr', 'hour': '/hr', 'hourly': '/hr', 'month': '/mo',
         'monthly': '/mo', 'week': '/wk', 'weekly': '/wk', 'day': '/day', 'daily': '/day'}


def format_pay(low, high, currency='USD', unit=''):
    """Posted numbers, only reformatted: 235000-235000 'annual' -> '$235,000/yr'. Never converted."""
    def num(v):
        try:
            f = float(str(v).replace(',', ''))
        except ValueError:
            return str(v)
        return f'{f:,.0f}' if f == int(f) else f'{f:,.2f}'
    sign = '$' if (currency or 'USD').upper() == 'USD' else (currency.upper() + ' ')
    values = [num(v) for v in (low, high) if v not in (None, '')]
    if len(values) == 2 and values[0] == values[1]:
        values = values[:1]
    if not values:
        return ''
    suffix = UNITS.get(str(unit or '').strip().lower(), '/' + unit if unit else '')
    return '–'.join(sign + v for v in values) + suffix


def _salary_from_ld(salary):
    try:
        value = salary.get('value', {})
        low, high = value.get('minValue'), value.get('maxValue')
        if low or high:
            return format_pay(low, high, salary.get('currency', 'USD'), value.get('unitText') or '')
    except AttributeError:
        pass
    return ''


def parse_detail(page_html):
    """Best-effort job page parse. JSON-LD JobPosting first, visible page text as fallback."""
    out = dict(title='', company='', location='', employment_type='', salary='', posted='',
               description='', apply_url='', parse_method='text')
    ld = _jsonld_jobposting(page_html)
    if ld:
        out['parse_method'] = 'json-ld'
        out['title'] = str(ld.get('title') or '')
        org = ld.get('hiringOrganization') or {}
        out['company'] = str(org.get('name') if isinstance(org, dict) else org or '')
        out['employment_type'] = _norm_type(ld.get('employmentType'))
        out['posted'] = str(ld.get('datePosted') or '')[:10]
        locations = ld.get('jobLocation') or []
        locations = locations if isinstance(locations, list) else [locations]
        names = []
        for loc in locations:
            addr = loc.get('address', {}) if isinstance(loc, dict) else {}
            if isinstance(addr, dict):
                names.append(', '.join(str(addr[k]) for k in ('addressLocality', 'addressRegion', 'addressCountry') if addr.get(k) and isinstance(addr[k], str)))
        if str(ld.get('jobLocationType', '')).upper() == 'TELECOMMUTE':
            names.insert(0, 'Remote')
        out['location'] = '; '.join(n for n in names if n)
        if isinstance(ld.get('baseSalary'), dict):
            out['salary'] = _salary_from_ld(ld['baseSalary'])
        desc = str(ld.get('description') or '')
        out['description'] = '\n'.join(text_parts(desc)) if '<' in desc else desc.strip()

    # Visible page text: fills anything JSON-LD did not provide.
    m = re.search(r'<title[^>]*>(.*?)</title>', page_html, re.S | re.I)
    if m and (not out['title'] or not out['company']):
        heading = htmllib.unescape(m.group(1)).split(' | ')[0]
        if ' at ' in heading:
            title, company = heading.rsplit(' at ', 1)
            out['title'] = out['title'] or title.strip()
            out['company'] = out['company'] or company.strip()
    body = re.search(r'<body\b.*', page_html, re.S | re.I)
    parts = text_parts(body.group(0) if body else page_html)
    lower = [p.lower() for p in parts]
    start = lower.index('about the role') if 'about the role' in lower else None
    end = next((i for i, p in enumerate(lower) if p == 'similar jobs' and (start is None or i > start)), None)
    if start is not None:
        if not out['description']:
            out['description'] = '\n'.join(parts[start + 1:end])
        header = parts[max(0, start - 15):start]
        for p in header:
            t = TYPES.get(p.lower())
            if t and not out['employment_type']:
                out['employment_type'] = t
            if SALARY.match(p) and not out['salary']:
                out['salary'] = p
        if not out['location'] and out['company'] and out['company'] in header:
            after = header[len(header) - 1 - header[::-1].index(out['company']) + 1:]
            if after and not TYPES.get(after[0].lower()) and not MONEY_OR_STAGE.match(after[0]):
                out['location'] = after[0]
    for href, inner in re.findall(r'<a\b[^>]*?href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>', page_html, re.S | re.I):
        if 'nextplay.so' in href.lower():
            continue
        if any(p.lower().startswith('apply') for p in text_parts(inner)):
            out['apply_url'] = htmllib.unescape(href)
            break
    # Embedded page data (Next.js payload, confirmed on the 2026-11-25 probe): official link, pay, visa flag, experience.
    data = embedded(page_html)
    if not out['apply_url'] and data.get('linkToRole', '').startswith('http') and 'nextplay.so' not in data['linkToRole']:
        out['apply_url'] = data['linkToRole']
    if not out['salary'] and (data.get('minComp') or data.get('maxComp')):
        out['salary'] = format_pay(data.get('minComp'), data.get('maxComp'), data.get('compCurrency') or 'USD', data.get('compensationRate') or '')
    out['visa_sponsorship'] = data.get('visaSponsorship', '')
    out['min_years_experience'] = data.get('minYearsExp', '')
    out['workplace_type'] = data.get('workplaceType', '')
    # Company logo + domain from NextPlay's own logo bucket (not the third-party logo API URL, which carries their key).
    # Only the <img> labelled with this company's name, so a "similar jobs" logo is never taken.
    out['logo_url'], out['company_domain'] = '', ''
    for tag in re.findall(r'<img\b[^>]*>', page_html, re.I):
        alt = re.search(r'\balt=["\']([^"\']*)', tag)
        m = LOGO.search(tag)
        if m and alt and out['company'] and htmllib.unescape(alt.group(1)).strip().casefold() == out['company'].strip().casefold():
            out['logo_url'], out['company_domain'] = m.group(1), m.group(2)
            break
    return out


LOGO = re.compile(r'(https://[^"\'\s]+/company-logos/v1/([a-z0-9.-]+\.[a-z]{2,})\.(?:png|jpg|jpeg|webp|svg))', re.I)
EMBEDDED_KEYS = ('linkToRole', 'minComp', 'maxComp', 'compCurrency', 'compensationRate', 'visaSponsorship', 'minYearsExp', 'workplaceType')


def embedded(page_html):
    """First value of selected keys in the page's escaped JSON payload; nulls/empties omitted."""
    text = page_html.replace('\\"', '"')
    found = {}
    for key in EMBEDDED_KEYS:
        m = re.search(r'"' + key + r'":("((?:[^"\\]|\\.)*)"|true|false|-?\d+(?:\.\d+)?)', text)
        if m:
            value = m.group(2) if m.group(2) is not None else m.group(1)
            if value not in ('', 'null'):
                found[key] = value.replace('\\u0026', '&').replace('\\/', '/')
    return found


def relevant(title):
    t = (title or '').lower()
    return (has(INCLUDE, t) or has(EXTRA_INCLUDE, t)) and not has(UNRELATED, t)


def listing_fingerprint(job):
    return hashlib.sha256(json.dumps([job['title'], job['company'], job['location']], ensure_ascii=False).encode()).hexdigest()


def page_urls():
    return [f'{BASE}/jobs/role/{slug}' for slug in ROLE_PAGES] + [f'{BASE}/jobs/in/{slug}' for slug in CITY_PAGES]


def lane_for(employment_type):
    return 'temporary / clarify hours' if re.search(r'part.?time|contract|intern|temporary', employment_type or '', re.I) else 'full-time watch'


def listed_on(days, today):
    """Approximate post date from the listing's "3d ago" when the job page has no datePosted."""
    return (today - timedelta(days=days)).isoformat() if days is not None else None


def scan(seen, fetch_html=get_html, sleep=time.sleep, max_detail=MAX_DETAIL, today=None, listing=None, found_on=None):
    """seen: {job_url: listing_fingerprint} already processed. Returns items/fingerprints/stats; no DB writes.
    Caller adds observed_at and null ratings before import.
    listing / found_on: jobs already found by the NextPlay connector (nextplay_connector.py, 2026-12-04), as
    {job_id: {title, company, location, age_days}} / {job_id: [search names]}; the listing pages are then skipped and
    only the job pages are read."""
    stats = dict(pages_ok=0, pages_failed=0, listed=0, recent=0, relevant=0, us_or_unclear=0,
                 already_seen=0, detail_fetched=0, deferred=0, dropped_non_us_after_detail=0)
    today = today or date.today()
    errors = []
    rate_limited = False
    if listing is None:
        listing, found_on, pages = {}, {}, page_urls()
    else:
        found_on, pages = found_on or {}, []
        stats['pages_ok'] = 1   # the connector's search answered (run_nextplay counts this as a successful read)
    for index, url in enumerate(pages):
        progress.update(index, total=len(pages) + max_detail, note='listing pages')
        try:
            page = fetch_html(url)
            jobs = parse_listing(page)
            if not jobs:
                raise ValueError('page loaded but no jobs parsed; page format may have changed')
            stats['pages_ok'] += 1
            for job_id, job in jobs.items():
                listing.setdefault(job_id, job)
                found_on.setdefault(job_id, []).append(url.rsplit('/', 2)[-2] + '/' + url.rsplit('/', 1)[-1])
        except RateLimited as error:
            errors.append(dict(url=url, error=str(error))); stats['pages_failed'] += 1; rate_limited = True
            break
        except Exception as error:
            errors.append(dict(url=url, error=str(error)[:300])); stats['pages_failed'] += 1
        sleep(DELAY)
    stats['listed'] = len(listing)

    queue = []
    for job_id, job in listing.items():
        if job['age_days'] is not None and job['age_days'] > MAX_AGE_DAYS:
            continue
        stats['recent'] += 1
        if not relevant(job['title']):
            continue
        stats['relevant'] += 1
        if us_location(job['location']) is False:
            continue
        stats['us_or_unclear'] += 1
        url = f'{BASE}/jobs/{job_id}'
        if seen.get(url) == listing_fingerprint(job):
            stats['already_seen'] += 1
            continue
        queue.append((job_id, url, job))

    items, fingerprints = [], []
    progress.update(len(pages), total=len(pages) + min(len(queue), max_detail), note='job pages')
    for index, (job_id, url, job) in enumerate(queue):
        progress.update(len(pages) + min(index, max_detail))
        if rate_limited or stats['detail_fetched'] >= max_detail:
            stats['deferred'] += 1
            continue
        try:
            detail = parse_detail(fetch_html(url))
            stats['detail_fetched'] += 1
        except RateLimited as error:
            errors.append(dict(url=url, error=str(error))); rate_limited = True; stats['deferred'] += 1
            continue
        except Exception as error:
            errors.append(dict(url=url, error=str(error)[:300])); stats['deferred'] += 1
            sleep(DELAY)
            continue
        sleep(DELAY)
        location = job['location'] or detail['location']
        if detail['location'] and us_location(detail['location']) is False and us_location(job['location']) is not True:
            stats['dropped_non_us_after_detail'] += 1
            fingerprints.append((url, listing_fingerprint(job)))
            continue
        loc_check = us_location(location)
        employment = detail['employment_type']
        item = dict(
            company=detail['company'] or job['company'] or 'Unknown company',
            role=detail['title'] or job['title'],
            source_url=url, platform='NextPlay', channel='opportunities',
            location=location or 'Location not listed', employment_type=employment,
            salary=detail['salary'], original_posted_at=detail['posted'] or listed_on(job['age_days'], today),
            evidence=('NextPlay ' + ('public listing' if pages else 'connector search') + ' (' + ', '.join(found_on.get(job_id, [])) + '); candidate fit and prerequisites need JD review.'
                      + ('' if loc_check is True else ' Check US location / US hiring entity.')
                      + ('' if employment else ' Employment type not shown; clarify.')
                      + (f" NextPlay visa-sponsorship field: {detail['visa_sponsorship']}." if detail.get('visa_sponsorship') else '')
                      + (f" Min. experience (NextPlay extraction): {detail['min_years_experience']} yrs." if detail.get('min_years_experience') else '')
                      + (f" Workplace: {detail['workplace_type']}." if detail.get('workplace_type') else '')),
            description=detail['description'], evidence_level='NextPlay public page; unassessed',
            recommendation='Needs JD review', lane=lane_for(employment))
        if detail['apply_url']:
            item['employer_url'] = detail['apply_url']
        if detail['salary']:
            item['salary_source'] = 'NextPlay job page'
        if detail.get('workplace_type'):
            item['workplace_type'] = detail['workplace_type'].replace('_', '-').title().replace('Onsite', 'On-site')
        if detail.get('logo_url'):
            item.update(logo_url=detail['logo_url'], company_domain=detail['company_domain'])
        items.append(item)
        fingerprints.append((url, listing_fingerprint(job)))
    return dict(items=items, fingerprints=fingerprints, stats=stats, errors=errors, rate_limited=rate_limited)


def probe():
    folder = ROOT / 'implementation' / 'nextplay-probe'
    folder.mkdir(parents=True, exist_ok=True)
    url = page_urls()[0]
    page = get_html(url)
    (folder / 'role-strategy.html').write_text(page, encoding='utf-8')
    jobs = parse_listing(page)
    print(f'{url}: {len(page)} bytes, {len(jobs)} jobs parsed')
    for job_id, job in list(jobs.items())[:8]:
        print('  ', job_id, json.dumps(job, ensure_ascii=False))
    if jobs:
        job_id = next(iter(jobs))
        time.sleep(DELAY)
        detail_html = get_html(f'{BASE}/jobs/{job_id}')
        (folder / 'job-detail.html').write_text(detail_html, encoding='utf-8')
        detail = parse_detail(detail_html)
        detail['description'] = detail['description'][:300] + ('…' if len(detail['description']) > 300 else '')
        print('Detail parse:', json.dumps(detail, ensure_ascii=False, indent=1))
    print('Raw HTML saved to', folder)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--probe', action='store_true', help='Fetch one role page + one job page and show the parse')
    args = parser.parse_args()
    if args.probe:
        probe()
    else:
        parser.print_help()
