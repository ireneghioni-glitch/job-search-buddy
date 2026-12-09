# src/job_models.py
"""Shared data model for a job posting."""

from dataclasses import dataclass


@dataclass
class JobPosting:
    title: str
    company: str
    location: str
    url: str
    description: str
    source: str = ""        # e.g. "indeed", "linkedin", "manual" (emitted as "Site:")
    posted_at: str = ""     # e.g. "2026-09-28" (emitted as "Posted:")
    query: str = ""         # search query that found it (emitted as "Search query:")
    role: str = ""          # role that found it (emitted as "Role:")

    def to_txt(self) -> str:
        """Serialize to the .txt format expected by analyze_all.py."""
        lines = [
            f"Title: {self.title}",
            f"Company: {self.company}",
            f"Location: {self.location}",
            f"URL: {self.url}",
        ]
        if self.posted_at:
            lines.append(f"Posted: {self.posted_at}")
        if self.source:
            lines.append(f"Site: {self.source}")
        if self.query:
            lines.append(f"Search query: {self.query}")
        if self.role:
            lines.append(f"Role: {self.role}")
        lines.append("-" * 40)
        lines.append("")
        lines.append(self.description.strip())
        return "\n".join(lines)
