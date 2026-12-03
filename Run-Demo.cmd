@echo off
rem Recruiting Genie demo: builds a fresh sample database (fictional jobs) and opens the dashboard.
rem Needs Python 3.10+ (standard library only). Stop with Ctrl+C.
cd /d "%~dp0"
py -3 -B sample-data\build_demo_db.py || goto :error
py -3 -B recruiting-review-queue\review_queue.py --db sample-data\data\review-queue.sqlite3 --serve --demo --open-browser
goto :eof
:error
echo Could not build the demo database.
pause
