# src/job_filters.py
"""Candidate-specific filtering rules shared by all scrapers."""

from job_models import JobPosting

NOISE_TITLE_KEYWORDS = [
    "forklift", "driver", "die cutter", "stitcher", "shipping",
    "receiving", "press operator", "apprentice", "warehouse",
    "clinical account", "faculty", "professor", "postdoc",
]

ACCEPTED_LOCATIONS = [
    "belgium", "belgië", "belgique", "belgien",
    "brussels", "bruxelles", "brussel", "etterbeek", "ixelles", "elsene",
    "schaerbeek", "schaarbeek", "woluwe", "anderlecht", "molenbeek",
    "zaventem", "diegem", "vilvoorde", "machelen",
    "leuven", "louvain", "mechelen", "malines",
    "antwerp", "antwerpen", "anvers",
    "ghent", "gent", "gand",
    "namur", "namen",
    "louvain-la-neuve", "lln",
    "wavre", "waterloo", "braine-l'alleud", "nivelles",
    "wallonia", "wallonie", "flanders", "vlaanderen",
    "remote",
]

REJECTED_LOCATIONS = [
    "united states", "usa", "u.s.", " wisconsin", " wisconsin,",
    " milwaukee", " chicago", " california", " new york", " texas",
    " florida", " boston", " seattle", " austin", " denver",
    ", ca", ", ny", ", tx", ", wa", ", il", ", ma", ", fl",
]

NON_EU_REMOTE_MARKERS = [
    "united states", "usa", "u.s.", " us,", ", us", "us -", "- us",
    "canada", "mexico", "brazil", "argentina", "chile", "colombia",
    "india", "pakistan", "bangladesh", "philippines", "indonesia",
    "singapore", "malaysia", "vietnam", "thailand", "china",
    "japan", "korea", "taiwan", "hong kong",
    "australia", "new zealand",
    "south africa", "nigeria", "kenya", "egypt", "morocco",
    "israel", "turkey", "uae", "saudi arabia", "qatar",
]


def is_obvious_noise(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in NOISE_TITLE_KEYWORDS)


def is_wrong_location(location: str) -> bool:
    if not location:
        return False
    loc = location.lower()
    if any(r in loc for r in REJECTED_LOCATIONS):
        return True
    if not any(a in loc for a in ACCEPTED_LOCATIONS):
        return True
    return False


def is_wrong_remote(location: str) -> bool:
    if not location:
        return False
    loc = location.lower()
    if "remote" not in loc:
        return False
    eu_markers = ["europe", " eu", "eu,", "eu ", "emea", "anywhere in europe"]
    if any(m in loc for m in eu_markers):
        return False
    if any(m in loc for m in NON_EU_REMOTE_MARKERS):
        return True
    return False


def rejection_reason(job: JobPosting) -> str | None:
    """Return why a job should be rejected, or None if it passes all filters."""
    if is_wrong_location(job.location):
        return "wrong_location"
    if is_wrong_remote(job.location):
        return "wrong_remote"
    if is_obvious_noise(job.title):
        return "noise"
    return None
