"""One manual entry point: approved company feeds + NextPlay public pages, then the local review dashboard.

Code runs from this repo; data (DB, backups, runs) lives in the synced OneDrive data folder, so either device
continues where the other left off. Before using the real database the launcher makes sure this repo is on a
clean `main` and pulls the latest merged code from GitHub.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'recruiting-review-queue'))
from review_queue import connect, serve
from workflow import lease, backup, import_watchlist, default_db, LOCAL_ARCHIVE, apply_company_aliases, setup_missing_feeds
from daily_scan import scan_all, report, eastern_day
import progress


def screen_all(db, day):
    import screening
    return screening.run(db, day)


def launch(db_path, *, day=None, port=8765, open_browser=True, scan=True, review=True,
           demo=False, scanner=scan_all, reporter=report, server=serve, overflow=None, screener=screen_all,
           show_progress=None, archiver=None):
    db_path=Path(db_path)
    if demo and db_path.resolve()==production_db():
        raise ValueError('Demo mode requires a separate database copy')
    with lease(db_path):
        db=connect(db_path)
        try:
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                raise ValueError('Database integrity check failed')
            backup(db,db_path,'before-daily-review',overflow=overflow)
            import_watchlist(db,ROOT/'watchlist'/'watchlist.csv')
            aliases=apply_company_aliases(db)   # company name variants (watchlist/company-aliases.json), after the backup
            if aliases['company_aliases_merged'] or aliases['company_aliases_skipped']:
                print('Company names merged:',json.dumps(aliases),flush=True)
            if scan:   # monitored companies without a feed or a HiringCafe search get one (network: job feed checks)
                try:
                    added=setup_missing_feeds(db)
                    if added:print('Watchlist companies set up for checking:',', '.join(added),flush=True)
                except Exception as e:print('Watchlist feed setup skipped:',str(e)[:200],flush=True)
            if scan:
                day=day or eastern_day()
                if show_progress is None:show_progress=sys.stdout.isatty()
                if archiver is None:
                    import archive;archiver=archive.sweep
                if show_progress:progress.start(screening=bool(screener))
                try:
                    result=scanner(db,day)
                    progress.say('Scan: '+json.dumps(result))
                    if screener:
                        progress.say('AI screening of new jobs (your Claude account; this can take a while)...')
                        try:
                            result.update(screener(db,day))
                        except Exception as e:  # screening must never block the dashboard
                            result.update(screening=f'failed: {str(e)[:200]}')
                        progress.say('Screening: '+json.dumps({k:v for k,v in result.items() if k.startswith('screening')}))
                    try:   # active vs archived jobs (archive.py); never blocks the dashboard
                        result.update(archiver(db,day))
                    except Exception as e:
                        result.update(archive=f'failed: {str(e)[:200]}')
                    progress.say('Archive: '+json.dumps({k:v for k,v in result.items() if k.startswith('archive')}))
                finally:
                    progress.stop('Scan finished.')
                output=reporter(db,day,result)
                print('Run report:',output,flush=True)
                print('Newsletters may still be outstanding (see the dashboard). Nothing was applied for or sent.',flush=True)
            if review:
                server(db,port,open_browser,demo)
        finally:
            db.close()


def production_db():
    try:
        return default_db().resolve()
    except ValueError:
        return None


def git(*args, timeout=30):
    return subprocess.run(['git','-C',str(ROOT),*args],capture_output=True,text=True,timeout=timeout)


def release_code(pull=True):
    """Refuse to run production on unmerged code; fast-forward main from GitHub when possible.
    Returns True when new code was pulled (the caller restarts so the new code is what runs)."""
    try:
        branch=git('rev-parse','--abbrev-ref','HEAD').stdout.strip()
    except (OSError,subprocess.SubprocessError):
        print('Note: git not available; running the code as it is.',flush=True);return False
    if branch!='main':
        raise ValueError(f'This code folder is on branch "{branch}", not main. Unmerged code must not touch the real database. '
                         f'Merge the PR, or run "git switch main" in {ROOT}.')
    if git('status','--porcelain','--untracked-files=no').stdout.strip():
        raise ValueError(f'Uncommitted code changes in {ROOT}. Commit them through a PR first.')
    if not pull:return False
    before=git('rev-parse','HEAD').stdout.strip()
    try:
        result=git('pull','--ff-only','--quiet','origin','main')
    except subprocess.TimeoutExpired:
        result=None
    if not result or result.returncode:
        print('Note: could not get the latest code from GitHub (offline?); running the current version.',flush=True)
        return False
    after=git('rev-parse','HEAD').stdout.strip()
    if after!=before:
        print(f'Updated code to the latest merged version ({after[:7]}).',flush=True)
    return after!=before


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,help='Database (default: the OneDrive data folder)')
    p.add_argument('--date')
    p.add_argument('--port',type=int,default=8765)
    p.add_argument('--no-browser',action='store_true')
    p.add_argument('--demo',action='store_true')
    p.add_argument('--no-pull',action='store_true',help='Skip getting the latest code from GitHub')
    p.add_argument('--no-screen',action='store_true',help='Skip the AI screening step after the scan')
    mode=p.add_mutually_exclusive_group()
    mode.add_argument('--scan-only',action='store_true')
    mode.add_argument('--review-only',action='store_true')
    a=p.parse_args()
    try:
        db=a.db or default_db()
        if not a.demo:
            if release_code(pull=not a.no_pull):
                # Run the freshly pulled code in a new process (Ctrl+C reaches it through the same console).
                child=subprocess.Popen([sys.executable,'-B',str(Path(__file__).resolve()),*sys.argv[1:],'--no-pull'])
                while True:
                    try:
                        return child.wait()
                    except KeyboardInterrupt:
                        continue
            if not db.exists():
                raise ValueError(f'Database not found: {db}. Is OneDrive synced on this device?')
        if a.no_screen:os.environ['RECRUITING_NO_SCREEN']='1'   # also turns off the HiringCafe card check
        launch(db,day=a.date,port=a.port,open_browser=not a.no_browser,
               scan=not a.review_only,review=not a.scan_only,demo=a.demo,
               overflow=None if a.demo else LOCAL_ARCHIVE/'db-backups',screener=None if a.no_screen else screen_all)
    except (ValueError,OSError) as error:
        print('Could not start recruiting workflow: '+str(error),file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':sys.exit(main())
