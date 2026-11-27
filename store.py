"""SQLite store with full-text search, plus an Adzuna-style search function."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

# One FTS row per job, at the job's own rowid, holding the job's stored id, title, company and
# description. The id column (UNINDEXED: stored, never searched) stays for other programs that
# join on it; jobscout itself finds a job's FTS row by rowid.
FTS_DDL = "CREATE VIRTUAL TABLE IF NOT EXISTS jobs_fts USING fts5(id UNINDEXED, title, company, description)"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    source TEXT, company TEXT, title TEXT, location TEXT, remote INTEGER,
    description TEXT, url TEXT, posted TEXT,
    salary_min REAL, salary_max REAL, salary_source TEXT,
    fingerprint TEXT,
    first_seen TEXT, last_seen TEXT, active INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS jobs_fp ON jobs(fingerprint);
{FTS_DDL};
"""

# PRAGMA user_version from which jobs_fts rowids equal jobs rowids. Before 2026-11-26 FTS rows
# were found by id, and as id is UNINDEXED each lookup scanned the whole index: a crawl of 10k
# jobs took 30 minutes. connect() rebuilds such a database once.
FTS_KEYED_BY_ROWID = 1

# When the same job appears in several sources, keep the most complete one.
SOURCE_PRIORITY = {"greenhouse": 0, "lever": 0, "ashby": 0, "workable": 0, "remotive": 1, "hn": 2}


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    if conn.execute("PRAGMA user_version").fetchone()[0] < FTS_KEYED_BY_ROWID:
        rebuild_fts(conn)
    return conn


def rebuild_fts(conn: sqlite3.Connection) -> int:
    """Rebuild jobs_fts from jobs, each row at its job's rowid, and return the number of jobs.

    connect() runs this once on an older database; it is also safe to rerun any time, e.g. after
    editing jobs by hand. Commits pending work first, then swaps the index in one transaction."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TABLE IF EXISTS jobs_fts")
        conn.execute(FTS_DDL)
        conn.execute("INSERT INTO jobs_fts (rowid, id, title, company, description) "
                     "SELECT rowid, id, title, company, description FROM jobs")
        conn.execute("INSERT INTO jobs_fts (jobs_fts) VALUES ('optimize')")  # merge into one segment
        conn.execute(f"PRAGMA user_version = {FTS_KEYED_BY_ROWID}")
        n = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return n


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(job: dict) -> str:
    def norm(s: str) -> str:
        s = re.sub(r"\b(inc|llc|ltd|corp|co)\b\.?", "", (s or "").lower())
        return re.sub(r"[^a-z0-9]+", " ", s).strip()
    return f"{norm(job['company'])}|{norm(job['title'])}"


def _indexed(conn: sqlite3.Connection, job_id: str) -> tuple | None:
    """A job's (rowid, id, title, company, description), i.e. its jobs_fts row, or None."""
    row = conn.execute("SELECT rowid, id, title, company, description FROM jobs WHERE id=?", (job_id,)).fetchone()
    return tuple(row) if row else None


def upsert(conn: sqlite3.Connection, jobs: list[dict], seen_at: str) -> int:
    """Insert or refresh jobs and return how many are new. A job's FTS row is replaced, by rowid,
    only when its stored title, company or description changed; most re-crawled jobs have not."""
    new = 0
    for j in jobs:
        before = _indexed(conn, j["id"])
        new += before is None
        conn.execute(
            """INSERT INTO jobs (id, source, company, title, location, remote, description, url, posted,
                                 salary_min, salary_max, salary_source, fingerprint, first_seen, last_seen, active)
               VALUES (:id, :source, :company, :title, :location, :remote, :description, :url, :posted,
                       :salary_min, :salary_max, :salary_source, :fingerprint, :seen, :seen, 1)
               ON CONFLICT(id) DO UPDATE SET
                 title=excluded.title, location=excluded.location, remote=excluded.remote,
                 description=excluded.description, url=excluded.url, posted=COALESCE(excluded.posted, posted),
                 salary_min=excluded.salary_min, salary_max=excluded.salary_max,
                 salary_source=excluded.salary_source, last_seen=excluded.last_seen, active=1""",
            {**j, "remote": int(j["remote"]), "fingerprint": fingerprint(j), "seen": seen_at},
        )
        after = _indexed(conn, j["id"])
        if after != before:
            conn.execute("INSERT OR REPLACE INTO jobs_fts (rowid, id, title, company, description) "
                         "VALUES (?,?,?,?,?)", after)
    conn.commit()
    return new


def close_missing(conn: sqlite3.Connection, id_prefix: str, seen_at: str) -> int:
    """A board was crawled; anything from it not seen this time has been taken down."""
    cur = conn.execute("UPDATE jobs SET active=0 WHERE id LIKE ? AND last_seen < ? AND active=1",
                       (id_prefix + "%", seen_at))
    conn.commit()
    return cur.rowcount


# ---------- Adzuna-style search ---------------------------------------------

def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def build_match(what: str = "", what_phrase: str = "", what_or: str = "",
                what_exclude: str = "", title_only: bool = False) -> str | None:
    """Translate Adzuna-style parameters into an FTS5 MATCH expression."""
    parts = [_quote(w) for w in what.split()]
    if what_phrase:
        parts.append(_quote(what_phrase))
    if what_or:
        parts.append("(" + " OR ".join(_quote(w) for w in what_or.split()) + ")")
    if not parts:
        return None
    expr = " AND ".join(parts)
    for w in what_exclude.split():
        expr = f"({expr}) NOT {_quote(w)}"
    if title_only:
        expr = f"title : ({expr})"
    return expr


def search(conn: sqlite3.Connection, *, what="", what_phrase="", what_or="", what_exclude="",
           title_only=False, remote=None, company="", max_days_old=None, salary_min=None,
           include_closed=False, sort_by="relevance", results_per_page=20, page=1) -> dict:
    match = build_match(what, what_phrase, what_or, what_exclude, title_only)
    where, args = [], []
    if match:
        where.append("j.id IN (SELECT id FROM jobs_fts WHERE jobs_fts MATCH ?)")
        args.append(match)
    elif what_exclude:  # exclusion with no positive terms
        for w in what_exclude.split():
            where.append("j.id NOT IN (SELECT id FROM jobs_fts WHERE jobs_fts MATCH ?)")
            args.append(_quote(w))
    if remote is not None:
        where.append("j.remote = ?")
        args.append(int(bool(remote)))
    if company:
        where.append("LOWER(j.company) LIKE ?")
        args.append(f"%{company.lower()}%")
    if max_days_old:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(max_days_old))).isoformat()
        where.append("COALESCE(j.posted, j.first_seen) >= ?")
        args.append(cutoff)
    if salary_min:
        where.append("j.salary_max >= ?")
        args.append(float(salary_min))
    if not include_closed:
        where.append("j.active = 1")
    sql = "SELECT j.* FROM jobs j" + (" WHERE " + " AND ".join(where) if where else "")
    rows = [dict(r) for r in conn.execute(sql, args)]

    # Collapse duplicates across sources, keeping the best source.
    best: dict[str, dict] = {}
    for r in rows:
        cur = best.get(r["fingerprint"])
        if cur is None or SOURCE_PRIORITY.get(r["source"], 9) < SOURCE_PRIORITY.get(cur["source"], 9):
            best[r["fingerprint"]] = r
    rows = list(best.values())

    if sort_by == "date":
        rows.sort(key=lambda r: r["posted"] or r["first_seen"] or "", reverse=True)
    elif sort_by == "salary":
        rows.sort(key=lambda r: r["salary_max"] or 0, reverse=True)
    else:  # relevance: title hits first, then newest
        terms = [t.lower() for t in (what + " " + what_phrase + " " + what_or).split()]
        rows.sort(key=lambda r: (-sum(t in (r["title"] or "").lower() for t in terms),
                                 r["posted"] or ""), reverse=False)

    start = (int(page) - 1) * int(results_per_page)
    page_rows = rows[start:start + int(results_per_page)]
    salaries = [(r["salary_min"] + r["salary_max"]) / 2 for r in rows if r["salary_min"] and r["salary_max"]]
    return {
        "count": len(rows),
        "mean": round(sum(salaries) / len(salaries)) if salaries else None,
        "results": [to_adzuna_shape(r) for r in page_rows],
    }


def to_adzuna_shape(r: dict) -> dict:
    """Same field names as Adzuna, so code written for Adzuna works unchanged."""
    return {
        "id": r["id"], "title": r["title"], "created": r["posted"] or r["first_seen"],
        "redirect_url": r["url"], "description": r["description"],
        "company": {"display_name": r["company"]},
        "location": {"display_name": r["location"] or ("Remote" if r["remote"] else "")},
        "salary_min": r["salary_min"], "salary_max": r["salary_max"],
        "salary_is_predicted": "0", "salary_source": r["salary_source"],
        "remote": bool(r["remote"]), "source": r["source"], "active": bool(r["active"]),
    }


def top_companies(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute("""SELECT company, COUNT(DISTINCT fingerprint) AS n, SUM(remote) AS remote
                           FROM jobs WHERE active=1 GROUP BY LOWER(company) ORDER BY n DESC LIMIT ?""", (limit,))
    return [dict(r) for r in rows]
