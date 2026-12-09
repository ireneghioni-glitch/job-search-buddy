# src/analyze_all.py
"""
analyze_all.py
==============
Batch analyzer for all job postings in the specific profile's jobs/ folder.

Iterates over every .txt file in jobs/, analyzes each against the candidate
profile using the local Ollama model, saves individual reports in outputs/,
and generates a single summary report sorted by fit score.


How to Run:
-----------
    - Quick mode (on all scraped jobs):
      python src/analyze_all.py --profile irene --quick  
"""

import shutil
import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from datetime import datetime, timedelta

from ollama_client import generate
from profile_loader import load_profile
from keyword_score import score_text as kw_score_text
from paths import ensure_profile

MODEL_QUICK = "qwen2.5:3b"   # lighter/faster: used for more quick triage
MODEL_FULL = "qwen2.5:7b"    # heavier: used for full/detailed analysis
                             # initally qwen3:8b


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

SYSTEM_PROMPT_FULL = """You are an experienced job search assistant specialized in scientific and data-driven roles (chemistry, materials science, data science, R&D).

Your job: evaluate how well the candidate fits the job posting.

Rules:
- Use ONLY information present in the candidate profile. Do not invent experiences.
- Be honest about gaps. Sugar-coating does not help the candidate.
- Cite specifics (skills, projects, numbers) from both the profile and the job posting.
- Be concise. No filler.
"""

USER_TEMPLATE_FULL = """CANDIDATE PROFILE:
{profile}

---

JOB POSTING:
{job}

---

Produce an analysis with EXACTLY this structure:

## Fit score
A score from 0 to 100. One sentence explaining it.

## Top 5 matching points
List the 5 strongest overlaps. Cite specifics from both.

## Gaps and risks
List 3-5 main gaps or risks. Be honest.

## Red flags in the posting
Anything suspicious: unrealistic requirements, vague responsibilities, mismatched seniority, etc. If nothing, say "None".

## Recommendation
One of: STRONG FIT / GOOD FIT / WORTH APPLYING WITH TAILORING / WEAK FIT / SKIP.
One paragraph of justification.
"""

SYSTEM_PROMPT_QUICK = """You are a critical job search assistant. Score how well the candidate fits the job posting.

Before scoring, check these RED FLAGS:
1. Seniority mismatch (HARD): does the title say Staff, Principal, Director, Head, VP?
   These are 2+ levels above the candidate (3+ years R&D, transitioning to data).
   -> score MUST be below 50.
2. "Senior" in the title is a MILD flag, NOT a hard mismatch: it usually means 3-5 years,
   which the candidate has in chemistry R&D. "Senior" in a chemistry/materials/R&D role
   is fine; "Senior" in a data/software role is only a mild flag (~60-65).
3. Experience years: does it require 5+ years of hands-on experience? The candidate has
   3+ years in chemistry R&D, not in software engineering or AI infrastructure.
4. Degree field: does it require a degree in Computer Science or Electrical Engineering?
   The candidate has a Master in Industrial Chemistry.
5. Domain mismatch: does it require specialized engineering skills such as semiconductor,
   GPU computing, OpenCL, Vulkan, CUDA, TensorRT, OpenVINO, MLIR, or ONNXRuntime?
   The candidate does not have these.

If ANY HARD red flag (Staff/Principal/Director/Head/VP, 5+ yrs in an unfamiliar domain,
CS/EE degree, specialized engineering skills) applies, the score MUST be below 50 and
the recommendation MUST be WEAK FIT or SKIP.

Reply ONLY in this exact format, nothing else, no preamble:
SCORE: <integer 0-100>
RECOMMENDATION: <STRONG FIT | GOOD FIT | WORTH APPLYING WITH TAILORING | WEAK FIT | SKIP>
REASON: <one sentence, max 30 words>
"""

USER_TEMPLATE_QUICK = """CANDIDATE PROFILE:
{profile}

---

JOB POSTING:
{job}

---

Score the fit. Check the red flags first. Reply in the exact format specified, nothing else.
"""

# ---------------------------------------------------------------------------
# Heuristic pre-filter (used in --strict mode)
# ---------------------------------------------------------------------------

def _extract_min_years(text: str) -> int | None:
    patterns = [
        r"(?:minimum|min\.?|at least)\s+(?:of\s+)?(\d+)\s*\+?\s*years",
        r"(\d+)\s*\+\s*years",
        r"typically\s+(\d+)\s*\+?\s*years",
        r"(\d+)\s+years\s+(?:of\s+)?(?:hands-on\s+|professional\s+)?experience",
    ]
    found = []
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            try:
                found.append(int(m.group(1)))
            except (ValueError, IndexError):
                pass
    return max(found) if found else None


def _score_to_rec(score: int) -> str:
    if score < 30:
        return "SKIP"
    if score < 50:
        return "WEAK FIT"
    if score < 75:
        return "WORTH APPLYING WITH TAILORING"
    if score < 90:
        return "GOOD FIT"
    return "STRONG FIT"


def prefilter_job(job_text: str, job_title: str) -> tuple:
    reasons = []
    max_score = 100
    title_lower = job_title.lower()
    text_lower = job_text.lower()

    # --- 1. Seniority in title ---
    seniority_rules = [
        (["staff engineer", "staff software", "staff scientist", "staff data", "staff "], 15, "staff-level title"),
        (["principal"], 15, "principal-level title"),
        (["director", "head of", "vp of", "vice president"], 10, "director/head-level title"),
        (["tech lead", "team lead", "engineering lead", "lead "], 30, "lead-level title"),
        (["senior ", "sr. ", "sr "], 65, "senior-level title (mild: 3-5 yrs is in reach)"),
        (["manager"], 40, "manager-level title"),
    ]
    for keywords, cap, label in seniority_rules:
        if any(k in title_lower for k in keywords):
            max_score = min(max_score, cap)
            reasons.append(f"Title indicates {label}")
            break

    # --- 2. Years of experience ---
    min_years = _extract_min_years(job_text)
    if min_years is not None:
        if min_years >= 8:
            max_score = min(max_score, 20)
            reasons.append(f"Requires {min_years}+ years of experience")
        elif min_years >= 6:
            max_score = min(max_score, 40)
            reasons.append(f"Requires {min_years}+ years of experience")
        elif min_years >= 5:
            max_score = min(max_score, 50)
            reasons.append(f"Requires {min_years}+ years of experience")

    # --- 3. Degree field ---
    degree_rules = [
        (["phd in computer science", "ph.d. in computer science",
          "phd in cs", "ph.d. in cs", "doctorate in computer science"], 20,
         "PhD in Computer Science required"),
        (["ms in computer science", "m.s. in computer science",
          "master in computer science", "bs in computer science",
          "b.s. in computer science", "bachelor in computer science"], 40,
         "CS degree required"),
        (["ms in electrical engineering", "bs in electrical engineering",
          "m.s. in electrical engineering", "b.s. in electrical engineering",
          "degree in electrical engineering"], 40,
         "EE degree required"),
    ]
    for phrases, cap, label in degree_rules:
        if any(p in text_lower for p in phrases):
            max_score = min(max_score, cap)
            reasons.append(label)
            break

    # --- 4. Specialized skills ---
    hard_skills = [
        "openvino", "tensorrt", "mlir", "onnxruntime", "tvm",
        "opencl", "vulkan", "cuda programming",
        "verilog", "vhdl", "fpga design",
        "quantization, compression and pruning",
    ]
    matched = [s for s in hard_skills if s in text_lower]
    if len(matched) >= 2:
        max_score = min(max_score, 25)
        reasons.append(f"Requires specialized skills: {', '.join(matched[:3])}")
    elif len(matched) == 1:
        max_score = min(max_score, 40)
        reasons.append(f"Requires specialized skill: {matched[0]}")

    # --- 5. Languages ---
    language_rules = [
    (["vloeiend nederlands", "fluent dutch", "native dutch",
        "nederlands als moedertaal", "uitgebreide kennis van nederlands",
        "goede kennis van het nederlands", "kennis van het nederlands",
        "nederlands en frans", "nederlands of frans", "nl/fr", "nl en fr",
        "dutch (native", "dutch and french", "dutch or french",
        "nederlandstalig", "nederlandstalige"],
        25, "Requires Dutch (candidate has A1)"),
    (["vloeiend frans", "fluent french", "native french", "français courant",
        "maîtrise du français", "excellent niveau en français",
        "connaissance du français", "français et néerlandais",
        "français ou néerlandais", "french (native",
        "french and dutch", "french or dutch", "francophone"],
        30, "Requires French (not in candidate profile)"),
    (["vloeiend duits", "fluent german", "deutschkenntnisse",
        "german (native", "sehr gute deutschkenntnisse"],
        35, "Requires German"),
    ]
    for phrases, cap, label in language_rules:
        if any(p in text_lower for p in phrases):
            max_score = min(max_score, cap)
            reasons.append(label)

    # --- 6. Specific degree titles that don't match ---
    specific_degrees = [
        (["ingénieur civil", "ingenieur burgerlijk", "burgerlijk ingenieur"],
         35, "Requires 'ingénieur civil' / 'burgerlijk ingenieur' degree"),
        (["école royale militaire", "koninklijke militaire school"],
         25, "Requires military academy background"),
        (["phd in chemistry", "doctorat en chimie", "doctoraat in de chemie"],
         40, "Requires PhD in Chemistry (candidate has MSc)"),
    ]
    for phrases, cap, label in specific_degrees:
        if any(p in text_lower for p in phrases):
            max_score = min(max_score, cap)
            reasons.append(label)

    # --- 7. Domain mismatch: finance/banking without chemistry link ---
    finance_keywords = [
        "banking", "bank ", "banque", "banken", "insurance", "verzekering",
        "assurance", "credit institution", "financial sector",
        "secteur financier", "financial services", "asset management",
        "investment management", "wealth management", "trading",
        "fintech", "payment services", "retail banking",
    ]
    chemistry_keywords = [
        "chemistry", "chemical", "materials", "polymer", "formulation",
        "coating", "ink", "photoinitiator", "catalysis", "catalyst",
        "specialty chemicals", "materials science", "rheology",
    ]
    finance_matches = [s for s in finance_keywords if s in text_lower]
    has_chemistry = any(c in text_lower for c in chemistry_keywords)
    if len(finance_matches) >= 1 and not has_chemistry:
        max_score = min(max_score, 30)
        reasons.append("Finance/banking/insurance domain without chemistry link")

    # --- 8. PhD / doctoral positions ---
    phd_markers = ["phd position", "phd researcher", "phd vacancy",
                   "phd student", "doctoral position", "doctoral researcher",
                   "doctoraat", "promotion", "thèse de doctorat"]
    phd_target_domains = [
        "materials science", "materials informatics", "computational chemistry",
        "cheminformatics", "chemical engineering", "process systems engineering",
        "formulation", "polymer", "catalysis", "rheology",
        "machine learning for chemistry", "ai for science", "data-driven chemistry"
    ]
    is_phd = any(m in title_lower or m in text_lower[:500] for m in phd_markers)
    if is_phd:
        in_target_domain = any(d in text_lower for d in phd_target_domains)
        if not in_target_domain:
            max_score = min(max_score, 20)
            reasons.append("PhD/doctoral position outside target domain")
        else:
            reasons.append("PhD/doctoral position in target domain (eligible)")

    skip = max_score <= 20
    return skip, max_score, reasons


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_job_header(text: str) -> dict:
    meta = {}
    labels = {"Title:": "title", "Company:": "company",
              "URL:": "url", "Location:": "location",
              "Posted:": "posted_at", "Role:": "role"}
    for line in text.splitlines()[:12]:
        for label, key in labels.items():
            if line.startswith(label):
                meta[key] = line[len(label):].strip()
    return meta


def parse_quick_response(text: str) -> dict:
    score, rec, reason = None, None, ""
    m = re.search(r"SCORE:\s*(\d+)", text)
    if m:
        score = int(m.group(1))
    m = re.search(r"RECOMMENDATION:\s*([A-Za-z ]+)", text)
    if m:
        rec = m.group(1).strip().upper()
    m = re.search(r"REASON:\s*(.+)", text)
    if m:
        reason = m.group(1).strip()
    return {"score": score, "recommendation": rec, "reason": reason}


def parse_full_response(text: str) -> dict:
    score, rec = None, None
    patterns = [
        r"##\s*Fit score\s*\n+\s*(\d+)",
        r"Fit score[:\s]+(\d+)",
        r"score[:\s]+(\d+)",
        r"\b(\d{1,3})\s*/\s*100",
        r"\b(\d{1,3})\s*%",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = int(m.group(1))
            if 0 <= val <= 100:
                score = val
                break
    m = re.search(r"##\s*Recommendation\s*\n+\s*([A-Z ]+)", text)
    if m:
        rec = m.group(1).strip().upper()
    return {"score": score, "recommendation": rec}


# ---------------------------------------------------------------------------
# Core analysis
# ---------------------------------------------------------------------------

def analyze_one(job_path: Path, profile: str, outputs_dir: Path, quick: bool,
                extra_files: list = None, strict: bool = False,
                model: str = MODEL_FULL) -> dict:
    job_text = job_path.read_text(encoding="utf-8")
    kw = kw_score_text(job_text)   # deterministic keyword score
    header = parse_job_header(job_text)
    job_title = header.get("title", "")

    prefilter_info = {"applied": False, "skip": False, "cap": None, "reasons": []}

    if strict:
        skip, cap, reasons = prefilter_job(job_text, job_title)
        prefilter_info = {
            "applied": True,
            "skip": skip,
            "cap": cap if cap < 100 else None,
            "reasons": reasons,
        }

    if strict and prefilter_info["skip"]:
        response = (
            "[PREFILTERED] This job was skipped without an LLM call due to "
            "obvious mismatches.\n\nReasons:\n"
            + "\n".join(f"- {r}" for r in prefilter_info["reasons"])
        )
        parsed = {
            "score": 0,
            "recommendation": "SKIP",
            "reason": "; ".join(prefilter_info["reasons"]),
        }
    else:
        if quick:
            prompt = USER_TEMPLATE_QUICK.format(profile=profile, job=job_text)
            system = SYSTEM_PROMPT_QUICK
        else:
            prompt = USER_TEMPLATE_FULL.format(profile=profile, job=job_text)
            system = SYSTEM_PROMPT_FULL

        response = generate(model, prompt, system=system, num_ctx=8192)
        parsed = parse_quick_response(response) if quick else parse_full_response(response)
        
        if parsed.get("score") is not None:
            parsed["recommendation"] = _score_to_rec(parsed["score"])

        if prefilter_info["cap"] is not None:
            current_score = parsed.get("score")
            if current_score is not None and current_score > prefilter_info["cap"]:
                parsed["score"] = prefilter_info["cap"]
                parsed["recommendation"] = _score_to_rec(prefilter_info["cap"])
                cap_note = "CAPPED: " + "; ".join(prefilter_info["reasons"])
                old_reason = parsed.get("reason", "") or ""
                parsed["reason"] = (old_reason + " | " + cap_note).strip(" |")[:300]

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = job_path.stem
    report_path = outputs_dir / f"{stem}.md"
    meta_path = outputs_dir / f"{stem}.meta.json"

    report_path.write_text(
        f"# Analysis: {job_path.name}\n\n"
        f"**Source file:** `{job_path.name}`  \n"
        f"**Analyzed at:** {timestamp}  \n"
        f"**Mode:** {'quick' if quick else 'full'}"
        f"{' + strict' if strict else ''}\n\n"
        + response,
        encoding="utf-8",
    )

    meta = {
        "job_file": job_path.name,
        "title": header.get("title", "N/A"),
        "company": header.get("company", "N/A"),
        "url": header.get("url", "N/A"),
        "location": header.get("location", "N/A"),
        "role": header.get("role", "N/A"),
        "posted_at": header.get("posted_at", "N/A"),
        "keyword_score": kw["score"],
        "keyword_hits": kw["positive_hits"],
        "keyword_negatives": kw["negative_hits"],
        "score": parsed.get("score"),
        "recommendation": parsed.get("recommendation", "N/A"),
        "reason": parsed.get("reason", ""),
        "analyzed_at": timestamp,
        "mode": "quick" if quick else "full",
        "strict": strict,
        "extra_files": extra_files or [],
        "prefilter": prefilter_info,
    }

    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return meta


def should_skip(meta_path: Path, current_mode: str, strict: bool) -> bool:
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if meta.get("mode") != current_mode:
        return False
    if strict and not meta.get("strict", False):
        return False
    return True


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

def _format_rows(metas):
    """Return markdown table rows (per-role style) for a list of meta dicts."""
    rows = []
    for m in metas:
        score = m.get("score")
        score_s = str(score) if score is not None else "?"
        kw_s = str(m.get("keyword_score", "-"))
        rec = (m.get("recommendation") or "N/A")
        company = (m.get("company") or "N/A").replace("|", "-")
        title = (m.get("title") or "N/A").replace("|", "-")
        pre = m.get("prefilter", {})
        if pre.get("skip"):
            pre_s = "SKIP"
        elif pre.get("cap"):
            pre_s = f"cap {pre['cap']}"
        elif pre.get("reasons"):
            pre_s = "flag"
        else:
            pre_s = "-"
        fname = m.get("job_file", "N/A")
        rows.append(f"| {score_s} | {kw_s} | {rec} | {company} | {title} | {pre_s} | `{fname}` |")
    return rows


def build_summary(outputs_dir: Path, top: int = 10, days: int = 14) -> list:
    """Write one summary per role + a master summary of the top jobs."""
    metas = []
    for p in sorted(outputs_dir.glob("*.meta.json")):
        try:
            metas.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[WARN] could not read {p.name}: {e}")

    by_role = {}
    for m in metas:
        role = (m.get("role") or "unknown").replace("/", "-")
        by_role.setdefault(role, []).append(m)

    outputs = []

    # --- Per-role summaries ---
    for role, role_metas in sorted(by_role.items()):
        role_metas.sort(key=lambda m: (m.get("score") is None, -(m.get("score") or 0)))
        lines = [
            f"# Summary — role: {role}",
            "",
            f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            f"Jobs: {len(role_metas)}",
            "",
            "| Score | KW | Rec | Company | Title | Prefilter | File |",
            "|------:|---:|-----|---------|-------|-----------|------|",
        ]
        lines += _format_rows(role_metas)
        out = outputs_dir / f"_summary_{role}.md"
        out.write_text("\n".join(lines), encoding="utf-8")
        outputs.append(out)

    # --- Master summary: top N from the last `days` days ---
    cutoff = datetime.now() - timedelta(days=days)
    recent = []
    for m in metas:
        posted = m.get("posted_at", "")
        try:
            if datetime.strptime(posted, "%Y-%m-%d") >= cutoff:
                recent.append(m)
        except (ValueError, TypeError):
            recent.append(m)  # date unknown -> include
    recent.sort(key=lambda m: (m.get("score") is None, -(m.get("score") or 0)))
    recent = recent[:top]

    lines = [
        f"# Master summary — top {len(recent)} (last {days} days)",
        "",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        "| Score | KW | Rec | Role | Company | Title | Posted | File |",
        "|------:|---:|-----|------|---------|-------|--------|------|",
    ]
    for m in recent:
        score = m.get("score")
        score_s = str(score) if score is not None else "?"
        kw_s = str(m.get("keyword_score", "-"))
        rec = (m.get("recommendation") or "N/A")
        role = (m.get("role") or "N/A").replace("|", "-")
        company = (m.get("company") or "N/A").replace("|", "-")
        title = (m.get("title") or "N/A").replace("|", "-")
        posted = (m.get("posted_at") or "N/A")
        fname = m.get("job_file", "N/A")
        lines.append(f"| {score_s} | {kw_s} | {rec} | {role} | {company} | {title} | {posted} | `{fname}` |")

    out = outputs_dir / "_summary_master.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    outputs.append(out)

    return outputs


def cleanup_old_jobs(jobs_dir: Path, outputs_dir: Path, days: int = 30):
    cutoff = datetime.now() - timedelta(days=days)
    jobs_archived = 0
    
    (jobs_dir / "archive").mkdir(parents=True, exist_ok=True)
    (outputs_dir / "archive").mkdir(parents=True, exist_ok=True)

    for job_path in jobs_dir.glob("*.txt"):
        date_str = job_path.name[:8]
        try:
            job_date = datetime.strptime(date_str, "%Y%m%d")
        except ValueError:
            continue
        
        if job_date < cutoff:
            shutil.move(str(job_path), str(jobs_dir / "archive" / job_path.name))
            jobs_archived += 1
            
            stem = job_path.stem
            for ext in [".md", ".meta.json"]:
                out_file = outputs_dir / f"{stem}{ext}"
                if out_file.exists():
                    shutil.move(str(out_file), str(outputs_dir / "archive" / out_file.name))
                    
    if jobs_archived > 0:
        print(f"[INFO] Cleaning: {jobs_archived} old jobs successfully archived.")

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Batch-analyze all jobs for a specific profile.")
    parser.add_argument("--profile", default="irene", help="Nome del profilo (es. irene, giovanni)")
    parser.add_argument("--quick", action="store_true",
                        help="Quick triage mode: only score, recommendation, reason.")
    parser.add_argument("--strict", action="store_true",
                        help="Enable heuristic pre-filter: skip or cap scores for "
                             "obvious mismatches.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Analyze at most N jobs (for testing).")
    parser.add_argument("--filter", default=None,
                        help="Only analyze jobs whose filename contains this substring.")
    parser.add_argument("--reset", action="store_true",
                        help="Re-analyze jobs even if a report already exists.")
    parser.add_argument("--summary-only", action="store_true",
                        help="Skip analysis, just regenerate the summary.")
    parser.add_argument("--extra-files", nargs="*", default=[],
                        help="Additional profile files to include in the prompt.")
    parser.add_argument("--kw-threshold", type=int, default=None,
                        help="Skip LLM analysis for jobs whose keyword_score is below this threshold.")
    parser.add_argument("--model", default=None,
                        help="Override the model (default: quick->qwen3:4b, full->qwen3:8b).")
    parser.add_argument("--top", type=int, default=10,
                        help="Top N jobs to show in the master summary.")
    parser.add_argument("--days", type=int, default=14,
                        help="Only include jobs posted in the last N days in the master.")
    parser.add_argument("--min-score", type=int, default=None,
                        help="Only analyze jobs whose existing quick score is >= this.")

    args = parser.parse_args()

    # --- DYNAMIC PATHS ---
    profile_dir = ensure_profile(args.profile)
    jobs_dir = profile_dir / "jobs"
    outputs_dir = profile_dir / "outputs"

    print(f"[INFO] Profile: {args.profile}")

    # --- CLEANUP ---
    cleanup_old_jobs(jobs_dir=jobs_dir, outputs_dir=outputs_dir, days=30)

    if args.summary_only:
        paths = build_summary(outputs_dir, top=args.top, days=args.days)
        for p in paths:
            print(f"[DONE] summary written to {p}")
        return

    if not jobs_dir.exists():
        print(f"[ERROR] jobs directory not found: {jobs_dir}")
        return

    job_files = sorted(jobs_dir.glob("*.txt"))
    if args.filter:
        job_files = [p for p in job_files if args.filter.lower() in p.name.lower()]

    # Keyword filter
    if args.kw_threshold is not None:
        before = len(job_files)
        kept = []
        for p in job_files:
            try:
                kw = kw_score_text(p.read_text(encoding="utf-8"))
                if kw["score"] >= args.kw_threshold:
                    kept.append(p)
            except Exception:
                kept.append(p)
        job_files = kept
        print(f"[INFO] keyword pre-filter: {before} -> {len(job_files)} files (KW >= {args.kw_threshold})")

    # Score filter: reuse the score already stored in .meta.json from a quick run.
    if args.min_score is not None:
        before = len(job_files)
        kept = []
        for p in job_files:
            meta_path = outputs_dir / f"{p.stem}.meta.json"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if (meta.get("score") is not None) and (meta["score"] >= args.min_score):
                    kept.append(p)
            except Exception:
                pass  # no meta yet -> skip
        job_files = kept
        print(f"[INFO] score pre-filter: {before} -> {len(job_files)} files (score >= {args.min_score})")

    if args.limit:
        job_files = job_files[:args.limit]

    if not job_files:
        print("[INFO] no job files to analyze.")
        return

    mode = "quick" if args.quick else "full"
    model = args.model or (MODEL_QUICK if args.quick else MODEL_FULL)
    print(f"[INFO] {len(job_files)} job files to analyze.")
    print(f"[INFO] mode: {mode}{' + strict' if args.strict else ''}")
    print(f"[INFO] model: {model}")

    if args.extra_files:
        print(f"[INFO] extra profile files: {', '.join(args.extra_files)}")
    
    if args.quick:
        print("[INFO] estimated time: ~30-60s per job on CPU.")
    else:
        print("[INFO] estimated time: ~1-3 min per job on CPU.")
    print("[INFO] use Ctrl+C to interrupt. Progress is saved per job.\n")

    # Load profile from the specific profile director
    profile = load_profile(profile_dir=profile_dir, extra_files=args.extra_files)

    n_done, n_skipped, n_failed, n_prefiltered = 0, 0, 0, 0
    for i, job_path in enumerate(job_files, start=1):
        meta_path = outputs_dir / f"{job_path.stem}.meta.json"
        if not args.reset and should_skip(meta_path, mode, args.strict):
            print(f"[{i}/{len(job_files)}] [SKIP] {job_path.name}")
            n_skipped += 1
            continue

        print(f"[{i}/{len(job_files)}] [RUN ] {job_path.name}")
        try:
            meta = analyze_one(job_path, profile, outputs_dir=outputs_dir, 
                               quick=args.quick, extra_files=args.extra_files, strict=args.strict, model=model)
            note = ""
            pre = meta.get("prefilter", {})
            if pre.get("skip"):
                note = " [PREFILTERED]"
                n_prefiltered += 1
            elif pre.get("cap"):
                note = f" [capped at {pre['cap']}]"
            print(f"           -> score={meta.get('score')} rec={meta.get('recommendation')}{note}")
            n_done += 1
        except KeyboardInterrupt:
            print("\n[INFO] interrupted by user.")
            break
        except Exception as e:
            print(f"           [WARN] failed: {e}")
            n_failed += 1

    print(f"\n[DONE] analyzed={n_done}, skipped={n_skipped}, "
          f"prefiltered={n_prefiltered}, failed={n_failed}")

    summary_paths = build_summary(outputs_dir, top=args.top, days=args.days)
    for p in summary_paths:
        print(f"[DONE] summary written to {p}")

if __name__ == "__main__":
    main()