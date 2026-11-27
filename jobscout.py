"""jobscout: your own job search engine, built from public job sources.

It works like Adzuna: crawl many sources, normalize them into one database,
de-duplicate, and search. Data comes only from public, documented APIs
(company job boards on Greenhouse/Lever/Ashby/Workable, Hacker News "Who is hiring?",
Remotive). No scraping of sites that forbid it.

Usage:
    python jobscout.py crawl                         # refresh the database
    python jobscout.py search --what "agents evals" --remote
    python jobscout.py search --what-phrase "forward deployed" --sort date
    python jobscout.py market                        # skills + remote report -> out/
    python jobscout.py companies                     # who is hiring most
    python jobscout.py serve                         # Adzuna-style API on localhost:8899
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import urllib.error
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import sources
import store

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "jobs.db"
OUT = ROOT / "out"


def load(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


# ---------- crawl -----------------------------------------------------------

def crawl(conn) -> None:
    cfg = load("companies.json")
    seen_at = store.now_iso()
    failed: list[str] = []
    total_new = total_closed = 0

    for kind, boards in ((k, cfg.get(k, {})) for k in sources.BOARD_FETCHERS):
        for token, name in boards.items():
            try:
                jobs = sources.BOARD_FETCHERS[kind](token, name)
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                failed.append(f"{kind}:{token} ({getattr(e, 'code', None) or e.__class__.__name__})")
                continue
            new = store.upsert(conn, jobs, seen_at)
            closed = store.close_missing(conn, f"{kind}:{token}:", seen_at)
            total_new += new
            total_closed += closed
            print(f"  {kind:10} {name:22} {len(jobs):4} open  (+{new} new, {closed} closed)")

    extra = []
    if cfg.get("hackernews"):
        extra.append(("hn", "HN Who is hiring", sources.fetch_hn_whos_hiring))
    if cfg.get("remotive") or cfg.get("remotive_searches"):
        extra.append(("remotive", "Remotive", lambda: sources.fetch_remotive(cfg.get("remotive_searches"))))
    for prefix, label, fn in extra:
        try:
            jobs = fn()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as e:
            failed.append(f"{label} ({getattr(e, 'code', None) or e.__class__.__name__})")
            continue
        new = store.upsert(conn, jobs, seen_at)
        total_new += new
        print(f"  {prefix:10} {label:22} {len(jobs):4} posts (+{new} new)")

    active = conn.execute("SELECT COUNT(DISTINCT fingerprint) FROM jobs WHERE active=1").fetchone()[0]
    print(f"\n{active} open jobs in the database (+{total_new} new, {total_closed} closed this run)")
    if failed:
        print("Could not read (check the token in companies.json):\n  " + "\n  ".join(failed))


# ---------- market report ---------------------------------------------------

def classify(title: str, roles: dict[str, re.Pattern]) -> str | None:
    for name, pat in roles.items():
        if pat.search(title or ""):
            return name
    return None


def pct(n: int, d: int) -> str:
    return f"{round(100 * n / d)}%" if d else "n/a"


def families(cfg: dict, roles: dict) -> dict[str, list[str]]:
    """Role groups by family ("AI", "Data") from market.json's role_families, in role order.
    With no role_families every role is AI (the original report); a role left out of every
    family is reported under "Other" rather than dropped."""
    fams = cfg.get("role_families")
    if not fams:
        return {"AI": list(roles)}
    out = {f: [r for r in roles if r in names] for f, names in fams.items()}
    rest = [r for r in roles if not any(r in names for names in out.values())]
    if rest:
        out["Other"] = rest
    return {f: names for f, names in out.items() if names}


def skill_hits(jobs: list[dict], skills: dict[str, re.Pattern]) -> dict[str, set[int]]:
    """For each skill, the indexes of the jobs that ask for it (title or description).

    A company naming its own product doesn't count: every Databricks posting says
    "Databricks" and every Snowflake posting says "Snowflake", which says nothing about
    what the rest of the market wants."""
    texts = [f"{j['title']}\n{j['description']}" for j in jobs]
    companies = [j["company"]["display_name"] or "" for j in jobs]
    return {s: {i for i, t in enumerate(texts) if pat.search(t) and not pat.search(companies[i])}
            for s, pat in skills.items()}


def my_skills(cfg: dict, path: Path | None = None) -> set[str]:
    """Your own skills, for the report's "You" column and gap list: my_skills.json (kept out of
    git) when it exists, plus any my_skills still listed in market.json."""
    path = path or ROOT / "my_skills.json"
    mine = set(cfg.get("my_skills", []))
    if path.exists():
        mine |= set(json.loads(path.read_text(encoding="utf-8")).get("my_skills", []))
    return mine


def market(conn) -> Path:
    cfg = load("market.json")
    roles = {k: re.compile(v, re.I) for k, v in cfg["roles"].items()}
    skills = {k: re.compile("|".join(f"(?:{p})" for p in v), re.I) for k, v in cfg["skills"].items()}
    mine = my_skills(cfg)
    fams = families(cfg, roles)

    rows = store.search(conn, results_per_page=10**6)["results"]  # active, de-duplicated
    groups: dict[str, list[int]] = {k: [] for k in roles}
    grouped: list[dict] = []
    for r in rows:
        role = classify(r["title"], roles)
        if role:
            groups[role].append(len(grouped))
            grouped.append(r)
    if not grouped:
        sys.exit("No matching jobs yet. Run: python jobscout.py crawl")
    hits = skill_hits(grouped, skills)
    fam_jobs = {f: [i for n in names for i in groups[n]] for f, names in fams.items()}

    def share(idx: list[int], s: str) -> int:
        return len(hits[s].intersection(idx))

    def median_salary(idx):
        mids = [(grouped[i]["salary_min"] + grouped[i]["salary_max"]) / 2 for i in idx
                if grouped[i]["salary_min"] and grouped[i]["salary_max"]]
        return (f"${round(statistics.median(mids)):,}", len(mids)) if mids else ("n/a", 0)

    def label(f: str) -> str:  # "AI" stays upper case, "Data" reads "data" mid-sentence
        return f if f.isupper() else f.lower()

    stamp = datetime.now().strftime("%Y-%m-%d")
    sources_used = sorted({r["source"] for r in grouped})
    parts = [f"{len(fam_jobs[f])} open {label(f)} jobs" for f in fams]
    counts = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    L = [f"# Job market report, {stamp}", "",
         f"{counts} (of {len(rows)} total) from: {', '.join(sources_used)}. "
         "Skills are matched on full descriptions; a company naming its own product (Databricks in "
         "Databricks postings) doesn't count. This covers the companies in companies.json plus "
         "HN and Remotive, not the whole market.", "",
         "## Roles", "",
         "| Family | Role | Open jobs | Remote | Median listed salary (n) |", "|---|---|---|---|---|"]
    for f, names in fams.items():
        for name in names:
            idx = groups[name]
            sal, n = median_salary(idx)
            remote = sum(grouped[i]["remote"] for i in idx)
            L.append(f"| {f} | {name} | {len(idx)} | {pct(remote, len(idx))} | {sal} ({n}) |")

    for f, names in fams.items():
        jobs_f = fam_jobs[f]
        if not jobs_f:
            continue
        order = sorted(skills, key=lambda s: -share(jobs_f, s))
        L += ["", f"## Skills asked for in {label(f)} roles (share of jobs in each role)", "",
              f"| Skill | All {label(f)} jobs | " + " | ".join(names) + " | You |",
              "|---|---|" + "---|" * len(names) + "---|"]
        for s in order:
            cells = [pct(share(groups[n], s), len(groups[n])) for n in names]
            L.append(f"| {s} | {pct(share(jobs_f, s), len(jobs_f))} | " + " | ".join(cells)
                     + f" | {'yes' if s in mine else '**gap**'} |")
        gaps = [s for s in order if s not in mine][:5]
        L += ["", f"## Your biggest gaps for {label(f)} roles (most-asked skills you don't list yet)", ""]
        L += [f"{i}. **{s}**: in {pct(share(jobs_f, s), len(jobs_f))} of {label(f)} jobs"
              for i, s in enumerate(gaps, 1)]

    for f in fams:
        companies: dict[str, int] = {}
        for i in fam_jobs[f]:
            c = grouped[i]["company"]["display_name"]
            companies[c] = companies.get(c, 0) + 1
        L += ["", f"## Who is hiring most for {label(f)} roles", ""]
        L += [f"- {c}: {n}" for c, n in sorted(companies.items(), key=lambda kv: -kv[1])[:15]]

    for f in fams:
        remote = [grouped[i] for i in fam_jobs[f] if grouped[i]["remote"]]
        L += ["", f"## Newest remote {label(f)} jobs ({len(remote)} total)", ""]
        for r in sorted(remote, key=lambda r: r["created"] or "", reverse=True)[:15]:
            L.append(f"- [{r['title']}]({r['redirect_url']}) at {r['company']['display_name']} "
                     f"({r['location']['display_name'] or 'Remote'}, via {r['source']})")
    L += ["", "Sources: company job boards (Greenhouse, Lever, Ashby, Workable), "
          "[Hacker News Who is hiring](https://news.ycombinator.com/submitted?id=whoishiring), "
          "[Remotive](https://remotive.com)."]

    OUT.mkdir(exist_ok=True)
    path = OUT / f"market-{stamp}.md"
    path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return path


# ---------- API server (Adzuna-shaped) -------------------------------------

def make_handler(db_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            conn = store.connect(db_path)
            m = re.fullmatch(r"/v1/api/jobs/\w+/search/(\d+)", url.path)
            if m:
                body = store.search(
                    conn, page=int(m.group(1)), what=q.get("what", ""), what_phrase=q.get("what_phrase", ""),
                    what_or=q.get("what_or", ""), what_exclude=q.get("what_exclude", ""),
                    title_only=q.get("title_only") == "1",
                    remote=(q["remote"] == "1") if "remote" in q else None, company=q.get("company", ""),
                    max_days_old=q.get("max_days_old"), salary_min=q.get("salary_min"),
                    sort_by=q.get("sort_by", "relevance"), results_per_page=int(q.get("results_per_page", 20)))
            elif url.path == "/v1/api/jobs/top_companies":
                body = {"leaderboard": store.top_companies(conn, int(q.get("limit", 20)))}
            else:
                self.send_error(404, "Try /v1/api/jobs/us/search/1?what=llm")
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    return Handler


# ---------- CLI -------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DB_PATH)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("crawl")
    s = sub.add_parser("search")
    s.add_argument("--what", default="")
    s.add_argument("--what-phrase", default="")
    s.add_argument("--what-or", default="")
    s.add_argument("--what-exclude", default="")
    s.add_argument("--title-only", action="store_true")
    s.add_argument("--remote", action="store_true")
    s.add_argument("--company", default="")
    s.add_argument("--max-days-old", type=int)
    s.add_argument("--salary-min", type=float)
    s.add_argument("--sort", default="relevance", choices=["relevance", "date", "salary"])
    s.add_argument("-n", type=int, default=20)
    sub.add_parser("market")
    sub.add_parser("companies")
    sv = sub.add_parser("serve")
    sv.add_argument("--port", type=int, default=8899)
    args = ap.parse_args(argv)

    conn = store.connect(args.db)
    if args.cmd == "crawl":
        crawl(conn)
    elif args.cmd == "search":
        res = store.search(conn, what=args.what, what_phrase=args.what_phrase, what_or=args.what_or,
                           what_exclude=args.what_exclude, title_only=args.title_only,
                           remote=True if args.remote else None, company=args.company,
                           max_days_old=args.max_days_old, salary_min=args.salary_min,
                           sort_by=args.sort, results_per_page=args.n)
        print(f"{res['count']} jobs" + (f", mean salary ${res['mean']:,}" if res["mean"] else ""))
        for r in res["results"]:
            sal = f"  ${r['salary_min']:,.0f}-{r['salary_max']:,.0f}" if r["salary_min"] else ""
            print(f"- {r['title']} | {r['company']['display_name']} | {r['location']['display_name']}{sal}\n  {r['redirect_url']}")
    elif args.cmd == "market":
        print(market(conn))
    elif args.cmd == "companies":
        for c in store.top_companies(conn):
            print(f"{c['n']:5}  {c['company']}  ({c['remote']} remote)")
    elif args.cmd == "serve":
        print(f"Adzuna-style API on http://127.0.0.1:{args.port}/v1/api/jobs/us/search/1?what=llm")
        ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.db)).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
