"""Offline tests: parsers, search translation, dedupe, the live market.json and the market report."""

import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import jobscout  # noqa: E402
import sources  # noqa: E402
import store  # noqa: E402

GREENHOUSE = {"jobs": [{
    "id": 1, "title": "Forward Deployed Engineer", "absolute_url": "https://x/1",
    "location": {"name": "Remote - US"}, "updated_at": "2026-11-01T00:00:00Z",
    "content": "&lt;p&gt;Build &lt;b&gt;LLM agents&lt;/b&gt; with customers. Python. $150,000 - $190,000&lt;/p&gt;",
}]}
LEVER = [{
    "id": "abc", "text": "AI Engineer", "hostedUrl": "https://x/abc", "workplaceType": "onsite",
    "categories": {"location": "New York, NY"}, "createdAt": 1762000000000,
    "descriptionPlain": "Own evals and RAG.", "lists": [{"text": "You have", "content": "<li>PyTorch</li>"}],
    "salaryRange": {"min": 160000, "max": 200000, "interval": "per-year-salary"},
}]
ASHBY = {"jobs": [{
    "id": "z9", "title": "AI Governance Lead", "location": "Philadelphia", "isRemote": True,
    "descriptionPlain": "Guardrails and HIPAA for agents.", "jobUrl": "https://x/z9",
    "publishedAt": "2026-11-02T00:00:00Z",
    "compensation": {"summaryComponents": [{"compensationType": "Salary", "interval": "1 YEAR",
                                            "minValue": 140000, "maxValue": 180000}]},
}]}
HN_COMMENT = {"id": 42, "created_at": "2026-11-03T00:00:00Z",
              "text": "Acme AI | Senior ML Engineer | REMOTE (US) | $170k-$210k<p>We build agents."}


class ParserTests(unittest.TestCase):
    def test_greenhouse_unescapes_html_and_parses_salary_from_text(self):
        j = sources.parse_greenhouse("acme", "Acme", GREENHOUSE)[0]
        self.assertEqual(j["id"], "greenhouse:acme:1")
        self.assertIn("LLM agents", j["description"])
        self.assertNotIn("<", j["description"])
        self.assertTrue(j["remote"])
        self.assertEqual((j["salary_min"], j["salary_max"]), (150000, 190000))
        self.assertEqual(j["salary_source"], "parsed from text")

    def test_lever_joins_lists_and_uses_listed_salary(self):
        j = sources.parse_lever("acme", "Acme", LEVER)[0]
        self.assertIn("PyTorch", j["description"])
        self.assertFalse(j["remote"])
        self.assertEqual(j["salary_source"], "listed")
        self.assertTrue(j["posted"].startswith("2025-11-01"))

    def test_ashby_reads_compensation_and_remote_flag(self):
        j = sources.parse_ashby("acme", "Acme", ASHBY)[0]
        self.assertTrue(j["remote"])
        self.assertEqual(j["salary_max"], 180000)

    def test_ashby_non_usd_salary_is_dropped(self):
        # Real case: Cohere's Korea FDE role lists KRW 230M-315M, which read as $230M before.
        comp = {"summaryComponents": [{"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "KRW",
                                       "minValue": 230000000, "maxValue": 315000000}]}
        j = sources.parse_ashby("acme", "Acme", {"jobs": [dict(ASHBY["jobs"][0], compensation=comp)]})[0]
        self.assertIsNone(j["salary_min"]); self.assertIsNone(j["salary_source"])

    def test_lever_non_usd_salary_is_dropped(self):
        data = [dict(LEVER[0], salaryRange={"min": 5600000, "max": 7350000, "interval": "per-year-salary", "currency": "INR"})]
        self.assertIsNone(sources.parse_lever("acme", "Acme", data)[0]["salary_min"])

    def test_salary_in_thousands_and_typos_are_cleaned(self):
        self.assertEqual(sources.sane_annual_usd(230, 350), (230000, 350000))      # Replit lists $k
        self.assertEqual(sources.sane_annual_usd(195, 415000), (195000, 415000))   # Cohere typo
        self.assertEqual(sources.sane_annual_usd(230000000, 315000000), (None, None))
        self.assertEqual(sources.sane_annual_usd(5, 9), (None, None))

    def test_ashby_hybrid_job_is_not_remote_even_if_isremote_is_true(self):
        data = {"jobs": [dict(ASHBY["jobs"][0], isRemote=True, workplaceType="Hybrid", location="New York City")]}
        self.assertFalse(sources.parse_ashby("acme", "Acme", data)[0]["remote"])

    def test_hn_comment_header_is_split_into_fields(self):
        j = sources.parse_hn_comment(HN_COMMENT)
        self.assertEqual(j["company"], "Acme AI")
        self.assertEqual(j["title"], "Senior ML Engineer")
        self.assertTrue(j["remote"])
        self.assertEqual(j["salary_min"], 170000)

    def test_hn_comment_without_header_is_skipped(self):
        self.assertIsNone(sources.parse_hn_comment({"id": 1, "text": "Is anyone hiring juniors?"}))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = store.connect(Path(self.tmp.name) / "t.db")
        jobs = (sources.parse_greenhouse("acme", "Acme", GREENHOUSE)
                + sources.parse_lever("acme", "Acme", LEVER)
                + sources.parse_ashby("acme", "Acme", ASHBY))
        store.upsert(self.conn, jobs, store.now_iso())

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_match_expression(self):
        self.assertEqual(store.build_match(what="llm agents"), '"llm" AND "agents"')
        self.assertEqual(store.build_match(what="ai", what_exclude="sales"), '("ai") NOT "sales"')

    def test_search_words_remote_and_exclude(self):
        self.assertEqual(store.search(self.conn, what="agents")["count"], 2)
        self.assertEqual(store.search(self.conn, what="agents", remote=True)["count"], 2)
        self.assertEqual(store.search(self.conn, what="agents", what_exclude="hipaa")["count"], 1)
        self.assertEqual(store.search(self.conn, what_phrase="forward deployed", title_only=True)["count"], 1)

    def test_salary_filter_and_adzuna_shape(self):
        res = store.search(self.conn, salary_min=195000)
        self.assertEqual(res["count"], 1)
        r = res["results"][0]
        self.assertEqual(r["company"]["display_name"], "Acme")
        self.assertIn("redirect_url", r)

    def test_duplicate_from_hn_collapses_into_board_listing(self):
        dup = dict(sources.parse_lever("acme", "Acme", LEVER)[0], id="hn:999", source="hn")
        store.upsert(self.conn, [dup], store.now_iso())
        res = store.search(self.conn, what="evals")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["source"], "lever")

    def test_reupserted_job_keeps_exactly_one_fts_row(self):
        job = sources.parse_lever("acme", "Acme", LEVER)[0]
        rowid = self.conn.execute("SELECT rowid FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]

        def fts_rowids():
            return [r[0] for r in self.conn.execute("SELECT rowid FROM jobs_fts WHERE id=?", (job["id"],))]

        sql = []
        self.conn.set_trace_callback(sql.append)
        store.upsert(self.conn, [job], store.now_iso())  # unchanged: its FTS row is not rewritten
        self.conn.set_trace_callback(None)
        fts_writes = [s for s in sql if re.match(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b.*jobs_fts", s, re.I | re.S)]
        self.assertEqual(fts_writes, [])
        self.assertEqual(fts_rowids(), [rowid])

        store.upsert(self.conn, [dict(job, description="Own evals on Kubernetes.")], store.now_iso())  # changed
        self.assertEqual(fts_rowids(), [rowid])
        self.assertEqual(store.search(self.conn, what="kubernetes")["count"], 1)
        self.assertEqual(store.search(self.conn, what="pytorch")["count"], 0)  # the old text left the index

    def test_old_database_gets_fts_rowids_matching_jobs(self):
        # Before 2026-11-26 every crawl deleted a job's FTS row by id and inserted a new one,
        # so FTS rowids drifted away from jobs rowids, and user_version stayed 0.
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(store.SCHEMA)
        rows = self.conn.execute("SELECT * FROM jobs ORDER BY rowid").fetchall()
        for n, r in enumerate(rows):
            old.execute(f"INSERT INTO jobs VALUES ({','.join('?' * len(r))})", tuple(r))
            old.execute("INSERT INTO jobs_fts (rowid, id, title, company, description) VALUES (?,?,?,?,?)",
                        (900 - n, r["id"], r["title"], r["company"], r["description"]))
        old.commit()
        old.close()

        conn = store.connect(path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], store.FTS_KEYED_BY_ROWID)
            pairs = conn.execute("SELECT j.rowid AS job, f.rowid AS fts FROM jobs j "
                                 "LEFT JOIN jobs_fts f ON f.id = j.id ORDER BY j.rowid").fetchall()
            self.assertEqual([p["fts"] for p in pairs], [p["job"] for p in pairs])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs_fts").fetchone()[0], len(rows))
            conn.execute("INSERT INTO jobs_fts (jobs_fts, rank) VALUES ('integrity-check', 1)")
            self.assertEqual(store.search(conn, what="agents")["count"], 2)
        finally:
            conn.close()

    def test_jobs_missing_from_a_recrawl_are_closed(self):
        later = "2999-01-01T00:00:00+00:00"
        store.upsert(self.conn, sources.parse_lever("acme", "Acme", LEVER), later)
        closed = store.close_missing(self.conn, "greenhouse:acme:", later)
        self.assertEqual(closed, 1)
        self.assertEqual(store.search(self.conn, what_phrase="forward deployed")["count"], 0)

    def test_market_report_runs(self):
        jobscout.OUT = Path(self.tmp.name) / "out"
        path = jobscout.market(self.conn)
        text = path.read_text(encoding="utf-8")
        self.assertIn("Forward Deployed / Solutions", text)
        self.assertIn("Your biggest gaps", text)

    def test_market_report_has_a_data_section(self):
        data_job = {"jobs": [{
            "id": 7, "title": "Senior Data Engineer", "absolute_url": "https://x/7",
            "location": {"name": "Remote - US"}, "updated_at": "2026-11-20T00:00:00Z",
            "content": "Build dbt models on Snowflake and orchestrate them with Airflow.",
        }]}
        store.upsert(self.conn, sources.parse_greenhouse("dataco", "DataCo", data_job), store.now_iso())
        jobscout.OUT = Path(self.tmp.name) / "out"
        text = jobscout.market(self.conn).read_text(encoding="utf-8")
        self.assertIn("| Data | Data Engineering | 1 | 100% |", text)
        self.assertIn("## Skills asked for in data roles", text)
        self.assertIn("## Your biggest gaps for data roles", text)
        self.assertIn("**dbt**: in 100% of data jobs", text)
        self.assertIn("open AI jobs, 1 open data jobs and 0 open cloud jobs", text)


class MarketConfigTests(unittest.TestCase):
    """The live market.json: role order (first match wins), families and skill patterns."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = jobscout.load("market.json")
        cls.roles = {k: re.compile(v, re.I) for k, v in cls.cfg["roles"].items()}
        cls.skills = {k: re.compile("|".join(f"(?:{p})" for p in v), re.I) for k, v in cls.cfg["skills"].items()}

    def role(self, title):
        return jobscout.classify(title, self.roles)

    def test_data_titles_land_in_data_groups(self):
        cases = {
            "Senior Data Engineer": "Data Engineering",
            "Software Engineer, Data Infrastructure": "Data Engineering",
            "Security Data Engineer": "Data Engineering",
            "Associate Data Engineer": "Data Engineering",
            "Analytics Engineer": "Analytics Engineering",
            "Business Intelligence Analytics Engineer": "Analytics Engineering",
            "BI Developer": "BI / Data Warehouse",
            "Senior BI Analyst": "BI / Data Warehouse",
            "Data Warehouse Architect": "BI / Data Warehouse",
            "Business Intelligence Analyst": "BI / Data Warehouse",
            "Power BI Developer": "BI / Data Warehouse",
            "ETL Developer": "ETL / Data Integration",
            "Informatica Developer": "ETL / Data Integration",
            "Data Governance Analyst": "Data Governance / Quality",
            "Data Profiling Analyst": "Data Governance / Quality",
            "Master Data Specialist": "Data Governance / Quality",
            "Data Scientist, Product": "Data Scientist",
            "Staff Data Scientist - Trust and Safety": "Data Scientist",
            "Data Analyst I, Product": "Data Analyst / Analytics",
            "Analyst, Marketing Analytics": "Data Analyst / Analytics",
        }
        for title, want in cases.items():
            self.assertEqual(self.role(title), want, title)

    def test_ai_titles_keep_their_groups(self):
        cases = {
            "Forward Deployed Engineer": "Forward Deployed / Solutions",
            "Forward Deployed Data Engineer": "Forward Deployed / Solutions",
            "Solutions Architect, Data & AI": "Forward Deployed / Solutions",
            "AI Governance Lead": "Security / Safety / Risk / Governance",
            "Inference Engineer": "Inference / GPU / Infra",
            "Research Scientist": "Research / Scientist",
            "Senior ML Engineer": "AI / LLM Engineer",
        }
        for title, want in cases.items():
            self.assertEqual(self.role(title), want, title)

    def test_lookalike_titles_are_not_data_roles(self):
        data = set(self.cfg["role_families"]["Data"])
        for title in ("Data Center Technician", "Data Center Mechanical Engineer", "Genie Sales Director (AI/BI)",
                      "Bi-lingual Support Specialist", "Financial Analyst", "Analyst Relations Manager"):
            self.assertNotIn(self.role(title), data, title)

    def test_associate_titles_land_in_their_groups(self):
        # Associate-level titles from real postings (2026-11-26).
        cases = {
            "Associate Data Engineer": "Data Engineering",
            "Associate Analytics Engineer": "Analytics Engineering",
            "Associate Infrastructure Engineer, Cloud": "Cloud / Infrastructure",
            "Associate Data Analyst": "Data Analyst / Analytics",
            "NOC Tier 1 Technician": "Cloud / Infrastructure",
        }
        for title, want in cases.items():
            self.assertEqual(self.role(title), want, title)

    def test_cloud_group_keeps_out_lookalikes(self):
        cloud_or_data = set(self.cfg["role_families"]["Data"]) | set(self.cfg["role_families"]["Cloud"])
        # Data center work is onsite and a different career from data warehousing or cloud roles.
        for title in ("Data Center Technician", "Data Center Engineer, Reliability & Infrastructure Management",
                      "Cloud Account Executive", "Marketing Cloud Developer", "Recruiter, Infrastructure",
                      "Product Manager, Cloud Infrastructure"):
            self.assertNotIn(self.role(title), cloud_or_data, title)
        self.assertEqual(self.role("AI Infrastructure Engineer"), "Inference / GPU / Infra")
        self.assertEqual(self.role("Data Infrastructure Engineer"), "Data Engineering")
        self.assertEqual(self.role("Site Reliability Engineer"), "Cloud / Infrastructure")
        self.assertEqual(self.role("IT Support Specialist"), "Cloud / Infrastructure")

    def test_every_role_is_in_exactly_one_family(self):
        listed = [r for names in self.cfg["role_families"].values() for r in names]
        self.assertEqual(sorted(listed), sorted(self.cfg["roles"]))
        self.assertEqual(list(self.cfg["roles"])[-1], "Cloud / Infrastructure")  # checked last: first match wins

    def test_families_default_and_leftovers(self):
        self.assertEqual(jobscout.families({}, {"A": 1, "B": 2}), {"AI": ["A", "B"]})
        self.assertEqual(jobscout.families({"role_families": {"AI": ["A"]}}, {"A": 1, "B": 2}),
                         {"AI": ["A"], "Other": ["B"]})

    def test_my_skills_are_skill_names(self):
        # my_skills.json is personal and stays out of git; the example file ships with the repo.
        for name in ("my_skills.example.json", "my_skills.json"):
            if not (jobscout.ROOT / name).exists():
                continue
            data = jobscout.load(name)
            self.assertLessEqual(set(data["my_skills"]), set(self.cfg["skills"]), name)
            # Skills go on the list only with evidence; _not_yet names the ones still waiting.
            self.assertFalse(set(data.get("_not_yet", [])) & set(data["my_skills"]), name)

    def test_my_skills_file_adds_to_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "my_skills.json"
            self.assertEqual(jobscout.my_skills({}, path), set())
            path.write_text('{"my_skills": ["Python", "dbt"]}', encoding="utf-8")
            self.assertEqual(jobscout.my_skills({"my_skills": ["SQL / data"]}, path), {"Python", "dbt", "SQL / data"})

    def test_data_skill_patterns(self):
        def hit(skill, text):
            return bool(self.skills[skill].search(text))
        self.assertTrue(hit("Snowflake", "Experience with Snowflake or BigQuery"))
        self.assertFalse(hit("SQL / data", "Experience with Snowflake"))  # Snowflake is its own skill
        self.assertTrue(hit("dbt", "build models in dbt"))
        self.assertTrue(hit("Spark", "Apache Spark and PySpark"))
        self.assertFalse(hit("Spark", "led by Altimeter Capital and Spark Capital"))
        self.assertTrue(hit("Data governance / quality", "data governance and lineage"))
        self.assertFalse(hit("AI governance / guardrails", "data governance and lineage"))
        self.assertTrue(hit("AI governance / guardrails", "AI governance and guardrails"))
        self.assertFalse(hit("Data governance / quality", "Mobile Device Management (MDM) tools"))
        self.assertTrue(hit("Excel / spreadsheets", "Advanced Excel and SQL"))
        self.assertFalse(hit("Excel / spreadsheets", "you will excel at this"))
        self.assertTrue(hit("ETL / ELT", "ETL/ELT pipelines with Fivetran"))
        self.assertTrue(hit("Data warehousing / modeling", "dimensional modeling (Kimball), star schemas"))
        self.assertTrue(hit("Data viz / BI", "dashboards in Tableau or Power BI"))
        self.assertTrue(hit("Certifications (cloud / IT)", "Google Cloud Associate Cloud Engineer certification"))
        self.assertTrue(hit("Certifications (cloud / IT)", "an associate Azure, GCP or OCI certification"))
        self.assertTrue(hit("Certifications (cloud / IT)", "Network+ a plus"))
        self.assertFalse(hit("Certifications (cloud / IT)", "HIPAA certified workflows"))
        self.assertTrue(hit("Networking", "troubleshoot DNS, DHCP and VPN issues"))
        self.assertFalse(hit("Networking", "networking events with our team"))

    def test_tool_names_map_to_exactly_one_skill(self):
        # A tool name should trigger exactly one skill, so code that maps a name to its skill gets one answer.
        for tool in ("Snowflake", "BigQuery", "Redshift", "dbt", "Airflow", "Dagster", "PySpark", "Databricks",
                     "Kafka", "Informatica", "Fivetran", "Kimball", "Tableau", "Power BI", "Looker", "Excel",
                     "data governance", "data quality", "Linux", "Terraform", "Ansible", "DNS", "Network+", "CCNA",
                     "CompTIA", "Associate Cloud Engineer", "AZ-104"):
            matched = [s for s, p in self.skills.items() if p.search(tool)]
            self.assertEqual(len(matched), 1, f"{tool}: {matched}")


class SkillCountTests(unittest.TestCase):
    def test_a_company_naming_its_own_product_does_not_count(self):
        skills = {"Databricks": re.compile(r"\bdatabricks\b", re.I), "Spark": re.compile(r"\bspark\b", re.I)}
        jobs = [{"title": "Solutions Architect", "description": "Databricks runs on Spark.",
                 "company": {"display_name": "Databricks"}},
                {"title": "Data Engineer", "description": "Experience with Databricks.",
                 "company": {"display_name": "Acme"}}]
        hits = jobscout.skill_hits(jobs, skills)
        self.assertEqual(hits["Databricks"], {1})
        self.assertEqual(hits["Spark"], {0})


class RemotiveTests(unittest.TestCase):
    def test_default_is_one_unfiltered_call(self):
        with mock.patch.object(sources, "get_json", return_value={"jobs": []}) as get:
            sources.fetch_remotive()
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args, ("https://remotive.com/api/remote-jobs",))

    def test_search_terms_are_spaced_under_their_rate_limit(self):
        with mock.patch.object(sources, "get_json", return_value={"jobs": []}) as get, \
                mock.patch.object(sources.time, "sleep") as sleep:
            sources.fetch_remotive(["data engineer", "data analyst"])
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(sources.REMOTIVE_GAP_S)


# Workable's public account endpoint (www.workable.com/api/accounts/<slug>?details=true), trimmed
# from AppGate's live response on 2026-11-26: one row per location, all under the job's shortcode.
_WK_US = {"title": "Associate Data Analyst", "shortcode": "AB12", "telecommuting": True,
          "url": "https://apply.workable.com/j/AB12", "published_on": "2026-11-20",
          "country": "United States", "state": "", "city": "",
          "locations": [{"country": "United States", "countryCode": "US", "city": "", "region": "", "hidden": False}],
          "description": "<p>Build <b>dbt</b> models and dashboards. $70,000 - $85,000 a year.</p>"}
WORKABLE = {"name": "Acme", "description": None, "jobs": [
    _WK_US,
    dict(_WK_US, state="Texas", city="Dallas", locations=[
        {"country": "United States", "countryCode": "US", "city": "Dallas", "region": "Texas", "hidden": False}]),
    {"title": "NOC Technician (Remote)", "shortcode": "CD34", "telecommuting": False,
     "url": "https://apply.workable.com/j/CD34", "published_on": "2026-11-21",
     "country": "Mexico", "state": "Nuevo Leon", "city": "Monterrey",
     "locations": [{"country": "Mexico", "countryCode": "MX", "city": "Monterrey", "region": "Nuevo Leon",
                    "hidden": False}],
     "description": "<p>Watch alerts and escalate. $40,000 - $50,000.</p>"},
]}


class WorkableTests(unittest.TestCase):
    def parse(self, data=WORKABLE):
        return sources.parse_workable("acme", "Acme", data)

    def test_rows_for_each_location_become_one_job(self):
        jobs = self.parse()
        self.assertEqual([j["id"] for j in jobs], ["workable:acme:AB12", "workable:acme:CD34"])
        j = jobs[0]
        self.assertEqual(j["location"], "United States; Dallas, Texas, United States")
        self.assertEqual(j["posted"], "2026-11-20T00:00:00+00:00")
        self.assertEqual(j["url"], "https://apply.workable.com/j/AB12")
        self.assertIn("dbt models", j["description"])
        self.assertNotIn("<", j["description"])

    def test_salary_comes_only_from_a_us_jobs_text(self):
        us, mexico = self.parse()
        self.assertEqual((us["salary_min"], us["salary_max"], us["salary_source"]), (70000, 85000, "parsed from text"))
        self.assertEqual((mexico["salary_min"], mexico["salary_source"]), (None, None))  # "$" may be pesos

    def test_workables_remote_flag_wins_over_the_title(self):
        self.assertFalse(self.parse()[1]["remote"])  # "(Remote)" in the title, telecommuting False
        hybrid = dict(_WK_US, workplace_type="hybrid")  # telecommuting is True on this row
        self.assertFalse(self.parse({"jobs": [hybrid]})[0]["remote"])
        self.assertTrue(self.parse({"jobs": [dict(WORKABLE["jobs"][2], workplace_type="remote")]})[0]["remote"])

    def test_fetch_uses_the_documented_endpoint_at_workables_pace(self):
        with mock.patch.object(sources, "get_json", return_value=WORKABLE) as get:
            self.assertEqual(len(sources.fetch_workable("acme", "Acme")), 2)
        get.assert_called_once_with("https://www.workable.com/api/accounts/acme", {"details": "true"},
                                    gap=sources.WORKABLE_GAP_S)
        self.assertGreaterEqual(sources.WORKABLE_GAP_S, 1.0)  # their API FAQ: 10 requests per 10 seconds

    def test_get_json_waits_the_gap_it_is_given(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b'{"jobs": []}'
        with mock.patch.object(sources.urllib.request, "urlopen", return_value=resp), \
                mock.patch.object(sources.time, "sleep") as sleep:
            self.assertEqual(sources.get_json("https://x", gap=1.0), {"jobs": []})
            sources.get_json("https://x")
        self.assertEqual([c.args for c in sleep.call_args_list], [(1.0,), (sources.REQUEST_GAP_S,)])

    def test_workable_is_a_company_board_and_wins_dedupe(self):
        self.assertIs(sources.BOARD_FETCHERS["workable"], sources.fetch_workable)
        self.assertEqual(store.SOURCE_PRIORITY["workable"], 0)
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.connect(Path(tmp) / "t.db")
            try:
                job = self.parse()[0]
                store.upsert(conn, [job, dict(job, id="hn:1", source="hn")], store.now_iso())
                res = store.search(conn, what="dbt")
                self.assertEqual((res["count"], res["results"][0]["source"]), (1, "workable"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
