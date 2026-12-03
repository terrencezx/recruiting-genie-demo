"""Two-pass AI screening of new jobs against the candidate's profile, plus the candidate's approved screening rules.

Runs after the scan (Run-Recruiting.cmd), on the candidate's own Claude account through headless Claude Code
(`claude -p`, no tools, structured JSON output). Nothing leaves the candidate's machine except the job text + the candidate's profile to
Claude, and nothing is applied for or sent anywhere.

  0. Rules (free): approved company/title rules from the candidate's feedback drop matching jobs without any AI call.
  1. Pass 1 (cheap model, batches of ~30): title, company, location, pay, employment type and the first lines
     of the description. Wide net: only clear misfits are dropped (they stay in the database, hidden by default).
  2. Pass 2 (stronger model, batches of ~4): the full job description against candidate-profile.md and
     scoring-rubric.md. Writes the 7 ratings (unchanged weights; unknown stays null), so the dashboard's fit
     score, band and daily shortlist come from the existing scoring code.

Only jobs that are new (status 'new'), posted within the 7-day gate, in the US/remote, and not screened before are
sent. Results are kept per job and pass (table `screenings`), so a job is never screened twice.
Settings: watchlist/screening.json.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'recruiting-review-queue'))
sys.path.insert(0, str(ROOT / 'watchlist'))
from review_queue import ingest, WEIGHTS, score, fresh_day
from workflow import now, company_id, screening_rules, db_file
import progress

CONFIG = ROOT / 'watchlist' / 'screening.json'
RUBRIC = ROOT / 'scoring-rubric.md'
DESCRIPTION_LIMIT = 60_000   # characters; longer postings are flagged rather than silently cut
PASS1_CODES = ['fit', 'possible_fit', 'wrong_function', 'too_senior', 'too_junior', 'clearance_or_license',
               'language', 'non_us', 'hours', 'rule', 'other']


def load_config(path=None):
    config = json.loads(Path(path or CONFIG).read_text(encoding='utf-8'))
    return config


def profile_path(db):
    return Path(os.environ.get('RECRUITING_PROFILE') or db_file(db).parent.parent / 'personal' / 'candidate-profile.md')


def find_claude():
    for candidate in (os.environ.get('RECRUITING_CLAUDE'), shutil.which('claude'),
                      str(Path.home() / '.local' / 'bin' / 'claude.exe'), str(Path.home() / '.local' / 'bin' / 'claude')):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


class LoginNeeded(RuntimeError):
    pass


class UsageLimited(RuntimeError):
    """The screening account hit its usage limit. The limit is shared by all models, so the run stops sending."""


USAGE_LIMIT = re.compile(r'usage limit|hit your (usage )?limit|limit (reached|exceeded)|rate.?limit|too many requests|\b429\b|out of (extra )?usage', re.I)


def account_dir(cfg):
    """Settings folder of the Claude login used for screening ('' = the normal Claude Code login).
    It can be a different account from the one used interactively (e.g. a plan that includes Claude Code)."""
    value = os.environ.get('RECRUITING_CLAUDE_CONFIG_DIR', cfg.get('claude_config_dir', '')) or ''
    return str(Path(os.path.expandvars(os.path.expanduser(value)))) if value.strip() else ''


def claude_env(config_dir):
    env = dict(os.environ)
    if config_dir:
        env['CLAUDE_CONFIG_DIR'] = config_dir
    return env


class ClaudeCLI:
    """One structured call to headless Claude Code. Returns (structured_output, cost_usd)."""

    def __init__(self, exe=None, timeout=900, config_dir=''):
        self.exe, self.timeout, self.config_dir = exe or find_claude(), timeout, config_dir
        if not self.exe:
            raise RuntimeError('Claude Code CLI not found (install it, or set RECRUITING_CLAUDE to claude.exe)')
        if config_dir and not Path(config_dir, '.claude.json').is_file():
            raise LoginNeeded(f'no Claude login in {config_dir}; run "py -3 -B screening.py --login" once')
        self.env = claude_env(config_dir)
        self.workdir = tempfile.mkdtemp(prefix='recruiting-screen-')   # empty folder: no project files or CLAUDE.md

    def __call__(self, system, prompt, schema, model, effort):
        system_file = Path(self.workdir) / f'system-{os.getpid()}-{id(prompt)}.md'
        system_file.write_text(system, encoding='utf-8')
        try:
            run = subprocess.run([self.exe, '-p', '--model', model, '--effort', effort, '--tools', '', '--no-session-persistence',
                                  '--strict-mcp-config', '--output-format', 'json', '--system-prompt-file', str(system_file),
                                  '--json-schema', json.dumps(schema)],
                                 input=prompt, capture_output=True, text=True, encoding='utf-8', cwd=self.workdir, timeout=self.timeout, env=self.env)
        finally:
            system_file.unlink(missing_ok=True)
        try:
            reply = json.loads(run.stdout)
        except ValueError:
            if USAGE_LIMIT.search(run.stderr or run.stdout or ''):
                raise UsageLimited(f'usage limit reached on the screening account: {(run.stderr or run.stdout)[:200]}')
            raise RuntimeError(f'Claude CLI failed (exit {run.returncode}): {(run.stderr or run.stdout)[:300]}')
        message = str(reply.get('result') or '')
        if reply.get('is_error') and USAGE_LIMIT.search(message):
            raise UsageLimited(f'usage limit reached on the screening account: {message[:200]}')
        if reply.get('is_error') and re.search(r'log ?in|/login|authenticat|credential|api key', message, re.I):
            where = f' in {self.config_dir}' if self.config_dir else ''
            raise LoginNeeded(f'Claude login needed{where}: {message[:200]}. Run "py -3 -B screening.py --login".')
        if reply.get('is_error') or not isinstance(reply.get('structured_output'), dict):
            raise RuntimeError(f"Claude CLI error: {str(reply.get('result') or reply.get('subtype'))[:300]}")
        return reply['structured_output'], float(reply.get('total_cost_usd') or 0)


# ---------------------------------------------------------------------------------------------------------------
def due_jobs(db, day, max_age):
    """New, US/remote jobs posted within the gate, not hidden as duplicates. -> [(job_id, payload)]"""
    from datetime import date
    from watchlist_check import region
    out = []
    for row in db.execute("SELECT id,payload,first_seen FROM jobs WHERE status='new' AND archived_at IS NULL "
                          "AND id NOT IN (SELECT duplicate_id FROM job_redirects) ORDER BY first_seen DESC"):
        p = json.loads(row['payload'])
        posted = fresh_day(p, row['first_seen'])
        if (date.fromisoformat(day) - date.fromisoformat(posted)).days > max_age or region(p.get('location') or '') == 'International':
            continue
        out.append((row['id'], p))
    return out


def screened(db, job_id, pass_no):
    return db.execute('SELECT verdict FROM screenings WHERE job_id=? AND pass=?', (job_id, pass_no)).fetchone()


def record(db, job_id, pass_no, verdict, code, reason, model, detail=None):
    db.execute('INSERT INTO screenings VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(job_id,pass) DO UPDATE SET verdict=excluded.verdict,'
               'reason_code=excluded.reason_code,reason=excluded.reason,model=excluded.model,screened_at=excluded.screened_at,detail=excluded.detail',
               (job_id, pass_no, verdict, code, reason[:1000], model, now(), json.dumps(detail or {}, ensure_ascii=False)))


def update_payload(db, payload, **changes):
    """Write screening results through the normal import path (keeps an observation; ratings -> score)."""
    item = {k: v for k, v in payload.items() if k not in ('screening',)}
    item.update(changes, observed_at=now())
    ingest(db, [item], commit=False)


def rule_match(rules, payload):
    cid = company_id(payload.get('company') or '')
    title = (payload.get('role') or '').lower()
    for r in rules:
        if r['kind'] == 'company' and company_id(r['value']) == cid:
            return r
        if r['kind'] == 'title' and r['value'].lower() in title:
            return r
    return None


def _summary(payload, chars):
    text = re.sub(r'\s+', ' ', payload.get('description') or '').strip()
    return text[:chars] + ('…' if len(text) > chars else '')


def pass1_card(index, payload):
    return dict(id=index, title=payload.get('role'), company=payload.get('company'), location=payload.get('location'),
                workplace=payload.get('workplace_type') or '', employment_type=payload.get('employment_type') or '',
                pay=payload.get('salary') or payload.get('compensation') or '', posted=str(payload.get('original_posted_at') or '')[:10],
                summary=_summary(payload, 600))


# Industry / function labels (2026-11-30): shown on the card so the candidate sees what the candidate is skipping. Descriptive only:
# they never change a rating. A fixed sector / function list (so the same thing always has the same name and skips can
# be counted) plus free-text detail for reading. A skip stores the text the candidate confirmed, not a reference to these labels.
SECTORS = ['Fintech', 'Banking & capital markets', 'Asset & wealth management', 'Insurance', 'Crypto & digital assets',
           'Enterprise software & SaaS', 'AI & data infrastructure', 'Consumer tech & e-commerce', 'Healthcare & life sciences',
           'Mobility & automotive', 'Energy & climate', 'Industrial & manufacturing', 'Real estate & proptech', 'Media & entertainment',
           'Consulting & professional services', 'Government, education & nonprofit', 'Other']
FUNCTIONS = ['Strategy & operations', 'Business operations', 'Product management', 'Finance / FP&A', 'Corporate development / M&A',
             'Solutions / pre-sales / implementation', 'Customer success / account management', 'Relationship management / client coverage',
             'Program / project management', 'Sales / business development', 'Consulting', 'Investing / research', 'Risk / compliance',
             'Marketing / growth', 'Data / analytics', 'Engineering', 'Other']
LABEL_PROPS = {'industry': {'type': 'string', 'enum': SECTORS}, 'industry_detail': {'type': 'string'},
               'function': {'type': 'string', 'enum': FUNCTIONS}, 'function_detail': {'type': 'string'}}
LABELS = ("industry = the employer's sector from the list, judged by what the employer sells and to whom, not by words in the "
          "title (a bank's payments team is 'Banking & capital markets', a payments startup is 'Fintech'); industry_detail = its "
          "niche in at most 6 words (e.g. 'tools for independent physician practices', 'transaction banking'). function = the "
          "job's function from the list; function_detail = at most 6 words (e.g. 'Chief of Staff', 'payments client coverage'). "
          "When the text is thin, judge the sector from what the employer is well known for and the function from the title; "
          "use 'Other' only when nothing fits.")

PASS1_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['jobs'], 'properties': {'jobs': {'type': 'array', 'items': {
    'type': 'object', 'additionalProperties': False, 'required': ['id', 'keep', 'code', 'reason', *LABEL_PROPS], 'properties': {
        'id': {'type': 'integer'}, 'keep': {'type': 'boolean'}, 'code': {'type': 'string', 'enum': PASS1_CODES},
        'reason': {'type': 'string'}, **LABEL_PROPS}}}}}

RATING = {'anyOf': [{'type': 'number'}, {'type': 'null'}]}
PASS2_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['jobs'], 'properties': {'jobs': {'type': 'array', 'items': {
    'type': 'object', 'additionalProperties': False,
    'required': ['id', 'ratings', 'evidence', 'summary', 'strongest_fit', 'gaps', 'constraints', *LABEL_PROPS],
    'properties': {
        'id': {'type': 'integer'},
        'ratings': {'type': 'object', 'additionalProperties': False, 'required': list(WEIGHTS), 'properties': {k: RATING for k in WEIGHTS}},
        'evidence': {'type': 'object', 'additionalProperties': False, 'required': list(WEIGHTS), 'properties': {k: {'type': 'string'} for k in WEIGHTS}},
        'summary': {'type': 'string'}, 'strongest_fit': {'type': 'string'}, 'gaps': {'type': 'string'}, 'constraints': {'type': 'string'},
        **LABEL_PROPS}}}}}

LABEL_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['jobs'], 'properties': {'jobs': {'type': 'array', 'items': {
    'type': 'object', 'additionalProperties': False, 'required': ['id', *LABEL_PROPS], 'properties': {
        'id': {'type': 'integer'}, **LABEL_PROPS}}}}}


# Card check (2026-12-01): HiringCafe searches return cards (title, company, place, date) without the description, and
# each description costs a detail call (at most max_details a run). Before 2026-12-01 a title had to contain one of
# the candidate's phrases, and the cards that passed were read first come first served: 2,527 waited, and 55 of 176 roles on
# the candidate's HiringCafe semantic tabs were lost there. Now haiku sorts every new card into fit / possible / drop from the card
# alone; details are read fits first. Wide net: only clear misfits are dropped; the quick screen and full read follow.
CARD_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['jobs'], 'properties': {'jobs': {'type': 'array', 'items': {
    'type': 'object', 'additionalProperties': False, 'required': ['id', 'v'], 'properties': {
        'id': {'type': 'integer'}, 'v': {'type': 'string', 'enum': ['fit', 'possible', 'drop']}}}}}}
CARD_DEFAULTS = dict(model='haiku', effort='low', batch=100, max_cards=12000)


def card_system(notes):
    rules = ''.join(f'\n- {n}' for n in notes) or '\n- (none yet)'
    return f"""You sort job-search result cards for the candidate looking for US roles. You see only each
job's title, employer and place. Answer for every card: v = "fit", "possible" or "drop".

fit: plainly one of the candidate's target tracks: strategy & operations / bizops / chief of staff / strategic initiatives / transformation;
product management, strategy, operations or marketing; GTM, revenue, pricing, monetization or growth strategy; business development
and partnerships; strategic finance, corporate development, FP&A, treasury, capital markets, payments, lending or credit strategy;
business analytics, consulting, program management, client solutions or customer success at a strategic level; MBA leadership or
rotational programs and general management; forward-deployed, solutions, implementation or AI deployment / enablement roles.
Financial services, fintech and AI companies are the candidate's priority, but any industry can fit.

possible: could be one of those or an adjacent role (unclear title, generic "Associate" / "Manager" / "Analyst", business manager,
relationship or account management at a firm serving institutions, a technical-sounding title that may not require writing code).

drop: clearly a different career or level: hourly, clerical, retail, store, branch, restaurant, warehouse, driver, facilities,
cleaning, hospitality or event staff; bank teller or branch banker; nurse, clinician or other healthcare worker; teacher or
academic; lawyer or paralegal; accountant, bookkeeper, auditor, tax or payroll staff; recruiter or HR generalist; quota-carrying
sales rep / AE / SDR; software, data or ML engineer whose job is writing code; designer; skilled trades; clearly executive (C-level,
SVP, EVP); or clearly outside the United States.
When unsure, answer "possible", never "drop". Unknown pay or sponsorship is never a reason to drop.

The candidate's notes from the candidate's own feedback:{rules}"""


def card_triage(cards, call=None, config_path=None, db=None):
    """[card dicts] -> ({index: 'fit'|'possible'|'drop'}, stats). Cards beyond max_cards and unanswered batches get no
    verdict (the caller checks them on the next run). Raises LoginNeeded / UsageLimited."""
    cfg = load_config(config_path)
    c = dict(CARD_DEFAULTS, **(cfg.get('card_check') or {}))
    stats = dict(sent=0, cost_usd=0.0, errors=[])
    notes = [f"{r['kind']} \"{r['value']}\": {r['reason']}" for r in screening_rules(db, 'active') if r['kind'] == 'note'] if db else []
    call = call or ClaudeCLI(timeout=cfg.get('timeout_seconds', 900), config_dir=account_dir(cfg))
    indexed = list(enumerate(cards))[:c['max_cards']]
    system = card_system(notes)

    def ask(batch):
        lines = [dict(id=n, title=card.get('title', ''), employer=card.get('company', ''), place=(card.get('location') or '')[:80])
                 for n, (_, card) in enumerate(batch)]
        out, cost = call(system, 'Sort these cards:\n' + json.dumps(lines, ensure_ascii=False, indent=0), CARD_SCHEMA, c['model'], c['effort'])
        return batch, out, cost

    verdicts = {}
    batches = _batches(indexed, c['batch'])
    progress.stage('hc_triage', total=len(batches), note=f'{len(indexed)} cards')
    for batch, out, cost in _parallel(ask, batches, cfg.get('parallel', 3), stats):
        stats['cost_usd'] += cost
        answers = {a['id']: a['v'] for a in out.get('jobs', []) if isinstance(a.get('id'), int)}
        for n, (index, _) in enumerate(batch):
            if answers.get(n) in ('fit', 'possible', 'drop'):
                verdicts[index] = answers[n]
                stats['sent'] += 1
    stats['cost_usd'] = round(stats['cost_usd'], 4)
    return verdicts, stats


def pass1_system(profile, notes):
    rules = ''.join(f'\n- {n}' for n in notes) or '\n- (none yet)'
    return f"""You do a quick first screen of job postings for the candidate. The candidate's profile is below.

The candidate casts a WIDE net on purpose. KEEP every job that could plausibly fit any of the candidate's target tracks or a reasonable adjacent role:
strategy & operations / bizops / chief of staff, product (management, strategy, operations, marketing, monetization), GTM / revenue /
pricing / growth strategy, business development & partnerships, strategic finance / corporate development / FP&A / treasury / capital
markets / payments / lending / credit strategy, analytics / consulting / program management / customer success / client solutions,
MBA leadership and rotational programs, forward-deployed / solutions / implementation / technical account management. Part-time,
contract, internship and temporary roles are wanted too (term-time and winter-break CPT).

DROP only clear misfits, with the matching code:
- wrong_function: the job is plainly a different career (e.g. bank teller, branch or retail banker, financial advisor/representative selling to
  individuals, insurance agent, retail/store/restaurant/warehouse staff, nurse or clinician, recruiter, accountant/bookkeeper, lawyer,
  quota-carrying sales rep/AE/SDR, hands-on software/data/ML engineer whose job is writing production code, designer).
- too_senior: clearly executive (C-level, SVP, head of a large function) or demands 15+ years.
- too_junior: clerical/administrative or hourly support work with no analytical scope.
- clearance_or_license: needs a security clearance or a license the candidate doesn't hold (CPA, Series 7 sales license as a requirement, bar, RN).
- language: requires a language other than English or Mandarin.
- non_us: the job is clearly outside the United States.
- rule: matches one of the candidate's notes below.
Do NOT drop for: unknown or modest pay, unknown sponsorship, company size or fame, a technical-sounding title (solutions engineer,
forward-deployed engineer, technical account manager) unless it clearly requires production software engineering, seniority words
like "Senior" or "Manager" or "Associate", or a location anywhere in the US. When unsure, KEEP (code possible_fit).
Use code fit for clear matches. Reason: one short phrase.
For every job, kept or dropped, also give {LABELS}

The candidate's notes from the candidate's own feedback:{rules}

<profile>
{profile}
</profile>"""


def pass2_system(profile, rubric, notes):
    rules = ''.join(f'\n- {n}' for n in notes) or '\n- (none yet)'
    return f"""You assess job postings for the candidate against the candidate's profile and the candidate's approved scoring rubric (both below). For each job,
give the seven ratings (0-5, halves allowed) with one short evidence note each, quoting the posting where you can.

Hard rules:
- Use null whenever the evidence isn't there. Never invent a rating.
- company: rate only from facts in the posting or well-established public facts you are confident about (scale, funding, profitability,
  reputation); otherwise null.
- visa: rate only from what the posting says about sponsorship / work authorization; otherwise null. Do not infer from company size.
  Quote any sentence about sponsorship or work authorization in the evidence.
- compensation: rate only disclosed pay; otherwise null. $150K+ base is preferred for full-time, not required.
- qualifications: compare the posting's must-haves to the candidate's actual experience; name the gaps.
- Hours, dates and CPT/OPT logistics are constraints to note, not rating penalties.
Also give {LABELS}
summary: 1-2 sentences on why this is or isn't worth the candidate's time; start with the substance, not a label such as "Strong match" or
"Deprioritize" (the band is computed from the ratings).
strongest_fit: 2-3 distinct strengths of the candidate's for THIS job, each a short phrase, separated by "; ".
gaps: 2-3 reservations about THIS job (missing must-haves, seniority, domain, scope), short phrases separated by "; ".
constraints: only logistics this posting creates (on-site days, relocation, travel, hours, a start date it demands), separated by
"; "; "" if none.
In gaps and constraints, leave out what is true of every job for the candidate: needing OPT for a full-time start after graduation, CPT for
term-time work, sponsorship being unaddressed or unknown, pay not being posted (the dashboard shows sponsorship and pay on its own).
Do mention CPT/OPT when the posting creates a specific conflict (e.g. 30+ hours a week during term, or a full-time start before graduation). Each phrase is shown as one bullet (green check for strengths, red question mark for reservations).

The candidate's notes from the candidate's own feedback:{rules}

<rubric>
{rubric}
</rubric>

<profile>
{profile}
</profile>"""


def pass2_job(index, payload):
    text = payload.get('description') or ''
    head = (f"### Job {index}\nTitle: {payload.get('role')}\nCompany: {payload.get('company')}\nLocation: {payload.get('location')}\n"
            f"Workplace: {payload.get('workplace_type') or 'not stated'}\nEmployment type: {payload.get('employment_type') or 'not stated'}\n"
            f"Pay as posted: {payload.get('salary') or payload.get('compensation') or 'not stated'}\n"
            f"Posted: {str(payload.get('original_posted_at') or 'unknown')[:10]}\n")
    if len(text) > DESCRIPTION_LIMIT:
        text = text[:DESCRIPTION_LIMIT] + '\n[Posting continues; longer than the screening limit.]'
    return head + 'Description:\n' + text + '\n'


def band(fit):
    return ('Unassessed' if fit is None else 'Strong match' if fit >= 85 else 'Good match' if fit >= 70
            else 'Stretch opportunity' if fit >= 55 else 'Deprioritize')


def _batches(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


def run(db, day, call=None, config_path=None, due=None):
    """Screen what's due (or the given [(job_id, payload)] list, for one-off backlog screens). Returns counts for the run report."""
    import daily_scan
    cfg = load_config(config_path)
    if not cfg.get('enabled', True):
        return dict(screening='off (watchlist/screening.json)')
    p1, p2 = cfg['pass1'], cfg['pass2']
    stats = dict(rule_dropped=0, pass1_sent=0, pass1_kept=0, pass1_dropped=0, pass2_scored=0, waiting_for_description=0,
                 errors=[], cost_usd=0.0)
    profile_file = profile_path(db)
    if not profile_file.is_file():
        return dict(screening=f'skipped: candidate profile not found at {profile_file}')
    profile = profile_file.read_text(encoding='utf-8')
    rubric = RUBRIC.read_text(encoding='utf-8')
    rules = screening_rules(db, 'active')
    notes = [f"{r['kind']} \"{r['value']}\": {r['reason']}" for r in rules if r['kind'] == 'note']
    due = due_jobs(db, day, cfg.get('max_posted_days', 7)) if due is None else due
    try:
        call = call or ClaudeCLI(timeout=cfg.get('timeout_seconds', 900), config_dir=account_dir(cfg))
    except RuntimeError as error:
        return dict(screening=f'skipped: {error}')
    mode = full_read_mode(db, day, cfg)
    if mode['fallback']:
        cfg = dict(cfg, pass2=dict(cfg['pass2'], model=mode['model']))
    try:
        return _run(db, day, cfg, call, stats, profile, rubric, rules, notes, due, mode)
    except LoginNeeded as error:   # don't fire dozens of failing calls; nothing was charged
        return dict(screening=f'skipped: {error}')
    except UsageLimited as error:   # keep what was scored; the next runs use the cheaper mode (full_read_mode)
        stats['cost_usd'] = round(stats['cost_usd'], 4)
        fallback = (cfg.get('fallback_after_limit') or {}).get('model', 'sonnet')
        with db:
            daily_scan.checkpoint(db, day, 'ai-screening', 'partial', dict(stats, errors=stats['errors'][:10], usage_limited=True,
                                  limit_message=str(error)[:300], mode=mode, models=dict(pass1=cfg['pass1']['model'], pass2=cfg['pass2']['model'])))
        return dict(screening=f'stopped: {error}. Everything scored so far is saved; the rest waits for the next run, '
                              f'which uses the cheaper mode ({fallback} + a re-read of borderline scores).',
                    screening_usage_limited=True, screening_mode=mode['label'],
                    **{f'screening_{k}': v for k, v in stats.items() if k != 'errors'}, screening_errors=len(stats['errors']))


def full_read_mode(db, day, cfg):
    """Normal model (pass2.model) unless one of the last `runs` screening runs before today hit the usage limit; then the
    cheaper mode: the fallback model for every full read plus a re-read of its borderline scores with the normal model."""
    fb = cfg.get('fallback_after_limit') or {}
    normal = dict(fallback=False, model=cfg['pass2']['model'], label=f"normal ({cfg['pass2']['model']})")
    if not fb:
        return normal
    recent = db.execute("SELECT day,detail FROM scan_steps WHERE source='ai-screening' AND day<? ORDER BY day DESC LIMIT ?",
                        (day, fb.get('runs', 3))).fetchall()
    hit = next((r['day'] for r in recent if json.loads(r['detail'] or '{}').get('usage_limited')), None)
    if not hit:
        return normal
    model = fb.get('model', 'sonnet')
    return dict(fallback=True, model=model, reread_model=cfg['pass2']['model'], reread_fit=fb.get('reread_fit', [45, 60]),
                reread_max=fb.get('reread_max', 60), limit_day=hit,
                label=f"cheaper mode after the usage limit on {hit}: {model} + {cfg['pass2']['model']} re-read of borderline scores")


def _run(db, day, cfg, call, stats, profile, rubric, rules, notes, due, mode=None):
    import daily_scan
    p1, p2 = cfg['pass1'], cfg['pass2']

    # 0 + 1. Rules, then the quick screen.
    todo1 = []
    with db:
        for job_id, p in due:
            if screened(db, job_id, 1):
                continue
            rule = rule_match(rules, p)
            if rule:
                reason = f"Rule #{rule['id']} ({rule['kind']} \"{rule['value']}\"): {rule['reason']}"
                record(db, job_id, 1, 'drop', 'rule', reason, 'rule')
                update_payload(db, p, recommendation='Deprioritize: screened out by your rule. ' + reason)
                stats['rule_dropped'] += 1
            else:
                todo1.append((job_id, p))
    todo1 = todo1[:p1.get('max_jobs', 800)]

    def quick(batch):
        cards = [pass1_card(i, payload) for i, (_, payload) in enumerate(batch)]
        out, cost = call(pass1_system(profile, notes), 'Screen these jobs:\n' + json.dumps(cards, ensure_ascii=False, indent=0),
                         PASS1_SCHEMA, p1['model'], p1.get('effort', 'low'))
        return batch, out, cost

    batches1 = _batches(todo1, p1.get('batch', 30))
    progress.stage('screen1', total=len(batches1), note=f'{len(todo1)} jobs')
    for result in _parallel(quick, batches1, cfg.get('parallel', 3), stats):
        batch, out, cost = result
        stats['cost_usd'] += cost
        answers = {a['id']: a for a in out.get('jobs', []) if isinstance(a.get('id'), int)}
        with db:
            for i, (job_id, payload) in enumerate(batch):
                a = answers.get(i)
                if a is None:
                    continue   # not answered: tried again next run
                stats['pass1_sent'] += 1
                found = labels(a, p1['model'])
                if a['keep']:
                    record(db, job_id, 1, 'keep', a['code'], a['reason'], p1['model'])
                    if found:
                        update_payload(db, payload, **found)
                    stats['pass1_kept'] += 1
                else:
                    record(db, job_id, 1, 'drop', a['code'], a['reason'], p1['model'])
                    update_payload(db, payload, **found, recommendation=f"Deprioritize: quick screen ({a['code'].replace('_', ' ')}): {a['reason']}")
                    stats['pass1_dropped'] += 1

    # 2. Full read of the survivors that have a description, best candidates first (2026-11-30): the quick screen's
    #    clear fits before its "possible fits", newest postings first within each, so on a day with more survivors than
    #    max_jobs the strongest are read and the rest wait (they are archived if they age out unread).
    todo2 = []
    for job_id, _ in due:
        row = db.execute("SELECT payload FROM jobs WHERE id=? AND status='new' AND archived_at IS NULL", (job_id,)).fetchone()
        if not row:
            continue
        p = json.loads(row['payload'])
        quick = db.execute('SELECT verdict,reason_code FROM screenings WHERE job_id=? AND pass=1', (job_id,)).fetchone()
        if screened(db, job_id, 2) or not quick or quick['verdict'] != 'keep':
            continue
        if len((p.get('description') or '').strip()) < 200:
            stats['waiting_for_description'] += 1
            continue
        todo2.append((quick['reason_code'] == 'fit', str(p.get('original_posted_at') or '')[:10], job_id, p))
    todo2.sort(key=lambda t: (t[0], t[1]), reverse=True)
    todo2 = [(job_id, p) for _, _, job_id, p in todo2][:p2.get('max_jobs', 150)]

    def full(batch):
        prompt = 'Assess these jobs:\n\n' + '\n'.join(pass2_job(i, payload) for i, (_, payload) in enumerate(batch))
        out, cost = call(pass2_system(profile, rubric, notes), prompt, PASS2_SCHEMA, p2['model'], p2.get('effort', 'medium'))
        return batch, out, cost

    batches2 = _batches(todo2, p2.get('batch', 4))
    progress.stage('screen2', total=len(batches2), note=f'{len(todo2)} jobs')
    scored_now = []
    for result in _parallel(full, batches2, cfg.get('parallel', 3), stats):
        batch, out, cost = result
        stats['cost_usd'] += cost
        answers = {a['id']: a for a in out.get('jobs', []) if isinstance(a.get('id'), int)}
        with db:
            for i, (job_id, payload) in enumerate(batch):
                a = answers.get(i)
                if a is None:
                    continue
                fit = apply_full_read(db, day, job_id, payload, a, p2['model'])
                scored_now.append((job_id, fit, a))
                stats['pass2_scored'] += 1
    # Cheaper mode only: the normal (stronger) model re-reads this run's borderline scores and has the final word.
    if mode and mode.get('fallback'):
        low, high = mode['reread_fit']
        reread = [(job_id, json.loads(db.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()[0]),
                   dict(model=p2['model'], fit=fit, ratings={k: _rating(a['ratings'].get(k)) for k in WEIGHTS}))
                  for job_id, fit, a in scored_now if fit is not None and low <= fit < high][:mode['reread_max']]
        stats['reread_sent'], stats['reread_scored'] = len(reread), 0

        def again(batch):
            prompt = 'Assess these jobs:\n\n' + '\n'.join(pass2_job(i, payload) for i, (_, payload, _) in enumerate(batch))
            out, cost = call(pass2_system(profile, rubric, notes), prompt, PASS2_SCHEMA, mode['reread_model'], p2.get('effort', 'medium'))
            return batch, out, cost

        progress.stage('screen2', note=f'{len(reread)} borderline re-reads')
        for batch, out, cost in _parallel(again, _batches(reread, p2.get('batch', 4)), cfg.get('parallel', 3), stats):
            stats['cost_usd'] += cost
            answers = {x['id']: x for x in out.get('jobs', []) if isinstance(x.get('id'), int)}
            with db:
                for i, (job_id, payload, previous) in enumerate(batch):
                    if i in answers:
                        apply_full_read(db, day, job_id, payload, answers[i], mode['reread_model'], previous=previous)
                        stats['reread_scored'] += 1
    label_missing(db, cfg, call, stats)
    stats['cost_usd'] = round(stats['cost_usd'], 4)
    stats['errors'] = stats['errors'][:10]
    with db:
        daily_scan.checkpoint(db, day, 'ai-screening', 'failed' if stats['errors'] and not (stats['pass1_sent'] or stats['pass2_scored']) else 'complete',
                              dict(stats, mode=mode, models=dict(pass1=p1['model'], pass2=p2['model'])))
    return dict(screening='complete' if not stats['errors'] else 'partial', **{f'screening_{k}': v for k, v in stats.items() if k != 'errors'},
                screening_errors=len(stats['errors']), screening_mode=(mode or {}).get('label', f"normal ({p2['model']})"))


def labels(a, model):
    """Industry / function from an AI answer, trimmed; empty values are not stored."""
    out = {k: str(a.get(k) or '').strip()[:80] for k in LABEL_PROPS}
    out = {k: v for k, v in out.items() if v}
    return dict(out, labels_by=model) if out else {}


def set_labels(db, payload, a, model):
    found = labels(a, model)
    if found:
        update_payload(db, payload, **found)
        payload.update(found)


def label_missing(db, cfg, call, stats):
    """One cheap call per batch for working-list jobs that have no industry/function label yet (jobs screened before
    2026-11-30, or answers that came back without labels). Title + the first part of the description."""
    lc = dict(dict(model=cfg['pass1']['model'], effort='low', batch=40, max_jobs=800), **(cfg.get('labels') or {}))
    todo = []
    # Only jobs that stay in the working list: ones the candidate acted on, and new ones with a full read. (Quick-screened jobs
    # get their labels in the quick-screen answer; rule drops and quick-screen drops are archived anyway.)
    for row in db.execute("SELECT id,payload FROM jobs WHERE archived_at IS NULL AND (status<>'new' OR id IN "
                          "(SELECT job_id FROM screenings WHERE pass=2))"):
        p = json.loads(row['payload'])
        if not p.get('industry'):
            todo.append((row['id'], p))
    todo = todo[:lc['max_jobs']]
    stats['labels_sent'] = stats.get('labels_sent', 0)
    if not todo:
        return
    system = 'You label job postings. For each job give ' + LABELS

    def ask(batch):
        cards = [dict(id=i, title=p.get('role'), company=p.get('company'), hiringcafe_category=p.get('hiringcafe_category') or '',
                      text=_summary(p, 1500)) for i, (_, p) in enumerate(batch)]
        out, cost = call(system, 'Label these jobs:\n' + json.dumps(cards, ensure_ascii=False, indent=0), LABEL_SCHEMA, lc['model'], lc['effort'])
        return batch, out, cost

    batches = _batches(todo, lc['batch'])
    progress.stage('labels', total=len(batches), note=f'{len(todo)} jobs')
    for batch, out, cost in _parallel(ask, batches, cfg.get('parallel', 3), stats):
        stats['cost_usd'] += cost
        answers = {a['id']: a for a in out.get('jobs', []) if isinstance(a.get('id'), int)}
        with db:
            for i, (_, payload) in enumerate(batch):
                if i in answers:
                    set_labels(db, payload, answers[i], lc['model'])
                    stats['labels_sent'] += 1


def apply_full_read(db, day, job_id, payload, a, model, previous=None):
    """Write one full-read answer: ratings, band and summary into the job, the verdict into screenings.
    previous: an earlier full read being replaced (kept in the screenings detail). Returns the fit."""
    ratings = {k: _rating(a['ratings'].get(k)) for k in WEIGHTS}
    s = score(ratings)
    fit = round(100 * s['points'] / s['assessed_weight'], 1) if s['assessed_weight'] else None
    evidence = ' '.join(f"{k}: {v}" for k, v in a['evidence'].items() if v)
    update_payload(db, payload, ratings=ratings, recommendation=f"{band(fit)}: {a['summary']}",
                   evidence_level='AI screened: full JD', ai_screened_at=now(), ai_model=model,
                   strongest_fit=a['strongest_fit'], gaps=a['gaps'], constraints=a['constraints'],
                   rating_evidence=a['evidence'],
                   **labels(a, model),
                   evidence=(payload.get('evidence') or '') + f" AI screen ({day}, {model}): {a['summary']}")
    detail = dict(ratings=ratings, fit=fit, evidence=evidence[:3000])
    if previous:
        detail['previous'] = previous
    record(db, job_id, 2, 'scored', '', a['summary'], model, detail)
    return fit


def _rating(value):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(5.0, round(float(value) * 2) / 2))


def _parallel(fn, batches, workers, stats):
    """Run Claude calls a few at a time; DB writes stay in this thread. Failed batches are retried next run."""
    if not batches:
        return
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(fn, b) for b in batches]
        for future in futures:
            try:
                result = future.result()
                progress.advance()
                yield result
            except (LoginNeeded, UsageLimited):
                for other in futures:
                    other.cancel()
                raise
            except Exception as error:
                stats['errors'].append(str(error)[:300])
                progress.advance()


def main():
    from review_queue import connect
    from workflow import default_db, lease
    from daily_scan import eastern_day
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', type=Path)
    p.add_argument('--date')
    p.add_argument('--login', action='store_true', help='One-time sign-in for the Claude account used for screening (claude_config_dir)')
    p.add_argument('--check', action='store_true', help='Tiny test call with the screening account')
    a = p.parse_args()
    cfg = load_config()
    if a.login or a.check:
        folder, exe = account_dir(cfg), find_claude()
        if not exe:
            raise SystemExit('Claude Code CLI not found.')
        if a.login:
            if folder:
                Path(folder).mkdir(parents=True, exist_ok=True)
            print(f'Opening Claude Code with the screening account folder {folder or "(default login)"}.\n'
                  'Sign in with the account screening should use (type /login if it does not ask), then type /exit.', flush=True)
            return subprocess.call([exe], env=claude_env(folder))
        out, cost = ClaudeCLI(exe, 120, folder)('Reply via the schema.', 'Return ok=true.',
                                               {'type': 'object', 'properties': {'ok': {'type': 'boolean'}}, 'required': ['ok'], 'additionalProperties': False},
                                               cfg['pass1']['model'], 'low')
        print(f'Screening account works ({folder or "default login"}): {out}, list-price cost ${cost:.4f}')
        return 0
    path = a.db or default_db()
    with lease(path):
        db = connect(path)
        try:
            print(json.dumps(run(db, a.date or eastern_day()), indent=1))
        finally:
            db.close()


if __name__ == '__main__':
    main()
