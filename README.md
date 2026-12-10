# jobscout

[![tests](https://github.com/kevinmastascusa/jobscout/actions/workflows/tests.yml/badge.svg)](https://github.com/kevinmastascusa/jobscout/actions/workflows/tests.yml)

Your own job search engine, built the way Adzuna works: crawl many sources, normalize them into one database, de-duplicate, and search. It uses only public, documented sources:

- **Company job boards:** Greenhouse, Lever, Ashby and Workable public job-board APIs (full descriptions, often salary ranges)
- **Hacker News "Who is hiring?"**, the latest monthly thread, via the HN Algolia API
- **Remotive** remote-jobs API, one unfiltered call per crawl (their terms: link back to Remotive and name it as the source; at most about 4 calls a day, never more than 2 a minute)

It tracks three families of roles: **AI roles** (forward deployed / solutions, AI security and governance, inference, research, AI/LLM engineer), **data roles** (data engineering, analytics engineering, BI / data warehouse, ETL / data integration, data governance / quality, data scientist, data analyst) and **cloud roles** (cloud and infrastructure, network and systems administration, SRE, DevOps, IT support).

No API keys, no signup, no third-party packages (Python 3.11+ standard library). It does not scrape LinkedIn, Indeed or other sites whose terms forbid it.

<!-- showcase:start -->
## How it's built

jobscout is a small ETL pipeline in standard-library Python. [`crawl()`](jobscout.py#L44-L81) pulls postings from six public job APIs, [`sources.py`](sources.py) turns each posting into one normalized job shape, and [`store.py`](store.py) loads the jobs into SQLite with a full-text index. Search, the market report and the local API all read that one table.

```mermaid
flowchart LR
  apis(["Greenhouse, Lever, Ashby, Workable, HN, Remotive"]) --> parse["sources.py: parse and normalize"]
  parse --> load["store.upsert()"]
  load --> db[("jobs.db: jobs + jobs_fts")]
  db --> search["store.search()"]
  search --> cli["CLI search"]
  search --> api["serve: Adzuna-style API"]
  search --> report["market report"]
```

**Why it's built this way**

- **Clean data where it enters.** Salaries listed in thousands or with a typo in one end are repaired, ranges in other currencies are dropped, and Ashby's remote flag is ignored for hybrid jobs, so a Korean won range no longer reads as a $230M salary. [`sane_annual_usd()`](sources.py#L84-L100)
- **History instead of deletes.** Every sighting refreshes `last_seen`. A job missing from its board's next crawl is marked closed, not removed, and a board that fails to load closes nothing. [`close_missing()`](store.py#L113-L118)
- **The search index is rewritten only when a job's text changes.** Index rows share the job's rowid, so re-crawling an unchanged job costs no index write. The code notes that the earlier layout made a 10k-job crawl take 30 minutes. [`upsert()`](store.py#L86-L110)
- **One result per job across sources.** The same posting on a company board and on Hacker News collapses by a company-and-title fingerprint, keeping the company board's copy. [`search()`](store.py#L145-L199)
- **Polite by default.** Every request waits half a second, Workable boards are read one a second to stay under Workable's published limit, and Remotive gets one call per crawl because its terms allow about four a day. [`get_json()`](sources.py#L109-L115)

**Stack:** Python standard library only (`sqlite3` with FTS5, `urllib`, `http.server`). No API keys.

**Run the tests** (offline, no network needed):

```bash
python -m unittest discover -s tests
```

**Search** a database built by `python jobscout.py crawl`, which calls the live APIs:

```bash
python jobscout.py search --what "dbt" --remote -n 2
```

**Go deeper:** [Architecture and design decisions](ARCHITECTURE.md) · [Code tour](docs/CODE_TOUR.md) · every command in [Commands](#commands)
<!-- showcase:end -->

## Commands

```bash
python jobscout.py crawl                    # refresh data/jobs.db (about 2 minutes)
python jobscout.py search --what "agents evals" --remote
python jobscout.py search --what-phrase "forward deployed" --sort date -n 30
python jobscout.py search --what llm --what-exclude sales --salary-min 150000
python jobscout.py market                   # writes out/market-DATE.md
python jobscout.py companies                # who has the most open jobs
python jobscout.py serve                    # Adzuna-style API on 127.0.0.1:8899
```

Search parameters mirror Adzuna's (`what`, `what_phrase`, `what_or`, `what_exclude`, `title_only`, `max_days_old`, `salary_min`, `sort_by`), and `serve` answers `/v1/api/jobs/us/search/{page}` with Adzuna-shaped JSON, so code written for Adzuna can point here instead.

### In a codespace

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/kevinmastascusa/jobscout)

The repo has a [dev container](.devcontainer/devcontainer.json): a description of a ready-made Linux environment that GitHub Codespaces and VS Code can start. It is a plain Python 3.13 image, because jobscout needs nothing installed, and creating it runs the tests once.

## Files you edit

- `companies.json`: which company boards to crawl. Find a company's token in its careers URL (`boards.greenhouse.io/<token>`, `jobs.lever.co/<token>`, `jobs.ashbyhq.com/<token>`, `apply.workable.com/<token>`). Crawls report boards that 404.
- `market.json`: role groups (matched on job title, first match wins), `role_families` (which groups count as AI, data or cloud roles) and skills (matched on the full description). A company naming its own product doesn't count toward that skill (every Databricks posting says "Databricks"). Keep each tool name matching exactly one skill; a test checks that.
- `my_skills.json`: your own skills, for the gap analysis in the market report. It stays out of git; start by copying `my_skills.example.json`.

## How it handles changes over time

Each crawl updates `last_seen`. A job missing from its company's board on the next crawl is marked closed, so the database keeps history (what was open when). The same job listed on a company board and on HN collapses into one result, keeping the company board version.

## Limits

Coverage is the companies you list plus HN and Remotive, not the whole market. Data warehousing and BI jobs at ordinary employers (hospitals, insurers, banks) mostly sit on Workday or iCIMS, which have no public API, so those roles are under-counted. SmartRecruiters boards are not read either: its API host's robots.txt disallows every crawler except LinkedIn's. Skill matching is keyword-based, so treat percentages as comparisons between skills, not exact numbers. Salary medians come from listed ranges only (many from high-cost cities).

## Tests

```bash
python -m unittest discover -s tests
```

[GitHub Actions](.github/workflows/tests.yml) runs these tests on every push to main and every pull request, on Python 3.11, 3.12 and 3.13. Nothing is installed first, because jobscout has no third-party packages.
