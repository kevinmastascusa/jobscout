<!-- showcase:managed -->
# Code tour

Follow one crawl from the command line into the database, then one search back out, then the report and the tests. Fourteen stops; links open the exact lines.

## 1. Where it starts: [`main()`](../jobscout.py#L259-L303)

`main()` defines the five subcommands with argparse, opens one SQLite connection with [`store.connect()`](../store.py#L37-L44), and hands it to the command. `crawl` writes to the database; `search`, `market`, `companies` and `serve` only read it.

## 2. The crawl loop: [`crawl()`](../jobscout.py#L44-L81)

For each board in `companies.json`, the crawl fetches, loads and then closes what disappeared. A failure is caught per board and listed at the end, and the `continue` skips the closing step, so a board that is down during a crawl doesn't get all of its jobs marked closed.

From [lines 50 to 61](../jobscout.py#L50-L61):

```python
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
```

## 3. Polite requests: [`get_json()`](../sources.py#L109-L115)

Every source goes through one function: it waits half a second (or the gap a source passes in, one second between Workable boards), names the tool in its User-Agent, and times out after 30 seconds.

From [`get_json()`](../sources.py#L109-L115):

```python
def get_json(url: str, params: dict | None = None, gap: float = REQUEST_GAP_S):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    time.sleep(gap)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)
```

## 4. One source's quirks: [`parse_ashby()`](../sources.py#L184-L204)

Each parser maps one API's fields into the shared shape. Ashby's shows the kind of cleaning involved: salaries are kept only when they are annual and in US dollars, and the remote flag comes from `workplaceType` when it is present, because `isRemote` is also set on hybrid jobs.

From [lines 187 to 199](../sources.py#L187-L199):

```python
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
```

## 5. The shared job shape: [`make_job()`](../sources.py#L118-L133)

`make_job()` builds the one dict every source returns. When a source gives no remote flag, it looks for words like "remote" or "anywhere" in the location and title, and when it gives no salary, it looks for a dollar range in the description.

From [lines 122 to 128](../sources.py#L127-L133):

```python
    if not job["remote"]:
        job["remote"] = bool(REMOTE_RE.search(f"{job['location']} {job['title']}"))
    if job["salary_min"] is None:
        lo, hi = parse_salary_text(job["description"])
        if lo:
            job.update(salary_min=lo, salary_max=hi, salary_source="parsed from text")
    return job
```

## 6. Repairing salaries: [`sane_annual_usd()`](../sources.py#L84-L100)

Boards sometimes give thousands (230 to 350 meaning $230k to $350k) or a typo in one end. This turns those into plausible annual ranges and drops anything that still isn't one, rather than let it skew medians.

From [lines 83 to 95](../sources.py#L88-L100):

```python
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
```

## 7. Loading: [`upsert()`](../store.py#L86-L110)

Each job is inserted, or refreshed if its id is known (`first_seen` is kept). Its index row is read before and after the write, and only a change in title, company or description rewrites it, at the job's own rowid.

From [lines 105 to 110](../store.py#L105-L110):

```python
        after = _indexed(conn, j["id"])
        if after != before:
            conn.execute("INSERT OR REPLACE INTO jobs_fts (rowid, id, title, company, description) "
                         "VALUES (?,?,?,?,?)", after)
    conn.commit()
    return new
```

## 8. History: [`close_missing()`](../store.py#L113-L118)

After a board is loaded, any of its jobs whose `last_seen` is older than this crawl has been taken down, so it is marked closed rather than deleted.

From [`close_missing()`](../store.py#L113-L118):

```python
def close_missing(conn: sqlite3.Connection, id_prefix: str, seen_at: str) -> int:
    """A board was crawled; anything from it not seen this time has been taken down."""
    cur = conn.execute("UPDATE jobs SET active=0 WHERE id LIKE ? AND last_seen < ? AND active=1",
                       (id_prefix + "%", seen_at))
    conn.commit()
    return cur.rowcount
```

## 9. A one-time index migration: [`rebuild_fts()`](../store.py#L47-L66)

[`connect()`](../store.py#L37-L44) checks `PRAGMA user_version`. An older database, whose index rows don't sit at their jobs' rowids, is rebuilt once: inside one transaction the index is dropped, refilled from `jobs` at matching rowids, merged into one segment, and stamped with the new version.

From [lines 52 to 60](../store.py#L52-L60):

```python
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TABLE IF EXISTS jobs_fts")
        conn.execute(FTS_DDL)
        conn.execute("INSERT INTO jobs_fts (rowid, id, title, company, description) "
                     "SELECT rowid, id, title, company, description FROM jobs")
        conn.execute("INSERT INTO jobs_fts (jobs_fts) VALUES ('optimize')")  # merge into one segment
        conn.execute(f"PRAGMA user_version = {FTS_KEYED_BY_ROWID}")
```

## 10. From Adzuna parameters to FTS5: [`build_match()`](../store.py#L127-L142)

Every term is quoted, so user input can't inject FTS5 syntax. `what` terms are joined with AND, `what_or` terms become one OR group, each `what_exclude` term wraps the expression in a NOT, and `title_only` scopes it to the title column.

From [lines 130 to 142](../store.py#L130-L142):

```python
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
```

## 11. One result per job: [`search()`](../store.py#L145-L199)

The filters become one SQL query. The matching rows are then collapsed by fingerprint, keeping the copy from the best source, sorted by relevance, date or salary, and cut to the requested page.

From [lines 175 to 181](../store.py#L175-L181):

```python
    # Collapse duplicates across sources, keeping the best source.
    best: dict[str, dict] = {}
    for r in rows:
        cur = best.get(r["fingerprint"])
        if cur is None or SOURCE_PRIORITY.get(r["source"], 9) < SOURCE_PRIORITY.get(cur["source"], 9):
            best[r["fingerprint"]] = r
    rows = list(best.values())
```

## 12. The local API: [`make_handler()`](../jobscout.py#L225-L254)

`serve` binds to 127.0.0.1 and answers `/v1/api/jobs/<country>/search/<page>` with the same parameters and field names as Adzuna ([`to_adzuna_shape()`](../store.py#L202-L212)), plus a company leaderboard. Any other path gets a 404 with an example URL.

## 13. The market report: [`market()`](../jobscout.py#L133-L220)

The report classifies each open job by title ([`classify()`](../jobscout.py#L86-L90)), groups the roles into families, counts how often each skill appears, and writes tables for roles, skills, gaps, top companies and the newest remote jobs. A company naming its own product is not counted toward that skill:

From [`skill_hits()`](../jobscout.py#L111-L120):

```python
def skill_hits(jobs: list[dict], skills: dict[str, re.Pattern]) -> dict[str, set[int]]:
    """For each skill, the indexes of the jobs that ask for it (title or description).

    A company naming its own product doesn't count: every Databricks posting says
    "Databricks" and every Snowflake posting says "Snowflake", which says nothing about
    what the rest of the market wants."""
    texts = [f"{j['title']}\n{j['description']}" for j in jobs]
    companies = [j["company"]["display_name"] or "" for j in jobs]
    return {s: {i for i, t in enumerate(texts) if pat.search(t) and not pat.search(companies[i])}
            for s, pat in skills.items()}
```

## 14. A test that watches the SQL: [`test_reupserted_job_keeps_exactly_one_fts_row`](../tests/test_jobscout.py#L129-L147)

To prove an unchanged job causes no index writes, the test records every SQL statement SQLite runs during a re-load, through the connection's trace callback, and asserts none of them touches `jobs_fts`. Then it changes the description and checks that the old text left the index.

From [lines 136 to 142](../tests/test_jobscout.py#L136-L142):

```python
        sql = []
        self.conn.set_trace_callback(sql.append)
        store.upsert(self.conn, [job], store.now_iso())  # unchanged: its FTS row is not rewritten
        self.conn.set_trace_callback(None)
        fts_writes = [s for s in sql if re.match(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b.*jobs_fts", s, re.I | re.S)]
        self.assertEqual(fts_writes, [])
        self.assertEqual(fts_rowids(), [rowid])
```

## Where to go next

- [Design decisions and trade-offs](../ARCHITECTURE.md#design-decisions-and-trade-offs), with what each choice costs
- [All the tests](../tests/test_jobscout.py)
- [The role and skill patterns](../market.json)
