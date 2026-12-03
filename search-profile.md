# Search profile: what every job source looks for

One place to check that all sources search the same way. This is the sample version shipped with the demo; in real use the user owns these settings.

## Shared settings (all sources)

| Setting | Value | Notes |
|---|---|---|
| **Roles** | Strategy & operations / BizOps; forward-deployed and solutions roles; Chief of Staff; product (PM, product strategy/ops); GTM, pricing, monetization; BD & partnerships; strategic finance / corp dev | Technical-sounding titles are kept: the AI screen reads the JD for real coding needs |
| **Employment types** | Full-time, part-time, contract, internship | Part-time and contract roles go to a "clarify hours" lane |
| **Location** | Whole US + remote; preferred cities score higher | Preference is a scoring factor, not a filter. Non-US roles are left out |
| **Posting date** | Past 7 days, for every source | Older postings rarely get a résumé read. Unknown post dates stay in |
| **Salary / sponsorship / seniority** | Not filters, scoring factors only | Unknown stays unknown |

## Sources

| Source | How it's searched |
|---|---|
| Company job feeds | Public Greenhouse / Ashby / Lever feeds of the approved watchlist companies (`watchlist/watchlist.csv`) |
| HiringCafe | Official MCP connector (`hiringcafe.py`, searches in `watchlist/hiringcafe-searches.json`). The connector returns ≤25 results per call and has no OR, so each phrase is its own call and capped calls are split by industry → workplace → seniority. An AI card check (cheap model, title + employer + place) decides which full job pages are worth reading |
| NextPlay | Public role and city pages (`nextplay_scan.py`), read politely (1.5 s apart, stops on HTTP 429) |
| Newsletters | Public Substack feeds of job newsletters (`newsletters.py`): roles parsed from each new issue, then matched against the official job page |

## Funnel

title / card check → US only → posted ≤ 7 days → not already known → not a duplicate of another source → full job page read → AI quick screen → AI full read against the rubric → dashboard.

AI tokens are spent only on jobs that survive the cheap steps.
