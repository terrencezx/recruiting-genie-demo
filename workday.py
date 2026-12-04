"""Workday careers sites (<tenant>.wdN.myworkdayjobs.com/<site>), read through the public JSON the careers page itself
uses (no login, nothing submitted). Added 2026-12-04 for the four watchlist companies on Workday, which were only
read through HiringCafe: on that day one of them listed 34 relevant US roles posted in the last 7 days, of which we
had 15.

Calls: one small call to find the site's "United States" filter, then the US list 20 at a time, then the full posting
(description, exact post date, every location) only for relevant titles that are new, changed or still inside the
7-day window. Calls are spaced PAUSE seconds apart and an HTTP 429 is retried after a longer wait.

Calls go through Windows' built-in curl.exe (Python's urllib only when curl is missing): on 2026-12-04 Workday's bot
protection answered urllib with HTTP 429 even after 3+ minutes of waiting, while curl read 8 pages of the same site in a row,
2 s apart, at the same moment. web.py uses curl the same way for sites that refuse urllib. Python 3.10+ standard
library only."""
import json
import re
import shutil
import subprocess
import time
from datetime import date, timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BOARD = re.compile(r'^https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)', re.I)
PAGE = 20              # Workday's page size limit
MAX_PAGES = 60         # 1,200 US postings per company: a safety stop, far above the largest site seen (333)
PAUSE = 2.0            # seconds between calls (1.2 s still drew 429s on 2026-12-04; 2 s did not)
RETRY_WAITS = (20, 60, 120)   # after an HTTP 429, unless Workday's Retry-After asks for longer
retries = 0   # 429 answers this run (shown in the company's checkpoint)
US = 'United States of America'
USER_AGENT = 'Mozilla/5.0 (personal job search; reads public postings only)'
WORKPLACE = {'hybrid': 'Hybrid', 'fully remote': 'Remote', 'remote': 'Remote', 'fully onsite': 'On-site', 'on-site': 'On-site', 'onsite': 'On-site'}


def board(url):
    """{'host','tenant','site','api','url'} for a Workday careers link (any job link on it works too), else None."""
    m = BOARD.match((url or '').strip())
    if not m:
        return None
    tenant, wd, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
    if site.lower() in ('wday', 'job'):
        return None
    host = f'{tenant}.{wd}.myworkdayjobs.com'
    return dict(host=host, tenant=tenant, site=site, api=f'https://{host}/wday/cxs/{tenant}/{site}', url=f'https://{host}/{site}')


def _curl(url, data):
    """(HTTP status, body bytes) through curl.exe. Arguments are passed as a list (no shell)."""
    command = ['curl', '-s', '--max-time', '30', '--proto', '=https', '-w', '\n%{http_code}', '-A', USER_AGENT,
               '-H', 'Accept: application/json']
    if data is not None:
        command += ['-X', 'POST', '-H', 'Content-Type: application/json', '--data-binary', '@-']
    result = subprocess.run(command + [url], input=data or b'', capture_output=True, timeout=60)
    body, _, code = result.stdout.rpartition(b'\n')
    if result.returncode or not code.strip().isdigit():
        raise OSError(f'curl failed (exit {result.returncode}) for {url}')
    return int(code), body


def _urllib(url, data):
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    try:
        with urlopen(Request(url, data=data, headers=headers), timeout=30) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, b''


def http(url, body=None, sleep=time.sleep, send=None):
    """GET (body None) or POST JSON; returns the decoded JSON. Retries HTTP 429 after RETRY_WAITS."""
    global retries
    data = None if body is None else json.dumps(body).encode()
    send = send or (_curl if shutil.which('curl') else _urllib)
    for wait in (*RETRY_WAITS, None):
        code, payload = send(url, data)
        if code == 200:
            return json.loads(payload.decode('utf-8'))
        if code != 429 or wait is None:
            raise OSError(f'HTTP {code} from {url}')
        retries += 1
        sleep(wait)


def us_filter(facets):
    """(facet parameter, value id) of the site's country filter for the United States, or None. Sites name the
    facet differently (locationCountry inside locationMainGroup on one site, Location_Country on another)."""
    for facet in facets or []:
        for value in facet.get('values') or []:
            if 'facetParameter' in value:
                found = us_filter([value])
                if found:
                    return found
            elif value.get('descriptor') == US and value.get('id'):
                return facet['facetParameter'], value['id']
    return None


def postings(b, call, sleep=time.sleep):
    """Every US posting on the board (list entries: title, externalPath, locationsText, postedOn, bulletFields).
    Without a US filter on the site, every posting (the scan's location check still applies)."""
    first = call(b['api'] + '/jobs', dict(appliedFacets={}, limit=1, offset=0, searchText=''))
    found = us_filter(first.get('facets'))
    facets = {found[0]: [found[1]]} if found else {}
    out, total, offset = [], None, 0
    while (total is None or offset < total) and offset < PAGE * MAX_PAGES:
        sleep(PAUSE)
        page = call(b['api'] + '/jobs', dict(appliedFacets=facets, limit=PAGE, offset=offset, searchText=''))
        if total is None:
            total = page.get('total') or 0   # Workday reports the total on the first page only
        batch = page.get('jobPostings') or []
        out += batch
        if not batch:
            break
        offset += PAGE
    return out


def posted_on(text, day):
    """Approximate post date from the list's 'Posted Today' / 'Posted Yesterday' / 'Posted 3 Days Ago' /
    'Posted 30+ Days Ago' (the posting itself gives the exact date). '' when unreadable."""
    t = (text or '').lower()
    today = date.fromisoformat(day)
    if 'today' in t:
        return today.isoformat()
    if 'yesterday' in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r'(\d+)\+?\s+days?\s+ago', t)
    return (today - timedelta(days=int(m.group(1)))).isoformat() if m else ''


def job_url(b, posting):
    return 'https://' + b['host'] + '/' + b['site'] + posting['externalPath']


def detail(b, posting, call):
    return (call(b['api'] + posting['externalPath'], None) or {}).get('jobPostingInfo') or {}


def location(info, fallback=''):
    places = [info.get('location') or ''] + [p for p in info.get('additionalLocations') or [] if p]
    return '; '.join(p for p in places if p) or fallback


def workplace(info):
    return WORKPLACE.get(str(info.get('remoteType') or '').strip().lower(), '')
