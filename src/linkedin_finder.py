# src/linkedin_finder.py
"""
linkedin_finder.py
==================
A Selenium-based scraper for LinkedIn jobs, using Brave.

Strategy (robust against LinkedIn's virtualised, obfuscated DOM):
1. Read the role's search rows from profiles/<profile>/searches.txt
   (format: role | query | location | max_age_hours).
2. For each query, open the search-results page and extract the job IDs
   embedded in the page source (they appear as `currentJobId=...`).
3. For each ID, navigate to `search-results?currentJobId=<id>`, which opens
   that job's detail panel, and read title/company/description/posted-age.
4. Skip jobs older than `max_age_hours`, and save up to `max_jobs` NEW jobs
   per query (duplicates and rejected jobs don't count toward the cap).

The list of cards is virtualised (only ~2 cards in the DOM at a time) and the
`/jobs/view/<id>` page has no stable selectors, so we avoid both.



How to Run:
-----------

python src/linkedin_finder.py --profile <profile_name> --role <role_name> --max_jobs 3 --max_queries 5

For Irene:
python src/linkedin_finder.py --profile irene --role data_scientist_scientific --max_jobs 3 --max_queries 5
"""

import argparse
import json
import random
import re
import time
from datetime import datetime, timedelta
from urllib.parse import quote

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.common.exceptions import NoSuchElementException
from webdriver_manager.chrome import ChromeDriverManager

from paths import ensure_profile, ROOT_DIR
from job_models import JobPosting
from job_writer import save_job
from job_filters import rejection_reason


# --- BRAVE path on MAC ---
BRAVE_PATH = "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"

# Chromium version embedded in Brave (see chrome://version). Update when Brave updates.
BRAVE_CHROMIUM_VERSION = "156.0.8078.74"

# Dedicated browser profile: keeps login cookies between runs (see .gitignore).
BRAVE_PROFILE_DIR = ROOT_DIR / ".brave-profile"


# --- CSS SELECTORS (attribute-based, more stable than obfuscated classes) ---
SELECTORS = {
    "title":       'a[href*="/jobs/view/"]',
    "company":     'a[aria-label^="Company,"]',
    "description": '[data-testid="expandable-text-box"]',
    "show_more":   '[data-testid="expandable-text-button"]',
}

# LinkedIn relative-time units, converted to hours.
_UNIT_HOURS = {
    "minute": 1 / 60,
    "hour": 1,
    "day": 24,
    "week": 24 * 7,
    "month": 24 * 30,
    "year": 24 * 365,
}

# Scientific-domain keywords: a scraped job must mention at least one of these
# to be kept. Filters out the generic "Data Scientist" roles at banks/consulting
# firms that LinkedIn returns for scientific queries (loose keyword matching).
# TODO: move to a per-profile config (Irene = chemistry/materials/pharma;
# Giovanni would need agriculture/agronomy/remote-sensing terms instead).
SCIENTIFIC_KEYWORDS = [
    "chemist", "chemistry", "chemical", "cheminformatics", "chemometric", "biochem",
    "materials", "polymer", "formulation", "coating", "rheology",
    "pharma", "pharmaceutical", "drug", "biotech", "biolog", "life science",
    "laborator", "molecular", "catalysis", "spectroscop", "chromatograph",
    "nanotechnolog", "battery", "semiconductor",
]

# Roles whose scraped jobs must pass the scientific-domain filter.
DOMAIN_FILTER_ROLES = {"data_scientist_scientific"}


def human_delay(min_sec=2, max_sec=5):
    """Pause for a random interval to look like a human user."""
    time.sleep(random.uniform(min_sec, max_sec))


def find_text(driver, selector):
    """Return the stripped text of the first element matching selector, or ''."""
    try:
        return driver.find_element(By.CSS_SELECTOR, selector).text.strip()
    except NoSuchElementException:
        return ""


def is_scientific(title, description):
    """Return True if the job looks scientific (chemistry/materials/pharma).

    Filters out generic "Data Scientist" roles at banks/consulting firms.
    """
    text = f"{title} {description}".lower()
    return any(keyword in text for keyword in SCIENTIFIC_KEYWORDS)


def load_searches(profile_dir, role):
    """Return [(query, location, max_age_hours), ...] for the given role.

    Reads profiles/<profile>/searches.txt, whose rows are shaped
    `role | query | location | max_age_hours` (blank lines and # comments
    are ignored).
    """
    searches_file = profile_dir / "searches.txt"
    if not searches_file.exists():
        return []

    rows = []
    for raw in searches_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 4:
            continue
        row_role, query, location, max_age = parts
        if row_role != role:
            continue
        try:
            max_age = int(max_age)
        except ValueError:
            max_age = None
        rows.append((query, location, max_age))
    return rows


def load_search_state(profile_dir):
    """Return the saved round-robin state as {role: next_index}."""
    path = profile_dir / ".searches_state.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_search_state(profile_dir, state):
    """Persist the round-robin state."""
    path = profile_dir / ".searches_state.json"
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def extract_job_ids(driver):
    """Return the distinct job IDs embedded in the search-results page source."""
    src = driver.page_source
    ids = []
    for match in re.finditer(r"currentJobId=(\d{5,})", src):
        job_id = match.group(1)
        if job_id not in ids:
            ids.append(job_id)
    return ids


def parse_age_to_hours(text):
    """Convert a LinkedIn relative-time string ('1 week ago') to hours.

    Returns None if the text can't be parsed.
    """
    text = (text or "").lower().strip()
    if text in ("just now", "today"):
        return 0
    if text == "yesterday":
        return 24
    match = re.search(r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", text)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    return int(round(amount * _UNIT_HOURS[unit]))


def extract_posted_hours(driver):
    """Return the selected job's age in hours, parsed from the panel's
    'X unit ago' text. Returns None if it can't be determined.

    The 'X ago' text is unique to the right-hand detail panel (job cards show
    applicant counts instead). We pick the rightmost match as an extra guard.
    """
    text = driver.execute_script("""
        const matches = [];
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
        while (walker.nextNode()) {
            const el = walker.currentNode;
            const t = (el.innerText || '').trim();
            if (el.children.length === 0 && /ago|today|yesterday|just now/i.test(t) && t.length < 60) {
                matches.push({ t: t, x: el.getBoundingClientRect().x });
            }
        }
        if (!matches.length) return null;
        return matches.reduce((a, b) => (a.x >= b.x ? a : b)).t;
    """)
    return parse_age_to_hours(text)


def read_panel(driver, default_location):
    """Read title/company/location/description from the open detail panel."""
    title = find_text(driver, SELECTORS["title"]) or "Unknown"
    company = find_text(driver, SELECTORS["company"]) or "Unknown"

    # Description: expand "show more" when present, then read the full text.
    try:
        driver.find_element(By.CSS_SELECTOR, SELECTORS["show_more"]).click()
        human_delay(1, 2)
    except NoSuchElementException:
        pass
    except Exception:
        pass
    description = find_text(driver, SELECTORS["description"])

    # Location: no verified stable selector in the panel yet, so we fall back
    # to the search location (each query is already location-scoped).
    location = default_location

    return title, company, location, description


def main():
    parser = argparse.ArgumentParser(description="LinkedIn Scraper with Selenium + Brave.")
    parser.add_argument("--profile", default="irene", help="Profile name (e.g. irene, giovanni)")
    parser.add_argument("--role", required=True,
                        help="Role to scrape (must match the first column in searches.txt)")
    parser.add_argument("--max_jobs", type=int, default=3,
                        help="Max number of NEW jobs to save per query")
    parser.add_argument("--max_queries", type=int, default=5,
                        help="Max number of queries to run per session (prudent default: 5)")
    args = parser.parse_args()

    profile_dir = ensure_profile(args.profile)
    jobs_dir = profile_dir / "jobs"

    # --- LOAD THE ROLE'S SEARCHES ---
    searches = load_searches(profile_dir, args.role)
    if not searches:
        print(f"[ERROR] No searches found for role '{args.role}' "
              f"in {profile_dir / 'searches.txt'}")
        return

    n_queries = len(searches) if args.max_queries is None else min(len(searches), args.max_queries)

    # Round-robin: start where the previous session left off, then wrap around.
    state = load_search_state(profile_dir)
    start = state.get(args.role, 0) % len(searches)
    selected = (searches[start:] + searches[:start])[:n_queries]


    # --- SELENIUM SETUP WITH BRAVE ---
    options = Options()
    options.binary_location = BRAVE_PATH
    options.add_argument(f"--user-data-dir={BRAVE_PROFILE_DIR}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
    )
    options.add_argument("--start-maximized")

    service = Service(ChromeDriverManager(driver_version=BRAVE_CHROMIUM_VERSION).install())
    driver = webdriver.Chrome(service=service, options=options)

    try:
        # --- OPEN LINKEDIN (login persists via the profile) ---
        print("[INFO] Opening LinkedIn...")
        driver.get("https://www.linkedin.com/jobs/")
        human_delay(4, 7)

        print("[INFO] If you are not logged in, please log in manually in the browser window.")
        print("[INFO] Waiting 15 seconds for login...")
        time.sleep(15)

        total_saved = 0
        print(f"[INFO] Role '{args.role}': {len(searches)} queries found, running {n_queries}.")

        for q_idx, (query, location, max_age) in enumerate(selected, start=1):
            print(f"\n=== Query {q_idx}/{n_queries}: '{query}' @ '{location}' (max_age={max_age}h) ===")

            # --- SEARCH ---
            search_url = (
                "https://www.linkedin.com/jobs/search/"
                f"?keywords={quote(query)}&location={quote(location)}"
            )
            driver.get(search_url)
            human_delay(4, 7)

            job_ids = extract_job_ids(driver)
            if not job_ids:
                print("  [WARN] no job IDs found; skipping query.")
                continue
            print(f"  [INFO] {len(job_ids)} job IDs found.")

            # --- PROCESS JOBS (up to max_jobs NEW ones) ---
            saved = 0
            for i, job_id in enumerate(job_ids, start=1):
                if saved >= args.max_jobs:
                    break
                try:
                    panel_url = (
                        "https://www.linkedin.com/jobs/search-results/"
                        f"?currentJobId={job_id}&keywords={quote(query)}"
                    )
                    driver.get(panel_url)
                    human_delay(3, 6)

                    title, company, _loc, description = read_panel(driver, location)

                    # Domain filter: skip non-scientific jobs, but only for the
                    # roles that target scientific positions (not for generic DS).
                    if args.role in DOMAIN_FILTER_ROLES and not is_scientific(title, description):
                        print(f"  [{i}] [SKIP] not scientific: {title} at {company}")
                        continue

                    posted_hours = extract_posted_hours(driver)

                    # Age filter (only when we know both the age and the cap).
                    if max_age is not None and posted_hours is not None and posted_hours > max_age:
                        print(f"  [{i}] [SKIP] too old ({posted_hours}h > {max_age}h): {title}")
                        continue

                    if posted_hours is not None:
                        posted_at = (datetime.now() - timedelta(hours=posted_hours)).strftime("%Y-%m-%d")
                    else:
                        posted_at = datetime.now().strftime("%Y-%m-%d")

                    job = JobPosting(
                        title=title,
                        company=company,
                        location=location,
                        url=driver.current_url,
                        description=description,
                        source="linkedin",
                        posted_at=posted_at,
                        query=query,
                        role=args.role,
                    )

                    reason = rejection_reason(job)
                    if reason:
                        print(f"  [{i}] [SKIP] {reason}: {job.title}")
                        continue

                    if save_job(job, jobs_dir):
                        saved += 1
                        print(f"  [{i}] [SAVED] {title} at {company}")
                    else:
                        print(f"  [{i}] [SKIP] Duplicate: {title}")

                except Exception as exc:
                    print(f"  [{i}] [WARN] failed: {exc}")
                    continue

            total_saved += saved
            print(f"  -> saved {saved} new jobs for this query.")

        # Advance the round-robin pointer for the next session.
        state[args.role] = (start + n_queries) % len(searches)
        save_search_state(profile_dir, state)

        print(f"\n[DONE] Saved {total_saved} new jobs across {n_queries} queries.")
        print(f"[INFO] Next session will start from query #{state[args.role] + 1} of {len(searches)}.")


    finally:
        print("[INFO] Closing browser...")
        driver.quit()


if __name__ == "__main__":
    main()
