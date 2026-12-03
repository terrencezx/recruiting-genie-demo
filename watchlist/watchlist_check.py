"""Check target companies' public job boards for new, relevant US roles.

No login, no subscription, nothing submitted. Python 3.10+ standard library only.
Reads watchlist.csv (same folder). Supports Greenhouse, Ashby and Lever feeds;
companies marked 'manual' are listed as a reminder to check by hand.

Usage (from this folder):
    py -3 watchlist_check.py            # new matches since last run
    py -3 watchlist_check.py --all      # every current match, new or not
Output: ../runs/watchlist-YYYY-MM-DD.md   Seen roles: seen.json (same folder)
"""
import argparse
import csv
import json
import re
import sys
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
FEEDS = {
    'greenhouse': 'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs',
    'ashby': 'https://api.ashbyhq.com/posting-api/job-board/{slug}',
    'lever': 'https://api.lever.co/v0/postings/{slug}?mode=json',
}

# Title must match one of these (case-insensitive, whole words where it matters).
INCLUDE = [
    r'strateg', r'\boperations?\b', r'\bops\b', r'chief of staff', r'deploy', r'forward[- ]deployed',
    r'solutions?\b', r'implementation', r'onboarding', r'partnerships?', r'business development',
    r'product (manager|lead|management|operations)', r'\bpricing\b', r'monetization',
    r'go[- ]to[- ]market', r'\bgtm\b', r'strategic finance', r'\bfp&a\b', r'corporate development',
    r'business (operations|analyst|lead)', r'program manager', r'special projects', r'founder.s office',
    r'technical account manager', r'customer engineer', r'value (consultant|engineer)',
    r'\bintern(ship)?\b',
]
# Drop even if included above.
EXCLUDE = [
    r'software engineer', r'\bsde\b', r'back[- ]?end', r'front[- ]?end', r'full[- ]?stack', r'\bml\b',
    r'machine learning engineer', r'data engineer', r'site reliability', r'security engineer',
    r'engineering manager', r'recruit', r'talent', r'accountant', r'payroll', r'\btax\b', r'counsel',
    r'paralegal', r'designer', r'sales development', r'business development rep', r'\bsdr\b', r'\bbdr\b',
    r'account executive',
    r'support specialist', r'customer support', r'warehouse', r'driver', r'\bjunior\b',
]
NON_US = [
    'london', 'united kingdom', r'\buk\b', 'england', 'ireland', 'dublin', 'canada', 'toronto', 'vancouver',
    'ontario', 'montreal', 'india', 'bangalore', 'bengaluru', 'hyderabad', 'pune', 'singapore', 'australia',
    'sydney', 'melbourne', 'germany', 'berlin', 'munich', 'france', 'paris', 'spain', 'madrid', 'barcelona',
    'poland', 'wroclaw', 'wrocław', 'warsaw', 'netherlands', 'amsterdam', 'portugal', 'lisbon', 'brazil',
    'são paulo', 'sao paulo', 'mexico', 'japan', 'tokyo', 'hong kong', 'philippines', 'manila', 'israel',
    'tel aviv', 'emea', 'apac', 'latam', 'europe', 'lithuania', 'vilnius', 'switzerland', 'zurich', 'belgium',
    'antwerp', 'dubai', 'uae', 'new zealand', 'colombia', 'argentina', 'czech', 'prague', 'romania',
]
US_HINTS = [
    'united states', r'\busa?\b', r'\bu\.s\.', 'new york', r'\bnyc\b', 'san francisco', r'\bsf\b', 'bay area',
    'austin', 'seattle', 'chicago', 'boston', 'los angeles', 'miami', 'denver', 'atlanta', 'dallas',
    'washington', 'salt lake', 'charlotte', 'jersey', 'palo alto', 'menlo park', 'mountain view', 'oakland',
    'san jose',
    r',\s*(al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc)\b',
]


PLACEHOLDER_LOCATIONS = {'', 'location', 'n/a', 'na', 'tbd', 'none', '-'}


def has(patterns, text):
    return any(re.search(p, text) for p in patterns)


def relevant(title):
    t = title.lower()
    return has(INCLUDE, t) and not has(EXCLUDE, t)


# HiringCafe lists a multi-city job as bare names joined by "or" ("Eagan or Frisco or Ann Arbor or Toronto",
# "Rochester or Buffalo or Warsaw"): judged place by place, so one foreign name doesn't make a US job international
# (3 strong roles were lost that way, 2026-12-01). Commas stay inside a place ("New York City, New York, United States").
ALTERNATIVES = re.compile(r'\s+or\s+|\s*;\s*|\s+\|\s+', re.I)


def places(loc):
    return [p for p in ALTERNATIVES.split(loc or '') if p.strip()]


def us_location(loc):
    """True = US/remote-US, False = clearly non-US, None = can't tell (keep for review)."""
    parts = places(loc)
    if len(parts) > 1:
        verdicts = [us_location(p) for p in parts]
        return True if True in verdicts else False if all(v is False for v in verdicts) else None
    l = (loc or '').lower()
    if not l:
        return None
    us, non = has(US_HINTS, l), has(NON_US, l)
    if us and not non:
        return True
    if non and not us:
        return False
    return None  # mixed (e.g. "New York / London") or bare "Remote": keep, flag for a human check


# Display grouping only (the scan filters above are unchanged): places outside the US that NON_US does
# not list, so a job there passes the scan as "unclear" (e.g. NextPlay's "Copenhagen", "Espoo").
# Names shared with US places (Cambridge, Waterloo, Paris TX...) are left out on purpose.
INTERNATIONAL = [
    'copenhagen', 'denmark', 'espoo', 'helsinki', 'finland', 'stockholm', 'sweden', 'oslo', 'norway', 'milan',
    'italy', 'rome', 'vienna', 'austria', 'luxembourg', 'brussels', 'rotterdam', 'utrecht', 'hamburg', 'frankfurt',
    'cologne', 'geneva', 'lausanne', 'basel', 'porto', 'valencia', 'krakow', 'kraków', 'gdansk', 'bucharest',
    'sofia', 'bulgaria', 'belgrade', 'serbia', 'zagreb', 'croatia', 'budapest', 'hungary', 'athens', 'greece',
    'istanbul', 'turkey', 'kyiv', 'ukraine', 'tallinn', 'estonia', 'riga', 'latvia', 'edinburgh', 'glasgow',
    'belfast', 'cork', 'galway', 'calgary', 'ottawa', 'quebec', 'alberta', 'british columbia', 'seoul', 'korea',
    'taipei', 'taiwan', 'shanghai', 'beijing', 'shenzhen', 'china', 'bangkok', 'thailand', 'jakarta', 'indonesia',
    'kuala lumpur', 'malaysia', 'vietnam', 'hanoi', 'ho chi minh', 'osaka', 'mumbai', 'delhi', 'gurgaon',
    'gurugram', 'noida', 'chennai', 'karachi', 'lahore', 'pakistan', 'dhaka', 'bangladesh', 'riyadh', 'saudi',
    'doha', 'qatar', 'abu dhabi', 'cairo', 'egypt', 'lagos', 'nigeria', 'nairobi', 'kenya', 'cape town',
    'johannesburg', 'south africa', 'brisbane', 'perth', 'auckland', 'bogota', 'bogotá', 'lima', 'peru',
    'santiago', 'chile', 'buenos aires', 'montevideo', 'uruguay', 'costa rica', 'guadalajara', 'mexico city',
]
INTERNATIONAL_RE = [r'\b' + re.escape(c) + r'\b' for c in INTERNATIONAL]


def region(loc):
    """'International' when every place named is outside the US, else 'US' (US, remote, mixed or unknown)."""
    parts = places(loc)
    if len(parts) > 1:
        return 'International' if all(region(p) == 'International' for p in parts) else 'US'
    l = (loc or '').lower()
    if us_location(loc) is False:
        return 'International'
    if not has(US_HINTS, l) and (has(NON_US, l) or has(INTERNATIONAL_RE, l)):
        return 'International'
    return 'US'

def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'personal-job-watchlist/1.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode('utf-8'))


def normalize(ats, data):
    """Return list of dicts: title, location, url, posted."""
    out = []
    if ats == 'greenhouse':
        for j in data.get('jobs', []):
            place = (j.get('location') or {}).get('name', '')
            if place.strip().lower() in PLACEHOLDER_LOCATIONS:  # e.g. Stripe: "LOCATION" / "N/A"; the office says where
                place = '; '.join(o.get('name', '') for o in j.get('offices') or [] if o.get('name')) or ''
            out.append(dict(title=j.get('title', ''), location=place,
                            url=j.get('absolute_url', ''), posted=(j.get('first_published') or j.get('updated_at') or '')[:10]))
    elif ats == 'ashby':
        for j in data.get('jobs', []):
            if j.get('isListed') is False:
                continue
            country = (((j.get('address') or {}).get('postalAddress') or {}).get('addressCountry') or '')
            locs = [(j.get('location') or '').strip() + (f', {country}' if country else '')]
            locs += [s.get('location', '') for s in j.get('secondaryLocations') or [] if isinstance(s, dict)]
            loc = ' / '.join(x for x in locs if x)
            if j.get('isRemote') and 'remote' not in loc.lower():
                loc = (loc + ' (Remote)').strip()
            out.append(dict(title=j.get('title', ''), location=loc, url=j.get('jobUrl', ''),
                            posted=(j.get('publishedAt') or '')[:10], type=j.get('employmentType', '')))
    elif ats == 'lever':
        for j in data if isinstance(data, list) else []:
            cats = j.get('categories') or {}
            created = j.get('createdAt')
            posted = datetime.fromtimestamp(created / 1000, timezone.utc).date().isoformat() if created else ''
            out.append(dict(title=j.get('text', ''), location=cats.get('location', ''), url=j.get('hostedUrl', ''),
                            posted=posted, type=cats.get('commitment', '')))
    return out


def run(watchlist, seen_path, out_dir, show_all=False, fetcher=fetch, today=None):
    today = today or date.today().isoformat()
    seen = json.loads(seen_path.read_text(encoding='utf-8')) if seen_path.exists() else {}
    rows = list(csv.DictReader(watchlist.open(encoding='utf-8-sig')))
    matches, manual, errors, checked = [], [], [], 0
    for row in rows:
        ats, slug, company = row['ats'].strip().lower(), row['slug'].strip(), row['company'].strip()
        if ats not in FEEDS or not slug:
            manual.append(row)
            continue
        try:
            jobs = normalize(ats, fetcher(FEEDS[ats].format(slug=slug)))
            checked += 1
        except Exception as e:  # one bad feed shouldn't stop the run
            errors.append((company, str(e)[:120]))
            continue
        for j in jobs:
            if not j['url'] or not relevant(j['title']):
                continue
            us = us_location(j['location'])
            if us is False:
                continue
            new = j['url'] not in seen
            if new:
                seen[j['url']] = dict(company=company, title=j['title'], first_seen=today)
            if new or show_all:
                matches.append(dict(j, company=company, new=new, priority=row.get('priority', ''),
                                    location_check='' if us else 'check location'))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f'watchlist-{today}.md'
    matches.sort(key=lambda m: (m['priority'] != 'high', m['company'].lower(), m['title'].lower()))
    lines = [f'# Watchlist check — {today}', '',
             f'Feeds checked: {checked} · {"Matches" if show_all else "New matches"}: {len(matches)} · '
             f'Manual companies: {len(manual)} · Errors: {len(errors)}', '',
             '_Title/location filter only. Next: read the JD and score with scoring-rubric.md before importing._', '',
             '| Company | Role | Location | Posted | New | Link |', '|---|---|---|---|---|---|']
    for m in matches:
        loc = m['location'] + (f" ⚠ {m['location_check']}" if m['location_check'] else '')
        title = m['title'].replace('|', '/') + (f" ({m['type']})" if m.get('type') else '')
        lines.append(f"| {m['company']}{' ★' if m['priority'] == 'high' else ''} | {title} | {loc.replace('|', '/')} | "
                     f"{m['posted']} | {'yes' if m['new'] else ''} | [open]({m['url']}) |")
    if manual:
        lines += ['', '## Check by hand (no public feed)', '']
        lines += [f"- {r['company']}: {r['careers_url']}" + (f" — {r['notes']}" if r.get('notes') else '') for r in manual]
    if errors:
        lines += ['', '## Feed errors', ''] + [f'- {c}: {e}' for c, e in errors]
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    seen_path.write_text(json.dumps(seen, indent=1, ensure_ascii=False, sort_keys=True), encoding='utf-8')
    return out, len(matches), errors


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--all', action='store_true', help='List every current match, not only new ones')
    p.add_argument('--watchlist', type=Path, default=HERE / 'watchlist.csv')
    p.add_argument('--seen', type=Path, default=HERE / 'seen.json')
    p.add_argument('--out-dir', type=Path, default=HERE.parent / 'runs')
    a = p.parse_args()
    out, n, errors = run(a.watchlist, a.seen, a.out_dir, a.all)
    print(f'{n} match(es) written to {out}' + (f' · {len(errors)} feed error(s)' if errors else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main())
