"""Job board ingestion: each source parses its real payload shape, filters by keywords and stores through upsert_job."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import ats_providers, ingest_boards as boards
from tools.db import get_db

CFG = {**boards.DEFAULT_CONFIG, "himalayas_queries": ["quantum"], "himalayas_pages": 1, "wwr_feeds": ["remote-programming-jobs"]}


def response(payload, status=200):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return SimpleNamespace(status_code=status, content=body, json=lambda: json.loads(body))


class SourceParsingTests(unittest.TestCase):
    def fetch(self, fn, payload, status=200):
        with mock.patch.object(boards, "get_with_retry", return_value=response(payload, status)):
            return fn(CFG)

    def test_remoteok_skips_the_legal_header_row(self):
        jobs = self.fetch(boards.fetch_remoteok, [{"legal": "terms"}, {"position": "Quantum Engineer", "company": "Acme", "url": "https://remoteok.com/1", "tags": ["python"], "description": "<p>x</p>"}])
        self.assertEqual([(j["company"], j["title"], j["is_remote"]) for j in jobs], [("Acme", "Quantum Engineer", True)])

    def test_remotive(self):
        jobs = self.fetch(boards.fetch_remotive, {"jobs": [{"company_name": "Acme", "title": "Dev", "url": "https://remotive.com/1", "candidate_required_location": "Worldwide", "description": "d", "tags": ["a"]}]})
        self.assertEqual(jobs[0]["location"], "Worldwide")
        self.assertEqual(jobs[0]["portal"], "remotive")

    def test_himalayas_uses_search_and_dedupes_by_link(self):
        item_ar = {"companyName": "QuEra", "title": "Quantum SWE", "applicationLink": "https://himalayas.app/x",
                   "locationRestrictions": ["Argentina"], "description": "d", "categories": ["Dev"]}
        item_us = {"companyName": "Acme", "title": "Backend Engineer", "applicationLink": "https://himalayas.app/y",
                   "locationRestrictions": ["United States"], "description": "d2", "categories": ["Dev"]}
        item_ww = {"companyName": "Foo", "title": "Fullstack Dev", "applicationLink": "https://himalayas.app/z",
                   "locationRestrictions": [], "description": "d3", "categories": ["Dev"]}
        # The function calls search for each query (himalayas_queries has "quantum") + browse.
        # Provide: 1 search response (page 1 for "quantum"), extra queries (4 more) → 5 search calls, then browse feed call.
        empty_search = {"jobs": []}
        all_responses = [{"jobs": [item_ar, item_us, item_ar, item_ww]}] + [empty_search] * 10
        cfg = {**CFG, "himalayas_browse_limit": 5, "himalayas_country": "Argentina"}
        responses = iter(all_responses)
        with mock.patch.object(boards, "get_with_retry", side_effect=lambda url, **kw: response(next(responses))):
            jobs = boards.fetch_himalayas(cfg)
        urls = {j["url"] for j in jobs}
        self.assertIn("https://himalayas.app/x", urls, "Argentina job included")
        self.assertIn("https://himalayas.app/z", urls, "Worldwide job included")
        self.assertNotIn("https://himalayas.app/y", urls, "US-only job excluded")
        self.assertEqual(len(jobs), 2, "deduplication works")

    def test_weworkremotely_rss_splits_company_and_title(self):
        rss = b"""<rss><channel><item><title>Dropbox: Backend Engineer</title><region>Anywhere in the World</region>
        <category>Back-End</category><description>&lt;p&gt;hi&lt;/p&gt;</description><link>https://weworkremotely.com/remote-jobs/dropbox-be</link></item></channel></rss>"""
        jobs = self.fetch(boards.fetch_weworkremotely, rss)
        self.assertEqual((jobs[0]["company"], jobs[0]["title"], jobs[0]["location"]), ("Dropbox", "Backend Engineer", "Anywhere in the World"))

    def test_hackernews_comment_parsing(self):
        ok = boards.parse_hn_comment(1, 'Acme | Quantum Engineer | REMOTE (US) | $150k<p>We build <a href="https:&#x2F;&#x2F;acme.io&#x2F;jobs">jobs</a>')
        self.assertEqual((ok["company"], ok["title"], ok["is_remote"]), ("Acme", "Quantum Engineer", True))
        self.assertEqual(ok["url"], "https://acme.io/jobs")
        self.assertNotIn("$150k", ok["location"])
        self.assertIsNone(boards.parse_hn_comment(2, "Just a reply, not a posting"))
        onsite = boards.parse_hn_comment(3, "Acme | Engineer | ONSITE (remote not possible) | NYC")
        self.assertFalse(onsite["is_remote"])
        self.assertTrue(onsite["url"].endswith("item?id=3"))

    def test_http_error_raises_source_error(self):
        with self.assertRaises(boards.SourceError):
            self.fetch(boards.fetch_remoteok, [], status=503)


class RelevanceTests(unittest.TestCase):
    def test_title_keyword_or_body_keyword(self):
        p = lambda t, d="": {"title": t, "tags": "", "raw_description": d}
        self.assertTrue(boards.relevant(p("Senior Software Engineer"), CFG))
        self.assertTrue(boards.relevant(p("Researcher", "<p>We work on qubits</p>"), CFG))
        self.assertFalse(boards.relevant(p("Account Executive", "sell things"), CFG))


class RunIngestionTests(unittest.TestCase):
    def test_stores_relevant_postings_once_and_reports_irrelevant(self):
        posting = lambda title, url, body="<p>Python and qubits.</p>": {"company": "Acme", "title": title, "url": url, "location": "Worldwide", "is_remote": True,
                                      "raw_description": body, "description_format": "html", "portal": "remoteok", "tags": ""}
        feed = [posting("Quantum Software Engineer", "https://r.io/1"), posting("Sales Manager", "https://r.io/2", "<p>Sell things.</p>")]
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "t.db"
            with mock.patch.dict(boards.SOURCES, {"remoteok": lambda cfg: feed}):
                first = boards.run_board_ingestion(db_path=db, sources=["remoteok"])
                second = boards.run_board_ingestion(db_path=db, sources=["remoteok"])
            with get_db(db) as conn:
                rows = conn.execute("SELECT title, portal, is_remote FROM jobs").fetchall()
        self.assertEqual((first["new"], first["irrelevant"]), (1, 1))
        self.assertEqual((second["new"], second["refreshed"]), (0, 1))
        self.assertEqual([tuple(r) for r in rows], [("Quantum Software Engineer", "remoteok", 1)])

    def test_failing_source_does_not_stop_the_others(self):
        def broken(cfg):
            raise boards.SourceError("remoteok", 503)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(boards.SOURCES, {"remoteok": broken, "remotive": lambda cfg: []}):
            stats = boards.run_board_ingestion(db_path=Path(tmp) / "t.db", sources=["remoteok", "remotive"])
        self.assertEqual(stats["sources_failed"], 1)


class NewAtsProviderTests(unittest.TestCase):
    def fetch(self, fn, slug, payload):
        with mock.patch.object(ats_providers, "get_with_retry", return_value=response(payload)):
            return fn(slug)

    def test_workable_widget_jobs(self):
        jobs = self.fetch(ats_providers.fetch_workable_jobs, "acme", {"jobs": [{"title": "ML Engineer", "url": "https://apply.workable.com/j/ABC", "city": "Paris", "country": "France", "telecommuting": True, "description": "<p>d</p>"}]})
        self.assertEqual((jobs[0]["portal"], jobs[0]["location"], jobs[0]["is_remote"]), ("workable:acme", "Paris, France", True))
        self.assertEqual(ats_providers.form_url("https://apply.workable.com/j/ABC"), "https://apply.workable.com/j/ABC/apply")
        self.assertEqual(ats_providers.detect("https://apply.workable.com/acme/j/ABC/"), ("workable", "acme"))

    def test_recruitee_offers_skip_unpublished(self):
        offers = {"offers": [
            {"title": "Copywriter", "slug": "copywriter-3", "status": "published", "location": "Amsterdam", "remote": False, "description": "<p>a</p>", "requirements": "<p>b</p>"},
            {"title": "Draft", "slug": "draft", "status": "draft"},
        ]}
        jobs = self.fetch(ats_providers.fetch_recruitee_jobs, "bunq", offers)
        self.assertEqual([j["url"] for j in jobs], ["https://bunq.recruitee.com/o/copywriter-3"])
        self.assertIn("<p>b</p>", jobs[0]["raw_description"])
        self.assertTrue(ats_providers.host_allowed("https://bunq.recruitee.com/o/copywriter-3/c/new"))
        self.assertEqual(ats_providers.detect("https://bunq.recruitee.com/o/x"), ("recruitee", "bunq"))


QUBITSOK_LIST = ('<script>self.__next_f.push([1,"{\\"jobMetadata\\":['
                 '{\\"id\\":1,\\"title\\":\\"Quantum SDK Engineer\\",\\"company\\":\\"Atom Computing\\",\\"is_active\\":true,\\"role_type\\":\\"🛠 Engineer / Developer\\",'
                 '\\"degree_requirement\\":\\"none_stated\\",\\"qubits_url\\":\\"atom-sdk-1\\",\\"location_details\\":{\\"city\\":\\"Boulder\\",\\"country\\":\\"United States\\",'
                 '\\"is_remote\\":false,\\"is_hybrid\\":true},\\"technology_tags\\":[{\\"name\\":\\"Python\\"}]},'
                 '{\\"id\\":2,\\"title\\":\\"Senior Physicist\\",\\"company\\":\\"Q Labs\\",\\"is_active\\":true,\\"role_type\\":\\"🧪 Scientist / Researcher\\",'
                 '\\"degree_requirement\\":\\"phd_required\\",\\"qubits_url\\":\\"q-phys-2\\",\\"location_details\\":{\\"is_remote\\":true}},'
                 '{\\"id\\":3,\\"title\\":\\"Account Executive\\",\\"company\\":\\"Q Sales\\",\\"is_active\\":true,\\"role_type\\":\\"💼 Business / Sales\\",'
                 '\\"degree_requirement\\":\\"none_stated\\",\\"qubits_url\\":\\"q-sales-3\\",\\"location_details\\":{\\"is_remote\\":true}},'
                 '{\\"id\\":4,\\"title\\":\\"Lab Engineer\\",\\"company\\":\\"Onsite Co\\",\\"is_active\\":true,\\"role_type\\":\\"🛠 Engineer / Developer\\",'
                 '\\"degree_requirement\\":\\"none_stated\\",\\"qubits_url\\":\\"onsite-4\\",\\"location_details\\":{\\"is_remote\\":false,\\"is_hybrid\\":false}}'
                 ']}"])</script>')
QUBITSOK_JOB = ('<nav><a class="ui-btn" href="/hire">Post a job</a></nav><div class="ui-actions">'
                '<a class="ui-btn" href="https://jobs.lever.co/atomcomputing/abc-123?ref=qubitsok" target="_blank">Apply</a></div>'
                '<script>self.__next_f.push([1,"{\\"description\\":\\"&lt;p&gt;Build our quantum SDK in Python.&lt;/p&gt;\\"}"])</script>')


class QubitsokTests(unittest.TestCase):
    def test_only_remote_or_hybrid_engineering_without_a_required_phd_is_fetched(self):
        jobs = boards.qubitsok_jobs(QUBITSOK_LIST)
        self.assertEqual(len(jobs), 4)
        self.assertEqual([j["id"] for j in jobs if boards.qubitsok_wanted(j)], [1])

    def test_job_page_gives_the_employers_apply_link_and_description(self):
        pages = {"https://qubitsok.com/job": QUBITSOK_LIST, "https://qubitsok.com/job/atom-sdk-1": QUBITSOK_JOB}
        fake = lambda url, source, params=None, accept=None: SimpleNamespace(content=pages[url].encode("utf-8"))
        with mock.patch.object(boards, "_get", side_effect=fake), mock.patch.object(boards.time, "sleep"):
            jobs = boards.fetch_qubitsok(CFG)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual((job["url"], job["portal"]), ("https://jobs.lever.co/atomcomputing/abc-123", "lever:atomcomputing"))
        self.assertEqual((job["location"], job["is_remote"]), ("Hybrid, Boulder, United States", False))
        self.assertIn("Build our quantum SDK in Python.", job["raw_description"])
        self.assertIn("Work arrangement: hybrid", job["raw_description"], "states the arrangement so the hybrid rule can see it")

    def test_portal_follows_the_apply_link(self):
        self.assertEqual(boards.qubitsok_portal("https://apply.workable.com/j/95FC0763E7"), "workable")
        self.assertEqual(boards.qubitsok_portal("https://uk.linkedin.com/jobs/view/x"), "qubitsok")


class IngestOnlyProviderTests(unittest.TestCase):
    def fetch(self, fn, slug, *payloads):
        with mock.patch.object(ats_providers, "get_with_retry", side_effect=[response(p) for p in payloads]) as get:
            return fn(slug), get

    def test_comeet_uses_uid_and_token_from_the_slug(self):
        item = {"name": "Quantum SDK Engineer", "url_comeet_hosted_page": "https://www.comeet.com/jobs/acme/F1.001/x/AB.1", "workplace_type": "Remote",
                "location": {"city": "Tel Aviv-Yafo", "country": "IL"}, "details": [{"name": "Description", "value": "<p>Build</p>"}]}
        jobs, get = self.fetch(ats_providers.fetch_comeet_jobs, "F1.001:TOKEN", [item])
        self.assertIn("company/F1.001/positions?token=TOKEN", get.call_args.args[0])
        self.assertEqual((jobs[0]["portal"], jobs[0]["is_remote"], jobs[0]["location"]), ("comeet:F1.001", True, "Tel Aviv-Yafo, IL"))
        self.assertIn("<p>Build</p>", jobs[0]["raw_description"])

    def test_hibob_sends_the_company_header_and_reads_workspace_type(self):
        ad = {"id": "abc", "title": "Software Developer", "site": "Remote", "country": "Canada", "workspaceType": "Remote", "description": "<p>d</p>"}
        jobs, get = self.fetch(ats_providers.fetch_hibob_jobs, "xanadu", {"jobAdDetails": [ad]})
        self.assertEqual(get.call_args.kwargs["headers"]["companyidentifier"], "xanadu")
        self.assertEqual((jobs[0]["url"], jobs[0]["is_remote"]), ("https://xanadu.careers.hibob.com/jobs/abc", True))

    def test_rippling_reads_the_description_from_the_detail_call(self):
        listing = [{"uuid": "u1", "name": "Engineer", "url": "https://ats.rippling.com/zq/jobs/u1", "workLocation": {"label": "Remote (United States)"}}]
        detail = {"uuid": "u1", "description": {"company": "<p>About us</p>", "role": "<p>The role</p>"}}
        jobs, get = self.fetch(ats_providers.fetch_rippling_jobs, "zq", listing, detail)
        self.assertEqual(get.call_count, 2)
        self.assertTrue(jobs[0]["is_remote"])
        self.assertIn("The role", jobs[0]["raw_description"])

    def test_comeet_and_hibob_are_ingested_and_fillable_only_on_their_own_hosts(self):
        # Approved by the user in Dec 2026 (they were ingest-only before); comeet.co (the form iframe host) approved the same month.
        # The host check still rejects look-alikes.
        for name, hosts in (("comeet", ("comeet.com", "comeet.co")), ("hibob", ("careers.hibob.com",))):
            provider = ats_providers.get(name)
            self.assertIsNotNone(provider.fetch)
            self.assertEqual(provider.apply_hosts, hosts)
        self.assertTrue(ats_providers.host_allowed("https://xanadu.careers.hibob.com/jobs/abc"))
        self.assertFalse(ats_providers.host_allowed("https://hibob.com.evil.io/jobs/abc"))
        self.assertFalse(ats_providers.host_allowed("http://xanadu.careers.hibob.com/jobs/abc"))

    def test_rippling_is_approved_with_its_own_form_url(self):
        url = "https://ats.rippling.com/zapata-quantum/jobs/95c4393e"
        self.assertTrue(ats_providers.host_allowed(url))
        self.assertFalse(ats_providers.host_allowed("https://ats.rippling.com.evil.io/zapata-quantum/jobs/1"))
        self.assertEqual(ats_providers.form_url(url), url + "/apply?step=application")
        self.assertEqual(ats_providers.form_url(url + "/apply?step=application"), url + "/apply?step=application")
        self.assertEqual(ats_providers.detect(url), ("rippling", "zapata-quantum"))


if __name__ == "__main__":
    unittest.main()
