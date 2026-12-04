# Recruiting Genie

**An AI recruiting agent I designed and run for my own job search.** Every morning it pulls new postings straight from the career sites of the companies on my watchlist, plus job boards and job newsletters, has Claude read and score each one against my profile and a weighted rubric, and hands me a short, ranked review queue in a local dashboard. It never applies or messages anyone: every decision stays with me.

It replaced about **3 hours a day** of checking job sites by hand.

![Dashboard with today's shortlist (sample data)](docs/dashboard.png)

> **This is a public demo snapshot.** The code is the real tool. The candidate profile, search settings, watchlist and every job and company in the sample data are fictional; my own profile, targets and data stay private.

## The problem

Searching for post-MBA roles means watching thousands of new postings a week across several boards, most of them irrelevant. Keyword alerts are either too narrow (good roles missed) or too broad (hours of skimming). And what actually matters, such as real scope, seniority, sponsorship wording or a hidden must-have, is buried in the job description.

## What it is

A one-stop job search engine. Each morning a local dashboard shortlists the **60 best-matched roles plus every relevant role at my watchlist companies**, and shows what I need to decide on each: location, visa sponsorship, salary, and the case for and against. It also keeps track of every role I act on (applied, interviewing, rejected) and every conversation and networking outreach with each company, so the record can be analysed later to sharpen the strategy.

## Impact

In the first 10 days of use:

| | |
|---|---|
| **Time saved** | **~3 hours a day** of checking job sites by hand |
| **Scanned** | ~32,000 job-board search results over five morning runs, plus watchlist career sites and newsletters |
| **Tracked** | ~4,600 unique postings, de-duplicated across sources |
| **Read by AI** | ~4,200 quick screens and ~1,900 full job-description reads, each rating backed by quoted evidence |
| **Shortlisted** | The top 60 plus every eligible watchlist role each day: about 200 distinct roles in the first four daily shortlists |

## What it does

| | |
|---|---|
| **Finds** | **Watchlist companies, straight from their career sites** (Greenhouse, Ashby, Lever and Workday job feeds; companies on their own sites are covered through HiringCafe searches by company name); **job boards**: HiringCafe and NextPlay through their official connectors (NextPlay's public pages as a fallback); **newsletters**: AI Operators and Ali Rohde Jobs, read from their Substack feeds |
| **Stays timely** | Only US / remote roles posted in the last 7 days, so every role is still early enough for an application to get read. The window is one setting (`max_posted_days`) |
| **Screens** | A cheap AI pass sorts thousands of search cards on title, employer and place; a quick screen drops clear misfits; a stronger model reads the full job description and rates it on 7 weighted criteria with quoted evidence |
| **Ranks** | A fixed daily shortlist: every eligible role at watchlist companies, plus the top 60 of the rest, best fit first |
| **Tracks** | Applied / saved / skipped with reasons, application dates, networking notes per company, and a daily / weekly / monthly progress card |
| **Learns** | Skip reasons become proposed screening rules, which take effect only after I approve them |

## Results: a sample week of daily use

| | |
|---|---|
| New postings per morning | 510–910 |
| Search cards sorted by the AI card check per run | 3,500–7,000, for $0.11–0.24 |
| Quick screens / full AI reads per run | 465–800 / 350 |
| AI cost per run | $5–15 at API list prices, covered by a Yale Claude Enterprise plan |
| Daily shortlist | The top 60 roles, plus every eligible role at a watchlist company |
| Morning run | 60–120 minutes, unattended |

## How it works

```mermaid
flowchart LR
    A[Watchlist career sites<br>Greenhouse / Ashby / Lever / Workday] --> D
    B[HiringCafe<br>official connector] --> C[AI card check<br>title + employer + place]
    C --> D
    N[NextPlay<br>official connector] --> D
    L[Newsletters<br>AI Operators, Ali Rohde Jobs] --> D
    D[Filters: US / remote,<br>posted within 7 days,<br>de-duplication] --> E[AI quick screen<br>drops clear misfits]
    E --> F[AI full read<br>7 weighted criteria,<br>quoted evidence]
    F --> G[(SQLite)]
    G --> H[Local dashboard<br>daily shortlist]
    H -- my decisions and<br>skip reasons --> G
```

Each step is cheaper than the next, so AI tokens are spent only on jobs that survive the cheap filters.

## Design decisions

- **The person decides, the agent prepares.** No auto-apply, no messages, no scheduled runs. Watchlist changes, scoring weights and screening rules all need my explicit approval, and the code enforces it.
- **Unknown stays unknown.** A rating with no evidence is null, not a guess. Fit is computed only over the criteria that have evidence, and the dashboard shows that coverage, so a sparse posting is neither punished nor flattered.
- **Cheap filters first.** The HiringCafe connector returns at most 25 results per call and has no OR, so searches are split by phrase, industry, workplace and seniority within a call budget, and a low-cost model sorts cards before any full page is read.
- **A fixed daily batch, not an endless feed.** The day's shortlist is locked on first load, so clearing a job doesn't pull in a replacement and the list actually ends.
- **Sponsorship wording is flagged, not scored.** An explicit "no sponsorship" or "must be authorized to work in the US" sentence is shown on the card in the employer's own words and sorts the role last, without changing its ratings.
- **Local-first and private.** Python standard library only, one SQLite file in a synced folder, a localhost dashboard. Personal data never goes to git; this public repo is produced by an export script with a privacy check that blocks publishing on any personal detail.

## How it was built

I own the product: the requirements, the scoring rubric, the screening rules and every trade-off. The code was written by AI coding agents (ChatGPT Codex for the first version, then Claude Code), working through branches and pull requests that I review and merge. The private repository had about 50 merged pull requests in its first eight days, each logged with the decision behind it.

- ~10,000 lines of Python and JavaScript, including 212 automated tests
- Python 3.10+ standard library, SQLite, plain HTML/JS; AI screening through headless Claude Code

## Try the demo

Needs Python 3.10+ on Windows (standard library only, no installs). Double-click:

```
Run-Demo.cmd
```

It builds a fresh sample database of fictional jobs, dated relative to today, and opens the dashboard at http://127.0.0.1:8765/. Stop it with Ctrl+C. The scanners and AI screening need real accounts and don't run in the demo.

Run the tests:

```
py -3 -B -m unittest discover -s recruiting-review-queue
```

## Where things are

| Path | What |
|---|---|
| `run_recruiting.py` | Entry point: scan → AI screening → dashboard |
| `daily_scan.py`, `workday.py`, `hiringcafe.py`, `nextplay_connector.py`, `nextplay_scan.py`, `newsletters.py` | Sources |
| `screening.py` | AI card check, quick screen and full read (prompts included) |
| `archive.py` | Keeps the working list short; archived jobs stay searchable |
| `recruiting-review-queue/` | Database, scoring, local server, dashboard and tests |
| `scoring-rubric.md`, `search-profile.md` | The sample rubric and search settings |
| `sample-data/` | Fictional candidate profile and jobs for the demo |
