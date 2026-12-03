# Scoring rubric

The AI full read rates every job against the candidate profile (`sample-data/personal/candidate-profile.md` in this demo) on seven criteria. This file is the sample version; in real use the user owns the rubric and nothing changes it without their approval.

| Criterion | Weight | Evidence anchors |
|---|---:|---|
| Career alignment / trajectory | 30 | 5: target responsibilities and growth; 3: adjacent path; 1: weak connection; 0: off-track |
| Qualifications / transferable skills | 25 | 5: strong evidence of the required capabilities; 3: core strengths plus gaps; 1: several large gaps; 0: a confirmed must-have is missing |
| Company quality / stability | 20 | Judged on real financial and operating evidence, not stage alone. No evidence = null |
| Visa feasibility | 10 | Role-relevant sponsorship history is favourable. No evidence = null; never inferred from company size |
| Scope / ownership | 5 | 5: owns outcomes and stakeholders; 0: purely administrative |
| Compensation | 5 | Judged on disclosed pay in context; undisclosed = null |
| Geography / flexibility | 5 | Preferred cities and remote-US score higher |

Each rating is 0–5 (halves allowed) or **null when unknown**: unknown never becomes a guess.

- Points = sum(rating / 5 × weight); assessed weight = sum of the weights with known ratings.
- **Assessed fit = points / assessed weight × 100**, shown with its coverage, so a job with missing facts isn't punished or flattered.

| Assessed fit | Classification |
|---|---|
| 85–100 | Strong match |
| 70–<85 | Good match |
| 55–<70 | Stretch opportunity |
| <55 | Deprioritize (archived from the working list, still searchable) |

Rules the screen follows:

- Technical-sounding titles are not a reason to drop a job: the AI reads the actual requirements.
- An explicit "no sponsorship" or "must be authorized to work in the US" sentence is flagged on the card with the employer's own words, and the job sorts last. Its ratings don't change.
- Scores guide the order of review. They never apply, skip or message anyone automatically.
