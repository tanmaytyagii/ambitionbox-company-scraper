"""
AmbitionBox company scraper.

Pulls the first 5 listing pages from ambitionbox.com/list-of-companies,
follows each company link, and collects ratings + descriptive fields
into a single CSV.

Run:  python scraper.py
"""

import csv
import logging
import os
import random
import re
import time
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://www.ambitionbox.com"
LIST_URL = "https://www.ambitionbox.com/list-of-companies?page={page}"
PAGES_TO_SCRAPE = 5

OUTPUT_CSV = "companies.csv"
LOG_FILE = "logs/scraper.log"

# Rotating a couple of UAs — single static UA gets flagged fairly quickly on AB.
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
]


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

def setup_logging():
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


def build_session() -> requests.Session:
    """Session with sane retries for the flaky requests."""
    session = requests.Session()

    retry = Retry(
        total=4,
        backoff_factor=1.5,           # 1.5s, 3s, 6s, 12s
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    })
    return session


def fetch(session: requests.Session, url: str) -> BeautifulSoup | None:
    """GET a page and return parsed soup, or None on failure."""
    headers = {"User-Agent": random.choice(USER_AGENTS)}
    try:
        resp = session.get(url, headers=headers, timeout=20)
    except requests.RequestException as e:
        logging.warning("request failed for %s -- %s", url, e)
        return None

    if resp.status_code != 200:
        logging.warning("non-200 (%s) for %s", resp.status_code, url)
        return None

    return BeautifulSoup(resp.text, "html.parser")


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------

def clean_text(value) -> str:
    """Collapse whitespace and strip. Returns '' for None."""
    if value is None:
        return ""
    if hasattr(value, "get_text"):
        value = value.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", str(value)).strip()


def safe_select_one(soup, *selectors):
    """Try each CSS selector in order and return the first match."""
    for sel in selectors:
        node = soup.select_one(sel)
        if node:
            return node
    return None


# ---------------------------------------------------------------------------
# listing page
# ---------------------------------------------------------------------------

def parse_listing_page(soup: BeautifulSoup) -> list[dict]:
    """Pull company name + profile link from a listing page."""
    companies = []

    # AmbitionBox has shipped a few markup variants over the years.
    # The card wrapper class names changed, so try the newer ones first
    # and fall back to the older one.
    cards = (
        soup.select("div.companyCardWrapper")
        or soup.select("div.company-content-wrapper")
    )

    for card in cards:
        # Name + link usually sit on the same anchor.
        link = card.select_one("a.companyCardWrapper__companyName") \
            or card.select_one("h2.company-name a") \
            or card.select_one("a[href*='/overview']")

        if not link:
            continue

        name = clean_text(link)
        href = link.get("href", "").strip()
        if not name or not href:
            continue

        companies.append({
            "name": name,
            "url": urljoin(BASE_URL, href),
        })

    return companies


def collect_companies(session: requests.Session, pages: int) -> list[dict]:
    seen_urls = set()
    results = []

    for page in range(1, pages + 1):
        url = LIST_URL.format(page=page)
        logging.info("listing page %d  ->  %s", page, url)

        soup = fetch(session, url)
        if soup is None:
            logging.error("could not load listing page %d, skipping", page)
            continue

        found = parse_listing_page(soup)
        new_on_page = 0
        for c in found:
            if c["url"] in seen_urls:
                continue
            seen_urls.add(c["url"])
            results.append(c)
            new_on_page += 1

        logging.info("  found %d companies (%d new)", len(found), new_on_page)
        time.sleep(random.uniform(1.5, 3.0))

    return results


# ---------------------------------------------------------------------------
# company profile page
# ---------------------------------------------------------------------------

# Rating labels we care about. Keys are normalised (lowercase, no punctuation)
# to make matching whatever AB ships robust against minor wording changes.
RATING_LABELS = {
    "job security": "job_security",
    "skill development": "skill_development",
    "work life balance": "work_life_balance",
    "work-life balance": "work_life_balance",
    "salary benefits": "salary_and_benefits",
    "salary & benefits": "salary_and_benefits",
    "promotions appraisal": "promotions_appraisal",
    "promotions / appraisal": "promotions_appraisal",
    "company culture": "company_culture",
    "work satisfaction": "work_satisfaction",
}


def _norm_label(s: str) -> str:
    s = re.sub(r"[^a-z ]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def parse_key_ratings(soup: BeautifulSoup) -> dict:
    """
    AmbitionBox renders the rating breakdown as a set of small cards,
    each with a label and a numeric score. The exact class names have
    drifted, so we look for any block where the text contains a known
    label and a number 0-5.
    """
    ratings = {v: None for v in set(RATING_LABELS.values())}
    extras = {}

    candidates = soup.select(
        "div.rating_section, div.ratings_section, "
        "div[class*='ratingTile'], div[class*='RatingTile'], "
        "div[class*='rating-tile']"
    )

    for node in candidates:
        text = clean_text(node)
        m = re.search(r"([1-5](?:\.\d)?)\s*$", text) or re.search(r"([1-5]\.\d)", text)
        if not m:
            continue
        score = m.group(1)

        # everything except the score is the label
        label_raw = text.replace(score, "").strip(" \u2022·-|")
        key = _norm_label(label_raw)

        mapped = RATING_LABELS.get(key)
        if mapped:
            ratings[mapped] = score
        elif label_raw:
            # Keep anything else we ran into (e.g. "Job Travel", "Leadership")
            extras[label_raw] = score

    if extras:
        # Compact "Foo: 4.1 | Bar: 3.8" style — easier on the eyes in a CSV cell.
        ratings["other_ratings"] = " | ".join(f"{k}: {v}" for k, v in extras.items())
    else:
        ratings["other_ratings"] = ""

    return ratings


def parse_company_page(soup: BeautifulSoup, fallback_name: str) -> dict:
    name = safe_select_one(soup,
                           "h1.companyInfoHeader__companyName",
                           "h1.company-name",
                           "h1")
    name = clean_text(name) or fallback_name

    rating = safe_select_one(soup,
                             "span.companyInfoHeader__rating",
                             "div.rating-value",
                             "span[class*='rating']")
    rating = clean_text(rating)
    # The header sometimes also shows total review count next to the rating
    # — keep just the numeric score.
    m = re.search(r"([0-5](?:\.\d)?)", rating)
    rating = m.group(1) if m else ""

    reviews_node = safe_select_one(soup,
                                   "a[href*='reviews']",
                                   "span[class*='review']")
    reviews_text = clean_text(reviews_node)
    rm = re.search(r"([\d.,]+\s*[KkLl]?)", reviews_text)
    total_reviews = rm.group(1) if rm else reviews_text

    industry = safe_select_one(soup,
                               "a[href*='industries']",
                               "div.companyInfoHeader__industry",
                               "div.industry")
    industry = clean_text(industry)

    about = safe_select_one(soup,
                            "div.aboutCompany__content",
                            "div.about-company",
                            "section[class*='about'] p")
    about = clean_text(about)
    # Profiles without a written description are common — leave empty.
    if about.lower().startswith("about"):
        about = about.split(":", 1)[-1].strip() if ":" in about else about

    out = {
        "company_name": name,
        "overall_rating": rating,
        "total_reviews": total_reviews,
        "industry": industry,
        "about": about,
    }
    out.update(parse_key_ratings(soup))
    return out


def scrape_company(session: requests.Session, company: dict) -> dict | None:
    soup = fetch(session, company["url"])
    if soup is None:
        return None
    try:
        data = parse_company_page(soup, fallback_name=company["name"])
    except Exception as e:
        # If a single page has weird markup, log and skip — don't kill the run.
        logging.exception("parse failed for %s: %s", company["url"], e)
        return None

    data["profile_url"] = company["url"]
    return data


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    "company_name",
    "overall_rating",
    "total_reviews",
    "industry",
    "about",
    "job_security",
    "skill_development",
    "work_life_balance",
    "salary_and_benefits",
    "promotions_appraisal",
    "company_culture",
    "work_satisfaction",
    "other_ratings",
    "profile_url",
]


def main():
    setup_logging()
    logging.info("starting ambitionbox scraper")

    session = build_session()

    companies = collect_companies(session, PAGES_TO_SCRAPE)
    logging.info("collected %d unique companies from %d listing pages",
                 len(companies), PAGES_TO_SCRAPE)

    rows = []
    failures = 0

    for i, c in enumerate(companies, 1):
        logging.info("[%d/%d] %s", i, len(companies), c["name"])
        data = scrape_company(session, c)
        if data is None:
            failures += 1
        else:
            rows.append(data)

        # Politeness delay — keeps the request rate well under a normal user's
        # browsing speed and noticeably reduces 429s on longer runs.
        time.sleep(random.uniform(1.0, 2.5))

    logging.info("done. %d rows, %d failures", len(rows), failures)

    if not rows:
        logging.error("nothing to write -- exiting without creating CSV")
        return

    df = pd.DataFrame(rows, columns=CSV_COLUMNS)
    df.drop_duplicates(subset=["profile_url"], inplace=True)
    df.to_csv(OUTPUT_CSV, index=False, quoting=csv.QUOTE_MINIMAL, encoding="utf-8")
    logging.info("wrote %d rows -> %s", len(df), OUTPUT_CSV)


if __name__ == "__main__":
    main()
