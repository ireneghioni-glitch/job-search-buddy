# src/job_writer.py
"""Shared writer that saves JobPosting objects to the jobs/ directory."""

import re
from pathlib import Path
from datetime import datetime

from job_models import JobPosting


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Make a string safe to use as a filename fragment."""
    name = re.sub(r'[<>:"/\\|?*]', "-", name)
    name = re.sub(r"\s+", " ", name).strip().replace(" ", "_")
    name = name.rstrip(". ")
    if len(name) > max_length:
        name = name[:max_length].rstrip("._- ")
    return name or "unknown"


def filename_for(job: JobPosting) -> str:
    """Build the .txt filename: <date>__<company>__<title>.txt."""
    timestamp = datetime.now().strftime("%Y%m%d")
    return f"{timestamp}_{sanitize_filename(job.company)}_{sanitize_filename(job.title)}.txt"


def save_job(job: JobPosting, jobs_dir: Path, overwrite: bool = False) -> Path | None:
    """Write a job posting to jobs/. Return its path, or None if duplicate."""
    jobs_dir = Path(jobs_dir)
    jobs_dir.mkdir(parents=True, exist_ok=True)
    path = jobs_dir / filename_for(job)

    if path.exists() and not overwrite:
        print(f"[job_writer] duplicate, skipping: {path.name}")
        return None

    path.write_text(job.to_txt(), encoding="utf-8")
    print(f"[job_writer] saved: {path.name}")
    return path
