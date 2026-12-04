"""Manual, resumable recruiting discovery. No scheduling, outreach sending or submissions."""
import argparse
import calendar
import hashlib
import html
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'recruiting-review-queue'))
from review_queue import connect, ingest, canonical, WEIGHTS, fresh_or_known, posted_too_long_ago
from workflow import lease, backup, import_watchlist, companies, now, update_company, default_db, db_file, LOCAL_ARCHIVE
sys.path.insert(0,str(ROOT/'watchlist'))
from watchlist_check import FEEDS, normalize, has, INCLUDE, us_location, places
import progress
import workday

BROWSER_SOURCES={
 'hiringcafe-broad':1, 'hiringcafe-temporary':1, 'hiringcafe-semantic':1,  # Simplify dropped 2026-11-26 (HiringCafe covers it; Simplify+ not needed)
 'ali-rohde':1, 'ai-operators':1, 'nextplay-newsletter':1, 'strictlyvc':1, 'nextplay-website':1,
}
# Sources the launcher runs itself (public pages, no login). Planned as 'pending', not 'manual'.
AUTOMATED_SOURCES={'nextplay-website','hiringcafe-broad','hiringcafe-temporary','hiringcafe-semantic',  # HiringCafe: official connector (hiringcafe.py)
                   'ai-operators','ali-rohde'}  # newsletters.py: public Substack feeds, checked every run (2026-12-02)


def eastern_day(utc=None):
    # US Eastern daylight rules since 2007; no third-party tzdata dependency on Windows. utc: an aware datetime (default now).
    utc=(utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    year=utc.year
    def sunday(month,n):
        first=date(year,month,1)
        return 1+(6-first.weekday())%7+7*(n-1)
    begin=datetime(year,3,sunday(3,2),7,tzinfo=timezone.utc)
    end=datetime(year,11,sunday(11,1),6,tzinfo=timezone.utc)
    return (utc+timedelta(hours=-4 if begin<=utc<end else -5)).date().isoformat()


def fetch(url):
    request=Request(url,headers={'User-Agent':'personal-recruiting-watchlist/2.0'})
    with urlopen(request,timeout=20) as response:
        return json.loads(response.read().decode('utf-8'))


def preliminary(title):
    # Keep technical-sounding deployment/solutions roles for JD review. No junior-title exclusion.
    text=title.lower()
    unrelated=[r'\brecruiter\b',r'\bpayroll\b',r'\bwarehouse\b',r'\bdriver\b',r'\bretail associate\b',r'\bparalegal\b',r'\bsales development representative\b']
    return has(INCLUDE,text) and not has(unrelated,text)


def _text(fragment):
    return re.sub(r'\s+',' ',re.sub('<[^>]+>',' ',html.unescape(html.unescape(fragment or '')))).strip()


PAY_RANGE=re.compile(r'(?:<div class="title">(?P<label>.*?)</div>\s*)?<div class="pay-range">(?P<range>.*?)</div>',re.S)
TEXT_RANGE=re.compile(r'\$\s?\d[\d,.]*\s?[kKmM]?\s*(?:USD\s*)?(?:-|–|—|to)\s*\$?\s?\d[\d,.]*\s?[kKmM]?')
PAY_WORDS=re.compile(r'\b(salary|base|OTE|compensation|pay|wage|hourly|rate)\b',re.I)
INTERVALS={'1 HOUR':'per hour','1 DAY':'per day','1 WEEK':'per week','1 MONTH':'per month'}


def pay_details(provider,raw,description):
    """Employer-posted pay as (text, source); ('','') when the posting states none. Copied, never computed:
    labels such as OTE, hourly or location tiers stay in the text."""
    if provider=='ashby':
        comp=raw.get('compensation') or {}
        summary=(comp.get('compensationTierSummary') or '').strip()
        if summary and raw.get('shouldDisplayCompensationOnJobPostings') is not False:
            intervals={c.get('interval') for c in comp.get('summaryComponents') or [] if c.get('compensationType')=='Salary'}
            extra=sorted(INTERVALS[i] for i in intervals if i in INTERVALS)
            return summary+(f" ({', '.join(extra)})" if extra else ''),'Ashby compensation field'
    elif provider=='lever':
        r=raw.get('salaryRange') or {}
        if r.get('min') or r.get('max'):
            interval=(r.get('interval') or '').replace('-',' ')
            return f"{r.get('currency') or ''} {r.get('min') or '?'}–{r.get('max') or '?'} {interval}".strip(),'Lever salary range'
    elif provider=='greenhouse':
        ranges=[]
        for m in PAY_RANGE.finditer(html.unescape(description or '')):
            span=_text(m['range'].replace('&mdash;',' – ').replace('—',' – '))
            span=re.sub(r'\s*–\s*',' – ',span)
            label=_text(m['label'] or '').rstrip(':')
            ranges.append(f'{label}: {span}' if label else span)
        if ranges:
            return '; '.join(ranges),'Greenhouse pay range'
    # Fallback: a JD sentence stating a $ range with a pay word just before it, quoted verbatim.
    for sentence in _sentences(description):
        for m in TEXT_RANGE.finditer(sentence):
            if PAY_WORDS.search(sentence[max(0,m.start()-120):m.start()]):
                start=max(0,m.start()-160);end=min(len(sentence),m.end()+80)
                quote=('…' if start else '')+sentence[start:end].strip()+('…' if end<len(sentence) else '')
                return 'From job description: "'+quote+'"','job description text (check base vs OTE)'
    return '',''


def _sentences(description):
    """Paragraph/list items, then sentences, so a quote never runs across unrelated text."""
    text=html.unescape(html.unescape(description or ''))
    text=re.sub(r'(?i)<br\s*/?>|</?(p|li|ul|ol|div|h\d|tr)\b[^>]*>','\n',text)
    text=re.sub('<[^>]+>',' ',text)
    for block in text.split('\n'):
        for sentence in re.split(r'(?<=[.!?])\s+(?=[A-Z])',re.sub(r'[ \t\r\f\v\xa0]+',' ',block).strip()):
            if sentence:yield sentence


def workplace(provider,raw,location):
    value=(raw.get('workplaceType') or '').strip()
    if value:
        return {'onsite':'On-site','on-site':'On-site','remote':'Remote','hybrid':'Hybrid'}.get(value.casefold(),'')
    if provider=='greenhouse':
        l=(location or '').lower()
        if 'hybrid' in l: return 'Hybrid'
        if 'remote' in l: return 'Remote'
        if re.search(r'on-?site|in-office',l): return 'On-site'
    return ''


def feed_items(company,data):
    provider=company.get('provider',company.get('ats',''))
    normalized=normalize(provider,data)
    raw_jobs=data.get('jobs',[]) if isinstance(data,dict) else data
    by_url={}
    for raw in raw_jobs:
        url=raw.get('absolute_url') or raw.get('jobUrl') or raw.get('hostedUrl')
        if url: by_url[canonical(url)]=raw
    output=[]
    for item in normalized:
        if not item.get('url') or not preliminary(item['title']): continue
        location_check=us_location(item['location'])
        if location_check is False: continue  # US scan; Singapore remains a separate manual lane.
        url=canonical(item['url']);raw=by_url.get(url,{})
        description=raw.get('descriptionPlain') or raw.get('descriptionHtml') or raw.get('content') or raw.get('description') or ''
        # Retain raw evidence as well as a readable copy; never derive a rating from a title.
        plain=re.sub('<[^>]+>',' ',html.unescape(html.unescape(description)))
        plain=re.sub(r'\s+',' ',plain).strip()
        # Lever's post date is createdAt (normalize() converts it); Greenhouse updated_at is not a post date.
        posted=(raw.get('first_published') or raw.get('publishedAt') or '')[:10] or (item.get('posted','') if provider=='lever' else '')
        salary,salary_source=pay_details(provider,raw,description)
        work=workplace(provider,raw,item['location'])
        extra={k:v for k,v in dict(salary=salary,salary_source=salary_source,workplace_type=work).items() if v}
        output.append(dict(company=company['name'],role=item['title'],source_url=url,employer_url=url,
          platform='Official careers: '+provider,channel='watchlist',location=item['location'],
          employment_type=item.get('type',''),employer_requisition_id=str(raw.get('id','')),
          original_posted_at=posted or None,source_updated_at=raw.get('updated_at'),**extra,
          evidence='Official feed discovery; candidate fit and mandatory prerequisites need JD review.'+(' Check US location/eligible hiring entity.' if location_check is not True else '')
            +(f' Pay as posted by employer ({salary_source}); not yet rated.' if salary else ' Pay not stated in feed.')
            +(f' Workplace: {work}.' if work else ''),
          description=plain,raw_description=description,evidence_level='official feed; unassessed',
          recommendation='Needs JD review',lane='temporary / clarify hours' if re.search('part.?time|contract|intern|temporary',item.get('type',''),re.I) else 'full-time watch',
          ratings=dict.fromkeys(WEIGHTS,None)))
    return output


WORKDAY_MAX_DETAILS=60   # full Workday postings read per company per run; the rest are read on the next run


def _cities(loc):
    """Lower-case city names of a location text ("US - New York, NY; Austin, TX" -> {'new york','austin'})."""
    out=set()
    for part in places(loc):
        for piece in re.split(r'\s+/\s+',part):
            city=re.sub(r'^\s*(?:us|usa)\s*-\s*','',piece,flags=re.I).split(',')[0].strip().lower()
            city=re.sub(r'\s+city$','',city)   # "New York City" = "New York"
            if city and not re.match(r'^(united states|usa?\b|remote|\d+ locations)',city):out.add(city)
    return out


def same_role(db,company,title,location):
    """A job from another source (e.g. HiringCafe) at the same company, with the same title and a city in common, not
    yet tied to a Workday posting; else None. The Workday posting then updates that job (status, notes and the AI
    assessment are kept) instead of adding a copy. A role in NYC and the same title in Austin stay separate cards
    (the user, 2026-12-04)."""
    from hiringcafe import _norm_title
    from workflow import company_id
    norm,cities=_norm_title(title),_cities(location)
    for job_id,payload in db.execute('SELECT id,payload FROM jobs WHERE company_id=? AND id NOT IN (SELECT duplicate_id FROM job_redirects) ORDER BY first_seen',(company_id(company),)).fetchall():
        p=json.loads(payload)
        if _norm_title(p.get('role'))!=norm:continue
        if db.execute("SELECT 1 FROM sources WHERE job_id=? AND url LIKE '%myworkdayjobs.com%'",(job_id,)).fetchone():continue
        theirs=_cities(p.get('location'))
        if cities&theirs or not (cities or theirs):return job_id
    return None


def workday_item(company,b,posting,info,day):
    url=canonical(workday.job_url(b,posting))
    title=info.get('title') or posting.get('title','')
    description=info.get('jobDescription') or ''
    location=workday.location(info,posting.get('locationsText',''))
    posted=(info.get('startDate') or '')[:10] or workday.posted_on(posting.get('postedOn'),day)
    salary,salary_source=pay_details('workday',{},description)
    work=workday.workplace(info)
    location_check=us_location(location)
    extra={k:v for k,v in dict(salary=salary,salary_source=salary_source,workplace_type=work).items() if v}
    return dict(company=company['name'],role=title,source_url=url,employer_url=url,platform='Official careers: workday',channel='watchlist',
        location=location,employment_type=info.get('timeType',''),employer_requisition_id=str(info.get('jobReqId','')),
        original_posted_at=posted or None,**extra,
        evidence='Official feed discovery (Workday careers site); candidate fit and mandatory prerequisites need JD review.'+(' Check US location/eligible hiring entity.' if location_check is not True else '')
          +(f' Pay as posted by employer ({salary_source}); not yet rated.' if salary else ' Pay not stated in the posting.')+(f' Workplace: {work}.' if work else ''),
        description=_text(description),raw_description=description,evidence_level='official feed; unassessed',recommendation='Needs JD review',
        lane='temporary / clarify hours' if re.search('part.?time|contract|intern|temporary',info.get('timeType',''),re.I) else 'full-time watch',
        ratings=dict.fromkeys(WEIGHTS,None))


def run_workday(db,day,company,source,b,call,sleep):
    """One Workday company: US list -> relevant titles (same title filter as the other feeds) -> full posting for new or
    changed ones inside the 7-day window -> import. Returns (created, reposts revived)."""
    workday.retries=0
    listing=workday.postings(b,call,sleep)
    seen=dict(db.execute('SELECT url,fingerprint FROM feed_postings WHERE source=?',(source,)).fetchall())
    stats=dict(provider='workday',board=b['url'],listed_us=len(listing),relevant=0,unchanged=0,details_read=0,deferred_to_next_run=0,
               left_out_older_than_7_days=0,outside_us=0,matched_existing_job=0,skipped=[])
    stamp=now();items=[];fingerprints=[]
    for posting in listing:
        if not posting.get('externalPath') or not preliminary(posting.get('title','')):continue
        if us_location(posting.get('locationsText',''))is False:stats['outside_us']+=1;continue
        stats['relevant']+=1
        url=canonical(workday.job_url(b,posting))
        fingerprint=hashlib.sha256(json.dumps([posting.get('title'),posting.get('locationsText'),posting.get('bulletFields')],sort_keys=True).encode()).hexdigest()
        if seen.get(url)==fingerprint:
            stats['unchanged']+=1;fingerprints.append((source,url,fingerprint,stamp));continue
        known=db.execute('SELECT 1 FROM sources WHERE source_key=?',(url,)).fetchone()
        if not known and posted_too_long_ago(dict(original_posted_at=workday.posted_on(posting.get('postedOn'),day)),day):
            stats['left_out_older_than_7_days']+=1;continue   # no detail call for old postings we never had
        if stats['details_read']>=WORKDAY_MAX_DETAILS:
            stats['deferred_to_next_run']+=1;continue
        sleep(workday.PAUSE)
        item=workday_item(company,b,posting,workday.detail(b,posting,call),day);stats['details_read']+=1
        fingerprints.append((source,url,fingerprint,stamp))
        if us_location(item['location']) is False:stats['outside_us']+=1;continue
        items.append(dict(item,observed_at=stamp))
    created=revived=0
    with db:
        for item in items:   # tie to a job another source already has before the 7-day gate, so that job counts as known
            if not db.execute('SELECT 1 FROM sources WHERE source_key=?',(item['source_url'],)).fetchone():
                other=same_role(db,company['name'],item['role'],item['location'])
                if other:
                    db.execute('INSERT INTO sources VALUES(?,?,?,?,?)',(item['source_url'],item['source_url'],other,item['platform'],
                               'Workday posting with the same company, title and city as a job from another source'))
                    stats['matched_existing_job']+=1
        items,too_old=fresh_or_known(db,items,day)
        stats['left_out_older_than_7_days']+=too_old
        for item in items:   # one at a time: an identity conflict skips that posting, not the company
            try:
                r=ingest(db,[item],commit=False);created+=r['created'];revived+=r.get('revived',0)
            except ValueError as e:
                stats['skipped'].append(dict(url=item['source_url'],error=str(e)[:200]))
        db.executemany('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',fingerprints)
        checkpoint(db,day,source,'complete',dict(company=company['name'],created=created,imported=len(items)-len(stats['skipped']),rate_limit_waits=workday.retries,**stats))
    return created,revived


def checkpoint(db,day,source,status,detail):
    db.execute('INSERT INTO scan_steps VALUES(?,?,?,?,?) ON CONFLICT(day,source) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at,detail=excluded.detail',
               (day,source,status,now(),json.dumps(detail,ensure_ascii=False)))
    db.execute('UPDATE scan_runs SET updated_at=? WHERE day=?',(now(),day))


def due(db,source,day):
    interval=BROWSER_SOURCES[source]
    if interval is None: return True
    row=db.execute("SELECT MAX(day) FROM scan_steps WHERE source=? AND status='complete'",(source,)).fetchone()
    return not row[0] or (date.fromisoformat(day)-date.fromisoformat(row[0])).days>=interval


def begin_run(db,day):
    date.fromisoformat(day)
    with db:
        db.execute('INSERT OR IGNORE INTO scan_runs VALUES(?,?,?,?)',(day,now(),now(),'running'))


def finish(db,day):
    steps=db.execute('SELECT source,status FROM scan_steps WHERE day=?',(day,)).fetchall()
    complete=bool(steps) and all(s['status'] in ('complete','inactive') for s in steps)
    with db: db.execute('UPDATE scan_runs SET status=?,updated_at=? WHERE day=?',('complete' if complete else 'partial',now(),day))
    return complete


def plan(db,day):
    begin_run(db,day)
    watched=[c for c in companies(db) if c['active']]
    # Persist every planned source before fetching so interruption cannot imply completion.
    with db:
        active_sources={'company:'+company['id'] for company in watched}
        for previous in db.execute("SELECT * FROM scan_steps WHERE day=? AND source LIKE 'company:%'",(day,)).fetchall():
            if previous['source'] not in active_sources and previous['status']!='inactive':
                detail=json.loads(previous['detail'])
                detail.update(previous_status=previous['status'],reason='Monitoring paused; the user approval required. Historical results retained.')
                checkpoint(db,day,previous['source'],'inactive',detail)
        for company in watched:
            source='company:'+company['id']
            existing=db.execute('SELECT status FROM scan_steps WHERE day=? AND source=?',(day,source)).fetchone()
            if not existing or existing['status']=='inactive':
                checkpoint(db,day,source,'pending',{'company':company['name'],'careers_url':company.get('careers_url','')})
        for source in AUTOMATED_SOURCES:
            # Older runs pre-marked an automated source 'manual'; the launcher runs it itself, so plan it again.
            if db.execute("SELECT 1 FROM scan_steps WHERE day=? AND source=? AND status='manual'",(day,source)).fetchone():
                checkpoint(db,day,source,'pending',{'reason':'Run by Run-Recruiting.cmd from public pages (no login).'})
        for source in BROWSER_SOURCES:
            if due(db,source,day) and not db.execute('SELECT 1 FROM scan_steps WHERE day=? AND source=?',(day,source)).fetchone():
                if source in AUTOMATED_SOURCES:
                    checkpoint(db,day,source,'pending',{'reason':'Run by Run-Recruiting.cmd from public pages (no login).'})
                else:
                    checkpoint(db,day,source,'manual',{'reason':'Browser/inbox source not executed by the public-feed launcher. Use DAILY-RUN.md; import verified results, then complete this checkpoint. Latest newsletter issue only.'})
    return watched


def run_nextplay(db,day,scanner):
    """Import NextPlay public-page candidates. scanner(seen)->nextplay_scan.scan result. Returns counts."""
    source='nextplay-website'
    step=db.execute('SELECT status FROM scan_steps WHERE day=? AND source=?',(day,source)).fetchone()
    if not step or step['status'] not in ('pending','failed'):
        return dict(nextplay='skipped (not due or already complete today)')
    seen={r['url']:r['fingerprint'] for r in db.execute('SELECT url,fingerprint FROM feed_postings WHERE source=?',(source,))}
    try:
        found=scanner(seen)
    except Exception as e:
        with db: checkpoint(db,day,source,'failed',{'error':str(e)[:500]})
        return dict(nextplay='failed',nextplay_error=str(e)[:200])
    stamp=now();created=0;revived=0;skipped=[]
    items,too_old=fresh_or_known(db,found['items'],day)  # 7-day gate
    with db:
        for item in items:
            item=dict(item,observed_at=stamp,ratings=dict.fromkeys(WEIGHTS,None))
            # One record at a time: ingest raises identity conflicts before writing that record,
            # so one conflict cannot drop the rest of the batch.
            try:
                try:
                    r=ingest(db,[item],commit=False)
                except ValueError:
                    if not item.get('employer_url'): raise
                    # Apply-link identity clashed with an existing job: keep the NextPlay record unlinked.
                    r=ingest(db,[dict(item,employer_url=None)],commit=False)
                created+=r['created'];revived+=r.get('revived',0)
            except ValueError as e:
                skipped.append(dict(url=item['source_url'],error=str(e)[:200]))
        db.executemany('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',
                       [(source,url,fp,stamp) for url,fp in found['fingerprints']])
        ok=found['stats']['pages_ok']>0 and not found['errors'] and not found['rate_limited']
        detail=dict(found['stats'],created=created,left_out_older_than_7_days=too_old,imported=len(items)-len(skipped),skipped=skipped,errors=found['errors'][:10])
        checkpoint(db,day,source,'complete' if ok else 'failed',detail)
    return dict(nextplay='complete' if ok else 'failed',nextplay_via=found['stats'].get('via','public pages'),nextplay_problem=found['stats'].get('connector_problem',''),
                nextplay_connector_found=found['stats'].get('connector_found',0),nextplay_slots_left=found['stats'].get('connector_slots_left'),nextplay_created=created,nextplay_reposts_revived=revived,nextplay_new_candidates=len(found['items']),
                nextplay_deferred=found['stats']['deferred'],nextplay_errors=len(found['errors']))


PAGES_SOURCE='official-pages'
MAX_PAGES=25        # employer job pages opened per run
PAGE_RETRY_DAYS=7   # a page that failed or showed nothing new is retried after this
PAY_HEADING=re.compile(r'<h[1-6][^>]*>\s*(?:<[^>]+>\s*)*(?:base\s+)?(?:salary|compensation|pay)(?:\s+range)?\s*:?\s*(?:<[^>]+>\s*)*</h[1-6]>(.{0,800})',re.I|re.S)


def page_details(page_html):
    """Pay, post date and description from an employer's own job page, copied as posted (never computed).
    Structured data (JSON-LD JobPosting) first, then a "Salary" section, then a JD sentence."""
    from nextplay_scan import _jsonld_jobposting, _salary_from_ld, text_parts
    out={}
    ld=_jsonld_jobposting(page_html) or {}
    if isinstance(ld.get('baseSalary'),dict) and _salary_from_ld(ld['baseSalary']):
        out.update(salary=_salary_from_ld(ld['baseSalary']),salary_source='official page (structured data)')
    if ld.get('datePosted'):
        out['original_posted_at']=str(ld['datePosted'])[:10]
    if not out.get('salary'):
        m=PAY_HEADING.search(page_html)
        if m:
            first=_text(re.split(r'(?i)</(?:p|div|li)>',m.group(1),1)[0])
            if TEXT_RANGE.search(first) and len(first)<=200:
                out.update(salary=first,salary_source='official page (Salary section)')
    body=re.search(r'<body\b.*',page_html,re.S|re.I)
    body=re.sub(r'(?is)<(script|style|nav|header|footer|noscript)\b.*?</\1>',' ',body.group(0) if body else page_html)
    description=str(ld.get('description') or '') or body
    if not out.get('salary'):
        salary,source=pay_details('',{},description)
        if salary: out.update(salary=salary,salary_source='official page text (check base vs OTE)')
    text='\n'.join(text_parts(description)) if '<' in description else description.strip()
    if text: out['description']=text[:20000]
    return out


def run_official_pages(db,day,fetch_html,sleep=None,limit=MAX_PAGES):
    """For jobs found on HiringCafe/Simplify/newsletters: open the official job page once and fill in pay,
    post date and JD text that the listing lacked. Existing values (and all ratings) are never overwritten."""
    if db.execute("SELECT 1 FROM scan_steps WHERE day=? AND source=? AND status='complete'",(day,PAGES_SOURCE)).fetchone():
        return dict(official_pages='skipped (already done today)')
    begin_run(db,day)
    sleep=sleep or __import__('time').sleep
    cutoff=(datetime.now(timezone.utc)-timedelta(days=PAGE_RETRY_DAYS)).isoformat()
    queue=[]
    for row in db.execute("SELECT id,payload FROM jobs WHERE status NOT IN ('skipped','closed') AND id NOT IN (SELECT duplicate_id FROM job_redirects) ORDER BY first_seen DESC"):
        job=json.loads(row['payload']);url=job.get('employer_url')
        if not url or job.get('platform','').startswith('Official careers') or job.get('platform')=='NextPlay':continue
        if (job.get('salary') or job.get('compensation')) and job.get('original_posted_at') and job.get('description'):continue
        prior=db.execute('SELECT fingerprint,last_seen FROM feed_postings WHERE source=? AND url=?',(PAGES_SOURCE,url)).fetchone()
        if prior and (prior['fingerprint']=='filled' or prior['last_seen']>cutoff):continue
        queue.append((row['id'],job,url))
    stats=dict(waiting=len(queue),opened=0,filled=0,deferred=max(0,len(queue)-limit),errors=[])
    progress.stage('pages',total=min(len(queue),limit))
    for index,(job_id,job,url) in enumerate(queue[:limit]):
        progress.update(index)
        try:
            details=page_details(fetch_html(url));stats['opened']+=1
        except Exception as e:
            stats['errors'].append(dict(url=url,error=str(e)[:200]))
            with db: db.execute('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',(PAGES_SOURCE,url,'error',now()))
            sleep(1.5);continue
        has_pay=bool(job.get('salary') or job.get('compensation'))
        new={k:v for k,v in details.items() if v and not job.get(k) and not (k in ('salary','salary_source') and has_pay)}
        with db:
            if new:
                ingest(db,[dict(job,**new,observed_at=now(),page_checked_at=now())],commit=False);stats['filled']+=1
            db.execute('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',(PAGES_SOURCE,url,'filled' if new else 'nothing new',now()))
        sleep(1.5)
    stats['errors']=stats['errors'][:10]
    with db: checkpoint(db,day,PAGES_SOURCE,'complete',dict(stats,reason='Official job pages of HiringCafe/Simplify/newsletter roles: pay, post date and JD text filled in where missing.'))
    return dict(official_pages='complete',official_pages_opened=stats['opened'],official_pages_filled=stats['filled'])


def run(db,day,fetcher=fetch,only=None,nextplay=None,pages=None,hiringcafe=None,newsletters=None,workday_call=None,sleep=None):
    watched=plan(db,day)
    counts=dict(feeds_checked=0,unchanged=0,created=0,changed=0,failed=0,resumed=0)
    progress.stage('feeds',total=len(watched))
    for index,company in enumerate(watched):
        progress.update(index,note=company['name'])
        source='company:'+company['id']
        step=db.execute('SELECT status FROM scan_steps WHERE day=? AND source=?',(day,source)).fetchone()
        if step and step['status']=='complete': counts['resumed']+=1;continue
        if only and company['name'].casefold() not in only: continue
        provider=(company.get('provider') or company.get('ats') or '').lower();slug=company.get('slug','')
        board=(workday.board(slug) or workday.board(company.get('careers_url',''))) if provider=='workday' else None
        if board:
            try:
                created,revived=run_workday(db,day,company,source,board,workday_call or workday.http,sleep or __import__('time').sleep)
                counts['feeds_checked']+=1;counts['created']+=created
                counts['reposts_revived']=counts.get('reposts_revived',0)+revived
            except Exception as e:   # a failed Workday read leaves the company to its HiringCafe search, as before
                with db: checkpoint(db,day,source,'failed',{'company':company['name'],'provider':'workday','error':str(e)[:500]})
                counts['failed']+=1
            continue
        if provider not in FEEDS or not slug:
            with db: checkpoint(db,day,source,'manual',{'company':company['name'],'careers_url':company.get('careers_url',''),'reason':'No configured public feed; browser check required'})
            continue
        try:
            url=FEEDS[provider].format(slug=slug)
            if provider=='greenhouse':url+='?content=true'
            if provider=='ashby':url+='?includeCompensation=true'
            data=fetcher(url)
            if (provider in ('greenhouse','ashby') and (not isinstance(data,dict) or not isinstance(data.get('jobs'),list))) or (provider=='lever' and not isinstance(data,list)):
                raise ValueError('Unexpected provider payload; not a verified empty board')
            candidates=feed_items(company,data)
            changed=[];fingerprints=[]
            for item in candidates:
                fingerprint=hashlib.sha256(json.dumps(item,sort_keys=True).encode()).hexdigest()
                old=db.execute('SELECT fingerprint FROM feed_postings WHERE source=? AND url=?',(source,item['source_url'])).fetchone()
                if old and old[0]==fingerprint:counts['unchanged']+=1
                else: changed.append(dict(item,observed_at=now()))
                fingerprints.append((source,item['source_url'],fingerprint,now()))
            changed,too_old=fresh_or_known(db,changed,day)  # 7-day gate: older new postings aren't imported
            counts['too_old']=counts.get('too_old',0)+too_old
            # A source's import, fingerprints and checkpoint commit together.
            with db:
                result=ingest(db,changed,commit=False) if changed else dict(created=0,observations_added=0)
                result['left_out_older_than_7_days']=too_old
                db.executemany('INSERT INTO feed_postings VALUES(?,?,?,?) ON CONFLICT(source,url) DO UPDATE SET fingerprint=excluded.fingerprint,last_seen=excluded.last_seen',fingerprints)
                checkpoint(db,day,source,'complete',dict(company=company['name'],candidates=len(candidates),**result))
            counts['feeds_checked']+=1;counts['created']+=result['created'];counts['changed']+=len(changed)
            counts['reposts_revived']=counts.get('reposts_revived',0)+result.get('revived',0)
        except Exception as e:
            with db: checkpoint(db,day,source,'failed',{'company':company['name'],'error':str(e)[:500]})
            counts['failed']+=1
    if nextplay and not only:
        progress.stage('nextplay')
        counts.update(run_nextplay(db,day,nextplay))
    if newsletters and not only:   # before HiringCafe, so a HiringCafe card of a newsletter job counts as a duplicate
        try:
            counts.update(newsletters(db,day))
        except Exception as e:  # one source must not stop the others
            counts.update(newsletters=f'failed: {str(e)[:200]}')
    if hiringcafe and not only:
        progress.stage('hc_search')
        try:
            counts.update(hiringcafe(db,day))
        except Exception as e:  # one source must not stop the others
            counts.update(hiringcafe=f'failed: {str(e)[:200]}')
    if pages and not only:
        progress.stage('pages')
        counts.update(run_official_pages(db,day,pages))
    finish(db,day)
    return counts


def scan_all(db,day):
    """Launcher default: approved company feeds, then NextPlay public pages."""
    import nextplay_scan, nextplay_connector, logos
    import web
    import hiringcafe
    import newsletters
    # The HiringCafe card check (haiku) runs on the screening account; off with --no-screen (2026-12-01).
    counts=run(db,day,nextplay=lambda seen:nextplay_connector.scan(seen,db),hiringcafe=lambda d,y:hiringcafe.run_connector(d,y,triage=hiringcafe.default_triage(d)),newsletters=newsletters.run,pages=lambda url:web.get(url,3_000_000,'text/html',truncate=True)[0].decode('utf-8','replace'))
    progress.stage('logos')
    try:
        counts.update(logos.refresh(db))
    except Exception as e:  # logos are cosmetic; never fail a scan over them
        counts.update(logos=f'failed: {str(e)[:200]}')
    return counts


def complete_source(db,day,source,evidence,items=None,issue=None,company_items=None):
    if source not in BROWSER_SOURCES and not (source.startswith('company:') and db.execute('SELECT 1 FROM companies WHERE id=?',(source[8:],)).fetchone()):raise ValueError('Unknown source')
    text=Path(evidence).read_text(encoding='utf-8-sig')
    if not text.strip():raise ValueError('Nonempty local execution evidence is required')
    if issue:
        if not all(issue.get(k) for k in ('id','published_at')):raise ValueError('Issue identifier and publication date required')
        date.fromisoformat(issue['published_at'][:10])
        already=db.execute('SELECT 1 FROM processed_issues WHERE source=? AND issue_id=?',(source,issue['id'])).fetchone()
    else:
        already=False
        if source in ('ali-rohde','ai-operators','nextplay-newsletter','strictlyvc'):raise ValueError('Newsletter issue identifier and publication date required')
    # Prevalidate all records, then run import + issue/checkpoint inside one savepoint-compatible transaction.
    from review_queue import validate
    items=[validate(i) for i in (items or [])]
    plan(db,day)
    with db:
        result={'already_processed':True} if already else ingest(db,items,commit=False)
        if not already:
            for company in company_items or []:update_company(db,company,commit=False)
            result['companies_updated']=len(company_items or [])
        if issue and not already: db.execute('INSERT INTO processed_issues VALUES(?,?,?,?,?)',(source,issue['id'],issue['published_at'],now(),str(Path(evidence).resolve())))
        checkpoint(db,day,source,'complete',dict(evidence=str(Path(evidence).resolve()),**result))
    finish(db,day)
    return result


def report(db,day,counts):
    rows=[dict(r) for r in db.execute('SELECT * FROM scan_steps WHERE day=? ORDER BY source',(day,))]
    status=db.execute('SELECT status FROM scan_runs WHERE day=?',(day,)).fetchone()[0]
    lines=[f'# Daily recruiting scan {day}', '',f'Status: **{status}**. Manual initiation; no recurring execution enabled.', '',
           f"This invocation: {counts.get('feeds_checked',0)} feeds checked; {counts.get('created',0)} new records; {counts.get('changed',0)} new/changed candidates; {counts.get('too_old',0)} new postings left out (posted more than 7 days ago); {counts.get('failed',0)} feed failures.",
           *( [f"NextPlay ({'official connector' if counts.get('nextplay_via')=='connector' else 'public pages'}): {counts['nextplay']}; "
               +(f"{counts.get('nextplay_connector_found',0)} jobs found by the searches ({counts.get('nextplay_slots_left')} of 2,000 daily NextPlay slots left), " if counts.get('nextplay_via')=='connector' else '')
               +f"{counts.get('nextplay_new_candidates',0)} new/changed candidates, {counts.get('nextplay_created',0)} new records, {counts.get('nextplay_deferred',0)} deferred to next run."
               +(f" Connector not used: {counts['nextplay_problem']}" if counts.get('nextplay_problem') else '')] if 'nextplay' in counts else []),
           *( [f"Newsletters ({counts['newsletters']}): AI Operators: {counts.get('ai-operators','not run')}. Ali Rohde Jobs: {counts.get('ali-rohde','not run')}. "
               f"{counts.get('newsletter_imported',0)} new records, {counts.get('newsletter_already_known',0)} already found by another source ({counts.get('newsletter_revived',0)} back from the archive), {counts.get('newsletter_non_us',0)} outside the US left out, {counts.get('newsletter_pages_opened',0)} official job pages read."] if 'newsletters' in counts else []),
           *( [f"HiringCafe connector: {counts['hiringcafe']}; {counts.get('hiringcafe_calls',0)} search calls, {counts.get('hiringcafe_found',0)} found, {counts.get('hiringcafe_passed',0)} passed the US/7-day filter, {counts.get('hiringcafe_imported',0)} new records, {counts.get('hiringcafe_duplicates',0)} duplicates of other sources, {counts.get('hiringcafe_details',0)} detail lookups ({counts.get('hiringcafe_backfilled',0)} for earlier card-only jobs), {counts.get('hiringcafe_waiting',0)} waiting for details, {counts.get('hiringcafe_uncovered',0)} searches not run (call budget) or still over the 25-job cap."] if 'hiringcafe' in counts else []),
           *( [f"HiringCafe card check (haiku, title + employer + place): {counts.get('hiringcafe_card_checked',0)} new cards sorted: {counts.get('hiringcafe_card_fit',0)} fit, {counts.get('hiringcafe_card_possible',0)} possible, {counts.get('hiringcafe_card_dropped',0)} dropped; list-price cost ${counts.get('hiringcafe_card_cost_usd',0)} (billed to your Claude plan)." + (f" Not available this run, title phrases used instead: {counts['hiringcafe_card_error']}" if counts.get('hiringcafe_card_error') else '')] if 'hiringcafe' in counts else []),
           f"Reposts (newer post date for a job we already had): {counts.get('reposts_revived',0)+counts.get('nextplay_reposts_revived',0)+counts.get('hiringcafe_reposts_revived',0)} brought back from the archive.",
           *( [f"Official pages (HiringCafe/Simplify roles): {counts['official_pages']}; {counts.get('official_pages_opened',0)} opened, {counts.get('official_pages_filled',0)} filled in."] if 'official_pages' in counts else []),
           *( [f"Company logos: {counts['logos']}."] if 'logos' in counts else []),
           *( [f"Archive: {counts['archive']}; {counts.get('archive_new',0)} jobs archived today {counts.get('archive_by_reason',{})}, {counts.get('archive_compacted',0)} compacted (14+ days archived), {counts.get('archive_observations_slimmed',0)} older observations slimmed; {counts.get('archive_active_jobs',0)} jobs in the working list."] if 'archive' in counts else []),
           *( [f"AI screening: {counts['screening']}; {counts.get('screening_rule_dropped',0)} dropped by your rules, {counts.get('screening_pass1_sent',0)} quick-screened ({counts.get('screening_pass1_kept',0)} kept, {counts.get('screening_pass1_dropped',0)} dropped), {counts.get('screening_pass2_scored',0)} fully assessed, {counts.get('screening_waiting_for_description',0)} waiting for a job description, {counts.get('screening_errors',0)} failed batches (retried next run); list-price cost ${counts.get('screening_cost_usd',0)} (billed to your Claude plan). Full-read mode: {counts.get('screening_mode','normal')}"+(f"; {counts.get('screening_reread_scored',0)} borderline re-reads" if 'screening_reread_sent' in counts else '')+('. USAGE LIMIT REACHED: the next 3 runs use the cheaper mode.' if counts.get('screening_usage_limited') else '.')] if 'screening' in counts else []),
           '', 'Official feed candidates are unassessed until JD screening. Existing pilot scores have not been refreshed. A feed check does not verify every employer application page.', '',
           'Review: http://127.0.0.1:8765/ — Job Opportunities, Company Watchlist, Networking & Outreach.', '', '## Source checkpoints', '']
    for row in rows:
        detail=json.loads(row['detail']); name=detail.get('company',row['source'])
        lines.append(f"- {name}: {row['status']} — {json.dumps(detail,ensure_ascii=False)}")
    folder=db_file(db).parent/'runs'/day;folder.mkdir(parents=True,exist_ok=True)  # synced with the DB
    stamp=datetime.now(timezone.utc).strftime('%H%M%S%fZ')
    path=folder/('scan-'+stamp+'.md');path.write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return path


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,help='Database (default: the OneDrive data folder)')
    p.add_argument('--date',default=eastern_day(),help='Recruiting date in America/New_York')
    p.add_argument('--companies',help='Optional comma-separated feed pilot; other companies stay pending')
    p.add_argument('--complete-source',help='Browser source key or company:<company_id>')
    p.add_argument('--evidence',type=Path)
    p.add_argument('--observations',type=Path)
    p.add_argument('--company-observations',type=Path,help='Funding/company intelligence JSON; no automatic watchlist promotion')
    p.add_argument('--issue-id');p.add_argument('--published-at')
    a=p.parse_args()
    a.db=a.db or default_db()
    with lease(a.db):
        db=connect(a.db)
        try:
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Database integrity check failed')
            backup(db,a.db,'before-scan',overflow=LOCAL_ARCHIVE/'db-backups')
            import_watchlist(db,ROOT/'watchlist'/'watchlist.csv')
            if a.complete_source:
                if not a.evidence:p.error('--evidence is required')
                issue={'id':a.issue_id,'published_at':a.published_at} if a.issue_id else None
                result=complete_source(db,a.date,a.complete_source,a.evidence,json.loads(a.observations.read_text(encoding='utf-8-sig')) if a.observations else [],issue,json.loads(a.company_observations.read_text(encoding='utf-8-sig')) if a.company_observations else [])
            else:
                result=run(db,a.date,only={n.strip().casefold() for n in a.companies.split(',')}) if a.companies else scan_all(db,a.date)
            print(json.dumps(result));print(report(db,a.date,result))
        finally:db.close()


if __name__=='__main__':main()
