"""Connectors for public, documented job sources.

Every connector returns a list of normalized job dicts with these keys:
    id, source, company, title, location, remote, description, url,
    posted, salary_min, salary_max, salary_source

Sources (all public and keyless):
  - Greenhouse job boards   https://boards-api.greenhouse.io/v1/boards/{token}/jobs
  - Lever job boards        https://api.lever.co/v0/postings/{company}
  - Ashby job boards        https://api.ashbyhq.com/posting-api/job-board/{org}
  - Workable job boards     https://www.workable.com/api/accounts/{subdomain}?details=true
    (Workable's documented public endpoint; their API FAQ allows 10 requests per 10 seconds)
  - Hacker News "Who is hiring?" via the HN Algolia API
  - Remotive remote-jobs API (their terms: link back to Remotive and name it as the source;
    at most about 4 calls a day, never more than 2 a minute)

Not used: SmartRecruiters. Its Posting API is documented for customers' own career sites, and
api.smartrecruiters.com/robots.txt disallows every crawler except LinkedIn's (checked 2026-11-26).
"""

from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

USER_AGENT = "jobscout/0.1 (personal job-market research)"
REQUEST_GAP_S = 0.5  # pause between requests; be a polite guest


# ---------- helpers ---------------------------------------------------------

class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "tr"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(raw: str | None) -> str:
    """Strip tags and entities. Handles Greenhouse's double-escaped HTML."""
    if not raw:
        return ""
    text = html.unescape(raw)
    if "<" in text:
        p = _TextExtractor()
        p.feed(text)
        text = "".join(p.parts)
    text = html.unescape(text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


REMOTE_RE = re.compile(r"\bremote\b|\banywhere\b|work from home|home[- ]based", re.I)
SALARY_RE = re.compile(
    r"\$\s?(\d{2,3})(?:,(\d{3})|\s?[kK])\s*(?:-|–|to)\s*\$?\s?(\d{2,3})(?:,(\d{3})|\s?[kK])")


def parse_salary_text(text: str) -> tuple[float | None, float | None]:
    """Find an annual USD range like '$150,000 - $190,000' or '$150k-$190k'."""
    m = SALARY_RE.search(text or "")
    if not m:
        return None, None
    lo = float(m.group(1)) * 1000 + (float(m.group(2)) if m.group(2) else 0)
    hi = float(m.group(3)) * 1000 + (float(m.group(4)) if m.group(4) else 0)
    if not (20_000 <= lo <= hi <= 1_500_000):
        return None, None
    return lo, hi


def sane_annual_usd(lo, hi) -> tuple[float | None, float | None]:
    """Clean a structured annual USD range from a job board. Boards sometimes give thousands
    ('230'-'350' meaning $230k-$350k) or a typo in one end ('195' to '415000'). Anything that
    still isn't a plausible annual salary is dropped rather than skewing medians and means."""
    try:
        lo, hi = float(lo), float(hi if hi is not None else lo)
    except (TypeError, ValueError):
        return None, None
    if lo < 1000 and hi < 1000:
        lo, hi = lo * 1000, hi * 1000
    elif lo < 1000 <= 20_000 <= hi:
        lo *= 1000
    if lo > hi:
        lo, hi = hi, lo
    if not (20_000 <= lo <= hi <= 1_500_000):
        return None, None
    return lo, hi


def iso_from_ms(ms) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()


def get_json(url: str, params: dict | None = None, gap: float = REQUEST_GAP_S):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    time.sleep(gap)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def make_job(**kw) -> dict:
    job = {
        "id": kw["id"], "source": kw["source"], "company": (kw.get("company") or "").strip(),
        "title": (kw.get("title") or "").strip(), "location": (kw.get("location") or "").strip(),
        "remote": bool(kw.get("remote")), "description": kw.get("description") or "",
        "url": kw.get("url") or "", "posted": kw.get("posted"),
        "salary_min": kw.get("salary_min"), "salary_max": kw.get("salary_max"),
        "salary_source": kw.get("salary_source"),
    }
    if not job["remote"]:
        job["remote"] = bool(REMOTE_RE.search(f"{job['location']} {job['title']}"))
    if job["salary_min"] is None:
        lo, hi = parse_salary_text(job["description"])
        if lo:
            job.update(salary_min=lo, salary_max=hi, salary_source="parsed from text")
    return job


# ---------- company job boards ---------------------------------------------

def parse_greenhouse(token: str, company: str, data: dict) -> list[dict]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(make_job(
            id=f"greenhouse:{token}:{j['id']}", source="greenhouse", company=company,
            title=j.get("title"), location=(j.get("location") or {}).get("name"),
            description=html_to_text(j.get("content")), url=j.get("absolute_url"),
            posted=j.get("first_published") or j.get("updated_at"),
        ))
    return jobs


def fetch_greenhouse(token: str, company: str) -> list[dict]:
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", {"content": "true"})
    return parse_greenhouse(token, company, data)


def parse_lever(token: str, company: str, data: list) -> list[dict]:
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(lst.get("text", ""))
            parts.append(html_to_text(lst.get("content")))
        parts.append(j.get("additionalPlain") or "")
        sal = j.get("salaryRange") or {}
        # Only annual USD ranges: other currencies (INR, KRW, MXN...) would read as huge dollar amounts.
        yearly = "year" in str(sal.get("interval", "")).lower() and str(sal.get("currency") or "USD").upper() == "USD"
        lo_l, hi_l = sane_annual_usd(sal.get("min"), sal.get("max")) if yearly else (None, None)
        jobs.append(make_job(
            id=f"lever:{token}:{j['id']}", source="lever", company=company,
            title=j.get("text"), location=cats.get("location"),
            remote=str(j.get("workplaceType", "")).lower() == "remote",
            description="\n".join(p for p in parts if p), url=j.get("hostedUrl"),
            posted=iso_from_ms(j.get("createdAt")),
            salary_min=lo_l, salary_max=hi_l,
            salary_source="listed" if lo_l else None,
        ))
    return jobs


def fetch_lever(token: str, company: str) -> list[dict]:
    return parse_lever(token, company, get_json(f"https://api.lever.co/v0/postings/{token}", {"mode": "json"}))


def parse_ashby(token: str, company: str, data: dict) -> list[dict]:
    jobs = []
    for j in data.get("jobs", []):
        lo = hi = None
        for comp in ((j.get("compensation") or {}).get("summaryComponents") or []):
            if comp.get("compensationType") == "Salary" and "YEAR" in str(comp.get("interval", "")).upper():
                # Ashby lists local currency (KRW, INR, MXN, SEK...). Keep USD only.
                if str(comp.get("currencyCode") or "USD").upper() == "USD" and comp.get("minValue") is not None:
                    lo, hi = sane_annual_usd(comp.get("minValue"), comp.get("maxValue"))
                break
        jobs.append(make_job(
            id=f"ashby:{token}:{j['id']}", source="ashby", company=company,
            title=j.get("title"), location=j.get("location"),
            # Ashby sets isRemote=True on hybrid jobs too; trust workplaceType when present.
            remote=(str(j.get("workplaceType")).lower() == "remote") if j.get("workplaceType")
            else bool(j.get("isRemote")),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
            url=j.get("jobUrl"), posted=j.get("publishedAt"),
            salary_min=lo, salary_max=hi, salary_source="listed" if lo else None,
        ))
    return jobs


def fetch_ashby(token: str, company: str) -> list[dict]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{token}", {"includeCompensation": "true"})
    return parse_ashby(token, company, data)


WORKABLE_GAP_S = 1.0  # one account a second keeps under Workable's 10 requests per 10 seconds


def _workable_place(loc: dict) -> str:
    """'Dallas, Texas, United States' from a job row (state) or one of its locations (region)."""
    return ", ".join(p for p in (loc.get("city"), loc.get("region") or loc.get("state"), loc.get("country")) if p)


def parse_workable(token: str, company: str, data: dict) -> list[dict]:
    """Workable lists a job once per location, every row under the job's one shortcode; those
    rows become one job with all its places. Remote comes from Workable's own flag (workplace_type
    when sent, else telecommuting), even when a title says "Remote". Workable has no salary field,
    so the only salary is a "$" range in a US job's text, found by make_job."""
    rows: dict[str, list[dict]] = {}
    for j in data.get("jobs", []):
        rows.setdefault(j["shortcode"], []).append(j)
    jobs = []
    for code, same in rows.items():
        j = same[0]
        locs = [loc for r in same for loc in (r.get("locations") or [r]) if not loc.get("hidden")]
        places = list(dict.fromkeys(p for p in map(_workable_place, locs) if p))
        in_us = any(loc.get("countryCode") == "US" or loc.get("country") == "United States" for loc in locs)
        kind = str(j.get("workplace_type") or "").lower()
        remote = kind == "remote" if kind else any(r.get("telecommuting") for r in same)
        posted = j.get("published_on") or j.get("created_at")
        job = make_job(
            id=f"workable:{token}:{code}", source="workable", company=company,
            title=j.get("title"), location="; ".join(places), remote=remote,
            description=html_to_text(j.get("description")), url=j.get("url") or j.get("shortlink"),
            posted=f"{posted}T00:00:00+00:00" if posted and "T" not in posted else posted,
        )
        job["remote"] = remote  # make_job would also count "remote" in the title or place
        if not in_us and job["salary_min"] is not None:  # "$" outside the US is rarely US dollars
            job.update(salary_min=None, salary_max=None, salary_source=None)
        jobs.append(job)
    return jobs


def fetch_workable(token: str, company: str) -> list[dict]:
    # The documented URL redirects to apply.workable.com; details=true adds each job's description.
    data = get_json(f"https://www.workable.com/api/accounts/{token}", {"details": "true"}, gap=WORKABLE_GAP_S)
    return parse_workable(token, company, data)


BOARD_FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby,
                  "workable": fetch_workable}


# ---------- Hacker News "Who is hiring?" -----------------------------------

TITLE_WORDS = re.compile(r"engineer|developer|scientist|researcher|architect|manager|designer|analyst|lead|founding|sre|devops", re.I)
LOCATION_WORDS = re.compile(r"remote|onsite|on-site|hybrid|\b[A-Z][a-z]+,\s?[A-Z]{2}\b|new york|san francisco|london|nyc|sf\b|usa|europe", re.I)


def parse_hn_comment(c: dict) -> dict | None:
    """Top-level 'Who is hiring' comments start with 'Company | Role | Location | ...'."""
    text = html_to_text(c.get("text"))
    if not text:
        return None
    first, _, rest = text.partition("\n")
    segs = [s.strip() for s in first.split("|") if s.strip()]
    if len(segs) < 2:
        return None
    company = segs[0]
    title = next((s for s in segs[1:] if TITLE_WORDS.search(s)), segs[1])
    location = next((s for s in segs[1:] if LOCATION_WORDS.search(s) and s != title), "")
    return make_job(
        id=f"hn:{c['id']}", source="hn", company=company[:120], title=title[:200],
        location=location[:200], remote=bool(REMOTE_RE.search(first)),
        description=text, url=f"https://news.ycombinator.com/item?id={c['id']}",
        posted=c.get("created_at"),
    )


def fetch_hn_whos_hiring() -> list[dict]:
    hits = get_json("https://hn.algolia.com/api/v1/search_by_date",
                    {"tags": "story,author_whoishiring", "query": "who is hiring", "hitsPerPage": 5})["hits"]
    story = next((h for h in hits if "who is hiring" in h.get("title", "").lower()), None)
    if not story:
        return []
    item = get_json(f"https://hn.algolia.com/api/v1/items/{story['objectID']}")
    jobs = [parse_hn_comment(c) for c in item.get("children", []) if c.get("text")]
    return [j for j in jobs if j]


# ---------- Remotive ---------------------------------------------------------

def parse_remotive(data: dict) -> list[dict]:
    return [make_job(
        id=f"remotive:{j['id']}", source="remotive", company=j.get("company_name"),
        title=j.get("title"), location=j.get("candidate_required_location") or "Remote",
        remote=True, description=html_to_text(j.get("description")),
        url=j.get("url"), posted=j.get("publication_date"),
    ) for j in data.get("jobs", [])]


REMOTIVE_GAP_S = 31  # Remotive blocks more than 2 requests a minute


def fetch_remotive(searches: list[str] | None = None) -> list[dict]:
    """Remotive's listings. Remotive asks for at most about 4 calls a day and blocks more than
    2 a minute, so with no search terms this is one unfiltered call and the role groups filter
    locally. Each search term is one more call, spaced to stay under their limit."""
    if not searches:
        return parse_remotive(get_json("https://remotive.com/api/remote-jobs"))
    jobs: dict[str, dict] = {}
    for n, term in enumerate(searches):
        if n:
            time.sleep(REMOTIVE_GAP_S)
        for j in parse_remotive(get_json("https://remotive.com/api/remote-jobs", {"search": term})):
            jobs[j["id"]] = j
    return list(jobs.values())
