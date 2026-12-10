<!-- showcase:managed -->
# Architecture

jobscout collects job postings from public, keyless job APIs, normalizes them into one SQLite table, and answers searches, a market report and an Adzuna-style HTTP API from that table. It runs locally on the Python standard library. The entry point is [`main()`](jobscout.py#L259-L303): [`crawl()`](jobscout.py#L44-L81) fills the database, and every other command reads it.

## Components

```mermaid
flowchart LR
  subgraph apis["Public job APIs"]
    boards(["Greenhouse, Lever, Ashby, Workable boards"])
    hn(["HN Who is hiring, via Algolia"])
    remotive(["Remotive"])
  end
  subgraph src["sources.py"]
    fetch["fetch_* and parse_*"]
    norm["make_job(): one job shape"]
  end
  subgraph st["store.py"]
    upsert["upsert() and close_missing()"]
    db[("jobs.db: jobs + jobs_fts")]
    search["search(): match, dedupe, sort, page"]
  end
  crawl["jobscout.py: crawl()"]
  crawl --> fetch
  boards --> fetch
  hn --> fetch
  remotive --> fetch
  fetch --> norm
  norm --> upsert
  upsert --> db
  db --> search
  search --> cli["CLI search"]
  search --> api["serve: Adzuna-style API"]
  search --> report["market(): report in out/"]
```

| Part | Does | Code |
|---|---|---|
| Crawl | reads `companies.json`, calls every board and the two feeds, loads what each returns, and closes board jobs that disappeared | [`crawl()`](jobscout.py#L44-L81) |
| Board connectors | one fetcher and one parser each for Greenhouse, Lever, Ashby and Workable | [`BOARD_FETCHERS`](sources.py#L256-L257) |
| Feeds | Hacker News "Who is hiring?" and Remotive | [`fetch_hn_whos_hiring()`](sources.py#L286-L294), [`fetch_remotive()`](sources.py#L311-L323) |
| Normalizing | one job dict for every source, with remote and salary filled in from text when the source left them out | [`make_job()`](sources.py#L118-L133) |
| Loading | inserts or refreshes jobs and keeps the full-text index in step | [`upsert()`](store.py#L86-L110) |
| History | marks a board's jobs that were not seen in this crawl as closed | [`close_missing()`](store.py#L113-L118) |
| Search | Adzuna-style filters, de-duplication across sources, sorting and paging | [`search()`](store.py#L145-L199) |
| Market report | role groups, skill shares, gaps, top companies and the newest remote jobs, written to `out/` | [`market()`](jobscout.py#L133-L220) |
| API | answers Adzuna's search URL shape on localhost | [`make_handler()`](jobscout.py#L225-L254) |

## Data flow

One crawl:

```mermaid
sequenceDiagram
  participant C as crawl()
  participant S as sources.py
  participant A as job APIs
  participant D as store.py and jobs.db
  loop each board in companies.json
    C->>S: fetch the board
    S->>A: GET after a half-second pause, a second for Workable
    A-->>S: JSON postings
    S-->>C: normalized jobs
    C->>D: upsert(jobs)
    C->>D: close_missing(board)
  end
  C->>S: the Hacker News thread, then Remotive
  S-->>C: normalized jobs
  C->>D: upsert(jobs)
  Note over C: boards that failed are listed at the end and close nothing
```

1. [`crawl()`](jobscout.py#L44-L81) reads [`companies.json`](companies.json) and walks [`BOARD_FETCHERS`](sources.py#L256-L257) for Greenhouse, Lever, Ashby and Workable.
2. Every request goes through [`get_json()`](sources.py#L109-L115), which pauses first (half a second, or the gap a source passes in, one second for Workable) and sends a User-Agent that names the tool.
3. A parser such as [`parse_lever()`](sources.py#L155-L177) maps the source's fields into [`make_job()`](sources.py#L118-L133), which trims the text and fills in remote and salary when the source left them out.
4. [`upsert()`](store.py#L86-L110) inserts new jobs or refreshes known ones, keeping `first_seen`, and rewrites a job's index row only when its text changed.
5. [`close_missing()`](store.py#L113-L118) marks that board's jobs not seen in this crawl as closed. A board that fails to load is recorded, skips this step, and the crawl moves on ([lines 52 to 58](jobscout.py#L52-L58)).
6. The Hacker News thread and Remotive are fetched last and loaded the same way, without the closing step.
7. The crawl prints new and closed counts per board, the number of open jobs, and the boards it could not read.

## Data model

```mermaid
erDiagram
  JOBS ||--|| JOBS_FTS : "same rowid"
  JOBS {
    text id PK "source-prefixed id"
    text source
    text company
    text title
    integer remote
    real salary_min
    real salary_max
    text fingerprint "company and title, normalized"
    text first_seen
    text last_seen
    integer active
  }
  JOBS_FTS {
    text id "stored, not searched"
    text title
    text company
    text description
  }
```

The [`jobs`](store.py#L15-L26) table holds one row per posting per source, keyed by an id such as `lever:<board>:<posting id>`. The full-text table [`jobs_fts`](store.py#L13) is an FTS5 index over title, company and description, one row per job at the job's own rowid. [`fingerprint()`](store.py#L73-L77) lowercases the company and title, drops suffixes such as Inc and LLC, and strips punctuation, so the same job from two sources gets the same key. The database records its index layout in `PRAGMA user_version` ([`FTS_KEYED_BY_ROWID`](store.py#L28-L31)).

Two JSON files steer the work: [`companies.json`](companies.json) lists the boards to crawl, and [`market.json`](market.json) holds the role groups (matched on the job title, first match wins), the role families and the skill patterns for the report. A person's own skills go in a local `my_skills.json` that git ignores, in the format of [`my_skills.example.json`](my_skills.example.json), read by [`my_skills()`](jobscout.py#L123-L130).

## Code map

| File | What's there |
|---|---|
| [`jobscout.py`](jobscout.py) | the CLI ([L259-L303](jobscout.py#L259-L303)), the crawl ([L44-L81](jobscout.py#L44-L81)), the report helpers and the market report ([L86-L220](jobscout.py#L86-L220)), and the API handler ([L225-L254](jobscout.py#L225-L254)) |
| [`sources.py`](sources.py) | HTML-to-text and salary helpers ([L39-L115](sources.py#L39-L115)), the shared job shape ([L118-L133](sources.py#L118-L133)), the board connectors ([L138-L257](sources.py#L138-L257)), Hacker News ([L262-L294](sources.py#L262-L294)) and Remotive ([L299-L323](sources.py#L299-L323)) |
| [`store.py`](store.py) | the schema and the index migration ([L10-L66](store.py#L10-L66)), loading and history ([L73-L118](store.py#L73-L118)), search and the Adzuna result shape ([L123-L212](store.py#L123-L212)), and the company leaderboard ([L215-L218](store.py#L215-L218)) |
| [`tests/test_jobscout.py`](tests/test_jobscout.py) | offline tests for the parsers, the store, the live config and the report |
| [`companies.json`](companies.json) | the boards to crawl, by board token |
| [`market.json`](market.json) | role groups, role families and skill patterns |
| [`my_skills.example.json`](my_skills.example.json) | the format of the local, untracked `my_skills.json` |
| [`.github/workflows/tests.yml`](.github/workflows/tests.yml) | CI: the tests on every push to main and every pull request, on Python 3.11, 3.12 and 3.13 |
| [`.devcontainer/devcontainer.json`](.devcontainer/devcontainer.json) | the dev container: a plain Python 3.13 image that runs the tests when it is created |

## Design decisions and trade-offs

### Only public, documented APIs, at a polite pace

**What:** every source is a public, keyless JSON API ([docstring](sources.py#L1-L19)). [`get_json()`](sources.py#L109-L115) waits `REQUEST_GAP_S` (half a second) before each request and names the tool in its User-Agent. Workable boards are read one a second (`WORKABLE_GAP_S`, [`fetch_workable()`](sources.py#L250-L253)). Remotive gets one unfiltered call per crawl, and any search terms are spaced `REMOTIVE_GAP_S` (31 seconds) apart ([`fetch_remotive()`](sources.py#L311-L323)).
**Why:** the [docstring](sources.py#L14-L15) records Remotive's terms: link back to Remotive and name it as the source, at most about 4 calls a day, never more than 2 a minute. The market report names and links Remotive as a source ([`market()`](jobscout.py#L133-L220)). Workable's API FAQ allows 10 requests per 10 seconds ([docstring](sources.py#L11-L12)). SmartRecruiters is not used: its Posting API is documented for customers' own career sites, and its API host's robots.txt disallows every crawler except LinkedIn's ([docstring](sources.py#L17-L18)).
**Trade-off:** coverage is the boards listed in `companies.json` plus the two feeds. Employers whose jobs sit on Workday or iCIMS, which have no public API, or on SmartRecruiters, are missed.

### Clean the data where it enters

**What:** [`make_job()`](sources.py#L118-L133) gives every source the same fields and fills in remote and salary from the text when the source left them out. [`sane_annual_usd()`](sources.py#L84-L100) repairs ranges given in thousands or with a typo in one end, swaps reversed ends, and drops anything outside $20,000 to $1,500,000. Lever and Ashby ranges in other currencies are dropped ([Lever](sources.py#L165-L166), [Ashby](sources.py#L190-L192)), and Ashby's `workplaceType` wins over its `isRemote` flag ([lines 197 to 199](sources.py#L197-L199)). Workable lists a job once per location; [`parse_workable()`](sources.py#L220-L247) merges those rows into one job, keeps Workable's remote flag even when the title says "Remote", and keeps a dollar range from the text only for a job in the US.
**Why:** the comments say other currencies would read as huge dollar amounts and that Ashby sets `isRemote` on hybrid jobs too. For Workable they note that `make_job()` would also count "remote" in a title, and that a dollar sign outside the US is rarely US dollars. A test keeps the real case of a Korean won range that once read as $230M ([test](tests/test_jobscout.py#L60-L65)).
**Trade-off:** pay outside that window, and pay in other currencies, is left out of medians rather than converted.

### Keep history: close jobs, don't delete them

**What:** [`upsert()`](store.py#L86-L110) refreshes `last_seen` and sets `active` each time a job is seen, and keeps `first_seen`. After each board, [`close_missing()`](store.py#L113-L118) marks that board's jobs that were not seen in this crawl as closed. A board that fails to load skips that step ([lines 52 to 58](jobscout.py#L52-L58)).
**Why:** the README: the database keeps history, what was open when.
**Trade-off:** Hacker News and Remotive posts never go through the closing step, so they stay marked open, and only a search's age filter leaves old ones out.

### Rewrite the search index only when a job's text changes

**What:** each full-text row sits at its job's rowid. [`upsert()`](store.py#L86-L110) reads a job's indexed fields before and after the write and replaces its index row only when they differ. On an older database, [`connect()`](store.py#L37-L44) rebuilds the index once with [`rebuild_fts()`](store.py#L47-L66), inside one transaction, and records the new layout in `PRAGMA user_version`.
**Why:** the [comment](store.py#L28-L30): index rows used to be found by id, an unindexed column, so each lookup scanned the whole index, and a crawl of 10k jobs took 30 minutes.
**Trade-off:** two extra reads per job on every load, in exchange for no index writes for unchanged jobs. A test checks both cases ([test](tests/test_jobscout.py#L129-L147)).

### One result per job across sources

**What:** [`search()`](store.py#L145-L199) groups matching rows by fingerprint and keeps the copy from the most complete source, by [`SOURCE_PRIORITY`](store.py#L33-L34): company boards first, then Remotive, then Hacker News.
**Why:** the comment above it: when the same job appears in several sources, keep the most complete one.
**Trade-off:** two openings with the same title at the same company, for example in two cities, collapse into one result.

### Adzuna's interface on a local database

**What:** search takes Adzuna's parameter names, and [`build_match()`](store.py#L127-L142) turns them into an FTS5 query with quoted terms. Results come back with Adzuna's field names ([`to_adzuna_shape()`](store.py#L202-L212)), and `serve` answers Adzuna's search URL on 127.0.0.1 ([`make_handler()`](jobscout.py#L225-L254)).
**Why:** the docstring of [`to_adzuna_shape()`](store.py#L202-L212): same field names as Adzuna, so code written for Adzuna works unchanged.
**Trade-off:** [`search()`](store.py#L145-L199) reads every matching row into memory to de-duplicate and sort, then returns one page, so paging is not pushed down into SQL.

### Count skills by what employers ask for, not what they sell

**What:** roles are matched on the title, and the first matching group wins ([`classify()`](jobscout.py#L86-L90)). Skills are matched on the title and full description, and a company naming its own product doesn't count toward that skill ([`skill_hits()`](jobscout.py#L111-L120)).
**Why:** the docstring of [`skill_hits()`](jobscout.py#L111-L120): every Databricks posting says "Databricks", which says nothing about what the rest of the market wants.
**Trade-off:** matching is by keyword, so the shares compare skills with each other rather than measure exact demand.

## Testing

The tests run offline: Greenhouse, Lever, Ashby and Hacker News each have a small fixture ([lines 16 to 35](tests/test_jobscout.py#L16-L35)), Workable has one next to its tests ([lines 374 to 391](tests/test_jobscout.py#L374-L391)), and the Remotive tests replace the network call with a mock. Run them with:

```bash
python -m unittest discover -s tests
```

What they pin down:

- the parsers: HTML unescaping, listed and parsed salaries, other currencies dropped, thousands and typos repaired, hybrid Ashby jobs not counted as remote, and the Hacker News header split into fields ([`ParserTests`](tests/test_jobscout.py#L38-L89));
- the store: query translation, filters, the Adzuna shape, a Hacker News copy collapsing into the board listing, an unchanged job causing no index writes (seen through SQLite's trace callback), the one-time migration of an old database with an FTS integrity check, closing missing jobs, and the report's sections ([`StoreTests`](tests/test_jobscout.py#L92-L202));
- the live `market.json`: data, AI and cloud titles landing in the right groups, look-alike titles kept out, every role in exactly one family, each tool name triggering exactly one skill, and skill lists using real skill names ([`MarketConfigTests`](tests/test_jobscout.py#L205-L344));
- a company naming its own product not counting ([test](tests/test_jobscout.py#L348-L356)), and Remotive getting one call by default and spaced calls for search terms ([`RemotiveTests`](tests/test_jobscout.py#L359-L371));
- Workable: one job from its rows for each location, a salary only from a US job's text, Workable's remote flag over the title, the documented endpoint read one board a second, `get_json()` waiting the gap it is given, and a Workable listing winning de-duplication ([`WorkableTests`](tests/test_jobscout.py#L394-L446)).

Not covered by tests: the live APIs, the crawl loop itself, the HTTP server and the CLI output.

[GitHub Actions](.github/workflows/tests.yml) runs these tests on every push to main and every pull request, once for each of Python 3.11, 3.12 and 3.13.

## Limits

- Coverage is the listed boards plus Hacker News and Remotive, not the whole market; employers on Workday, iCIMS or SmartRecruiters are missed.
- Hacker News and Remotive posts are never marked closed, so older ones stay in results unless a search filters by age.
- Hacker News fields are guessed from the first line of each comment ([`parse_hn_comment()`](sources.py#L266-L283)), so an unusual header can put text in the wrong field.
- Openings with the same title at the same company collapse into one result.
- Skill matching is keyword-based, and salary medians use listed ranges only.
- Search loads all matches into memory before paging.
