"""NextPlay's official connector (nextplay.so/mcp) for job discovery (the user: approved 2026-11-26 as read-only
search_jobs; wired in 2026-12-04). The connector needs the user's NextPlay sign-in, which lives in the user's personal Claude Code
login (the screening account's plan blocks connectors), so each search runs as a short headless Claude Code session on the personal
login (haiku, only the search_jobs tool allowed, empty working folder, no project files). Python checks that every
call used exactly the approved filters (watchlist/nextplay-searches.json) and reads the raw results from the session's
event stream; the model only issues the calls.

Discovery only: the jobs found go to nextplay_scan.scan(listing=...), which reads each job page for the full
description, pay and official apply link, exactly as for the public listing pages. If the connector can't be used
(not signed in on this device, Claude Code missing, an unexpected call or answer), the run falls back to the public
listing pages and says why in the run report.

Measured 2026-12-04 (last 7 days, US, the 3 searches): 227 jobs for ~300 of the 2,000 daily NextPlay slots and $0.08
of Claude usage; of the 147 added before that morning's scan, 36 relevant roles (15 "fit" by the AI card check) were
not in the database. Each run asks only for jobs added since the previous connector run (1 day overlap)."""
import json
import os
import subprocess
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import nextplay_scan

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'watchlist' / 'nextplay-searches.json'
TOOL = 'mcp__nextplay__search_jobs'
SERVER = {'mcpServers': {'nextplay': {'type': 'http', 'url': 'https://nextplay.so/mcp'}}}
PAGE = 20
MAX_OFFSET = 180      # the connector's offset limit is 200, so 10 pages = 200 jobs per search
FIRST_RUN_DAYS = 7
OVERLAP = timedelta(days=1)
SIGN_IN = ('NextPlay is not signed in for the personal Claude Code login on this computer. Once per computer: '
           'claude mcp add --scope user --transport http nextplay https://nextplay.so/mcp, then start claude, '
           'type /mcp, choose nextplay, Authenticate (see DAILY-RUN.md).')


class NotConnected(RuntimeError):
    pass


def load_config(path=None):
    return json.loads(Path(path or CONFIG).read_text(encoding='utf-8'))


def since(db, now=None):
    """addedAfter for this run: the previous connector search time minus a day, else 7 days back. If the previous run
    left job pages unread (deferred by the per-run cap), keep its start so those jobs are found again; never more than
    7 days back (older jobs fail the 7-day rule anyway)."""
    now = now or datetime.now(timezone.utc)
    oldest = (now - timedelta(days=FIRST_RUN_DAYS)).date().isoformat()
    for (detail,) in db.execute("SELECT detail FROM scan_steps WHERE source='nextplay-website' AND status='complete' ORDER BY day DESC"):
        d = json.loads(detail or '{}')
        if d.get('via') == 'connector' and d.get('searched_at'):
            start = d['added_after'] if d.get('deferred') and d.get('added_after') else \
                (datetime.fromisoformat(d['searched_at']) - OVERLAP).isoformat(timespec='seconds')
            return max(start, oldest)
    return oldest


def claude_run(prompt, model='haiku', exe=None, timeout=900):
    """One headless Claude Code session on the personal login. Returns the parsed stream-json events."""
    from screening import find_claude
    exe = exe or find_claude()
    if not exe:
        raise NotConnected('Claude Code CLI not found on this computer')
    env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_CONFIG_DIR'}   # personal login, not the screening account
    with tempfile.TemporaryDirectory(prefix='recruiting-nextplay-') as work:
        run = subprocess.run([exe, '-p', prompt, '--model', model, '--strict-mcp-config', '--mcp-config', json.dumps(SERVER),
                              '--allowedTools', TOOL, '--no-session-persistence', '--output-format', 'stream-json', '--verbose'],
                             cwd=work, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    events = []
    for line in run.stdout.decode('utf-8', 'replace').splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    if not events:
        raise RuntimeError(f'Claude Code gave no output (exit {run.returncode}): {run.stderr.decode("utf-8", "replace")[:300]}')
    return events


def search(args, run=claude_run, model='haiku'):
    """Every page of one search (offset 0..MAX_OFFSET). Returns (items, stats). Raises NotConnected / RuntimeError."""
    prompt = (f'Call {TOOL} repeatedly with exactly these arguments: {json.dumps(args)}. First with offset 0, then offset 20, '
              f'40, 60 ... adding 20 each time, up to and including offset {MAX_OFFSET}. Stop early if a result has nextOffset '
              'null or fewer than 20 items. Do not change any other argument. Do not call any other tool. When finished reply only DONE.')
    events = run(prompt, model=model)
    init = next((e for e in events if e.get('type') == 'system' and e.get('subtype') == 'init'), {})
    status = {m.get('name'): m.get('status') for m in init.get('mcp_servers') or []}.get('nextplay')
    if status != 'connected':
        raise NotConnected(SIGN_IN + f' (connector status: {status or "missing"})')
    calls, items, pages, budget, cost = {}, [], 0, None, 0.0
    for e in events:
        if e.get('type') == 'assistant':
            for c in e['message'].get('content') or []:
                if c.get('type') == 'tool_use' and c.get('name') == TOOL:
                    given = dict(c.get('input') or {})
                    offset = given.pop('offset', 0)
                    if given != args or not isinstance(offset, int) or offset % PAGE or not 0 <= offset <= MAX_OFFSET:
                        raise RuntimeError(f'unexpected connector call {json.dumps(c.get("input"))[:300]}')
                    calls[c['id']] = offset
        elif e.get('type') == 'user':
            for c in e['message'].get('content') or []:
                if c.get('type') != 'tool_result' or c.get('tool_use_id') not in calls:
                    continue
                text = ''.join(x.get('text', '') for x in c.get('content') or [] if isinstance(x, dict)) if isinstance(c.get('content'), list) else str(c.get('content') or '')
                if c.get('is_error') or not text.startswith('{'):
                    raise RuntimeError(f'connector error: {text[:300]}')
                page = json.loads(text)
                items += page.get('items') or []
                pages += 1
                budget = page.get('discoveryBudget') or budget
        elif e.get('type') == 'result':
            cost = float(e.get('total_cost_usd') or 0)
            if e.get('is_error'):
                raise RuntimeError(f'Claude Code error: {str(e.get("result"))[:300]}')
    capped = bool(calls) and max(calls.values()) == MAX_OFFSET and len(items) >= PAGE * (MAX_OFFSET // PAGE + 1)
    return items, dict(pages=pages, capped=capped, budget=budget, cost_usd=cost)


def age_days(item, today):
    when = (item.get('publishedAt') or item.get('addedAt') or '')[:10]
    try:
        return (today - date.fromisoformat(when)).days
    except ValueError:
        return None


def location(item):
    places = '; '.join(item.get('locations') or [])
    if item.get('remote'):
        places = (places + ' (Remote)').strip() if places else 'Remote'
    return places


def discover(db, run=claude_run, config=None, today=None, now=None):
    """All approved searches -> (listing, found_on, stats) in nextplay_scan's listing format."""
    cfg = config or load_config()
    today = today or date.today()
    now = now or datetime.now(timezone.utc)
    added_after = since(db, now)
    listing, found_on = {}, {}
    stats = dict(via='connector', added_after=added_after, searched_at=now.isoformat(timespec='seconds'), connector_found=0,
                 connector_cost_usd=0.0, connector_searches={})
    for s in cfg['searches']:
        args = dict(cfg['common'], addedAfter=added_after, **s['filters'])
        items, st = search(args, run=run, model=cfg.get('model', 'haiku'))
        stats['connector_searches'][s['name']] = dict(found=len(items), pages=st['pages'], capped=st['capped'])
        stats['connector_cost_usd'] = round(stats['connector_cost_usd'] + st['cost_usd'], 4)
        if st['budget']:
            stats['connector_slots_left'] = st['budget'].get('remaining')
        for item in items:
            if not item.get('id') or not item.get('title'):
                continue
            listing.setdefault(item['id'], dict(title=item['title'], company=item.get('company') or '', location=location(item),
                                                age_days=age_days(item, today)))
            found_on.setdefault(item['id'], []).append(s['name'])
    stats['connector_found'] = len(listing)
    return listing, found_on, stats


def scan(seen, db, run=claude_run, page_scan=None, config=None, today=None):
    """Launcher entry (daily_scan.run_nextplay's scanner): connector discovery + job pages, else the public pages."""
    page_scan = page_scan or nextplay_scan.scan
    try:
        listing, found_on, stats = discover(db, run=run, config=config, today=today)
    except Exception as error:   # never lose the day's NextPlay read: fall back to the public listing pages
        result = page_scan(seen)
        result['stats'].update(via='public pages', connector_problem=str(error)[:400])
        return result
    result = page_scan(seen, listing=listing, found_on=found_on, today=today)
    result['stats'].update(stats)
    return result


if __name__ == '__main__':   # read-only check: is the connector usable on this computer?
    events = claude_run('Reply only OK. Do not call any tool.')
    init = next((e for e in events if e.get('subtype') == 'init'), {})
    print({m.get('name'): m.get('status') for m in init.get('mcp_servers') or []}.get('nextplay') or 'missing', '-',
          'ready' if any(m.get('name') == 'nextplay' and m.get('status') == 'connected' for m in init.get('mcp_servers') or []) else SIGN_IN)
