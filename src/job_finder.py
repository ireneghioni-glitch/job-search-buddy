# src/job_finder.py
"""
job_finder.py
=============
Main orchestrator. Reads searches.txt, scrapes JobSpy sites (Indeed, Glassdoor, Google),
applies filters and saves results to the jobs/ directory.

Note: Sites like Jobat and StepStone are excluded because they use heavy anti-bot 
protection (Cloudflare). For those, use `src/manual_adder.py`.
"""

import argparse
import time
from pathlib import Path
from datetime import datetime
import pandas as pd
from jobspy import scrape_jobs

from paths import ensure_profile
from job_models import JobPosting
from job_writer import save_job, filename_for
from job_filters import rejection_reason


def process_and_save_jobs(jobs_list: list[dict], query: str, jobs_dir: Path):
    """Apply filters, then save unique jobs (rejected ones go to rejected/)."""
    rejected_dir = jobs_dir / "rejected"

    def save_to_rejected(job: JobPosting, reason: str):
        folder = rejected_dir / reason
        folder.mkdir(parents=True, exist_ok=True)
        (folder / filename_for(job)).write_text(job.to_txt(), encoding="utf-8")

    saved, skipped, failed = 0, 0, 0

    for j in jobs_list:
        job = JobPosting(
            title=str(j.get("title", "Unknown")),
            company=str(j.get("company", "Unknown")),
            location=str(j.get("location", "")),
            url=str(j.get("url", "")),
            description=str(j.get("description", "No description available.")),
            source=str(j.get("site", "unknown")),
            posted_at=str(j.get("date_posted", datetime.now().strftime("%Y-%m-%d"))),
            query=query,
        )

        reason = rejection_reason(job)
        if reason:
            save_to_rejected(job, reason)
            skipped += 1
            continue

        try:
            result = save_job(job, jobs_dir)
        except OSError as e:
            print(f"[WARN] could not save: {e}")
            failed += 1
            continue

        if result is None:
            save_to_rejected(job, "duplicate")
            skipped += 1
        else:
            saved += 1

    return saved, skipped, failed

def parse_searches_file(path: Path) -> list:
    entries = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"): continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3: continue
        query, location, hours = parts
        try:
            entries.append({"query": query, "location": location, "hours_old": int(hours)})
        except ValueError:
            continue
    return entries

def main():
    parser = argparse.ArgumentParser(description="Master Job Scraper.")
    parser.add_argument("--sites", nargs="+", default=["indeed", "glassdoor"],
                        help="JobSpy sites to use (e.g., linkedin indeed glassdoor google)")
    parser.add_argument("--profile", default="irene", help="Nome del profilo (es. irene)")
    parser.add_argument("--results", type=int, default=5, help="Results per JobSpy site")
    parser.add_argument("--query", help="Run a single ad-hoc query instead of the file.")
    parser.add_argument("--location", default="Brussels, Belgium", help="Location for ad-hoc query.")
    parser.add_argument("--hours", type=int, default=168, help="Max age in hours for ad-hoc query.")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of queries to run")
    
    args = parser.parse_args()

    profile_dir = ensure_profile(args.profile)
    jobs_dir = profile_dir / "jobs"
    searches_file = profile_dir / "searches.txt"

    if args.query:
        entries = [{"query": args.query, "location": args.location, "hours_old": args.hours}]
    else:
        searches_path = Path(searches_file)
        if not searches_path.exists():
            print(f"[ERROR] {searches_path} not found.")
            return
        entries = parse_searches_file(searches_path)

    if args.limit:
        entries = entries[:args.limit]

    print(f"[INFO] Starting run for {len(entries)} queries.")
    print(f"[INFO] Sites: {', '.join(args.sites)}\n")

    for entry in entries:
        query = entry["query"]
        location = entry["location"]
        hours_old = entry["hours_old"]
        
        print(f"\n{'='*50}")
        print(f"QUERY: '{query}' in '{location}' (last {hours_old}h)")
        print(f"{'='*50}")

        all_jobs = []

        # Fetch from JobSpy (Indeed, Glassdoor)
        print(f"  -> Scraping JobSpy...")
        try:
            df = scrape_jobs(
                site_name=args.sites,
                search_term=query,
                location=location,
                results_wanted=args.results,
                hours_old=hours_old,
                fetch_description=True
            )
            if df is not None and not df.empty:
                all_jobs.extend(df.to_dict("records"))
        except Exception as e:
            print(f"     [ERROR] JobSpy failed: {e}")

        # Filter and Save
        if all_jobs:
            saved, skipped, failed = process_and_save_jobs(all_jobs, query, jobs_dir)
            print(f"[DONE] Saved: {saved} | Rejected/Skipped: {skipped} | Failed: {failed}")
        else:
            print("[INFO] No jobs found.")

        # Polite delay between queries
        time.sleep(20)

if __name__ == "__main__":
    main()