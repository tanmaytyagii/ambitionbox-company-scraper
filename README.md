# AmbitionBox Company Scraper

A small Python scraper that pulls company information from
[ambitionbox.com](https://www.ambitionbox.com/list-of-companies) and writes
it into a single CSV.

## What it does

1. Walks the first 5 pages of the company directory.
2. From each card it grabs the company name and the link to its profile.
3. Visits every profile page and pulls:
   - Overall rating and total review count
   - Industry
   - "About" / description
   - The seven key ratings (Job Security, Skill Development,
     Work-Life Balance, Salary & Benefits, Promotions / Appraisal,
     Company Culture, Work Satisfaction)
   - Any other rated dimensions the page exposes (kept in an `other_ratings`
     column so nothing useful is dropped).
4. Writes the result to `companies.csv`. ~50 rows after 5 pages, give or take.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python scraper.py
```

The CSV lands at `companies.csv`, logs at `logs/scraper.log`.

## Libraries

- `requests` — HTTP, with a `Session` for connection reuse
- `urllib3.util.retry.Retry` — automatic retries on 429/5xx
- `beautifulsoup4` — HTML parsing
- `pandas` — CSV writing + the `drop_duplicates` step

No Selenium / no headless browser — the data is in the server-rendered HTML,
so `requests` is enough.

## Approach

I started by inspecting the listing page in DevTools to find the company card
container, then opened a couple of profile pages (TCS, Infosys, a small
startup) to see what selectors stay stable. The detail page markup is the
trickier part — AmbitionBox has shipped a few different class names for the
rating tiles over the years, so instead of hard-coding one CSS path I:

- Try a handful of selectors in order and use the first match.
- For the key ratings, find every "rating tile" candidate and match its label
  text against a normalised dictionary, so small label changes
  ("Salary & Benefits" vs "Salary and Benefits") don't break the scrape.
- Anything that looks like a rating but doesn't match a known label gets
  stashed in `other_ratings` rather than discarded.

The rest is straightforward: a session with `Retry`, randomised UA + delay,
broad `try/except` around each company so a single bad page doesn't stop the
run, and de-duplication on `profile_url`.

## Things I handled

- **Retries / transient failures** — `urllib3.Retry` with exponential backoff
  on 429 and 5xx, plus a top-level try/except around each profile fetch.
- **Rate limiting** — 1–3s randomised sleep between requests. A constant
  sleep is more obvious to anti-bot systems than a jittered one.
- **Markup drift** — multiple fallback selectors and label-based rating
  parsing instead of positional indexing.
- **Missing fields** — every parser returns `""` or `None` rather than
  raising, so a profile missing an "About" section still produces a row.
- **Duplicates** — listing pages occasionally repeat featured companies;
  `seen_urls` filters those, and `drop_duplicates` is a belt-and-braces
  step before writing.
- **Relative URLs** — `urljoin` so `/overview/tcs` becomes a full URL.

## CSV columns

```
company_name, overall_rating, total_reviews, industry, about,
job_security, skill_development, work_life_balance, salary_and_benefits,
promotions_appraisal, company_culture, work_satisfaction,
other_ratings, profile_url
```

## Notes / known limitations

- AmbitionBox occasionally returns interstitial pages when it suspects
  automation — the retry layer recovers from most of these, but if you run
  the scraper many times in a row from the same IP you'll see more failures.
  A residential proxy would fix that but felt out of scope here.
- I capped at 5 pages per the assignment. Bumping `PAGES_TO_SCRAPE` at the
  top of `scraper.py` is enough to scale up.
