"""New job sources: remote boards, generic RSS, keyed aggregators, SmartRecruiters / Workday ingestion, EU Greenhouse
boards, the apply-redirect resolver and the stored-postings board discovery. Every parser runs on the payload shape the
live endpoint returned in Dec 2026, so a shape change shows up here and not as a silent zero in a run."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from tools import ats_prober as prober
from tools import ats_providers as ats
from tools import company_sources
from tools import ingest_boards as boards
from tools import net
from tools import resolve_ats as ra
from tools.db import get_db, init_db, upsert_job

CFG = dict(boards.DEFAULT_CONFIG, board_delay_seconds=0)


def response(payload, status=200, headers=None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return SimpleNamespace(status_code=status, content=body, text=body.decode("utf-8", "replace"),
                           json=lambda: json.loads(body), headers=headers or {})


def routed(routes):
    """A get_with_retry stand-in answering by URL substring; `params` are handed to a callable route."""
    def get(url, **kw):
        for key, value in routes.items():
            if key in url:
                return response(value(kw.get("params") or {}) if callable(value) else value)
        raise AssertionError(f"unexpected URL {url}")
    return get


class NetTests(unittest.TestCase):
    def test_post_retries_transient_errors_and_sends_the_json_body(self):
        calls = []
        def post(url, json=None, **kw):
            calls.append(json)
            return SimpleNamespace(status_code=503 if len(calls) == 1 else 200)
        resp = net.post_with_retry("https://x/api", json_body={"q": 1}, post=post, sleep=lambda s: None)
        self.assertEqual((resp.status_code, calls), (200, [{"q": 1}, {"q": 1}]))

    def test_redirect_target_reads_one_hop_without_following(self):
        seen = {}
        def get(url, allow_redirects=True, **kw):
            seen["follow"] = allow_redirects
            return SimpleNamespace(status_code=302, headers={"Location": "https://jobs.lever.co/acme/1"})
        self.assertEqual(net.redirect_target("https://board/x", get=get), "https://jobs.lever.co/acme/1")
        self.assertFalse(seen["follow"])
        self.assertIsNone(net.redirect_target("https://board/x", get=lambda u, **kw: SimpleNamespace(status_code=200, headers={})))


class AtsProviderTests(unittest.TestCase):
    def test_detect_new_and_eu_boards(self):
        cases = {
            "https://job-boards.eu.greenhouse.io/skdse/jobs/5029541101": ("greenhouse", "skdse"),
            "https://jobs.smartrecruiters.com/BoschGroup/744000167024609-ebike": ("smartrecruiters", "BoschGroup"),
            "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA/Engineer_JR1": ("workday", "nvidia.wd5/NVIDIAExternalCareerSite"),
            "https://acme.wd1.myworkdayjobs.com/Careers/job/Remote/Dev_R1": ("workday", "acme.wd1/Careers"),
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(ats.detect(url), expected)
        self.assertIsNone(ats.detect("https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"))

    def test_eu_greenhouse_form_stays_on_the_eu_host(self):
        self.assertEqual(ats.form_url("https://job-boards.eu.greenhouse.io/skdse/jobs/5074566101", "greenhouse:skdse"),
                         "https://job-boards.eu.greenhouse.io/embed/job_app?for=skdse&token=5074566101")
        self.assertEqual(ats.form_url("https://boards.greenhouse.io/ionq/jobs/123", "greenhouse:ionq"),
                         "https://boards.greenhouse.io/embed/job_app?for=ionq&token=123")
        self.assertTrue(ats.host_allowed("https://job-boards.eu.greenhouse.io/embed/job_app?for=skdse&token=1"))

    def test_smartrecruiters_lists_pages_and_reads_details(self):
        listing = {"totalFound": 2, "content": [
            {"id": "1", "name": "Backend Engineer", "location": {"fullLocation": "Lisbon, Portugal", "remote": True}},
            {"id": "2", "name": "Sales Lead", "location": {"city": "Berlin", "country": "de", "remote": False}}]}
        detail = {"postingUrl": "https://jobs.smartrecruiters.com/Acme/1-backend",
                  "jobAd": {"sections": {"jobDescription": {"text": "<p>Python</p>"}, "videos": {"urls": []}}}}
        urls = []
        def get_json(url, source, headers=None):
            urls.append(url)
            return detail if url.endswith("/postings/1") or url.endswith("/postings/2") else listing
        with mock.patch.object(ats, "_get_json", side_effect=get_json):
            jobs = ats.fetch_company({"ats_provider": "smartrecruiters", "slug": "Acme", "search": "python dev"})
        self.assertIn("q=python%20dev", urls[0])
        self.assertEqual([(j["title"], j["is_remote"], j["portal"]) for j in jobs],
                         [("Backend Engineer", True, "smartrecruiters:Acme"), ("Sales Lead", False, "smartrecruiters:Acme")])
        self.assertEqual((jobs[0]["url"], jobs[0]["raw_description"], jobs[1]["location"]),
                         ("https://jobs.smartrecruiters.com/Acme/1-backend", "<p>Python</p>", "Berlin, de"))

    def test_workday_posts_the_search_then_reads_each_detail(self):
        bodies = []
        def post(url, json_body=None, **kw):
            bodies.append((url, json_body))
            return response({"total": 1, "jobPostings": [{"title": "Python Engineer", "externalPath": "/job/Remote/Python-Engineer_R1",
                                                           "locationsText": "Remote, US"}]})
        info = {"jobPostingInfo": {"jobDescription": "<p>CUDA</p>", "location": "Remote - USA",
                                   "externalUrl": "https://acme.wd1.myworkdayjobs.com/Careers/job/Remote/Python-Engineer_R1"}}
        with mock.patch.object(ats, "post_with_retry", side_effect=post), mock.patch.object(ats, "_get_json", return_value=info):
            jobs = ats.fetch_workday_jobs("acme.wd1/Careers", "python", sleep=lambda s: None)
        self.assertEqual(bodies[0], ("https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs",
                                     {"limit": 20, "offset": 0, "searchText": "python", "appliedFacets": {}}))
        self.assertEqual((jobs[0]["url"], jobs[0]["location"], jobs[0]["is_remote"], jobs[0]["portal"]),
                         (info["jobPostingInfo"]["externalUrl"], "Remote - USA", True, "workday:acme.wd1/Careers"))

    def test_workday_rejects_a_slug_it_cannot_address(self):
        with self.assertRaises(ValueError):
            ats.fetch_company({"ats_provider": "workday", "slug": "acme"})


class BoardSourceTests(unittest.TestCase):
    def run_source(self, fn, routes, cfg=None):
        with mock.patch.object(boards, "get_with_retry", side_effect=routed(routes)):
            return fn(dict(CFG, **(cfg or {})))

    def test_jobicy_follows_the_cursor(self):
        page = lambda params: {"hasMore": "cursor" not in params, "nextCursor": "abc", "jobs": [
            {"companyName": "Acme", "jobTitle": "Python &amp; Go Dev", "url": f"https://jobicy.com/jobs/{len(params)}", "jobGeo": "LATAM",
             "jobDescription": "<p>x</p>", "jobIndustry": ["Programming"], "jobType": ["Full-Time"]}]}
        jobs = self.run_source(boards.fetch_jobicy, {"jobicy.com": page})
        self.assertEqual(len(jobs), 2)
        self.assertEqual((jobs[0]["title"], jobs[0]["location"], jobs[0]["tags"]), ("Python & Go Dev", "LATAM", "Programming Full-Time"))

    def test_arbeitnow_keeps_remote_only_by_default(self):
        payload = {"links": {"next": None}, "data": [
            {"company_name": "Acme", "title": "Dev", "url": "https://www.arbeitnow.com/jobs/companies/acme/dev-1", "remote": True,
             "location": "Berlin", "description": "&lt;p&gt;x&lt;/p&gt;", "tags": ["IT"], "job_types": []},
            {"company_name": "Beta", "title": "Dev", "url": "https://www.arbeitnow.com/jobs/companies/beta/dev-2", "remote": False}]}
        jobs = self.run_source(boards.fetch_arbeitnow, {"arbeitnow.com": payload})
        self.assertEqual([(j["company"], j["raw_description"]) for j in jobs], [("Acme", "<p>x</p>")])
        self.assertEqual(len(self.run_source(boards.fetch_arbeitnow, {"arbeitnow.com": payload}, {"arbeitnow_remote_only": False})), 2)

    def test_workingnomads(self):
        jobs = self.run_source(boards.fetch_workingnomads, {"workingnomads.com": [
            {"url": "https://www.workingnomads.com/job/go/1/", "title": "Go Dev", "company_name": "Acme", "category_name": "Development",
             "tags": "go,api", "location": "Europe", "description": "<p>d</p>"}]})
        self.assertEqual((jobs[0]["company"], jobs[0]["location"], jobs[0]["tags"]), ("Acme", "Europe", "Development go,api"))

    def test_getonbrd_keeps_remote_and_names_the_company(self):
        def job(slug, modality, remote=False):
            return {"id": slug, "links": {"public_url": f"https://www.getonbrd.com/jobs/{slug}"}, "attributes": {
                "title": slug.title(), "remote": remote, "remote_modality": modality, "countries": ["Chile"], "category_name": "Programming",
                "description": "<p>Python</p>", "description_headline": "About", "company": {"data": {"attributes": {"name": "Acme SpA"}}}}}
        anywhere = job("anywhere", "fully_remote", True)
        anywhere["attributes"]["countries"] = ["Remote"]
        payload = {"meta": {"total_pages": 1}, "data": [job("full", "fully_remote", True), job("local", "remote_local"), job("office", "no_remote"), anywhere]}
        jobs = self.run_source(boards.fetch_getonbrd, {"getonbrd.com": payload}, {"getonbrd_categories": ["programming"]})
        self.assertEqual([(j["title"], j["location"], j["company"]) for j in jobs],
                         [("Full", "Remote", "Acme SpA"), ("Local", "Remote (Chile)", "Acme SpA"), ("Anywhere", "Remote", "Acme SpA")])
        self.assertIn("Work arrangement: remote local (Chile)", jobs[1]["raw_description"])

    def test_fourdayweek_and_landingjobs(self):
        four = self.run_source(boards.fetch_fourdayweek, {"4dayweek.io": {"has_more": False, "jobs": [
            {"title": "SRE", "url": "https://4dayweek.io/job/sre", "company_name": "LSEG", "is_remote": True, "location_original": "Remote (US)",
             "description": "**About**", "category": "DevOps", "level": "Senior"},
            {"title": "Office", "url": "https://4dayweek.io/job/o", "company_name": "X", "is_remote": False}]}})
        self.assertEqual([(j["company"], j["location"], j["tags"]) for j in four], [("LSEG", "Remote (US)", "DevOps Senior")])
        landing = self.run_source(boards.fetch_landingjobs, {"landing.jobs": [
            {"title": "Java Dev", "url": "https://landing.jobs/at/in-scale/java-dev-2025", "remote": True,
             "locations": [{"city": "Lisbon", "country_code": "PT"}], "role_description": "<p>r</p>", "tags": ["Java"]}]})
        self.assertEqual((landing[0]["company"], landing[0]["location"], landing[0]["is_remote"]), ("In Scale", "Remote / Lisbon (PT)", True))

    def test_rss_feeds_split_company_by_rule(self):
        def feed(*items):
            return ("<rss xmlns:dc='http://purl.org/dc/elements/1.1/'><channel>" + "".join(items) + "</channel></rss>").encode()
        routes = {
            "remotefirst": feed("<item><title>Senior Dev at Netguru</title><link>https://remotefirstjobs.com/1</link><description>d</description></item>"),
            "jobspresso": feed("<item><title>Support Engineer</title><link>https://jobspresso.co/2</link>"
                               "<dc:creator><![CDATA[Ashby<br>⚲&nbsp;Asia-Pacific]]></dc:creator></item>"),
            "python.org": feed("<item><title>Junior Python Developer, Pandalogic</title><link>https://www.python.org/jobs/3/</link></item>"),
            "golang": feed("<item><title>Platform Engineer @ Buoyant</title><link>https://golangprojects.com/4</link></item>"),
        }
        cfg = {"rss_feeds": [
            {"name": "rf", "url": "https://remotefirst/rss", "company": "title_at"},
            {"name": "jp", "url": "https://jobspresso/feed", "company": "creator"},
            {"name": "py", "url": "https://python.org/feed", "company": "title_comma", "remote": False},
            {"name": "go", "url": "https://golang/feed", "company": "title_at_sign"},
            {"name": "off", "url": "https://disabled/feed", "enabled": False}]}
        with mock.patch.object(boards, "get_with_retry", side_effect=lambda url, **kw: response(next(v for k, v in routes.items() if k in url))):
            jobs = boards.fetch_rss(dict(CFG, **cfg))
        self.assertEqual([(j["company"], j["title"], j["portal"]) for j in jobs], [
            ("Netguru", "Senior Dev", "rss:rf"), ("Ashby", "Support Engineer", "rss:jp"),
            ("Pandalogic", "Junior Python Developer", "rss:py"), ("Buoyant", "Platform Engineer", "rss:go")])
        self.assertEqual((jobs[1]["location"], jobs[2]["is_remote"]), ("Asia-Pacific", False))

    def test_a_broken_feed_does_not_stop_the_others(self):
        def get(url, **kw):
            return response(b"not xml <") if "bad" in url else response(b"<rss><channel><item><title>A at B</title><link>https://ok/1</link></item></channel></rss>")
        with mock.patch.object(boards, "get_with_retry", side_effect=get):
            jobs = boards.fetch_rss(dict(CFG, rss_feeds=[{"name": "bad", "url": "https://bad/x", "company": "title_at"},
                                                         {"name": "ok", "url": "https://ok/x", "company": "title_at"}]))
        self.assertEqual([j["company"] for j in jobs], ["B"])

    def test_keyed_aggregators_skip_without_a_key(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(boards, "get_with_retry") as get, \
                mock.patch.object(boards, "post_with_retry") as post:
            self.assertEqual((boards.fetch_adzuna(CFG), boards.fetch_jooble(CFG)), ([], []))
        get.assert_not_called()
        post.assert_not_called()

    def test_adzuna_and_jooble_parse_with_a_key(self):
        env = {"ADZUNA_APP_ID": "id", "ADZUNA_APP_KEY": "k", "JOOBLE_API_KEY": "j"}
        adz = {"results": [{"title": "<strong>Python</strong> Dev", "redirect_url": "https://adzuna/1", "company": {"display_name": "Acme"},
                            "location": {"display_name": "London"}, "description": "Fully remote role", "category": {"label": "IT Jobs"}}]}
        joo = {"jobs": [{"title": "Go Dev", "link": "https://jooble/1", "company": "Beta", "location": "Remote", "snippet": "s", "type": "Full-time"}]}
        cfg = dict(CFG, adzuna_countries=["gb"], adzuna_queries=["python"], jooble_queries=["go"])
        with mock.patch.dict(os.environ, env), mock.patch.object(boards, "get_with_retry", return_value=response(adz)), \
                mock.patch.object(boards, "post_with_retry", return_value=response(joo)) as post:
            a, j = boards.fetch_adzuna(cfg), boards.fetch_jooble(cfg)
        self.assertEqual((a[0]["title"], a[0]["company"], a[0]["is_remote"], a[0]["portal"]), ("Python Dev", "Acme", True, "adzuna:gb"))
        self.assertEqual((j[0]["company"], j[0]["is_remote"]), ("Beta", True))
        self.assertEqual(post.call_args.kwargs["json_body"], {"keywords": "go", "location": "remote"})

    def test_every_default_source_is_registered(self):
        self.assertEqual(set(boards.DEFAULT_CONFIG["sources"]) - set(boards.SOURCES), set())
        from tools.presets import BOARD_SOURCES
        self.assertEqual(set(BOARD_SOURCES) - set(boards.SOURCES), set())


class HimalayasCountryTests(unittest.TestCase):
    def test_configured_country_wins_and_empty_means_all(self):
        self.assertEqual(boards.himalayas_countries({"himalayas_country": "de"}), {"Germany"})
        self.assertEqual(boards.himalayas_countries({"himalayas_country": "Argentina"}), {"Argentina"})
        self.assertIsNone(boards.himalayas_countries({"himalayas_country": ""}))

    def test_without_config_or_profile_nothing_is_filtered(self):
        with mock.patch("tools.profile_manager.DEFAULT_PROFILE_FILE", Path("/nonexistent/profile.yaml")):
            self.assertIsNone(boards.himalayas_countries({}))
        self.assertTrue(boards._himalayas_eligible({"locationRestrictions": ["Japan"]}, None))


class RedirectResolverTests(unittest.TestCase):
    def test_arbeitnow_apply_redirect_becomes_the_ats_posting(self):
        seen = []
        def follow(url):
            seen.append(url)
            return "https://job-boards.eu.greenhouse.io/skdse/jobs/5029541101?utm_source=arbeitnow.com&ref=arbeitnow.com"
        found = ra.redirect_ats_link("https://www.arbeitnow.com/jobs/companies/skdse/uav-1", follow)
        self.assertEqual(seen, ["https://www.arbeitnow.com/jobs/companies/skdse/uav-1/apply"])
        self.assertEqual(found, ("https://job-boards.eu.greenhouse.io/skdse/jobs/5029541101", "greenhouse:skdse"))

    def test_arbeitnow_country_domains_are_followed_too(self):
        seen = []
        found = ra.redirect_ats_link("https://www.arbeitnow.ch/jobs/companies/acme/dev-1", lambda u: seen.append(u) or "https://jobs.lever.co/acme/1")
        self.assertEqual((seen, found), (["https://www.arbeitnow.ch/jobs/companies/acme/dev-1/apply"], ("https://jobs.lever.co/acme/1", "lever:acme")))
        self.assertTrue(boards.is_board_host("www.arbeitnow.ch"))

    def test_working_nomads_link_is_followed_as_is_and_gh_jid_is_kept(self):
        seen = []
        found = ra.redirect_ats_link("https://www.workingnomads.com/job/go/7/",
                                     lambda u: seen.append(u) or "https://acme.com/careers?gh_jid=42&utm_medium=x")
        self.assertEqual(seen, ["https://www.workingnomads.com/job/go/7/"])
        self.assertIsNone(found, "a company page carrying gh_jid has no board slug in it")

    def test_non_ats_targets_and_other_boards_are_ignored(self):
        self.assertIsNone(ra.redirect_ats_link("https://www.workingnomads.com/job/go/1/", lambda u: "https://lemon.io/for-developers/"))
        self.assertIsNone(ra.redirect_ats_link("https://remoteok.com/x", lambda u: self.fail("not a redirect board")))
        self.assertIsNone(ra.redirect_ats_link("https://www.arbeitnow.com/jobs/x", lambda u: None))

    def test_resolve_pending_uses_the_redirect_before_probing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            init_db(db)
            with get_db(db) as conn:
                job, _ = upsert_job(conn, "Robotics Engineer", "SKDSE", "https://www.arbeitnow.com/jobs/companies/skdse/r-1", "arbeitnow")
                conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (job,))
            stats = ra.resolve_pending(db, cache=ra.BoardCache(persist=False), probe=lambda c: self.fail("probed"),
                                       follow=lambda u: "https://job-boards.eu.greenhouse.io/skdse/jobs/9")
            self.assertEqual((stats["resolved"], stats["by_link"]), (1, 1))
            with get_db(db) as conn:
                self.assertEqual(tuple(conn.execute("SELECT url, portal FROM jobs WHERE id = ?", (job,)).fetchone()),
                                 ("https://job-boards.eu.greenhouse.io/skdse/jobs/9", "greenhouse:skdse"))


class StoredBoardDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)
        with get_db(self.db) as conn:
            upsert_job(conn, "Engineer", "Gamma", "https://boards.greenhouse.io/gamma/jobs/9", "greenhouse:gamma")
            upsert_job(conn, "Dev", "Delta", "https://news.ycombinator.com/item?id=1", "hackernews",
                       raw_description="Apply at https://jobs.ashbyhq.com/delta/abc please", cleaned_description="")
            upsert_job(conn, "Dev", "Epsilon", "https://www.arbeitnow.com/jobs/companies/eps/dev-1", "arbeitnow")
            upsert_job(conn, "Dev", "Talent Recruiters Ltd", "https://jobs.lever.co/agency/1", "lever:agency")
            upsert_job(conn, "Dev", "Zeta", "https://zeta.comeet.co/jobs/1", "comeet")

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_job_urls_and_description_links_and_skips_recruiters(self):
        found = company_sources.db_employer_boards(self.db)
        self.assertEqual(found, {"Gamma": ("greenhouse", "gamma"), "Delta": ("ashby", "delta")})

    def test_follows_board_redirects_only_when_asked(self):
        follow = mock.Mock(return_value="https://jobs.lever.co/eps/123?ref=arbeitnow.com")
        found = company_sources.db_employer_boards(self.db, follow_redirects=True, follow=follow)
        self.assertEqual(found["Epsilon"], ("lever", "eps"))
        follow.assert_called_once_with("https://www.arbeitnow.com/jobs/companies/eps/dev-1/apply")
        self.assertEqual(company_sources.db_employer_boards(self.db, follow_redirects=True, limit=0, follow=follow).get("Epsilon"), None)

    def test_prober_from_db_adds_verified_boards(self):
        path = Path(self.tmp.name) / "companies.yaml"
        path.write_text('companies:\n  - {name: "Gamma", ats_provider: "greenhouse", slug: "gamma"}\n', encoding="utf-8")
        stored = {"Gamma": ("greenhouse", "gamma"), "Delta": ("ashby", "delta")}
        postings = [{"title": "Backend Engineer", "is_remote": True, "raw_description": "Delta builds things"}]
        with mock.patch.object(company_sources, "db_employer_boards", return_value=stored), contextlib.redirect_stdout(io.StringIO()):
            prober.main(["--from-db", "--add", "--workers", "1"], probes={}, companies_path=path, fit_fetch=lambda p, s: postings)
        names = [(c["name"], c["ats_provider"], c["slug"]) for c in yaml.safe_load(path.read_text())["companies"]]
        self.assertEqual(names, [("Gamma", "greenhouse", "gamma"), ("Delta", "ashby", "delta")])


class SalaryIntegrationTests(unittest.TestCase):
    def test_salary_line_is_read_back_by_the_floor_parser(self):
        from tools.preferences import posted_monthly_pay, salary_line
        self.assertEqual(posted_monthly_pay(salary_line("120,000", 180000, "USD", "yearly")), 15000)
        self.assertEqual(posted_monthly_pay(salary_line(3000, 4500, "usd", "month")), 4500)
        self.assertEqual(posted_monthly_pay(salary_line(None, 50, "USD", "hourly")), 50 * 168)
        self.assertEqual((salary_line(50000, 60000, "EUR", "year"), salary_line(None, 0, "USD")), ("", ""))

    def test_board_salary_reaches_the_floor_only_when_the_text_has_none(self):
        bare = {"raw_description": "<p>Python role</p>", "salary_min": 1000, "salary_max": 2000, "currency": "USD", "salary_period": "month"}
        self.assertTrue(boards.with_salary_line(bare).startswith("<p>Salary: USD 1,000 - USD 2,000 per month.</p>"))
        stated = dict(bare, raw_description="<p>Salary: $5,000 - $6,000 per month</p>")
        self.assertEqual(boards.with_salary_line(stated), stated["raw_description"])
        self.assertTrue(boards.with_salary_line(dict(bare, description_format="text")).startswith("Salary: USD 1,000"))

    def test_ingestion_stores_salary_and_reports_each_source(self):
        posting = {"company": "Acme", "title": "Python Engineer", "url": "https://jobicy.com/jobs/1", "location": "Anywhere", "is_remote": True,
                   "raw_description": "<p>Python</p>", "description_format": "html", "portal": "jobicy", "tags": "",
                   "salary_min": "1000", "salary_max": "2000", "currency": "usd", "salary_period": "monthly"}
        def broken(cfg):
            raise boards.SourceError("brokenboard", 500)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(boards.SOURCES, {"jobicy": lambda cfg: [posting], "brokenboard": broken}), \
                mock.patch.object(boards, "load_board_config", return_value=dict(CFG, title_keywords=["python"], require_keywords=[])):
            db = Path(tmp) / "t.db"
            stats = boards.run_board_ingestion(db_path=db, sources=["jobicy", "brokenboard"])
            with get_db(db) as conn:
                row = conn.execute("SELECT salary_min, salary_max, currency, cleaned_description FROM jobs").fetchone()
        self.assertEqual((row["salary_min"], row["salary_max"], row["currency"]), (1000.0, 2000.0, "USD"))
        self.assertIn("Salary: USD 1,000 - USD 2,000 per month.", row["cleaned_description"])
        self.assertEqual(stats["by_source"]["jobicy"], {"fetched": 1, "relevant": 1, "new": 1})
        self.assertEqual(stats["failed_sources"], ["brokenboard"])
        self.assertIn("error", stats["by_source"]["brokenboard"])

    def test_low_structured_pay_is_vetoed_by_the_ranker_rule(self):
        from tools.preferences import below_salary_floor
        from tools.profile_schema import CareerPreferences
        prefs = CareerPreferences(salary_floor_usd=3000, salary_floor_period="month")
        text = boards.with_salary_line({"raw_description": "Python", "description_format": "text", "salary_min": 800, "salary_max": 1200,
                                        "currency": "USD", "salary_period": "month"})
        self.assertIsNotNone(below_salary_floor(prefs, text))


class SingleSourceOfTruthTests(unittest.TestCase):
    def test_presets_use_every_general_board(self):
        from tools.presets import BOARD_SOURCES
        self.assertEqual(BOARD_SOURCES, boards.GENERAL_SOURCES)
        self.assertNotIn("qubitsok", BOARD_SOURCES)

    def test_board_hosts_include_configured_feeds_and_are_never_taken_for_a_company_site(self):
        self.assertTrue(boards.is_board_host("www.arbeitnow.com"))
        self.assertTrue(boards.is_board_host("remotefirstjobs.com"))
        self.assertFalse(boards.is_board_host("acme.io"))
        visited = []
        text = "See https://www.getonbrd.com/jobs/x and https://acme.io/about"
        ra.website_board(text, get=lambda url: visited.append(url) or "")
        self.assertTrue(visited and all("acme.io" in u for u in visited))


class ArbeitnowNameTests(unittest.TestCase):
    def test_glued_legal_form_is_split_so_cooldown_and_dedupe_match(self):
        from tools.db import normalize_company_name
        self.assertEqual(boards.arbeitnow_company("Constellrgmbh"), "Constellr GmbH")
        self.assertEqual(normalize_company_name(boards.arbeitnow_company("Constellrgmbh")), normalize_company_name("constellr GmbH"))
        for name in ("GORNATION GmbH", "Skdse", "Gmbh", "Deliveroo"):
            with self.subTest(name=name):
                self.assertEqual(boards.arbeitnow_company(name), name)


class PipelineAndDoctorTests(unittest.TestCase):
    def test_failed_board_sources_become_a_run_warning(self):
        from tools import pipeline
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            ingesters = {name: (lambda d: {}) for name in pipeline.ALL_SOURCES}
            ingesters["boards"] = lambda d: {"new": 0, "failed_sources": ["jobicy", "4dayweek"]}
            with mock.patch("tools.ranker.run_ranker", return_value=[]):
                report = pipeline.run_pipeline(pipeline.Options(sources=["boards"], skip_resolve=True), db_path=db,
                                               ingesters=ingesters, reports_dir=Path(tmp))
        self.assertIn("job board source(s) failed: jobicy, 4dayweek", report.warnings)

    def test_doctor_lists_optional_sources_without_warning(self):
        from tools import doctor
        with mock.patch.dict(os.environ, {"ADZUNA_APP_ID": "a", "ADZUNA_APP_KEY": "b", "JOOBLE_API_KEY": ""}), \
                mock.patch.object(doctor, "_env_file_has", return_value=False):
            result = doctor.check_job_sources()
        self.assertEqual(result["status"], doctor.OK)
        self.assertIn("adzuna on", result["detail"])
        self.assertIn("jooble off", result["detail"])


class QuantumSourceTests(unittest.TestCase):
    LD_PAGE = ('<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"WebPage"},'
               '{"@type":"JobPosting","title":"Quantum Software Intern","description":"&lt;p&gt;Qiskit&lt;/p&gt;","employmentType":"INTERN",'
               '"hiringOrganization":{"@type":"Organization","name":"Peak Quantum"},'
               '"jobLocation":{"@type":"Place","address":{"addressLocality":"Munich","addressCountry":"Germany"}},'
               '"baseSalary":{"currency":"USD","value":{"minValue":2000,"maxValue":3000,"unitText":"MONTH"}}}]}</script>'
               '<a href="https://jobs.lever.co/peakquantum/abc">Apply</a></html>')

    def test_job_posting_ld_becomes_a_posting_with_the_employers_ats_link(self):
        ld = boards.job_posting_ld(self.LD_PAGE)
        posting = boards.ld_posting(ld, "https://board/job/1", self.LD_PAGE, "quantumjobslist")
        self.assertEqual((posting["company"], posting["title"], posting["location"]), ("Peak Quantum", "Quantum Software Intern", "Munich, Germany"))
        self.assertEqual((posting["url"], posting["portal"]), ("https://jobs.lever.co/peakquantum/abc", "lever:peakquantum"))
        self.assertEqual((posting["salary_max"], posting["salary_period"]), (3000, "month"))
        self.assertIn("Employment type: intern.", posting["raw_description"])
        self.assertIsNone(boards.job_posting_ld("<html>no data</html>"))

    def test_jsonld_sites_follow_listing_pages_and_cap_the_jobs(self):
        pages = {"https://b.io/": '<a href="/job/a">a</a><a href="?x_page=2">2</a>', "https://b.io/?x_page=2": '<a href="/job/b">b</a>',
                 "https://b.io/job/a": self.LD_PAGE, "https://b.io/job/b": self.LD_PAGE.replace("jobs.lever.co/peakquantum/abc", "x.io")}
        site = {"name": "b", "url": "https://b.io/", "link_pattern": r'href="(/job/\w+)"', "page_pattern": r'href="(\?x_page=\d+)"', "pages": 3}
        with mock.patch.object(boards, "get_with_retry", side_effect=lambda url, **kw: response(pages[url].encode())):
            jobs = boards.fetch_jsonld(dict(CFG, sites=[site]), "sites")
        self.assertEqual(sorted(j["url"] for j in jobs), ["https://b.io/job/b", "https://jobs.lever.co/peakquantum/abc"])

    def test_rss_company_tag_and_location_tag(self):
        feed = (b"<rss><channel><item><title>Quantum Intern at Quantinuum</title><company>Quantinuum</company>"
                b"<location>Germany Munich</location><link>https://quantum.jobs/jobs/1</link></item></channel></rss>")
        with mock.patch.object(boards, "get_with_retry", return_value=response(feed)):
            jobs = boards.fetch_rss(dict(CFG, q=[{"name": "quantum.jobs", "url": "https://quantum.jobs/rss/jobs", "company": "company_tag"}]), "q")
        self.assertEqual([(j["company"], j["title"], j["location"]) for j in jobs], [("Quantinuum", "Quantum Intern", "Germany Munich")])

    def test_ibm_amazon_google_inspire_parse(self):
        ibm = {"hits": {"hits": [{"_source": {"title": "Quantum Intern", "url": "https://careers.ibm.com/careers/JobDetail?jobId=1",
                                              "description": "Qiskit research", "field_keyword_05": "United States", "field_keyword_08": "Research",
                                              "field_keyword_17": "Hybrid", "field_keyword_18": "Internship", "field_keyword_19": "Yorktown Heights, US"}}]}}
        with mock.patch.object(boards, "post_with_retry", return_value=response(ibm)):
            [job] = boards.fetch_ibm(CFG)
        self.assertEqual((job["company"], job["location"], job["tags"]), ("IBM", "Hybrid, Yorktown Heights, US, United States", "Internship Research"))
        self.assertIn("Work arrangement: Hybrid", job["raw_description"])
        amazon = {"jobs": [{"title": "Quantum Research Intern", "job_path": "/en/jobs/1/q", "normalized_location": "Pasadena, California, USA",
                            "is_intern": True, "description": "Error correction", "team": "AWS CQC"}]}
        with mock.patch.object(boards, "get_with_retry", return_value=response(amazon)):
            [job] = boards.fetch_amazon(CFG)
        self.assertEqual((job["url"], job["tags"].split()[-1]), ("https://www.amazon.jobs/en/jobs/1/q", "internship"))
        page = ('<li><h3>Quantum Software Engineer</h3><span>Google</span> | <span>; Goleta, CA, USA</span>'
                '<h4>Minimum qualifications</h4><li>Python</li><a class="x" href="jobs/results/123-quantum-swe?q=quantum" '
                'aria-label="Learn more about Quantum Software Engineer, Quantum AI">Learn more</a></li>')
        [card] = boards.parse_google_results(page)
        self.assertEqual((card["title"], card["location"], card["url"]),
                         ("Quantum Software Engineer, Quantum AI", "Goleta, CA, USA", boards.GOOGLE_CAREERS + "jobs/results/123-quantum-swe"))
        self.assertIn("Python", card["raw_description"])
        inspire = {"hits": {"hits": [
            {"metadata": {"position": "PhD in quantum computing", "ranks": ["PHD"], "status": "open", "institutions": [{"value": "TU Munich"}],
                          "regions": ["Europe"], "urls": [{"value": "https://tum.de/job"}], "control_number": 1}},
            {"metadata": {"position": "Closed postdoc", "ranks": ["POSTDOC"], "status": "closed", "control_number": 2}}]}}
        with mock.patch.object(boards, "get_with_retry", return_value=response(inspire)):
            jobs = boards.fetch_inspire(CFG)
        self.assertEqual([(j["company"], j["url"], j["tags"]) for j in jobs], [("TU Munich", "https://tum.de/job", "PHD")])

    def test_quantum_sources_are_kept_out_of_other_role_presets(self):
        for name in ("quantum_rss", "quantum_pages", "ibm", "amazon", "google", "inspire"):
            with self.subTest(source=name):
                self.assertIn(name, boards.SOURCES)
                self.assertNotIn(name, boards.GENERAL_SOURCES)


class OnsiteInTargetFieldTests(unittest.TestCase):
    def prefs(self, accept):
        from tools.profile_schema import CareerPreferences
        return CareerPreferences(remote_only=True, relocation=False,
                                 work_authorization={"current_country": "AR", "authorized_regions": ["EU"]},
                                 rules={"onsite_abroad": {"mode": "veto"}},
                                 location_flex={"enabled": True, "min_hits": 1, "accept_onsite_in": accept, "onsite_penalty": 1.0})

    def test_onsite_in_an_accepted_region_is_a_penalty_not_a_veto(self):
        from tools.preferences import onsite_abroad_effect
        text = "Quantum Software Intern\nQiskit work in our Munich office."
        self.assertEqual(onsite_abroad_effect(self.prefs(["EU"]), "Munich, Germany", False, text), (False, 1.0))
        self.assertEqual(onsite_abroad_effect(self.prefs(["EU"]), "Boston, MA, United States", False, text), (True, 0.0))
        self.assertEqual(onsite_abroad_effect(self.prefs([]), "Munich, Germany", False, text), (True, 0.0))
        self.assertEqual(onsite_abroad_effect(self.prefs(["EU"]), "Munich, Germany", False, "Backend Engineer\nPython APIs"), (True, 0.0),
                         "only postings in the target field are relaxed")


if __name__ == "__main__":
    unittest.main()
