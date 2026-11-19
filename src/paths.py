# src/paths.py
"""Shared path helpers for the job-search-buddy pipeline."""

from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent

SEARCHES_TEMPLATE = (
    "# One query per line: query | location | max_age_hours\n"
    "# Example: Data Scientist | Brussels, Belgium | 720\n"
)


def ensure_profile(profile_name: str) -> Path:
    """Create the full folder structure for a profile if it is missing.

    Creates profiles/<name>/profile/, jobs/, outputs/, and a searches.txt
    template if absent. Returns the profile directory.
    """
    profile_dir = ROOT_DIR / "profiles" / profile_name

    (profile_dir / "profile").mkdir(parents=True, exist_ok=True)
    (profile_dir / "jobs").mkdir(parents=True, exist_ok=True)
    (profile_dir / "outputs").mkdir(parents=True, exist_ok=True)

    searches_file = profile_dir / "searches.txt"
    if not searches_file.exists():
        searches_file.write_text(SEARCHES_TEMPLATE, encoding="utf-8")

    return profile_dir
