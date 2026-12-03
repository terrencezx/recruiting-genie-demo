import csv
import json
import sqlite3
import sys
import re
import socket
import subprocess
import time
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

from review_queue import connect, ingest, records, review, render
from test_review_queue import item
import os
from workflow import companies, import_watchlist, lease, check_lease, pid_alive, update_company, export_csv, migrate_identity

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
import daily_scan
import run_recruiting


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.folder=Path(self.temp.name)
        self.path=self.folder/'data'/'queue.sqlite3'
        self.path.parent.mkdir()
        self.db=connect(self.path)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_old_database_migrates_with_history_and_backup(self):
        self.db.close()
        legacy=self.path.with_name('legacy.sqlite3')
        # The pre-v2 snapshot is personal data: it lives in the repo's git-ignored archive/ on the user's laptop.
        original=next((ROOT/'archive').glob('pre-v2-*/recruiting-review-queue/review-queue.sqlite3'),None)
        if original is None:self.skipTest('pre-v2 archive snapshot not on this machine')
        source=sqlite3.connect(original.as_uri()+'?mode=ro',uri=True)
        target=sqlite3.connect(legacy);source.backup(target);source.close()
        target.execute("UPDATE jobs SET status='shortlist',notes='keep this' WHERE id=(SELECT id FROM jobs LIMIT 1)")
        target.commit();target.close()
        self.db=connect(legacy)
        self.assertEqual(self.db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        self.assertEqual(len(records(self.db)),41)
        self.assertEqual(self.db.execute('SELECT count(*) FROM sources').fetchone()[0],42)
        saved=next(j for j in records(self.db) if j['status']=='saved')
        self.assertEqual(saved['notes'],'keep this')
        self.assertEqual(self.db.execute('SELECT count(*) FROM review_history').fetchone()[0],3)
        backups=list((self.path.parent/'backups').glob('*.sqlite3'))
        self.assertGreaterEqual(len(backups),1)
        original_backup=next(p for p in backups if '-before-v2-' in p.name and 'identity' not in p.name)
        with closing(sqlite3.connect(original_backup)) as copy:
            self.assertEqual(copy.execute("SELECT count(*) FROM jobs WHERE status='shortlist'").fetchone()[0],1)

    def test_shared_record_official_identity_and_distinct_requisitions(self):
        a=item(employer_url='https://employer.test/jobs/123')
        ingest(self.db,[a]);identifier=records(self.db)[0]['id']
        review(self.db,identifier,'saved','shared note')
        b=item('https://second.test/1',employer_url=a['employer_url'],platform='Official',channel='watchlist')
        ingest(self.db,[b,item('https://employer.test/jobs/124',employer_url='https://employer.test/jobs/124')])
        rows=records(self.db);self.assertEqual(len(rows),2)
        shared=next(r for r in rows if r['id']==identifier)
        self.assertEqual(set(shared['channels']),{'opportunities','watchlist'})
        self.assertEqual(shared['notes'],'shared note')
        self.assertEqual(len(shared['sources']),2)

    def test_greenhouse_regional_hosts_merge_but_different_requisitions_do_not(self):
        ingest(self.db,[item(employer_url='https://job-boards.greenhouse.io/ivyford/jobs/5041141101')])
        ingest(self.db,[item('https://job-boards.eu.greenhouse.io/ivyford/jobs/5041141101',employer_url='https://job-boards.eu.greenhouse.io/ivyford/jobs/5041141101',channel='watchlist')])
        ingest(self.db,[item('https://job-boards.eu.greenhouse.io/ivyford/jobs/4945245101',employer_url='https://job-boards.eu.greenhouse.io/ivyford/jobs/4945245101',channel='watchlist')])
        self.assertEqual(len(records(self.db)),2)
        self.assertEqual(len(records(self.db)[0]['sources']),2)

    def test_existing_regional_duplicate_is_redirected_without_deleting_evidence(self):
        ingest(self.db,[item('https://board.test/old'),item('https://board.test/regional')])
        rows=records(self.db)
        with self.db:
            self.db.execute('DROP TABLE job_redirects')
            self.db.execute('PRAGMA user_version=2')
            for j,url in zip(rows,['https://job-boards.greenhouse.io/ivyford/jobs/123','https://job-boards.eu.greenhouse.io/ivyford/jobs/123']):
                self.db.execute('INSERT INTO official_links VALUES(?,?)',(url,j['id']))
        migrate_identity(self.db,self.path)
        self.assertEqual(len(records(self.db)),1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM jobs').fetchone()[0],2)
        self.assertEqual(len(records(self.db)[0]['sources']),2)
        self.assertEqual(records(self.db)[0]['observation_count'],2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM job_redirects').fetchone()[0],1)

    def test_apply_is_preparation_and_confirmed_submission_is_required(self):
        ingest(self.db,[item()]);identifier=records(self.db)[0]['id']
        review(self.db,identifier,'saved','tailor resume',action='apply')
        j=records(self.db)[0]
        self.assertTrue(j['application_requested']);self.assertFalse(j['applied_at'])
        with self.assertRaises(ValueError):review(self.db,identifier,'applied','')
        with self.assertRaises(ValueError):review(self.db,identifier,'saved','',applied_at='2026-11-25')
        review(self.db,identifier,'applied','confirmed by user',confirmed_submission=True,resume_version='SO-v1')
        self.assertTrue(records(self.db)[0]['applied_at'])
        self.db.close();self.db=connect(self.path)
        j=records(self.db)[0];self.assertEqual(j['status'],'applied');self.assertEqual(j['resume_version'],'SO-v1')
        review(self.db,identifier,'skipped','reason kept',skip_reason='scope',action='skip')
        j=records(self.db)[0];self.assertEqual(j['skip_reason'],'scope');self.assertEqual(len(j['history']),3)

    def test_networking_without_job_and_append_only_notes(self):
        ident=update_company(self.db,dict(name='Warm lead',outreach_active=True,note='First email pasted by the user'))
        update_company(self.db,dict(id=ident,outreach_status='Replied',note='Reply pasted later'))
        self.db.close();self.db=connect(self.path)
        c=companies(self.db)[0];self.assertEqual(len(c['notes_log']),2)
        self.assertEqual(c['outreach_status'],'Replied');self.assertEqual(records(self.db),[])
        ingest(self.db,[item(company='Warm lead')]);j=records(self.db)[0]
        review(self.db,j['id'],'new','',action='network')
        self.assertTrue(records(self.db)[0]['networking'])
        self.assertEqual(records(self.db)[0]['status'],'new')

    def test_company_watchlist_import_is_once_and_does_not_reset_edits(self):
        path=self.folder/'watch.csv';path.write_text('company,ats,slug,careers_url\nExample,ashby,example,https://example.test/careers\n')
        self.assertEqual(import_watchlist(self.db,path),1)
        c=companies(self.db)[0];update_company(self.db,dict(id=c['id'],active=False,note='paused'))
        self.assertEqual(import_watchlist(self.db,path),0)
        self.assertFalse(companies(self.db)[0]['active'])

    def test_new_monitoring_requires_explicit_user_approval(self):
        with self.assertRaises(ValueError):
            update_company(self.db,dict(name='Suggested',active=True))
        self.assertEqual(companies(self.db),[])
        ident=update_company(self.db,dict(name='Suggested',active=False))
        with self.assertRaises(ValueError):update_company(self.db,dict(id=ident,active=True))
        update_company(self.db,dict(id=ident,active=True),allow_watchlist_change=True,approval_evidence='The user approved this company')
        c=companies(self.db)[0]
        self.assertTrue(c['active']);self.assertEqual(c['watchlist_approval']['by'],'the user')
        update_company(self.db,dict(id=ident,active=False),allow_watchlist_change=True,approval_evidence='The user explicitly paused this company')
        with self.assertRaises(ValueError):update_company(self.db,dict(id=ident,active=True))

    def test_csv_suggestions_are_not_automatically_monitored(self):
        path=self.folder/'watch.csv'
        path.write_text('company,ats,slug,careers_url,source\nOriginal,ashby,original,https://original.test,Tracker: Companies to watch\nSuggestion,ashby,extra,https://extra.test,Test run shortlist\n')
        import_watchlist(self.db,path,approved_names=['Original'])
        by_name={c['name']:c for c in companies(self.db)}
        self.assertTrue(by_name['Original']['active'])
        self.assertFalse(by_name['Suggestion']['active'])
        self.assertEqual(by_name['Suggestion']['watchlist_review_status'],'awaiting_approval')

    def test_funding_import_cannot_activate_unapproved_monitoring(self):
        evidence=self.folder/'issue.md';evidence.write_text('Funding signal, not a watchlist decision')
        with self.assertRaises(ValueError):
            daily_scan.complete_source(self.db,'2026-11-25','strictlyvc',evidence,[],dict(id='new-issue',published_at='2026-11-25'),[dict(name='Suggestion',active=True)])
        self.assertEqual(companies(self.db),[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM processed_issues').fetchone()[0],0)

    def test_funding_import_cannot_remove_an_approved_company(self):
        self.add_feed_company('Approved','approved')
        evidence=self.folder/'issue.md';evidence.write_text('Funding discovery must not change user membership')
        with self.assertRaises(ValueError):
            daily_scan.complete_source(self.db,'2026-11-25','strictlyvc',evidence,[],dict(id='existing-company-issue',published_at='2026-11-25'),[dict(name='Approved',active=False)])
        self.assertTrue(companies(self.db)[0]['active'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM processed_issues').fetchone()[0],0)

    def test_official_button_deduplicates_regional_hosts_and_retains_sources(self):
        official='https://job-boards.greenhouse.io/ivyford/jobs/5041141101'
        ingest(self.db,[item('https://hiringcafe.test/ivyford',platform='HiringCafe',employer_url=official),
                        item('https://job-boards.eu.greenhouse.io/ivyford/jobs/5041141101',platform='Official careers: greenhouse',employer_url=official,channel='watchlist'),
                        item('https://simplify.test/ivyford',platform='Simplify',employer_url=official)])
        row=records(self.db)[0]
        self.assertEqual(len(row['sources']),3)
        self.assertEqual([s['label'] for s in row['display_links']],['Official application','HiringCafe','Simplify'])
        self.assertEqual(row['display_links'][0]['url'],official)

    def test_one_entry_point_scans_then_opens_review_under_same_lease(self):
        events=[]
        def scanner(db,day):
            events.append('scan');self.assertEqual(day,'2026-11-25')
            ingest(db,[item()]);return dict(created=1)
        def reporter(db,day,result):
            events.append('report');return self.folder/'report.md'
        def server(db,port,open_browser,demo):
            events.append('review')
            self.assertTrue(self.path.with_suffix('.sqlite3.lock').exists())
            self.assertEqual(len(records(db)),1);self.assertEqual(port,8769)
            self.assertFalse(open_browser)
        run_recruiting.launch(self.path,day='2026-11-25',port=8769,open_browser=False,scanner=scanner,reporter=reporter,server=server)
        self.assertEqual(events,['scan','report','review'])
        self.assertFalse(self.path.with_suffix('.sqlite3.lock').exists())

    def test_paused_company_is_not_refetched_or_counted_as_due(self):
        ident=self.add_feed_company('Paused','paused')
        daily_scan.run(self.db,'2026-11-25',lambda _:dict(jobs=[]))
        update_company(self.db,dict(id=ident,active=False),allow_watchlist_change=True,approval_evidence='The user explicitly paused this company')
        def unexpected(_):raise AssertionError('Must not fetch a paused company')
        result=daily_scan.run(self.db,'2026-11-25',unexpected)
        self.assertEqual(result['feeds_checked'],0)
        self.assertEqual(self.db.execute('SELECT status FROM scan_steps WHERE source=?',('company:'+ident,)).fetchone()[0],'inactive')

    def test_database_lease_and_conflicting_copies(self):
        with lease(self.path):
            with self.assertRaises(ValueError):
                with lease(self.path):pass
        self.assertFalse(self.path.with_suffix('.sqlite3.lock').exists())
        self.path.with_name('queue-other-device.sqlite3').touch()
        with self.assertRaises(ValueError):
            with lease(self.path):pass

    def dead_pid(self):
        p=subprocess.Popen([sys.executable,'-c','pass']);p.wait()
        self.assertFalse(pid_alive(p.pid))
        return p.pid

    def write_lock(self,content):
        lock=self.path.with_suffix('.sqlite3.lock')
        lock.write_text(content if isinstance(content,str) else json.dumps(content),encoding='utf-8')
        return lock

    def test_pid_alive_is_conservative(self):
        self.assertTrue(pid_alive(os.getpid()))
        for bad in (None,'123',0,-5,True):self.assertTrue(pid_alive(bad))

    def test_stale_lock_on_this_host_with_dead_pid_is_recovered(self):
        lock=self.write_lock(dict(host=socket.gethostname(),pid=self.dead_pid(),started_at='2026-11-25T00:00:00+00:00'))
        with patch('builtins.print') as shown:
            with lease(self.path):
                self.assertEqual(json.loads(lock.read_text(encoding='utf-8'))['pid'],os.getpid())
        self.assertIn('Recovered stale database lock',shown.call_args[0][0])
        self.assertFalse(lock.exists())
        self.assertEqual(list(self.folder.glob('*.stale-*')),[])

    def test_live_remote_or_unreadable_locks_are_never_cleared(self):
        cases={
            'live process on this host':dict(host=socket.gethostname(),pid=os.getpid(),started_at='x'),
            'other device, dead-looking pid':dict(host='Other-Desktop',pid=self.dead_pid(),started_at='x'),
            'unreadable':'{not json',
            'missing pid':dict(host=socket.gethostname(),started_at='x'),
        }
        for name,content in cases.items():
            with self.subTest(name):
                lock=self.write_lock(content);before=lock.read_text(encoding='utf-8')
                with self.assertRaisesRegex(ValueError,'already in use'):
                    with lease(self.path):pass
                self.assertEqual(lock.read_text(encoding='utf-8'),before)
                lock.unlink()

    def test_onedrive_lock_conflict_copy_blocks_start(self):
        # OneDrive renames the losing device's lock to `<db>.sqlite3-<HOST>.lock` (seen 2026-11-25).
        copy=self.path.with_name('queue.sqlite3-T-Laptop.lock')
        copy.write_text(json.dumps(dict(host='T-Laptop',pid=1,started_at='x')),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'lock conflict'):
            with lease(self.path):pass
        self.assertTrue(copy.exists())
        self.assertFalse(self.path.with_suffix('.sqlite3.lock').exists())

    def test_release_keeps_a_lock_that_now_belongs_to_another_device(self):
        lock=self.path.with_suffix('.sqlite3.lock')
        other=json.dumps(dict(host='Other-Desktop',pid=11904,started_at='x'))
        with lease(self.path):
            lock.write_text(other,encoding='utf-8')  # what OneDrive does when the other device's lock wins
        self.assertEqual(lock.read_text(encoding='utf-8'),other)

    def test_check_lease_requires_own_lock_and_no_conflicts(self):
        lock=self.path.with_suffix('.sqlite3.lock')
        with self.assertRaisesRegex(ValueError,'no longer holds'):
            check_lease(self.path)
        with lease(self.path):
            check_lease(self.path)
            copy=self.path.with_name('queue.sqlite3-Other-Desktop.lock');copy.write_text('{}',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'lock conflict'):
                check_lease(self.path)
            copy.unlink()
            self.path.with_name('queue-Other-Desktop.sqlite3').touch()
            with self.assertRaisesRegex(ValueError,'database conflicts'):
                check_lease(self.path)
            self.path.with_name('queue-Other-Desktop.sqlite3').unlink()
            mine=lock.read_text(encoding='utf-8')
            lock.write_text(json.dumps(dict(host='Other-Desktop',pid=11904,started_at='x')),encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'no longer holds'):
                check_lease(self.path)
            lock.write_text(mine,encoding='utf-8')
            check_lease(self.path)

    def add_feed_company(self,name,slug):
        return update_company(self.db,dict(name=name,active=True,provider='ashby',slug=slug,outreach_active=False),allow_watchlist_change=True,approval_evidence='Explicit test-fixture approval')

    def test_scan_retries_failure_and_preserves_decisions_and_unchanged_observations(self):
        self.add_feed_company('Example','example');self.add_feed_company('Fail once','bad')
        payload={'jobs':[{'id':'req1','title':'Forward Deployed Solutions Engineer','location':'New York, NY','jobUrl':'https://official.test/req1','descriptionPlain':'Coding needs human review.','employmentType':'FullTime'}]}
        calls=[]
        def first(url):
            calls.append(url)
            if '/bad' in url:raise OSError('offline')
            return payload
        result=daily_scan.run(self.db,'2026-11-25',first)
        self.assertEqual(result['created'],1);self.assertEqual(result['failed'],1)
        j=records(self.db)[0];review(self.db,j['id'],'saved','keep this')
        calls.clear()
        daily_scan.run(self.db,'2026-11-25',lambda url:(calls.append(url) or {'jobs':[]}))
        self.assertEqual(len(calls),1)
        self.assertIn('/bad',calls[0])
        count=self.db.execute('SELECT count(*) FROM observations').fetchone()[0]
        daily_scan.run(self.db,'2026-11-26',lambda url:payload if '/example' in url else {'jobs':[]})
        self.assertEqual(self.db.execute('SELECT count(*) FROM observations').fetchone()[0],count)
        self.assertEqual(records(self.db)[0]['notes'],'keep this')
        self.assertEqual(self.db.execute("SELECT status FROM scan_runs WHERE day='2026-11-25'").fetchone()[0],'partial')

    def test_feed_ingest_and_checkpoint_rollback_together(self):
        self.add_feed_company('Example','example')
        payload={'jobs':[{'title':'Strategy Operations','location':'New York','jobUrl':'https://official.test/job'}]}
        original=daily_scan.checkpoint
        def broken(db,day,source,status,detail):
            if status=='complete':raise ValueError('simulated interruption at commit')
            return original(db,day,source,status,detail)
        with patch.object(daily_scan,'checkpoint',broken):daily_scan.run(self.db,'2026-11-25',lambda _:payload)
        self.assertEqual(records(self.db),[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM feed_postings').fetchone()[0],0)
        self.assertEqual(daily_scan.run(self.db,'2026-11-25',lambda _:payload)['created'],1)

    def test_newsletter_issue_dedup_and_invalid_observation_does_not_complete(self):
        evidence=self.folder/'evidence.md';evidence.write_text('Latest issue reviewed from its public page.')
        issue={'id':'https://newsletter.test/issue-1','published_at':'2026-11-25'}
        result=daily_scan.complete_source(self.db,'2026-11-25','ali-rohde',evidence,[item()],issue)
        self.assertEqual(result['created'],1)
        self.assertTrue(daily_scan.complete_source(self.db,'2026-11-26','ali-rohde',evidence,[],issue)['already_processed'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM processed_issues').fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT status FROM scan_runs WHERE day='2026-11-25'").fetchone()[0],'partial')
        with self.assertRaises(ValueError):daily_scan.complete_source(self.db,'2026-11-25','hiringcafe-semantic',evidence,[item(source_url='javascript:bad')])
        self.assertNotEqual(self.db.execute("SELECT status FROM scan_steps WHERE day='2026-11-25' AND source='hiringcafe-semantic'").fetchone()[0],'complete')

    def test_funding_companies_issue_and_notes_commit_once_together(self):
        evidence=self.folder/'funding.md';evidence.write_text('Funding extracted from the latest issue; hiring unknown.')
        issue={'id':'funding-1','published_at':'2026-11-25'}
        companies_in=[dict(name='Funded company',outreach_active=True,active=False,note='AI suggestion, not a user conversation.')]
        daily_scan.complete_source(self.db,'2026-11-25','strictlyvc',evidence,[],issue,companies_in)
        daily_scan.complete_source(self.db,'2026-11-25','strictlyvc',evidence,[],issue,companies_in)
        c=companies(self.db)[0];self.assertEqual(len(c['notes_log']),1);self.assertFalse(c['active'])
        invalid=companies_in+[dict(name='Bad',outreach_status='Invalid')]
        with self.assertRaises(ValueError):daily_scan.complete_source(self.db,'2026-11-25','strictlyvc',evidence,[],dict(id='funding-2',published_at='2026-11-25'),invalid)
        self.assertEqual(self.db.execute('SELECT count(*) FROM processed_issues').fetchone()[0],1)
        self.assertEqual(len(companies(self.db)[0]['notes_log']),1)

    def test_csv_snapshot_preserves_records_and_escapes_formulas(self):
        ingest(self.db,[item(company='=HYPERLINK("https://bad")')])
        folder=self.folder/'export';result=export_csv(self.db,folder)
        self.assertEqual(result['Jobs'],1)
        with (folder/'Jobs.csv').open(encoding='utf-8-sig',newline='') as f:row=next(csv.DictReader(f))
        self.assertTrue(row['Company'].startswith("'="))
        with self.assertRaises(ValueError):export_csv(self.db,folder)
        self.assertEqual(len(records(self.db)),1)

    def test_unknown_ratings_no_invented_score_and_safe_three_tabs(self):
        ingest(self.db,[item(company='</script><script>alert(1)</script>')])
        row=records(self.db)[0];self.assertIsNone(row['assessed_fit'])
        output=render([row])
        self.assertEqual(output.count('role="tab"'),3)
        self.assertNotIn('</script><script>alert(1)',output)
        self.assertIn('Networking &amp; Outreach',output)
        ingest(self.db,[item('https://second.test/marker',evidence='Literal /*DASHBOARD*/ stays data')])
        self.assertIn('Literal /*DASHBOARD*/ stays data',render(records(self.db)))

    def test_http_origin_token_and_persistent_review(self):
        ingest(self.db,[item()]);identifier=records(self.db)[0]['id']
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        process=subprocess.Popen([sys.executable,'-B',str(ROOT/'recruiting-review-queue'/'review_queue.py'),'--db',str(self.path),'--serve','--port',str(port)],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        url=f'http://127.0.0.1:{port}'
        try:
            html=None
            for _ in range(100):
                if process.poll() is not None:
                    self.fail(process.communicate()[1].decode(errors='replace'))
                try:
                    with urlopen(url,timeout=1) as response:html=response.read().decode()
                    break
                except (URLError,ConnectionError):time.sleep(.05)
            self.assertIsNotNone(html)
            bootstrap=json.loads(re.search(r'window.QUEUE=(.*?);\n',html).group(1))
            payload=json.dumps(dict(id=identifier,status='saved',notes='HTTP persisted')).encode()
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url+'/review',data=payload,headers={'Origin':'https://other.test','Content-Type':'application/json'}))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url+'/review',data=payload,headers={'Origin':url,'X-Queue-Token':'wrong','Content-Type':'application/json'}))
            self.assertEqual(error.exception.code,403)
            error.exception.close()
            with urlopen(Request(url+'/review',data=payload,headers={'Origin':url,'X-Queue-Token':bootstrap['token'],'Content-Type':'application/json'})) as response:
                result=json.load(response)
            self.assertEqual(result['jobs'][0]['status'],'saved')
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url+'/review',data=json.dumps(dict(id=identifier,status='applied',notes='not submitted')).encode(),headers={'Origin':url,'X-Queue-Token':bootstrap['token'],'Content-Type':'application/json'}))
            self.assertEqual(error.exception.code,400)
            error.exception.close()
            # A second device that slipped past the lock is caught before any save.
            copy=self.path.with_name('queue.sqlite3-Other-Desktop.lock');copy.write_text('{}',encoding='utf-8')
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url+'/review',data=json.dumps(dict(id=identifier,status='rejected',notes='must not save')).encode(),headers={'Origin':url,'X-Queue-Token':bootstrap['token'],'Content-Type':'application/json'}))
            self.assertEqual(error.exception.code,400)
            self.assertIn('lock conflict',json.load(error.exception)['error'])
            error.exception.close()
        finally:
            process.terminate();process.communicate(timeout=10)
        self.db.close();self.db=connect(self.path)
        self.assertEqual(records(self.db)[0]['notes'],'HTTP persisted')
        self.assertEqual(records(self.db)[0]['status'],'saved')


if __name__=='__main__':unittest.main()
