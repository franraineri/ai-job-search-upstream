"""Config-driven site sources (tools/ingest_sites.py), per-source keyword filters and the Odoo careers provider."""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from tools import ats_providers as ats, ingest_boards as boards, ingest_sites as sites

CFG = {**boards.DEFAULT_CONFIG, "board_delay_seconds": 0, "workable_delay_seconds": 0}


def response(payload, status=200):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return SimpleNamespace(status_code=status, content=body, text=body.decode(), json=lambda: json.loads(body))


def feed(*payloads):
    queue = iter(payloads)
    return mock.patch.object(boards, "get_with_retry", side_effect=lambda url, **kw: response(next(queue)))


WORKABLE_JOB = {
    "id": "a1", "title": "Backend Developer", "url": "https://jobs.workable.com/view/a1/backend", "workplace": "remote",
    "locations": ["TELECOMMUTE", "Argentina"], "company": {"title": "OrderMesh"}, "department": "Tech",
    "location": {"city": "", "subregion": None, "countryName": "Argentina"}, "description": "<p>APIs</p>",
    "requirementsSection": "<ul><li>Python</li></ul>", "benefitsSection": "",
}


class WorkableSearchTests(unittest.TestCase):
    def test_posting_is_remote_with_place_and_full_text(self):
        posting = sites.workable_posting(WORKABLE_JOB)
        self.assertEqual((posting["company"], posting["title"], posting["is_remote"]), ("OrderMesh", "Backend Developer", True))
        self.assertEqual(posting["location"], "Remote (Argentina)")
        self.assertIn("Python", posting["raw_description"])

    def test_a_job_without_company_or_link_is_dropped(self):
        self.assertIsNone(sites.workable_posting({**WORKABLE_JOB, "company": {}}))
        self.assertIsNone(sites.workable_posting({**WORKABLE_JOB, "url": ""}))

    def test_every_query_runs_in_every_location_following_the_page_token(self):
        cfg = {**CFG, "workable_queries": ["developer"], "workable_locations": ["Argentina", "Chile"], "workable_pages": 3}
        second = {**WORKABLE_JOB, "id": "a2", "url": "https://jobs.workable.com/view/a2/x"}
        with feed({"jobs": [WORKABLE_JOB], "nextPageToken": "t"}, {"jobs": [second]}, {"jobs": [WORKABLE_JOB]}) as get:
            jobs = sites.fetch_workable_search(cfg)
        self.assertEqual({j["url"] for j in jobs}, {WORKABLE_JOB["url"], second["url"]})
        params = [c.kwargs["params"] for c in get.call_args_list]
        self.assertEqual([p.get("location") for p in params], ["Argentina", "Argentina", "Chile"])
        self.assertEqual(params[1]["pageToken"], "t")

    def test_a_rate_limit_after_some_results_keeps_what_was_read(self):
        cfg = {**CFG, "workable_queries": ["a", "b"], "workable_locations": [""], "workable_pages": 1}
        queue = iter([response({"jobs": [WORKABLE_JOB]}), response({}, status=429)])
        with mock.patch.object(boards, "get_with_retry", side_effect=lambda url, **kw: next(queue)), mock.patch.object(sites.logger, "warning"):
            self.assertEqual(len(sites.fetch_workable_search(cfg)), 1)


class WordpressTests(unittest.TestCase):
    SITE = {"name": "wp", "url": "https://wp.example", "type": "job", "company": "Fallback", "company_regex": r"\bAt ([A-Z][\w ]+?),"}

    def item(self, **over):
        return {"title": {"rendered": "Dev &amp; Ops"}, "link": "https://wp.example/jobs/1",
                "content": {"rendered": "<p>At Acme Corp, we build. Remote friendly.</p>"}, "job_location": [7], **over}

    def test_posting_takes_company_from_the_text_and_place_from_the_taxonomy(self):
        posting = sites.wordpress_posting(self.item(), self.SITE, {7: "Chile"})
        self.assertEqual((posting["company"], posting["title"], posting["location"], posting["is_remote"]),
                         ("Acme Corp", "Dev & Ops", "Chile", True))

    def test_company_falls_back_to_the_site_entry(self):
        posting = sites.wordpress_posting(self.item(content={"rendered": "<p>No name here.</p>"}), self.SITE, {})
        self.assertEqual(posting["company"], "Fallback")
        self.assertFalse(posting["is_remote"])

    def test_disabled_sites_are_not_read_and_pages_stop_on_a_short_page(self):
        cfg = {**CFG, "wordpress_sites": [{**self.SITE, "enabled": False}, {**self.SITE, "per_page": 2, "pages": 3}]}
        with feed([{"id": 7, "name": "Peru"}], [self.item(), self.item(link="https://wp.example/jobs/2")], [self.item(link="https://wp.example/jobs/3")]) as get:
            jobs = sites.fetch_wordpress_jobs(cfg)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(get.call_count, 3)

    def test_categories_are_sent_for_post_routes(self):
        cfg = {**CFG, "wordpress_sites": [{"name": "p", "url": "https://p.example", "type": "posts", "categories": [8, 9], "pages": 1}]}
        with feed([]) as get:
            sites.fetch_wordpress_jobs(cfg)
        self.assertEqual(get.call_args.kwargs["params"]["categories"], "8,9")


class PositionsApiTests(unittest.TestCase):
    ITEM = {"id": 1, "displayJobId": "122", "name": "Software Engineer", "standardizedLocations": ["CABA, CABA, AR"],
            "workLocationOption": "hybrid", "department": "Fintech"}
    SITE = {"name": "meli", "url": "https://careers.example", "company": "Meli", "pages": 3, "queries": ["dev"]}

    def test_posting_has_company_place_and_arrangement(self):
        posting = sites.positions_posting(self.ITEM, self.SITE)
        self.assertEqual((posting["company"], posting["location"], posting["is_remote"]), ("Meli", "CABA, CABA, AR", False))
        self.assertIn("hybrid", posting["raw_description"])
        self.assertTrue(posting["url"].endswith("?query=122"))

    def test_paging_follows_start_until_the_site_says_no_more(self):
        other = {**self.ITEM, "displayJobId": "123"}
        with feed({"positions": [self.ITEM], "hasMore": True}, {"positions": [other], "hasMore": False}) as get:
            jobs = sites.fetch_positions_api({**CFG, "positions_sites": [self.SITE]})
        self.assertEqual(len(jobs), 2)
        self.assertEqual([c.kwargs["params"]["start"] for c in get.call_args_list], [0, 1])


class SourceFilterTests(unittest.TestCase):
    CFG = {"require_keywords": ["quantum"], "title_keywords": ["sdk"],
           "source_filters": {"workable_search": {"require_keywords": [], "title_keywords": ["developer"]}}}

    def test_a_source_overrides_only_the_lists_it_names(self):
        posting = {"title": "Backend Developer", "tags": "", "raw_description": "Python"}
        self.assertFalse(boards.relevant(posting, boards.source_config(self.CFG, "remoteok")))
        self.assertTrue(boards.relevant(posting, boards.source_config(self.CFG, "workable_search")))

    def test_new_sources_are_registered_and_general(self):
        for name in ("workable_search", "wordpress_jobs", "positions_api"):
            self.assertIn(name, boards.SOURCES)
            self.assertIn(name, boards.GENERAL_SOURCES)

    def test_a_configured_wordpress_host_is_a_board_host(self):
        cfg = {"wordpress_sites": [{"url": "https://jobs.example.org"}]}
        self.assertTrue(boards.is_board_host("jobs.example.org", cfg))
        self.assertTrue(boards.is_board_host("jobs.workable.com"))


LISTING = '<a href="/en/jobs/abc-1">x</a><a href="/en/jobs/apply/abc-1">apply</a><a href="/en/jobs/page/2">2</a>'
PAGE_2 = '<a href="/en/jobs/def-2">y</a>'
DETAIL = "<main><h1>(ABC1) Backend  Developer</h1><p>LATAM | hybrid</p><p>Build APIs.</p></main>"


class OdooProviderTests(unittest.TestCase):
    def test_listing_pages_and_detail_become_postings(self):
        pages = {"https://acme.test/en/jobs": LISTING, "https://acme.test/en/jobs/page/2": PAGE_2,
                 "https://acme.test/en/jobs/abc-1": DETAIL, "https://acme.test/en/jobs/def-2": DETAIL.replace("hybrid", "Remote")}
        with mock.patch.object(ats, "get_with_retry", side_effect=lambda url, **kw: response(pages[url].encode())):
            jobs = ats.fetch_odoo_jobs("acme.test", "/en/jobs")
        self.assertEqual([j["url"] for j in jobs], ["https://acme.test/en/jobs/abc-1", "https://acme.test/en/jobs/def-2"])
        self.assertEqual((jobs[0]["title"], jobs[0]["location"], jobs[0]["is_remote"]), ("Backend Developer", "LATAM | hybrid", False))
        self.assertTrue(jobs[1]["is_remote"])
        self.assertEqual(jobs[0]["portal"], "odoo:acme.test")

    def test_form_is_the_apply_route_and_stays_put_when_already_there(self):
        self.assertEqual(ats.form_url("https://acme.test/en/jobs/abc-1", "odoo:acme.test"), "https://acme.test/en/jobs/apply/abc-1")
        self.assertEqual(ats.form_url("https://acme.test/jobs/detail/abc-1", "odoo:acme.test"), "https://acme.test/jobs/apply/abc-1")
        self.assertEqual(ats.form_url("https://acme.test/jobs/apply/abc-1", "odoo:acme.test"), "https://acme.test/jobs/apply/abc-1")

    def test_no_host_is_approved_by_the_provider_itself(self):
        self.assertEqual(ats.get("odoo").apply_hosts, ())
        self.assertFalse(ats.host_allowed("https://acme.test/jobs/apply/abc-1"))
        self.assertTrue(ats.host_allowed("https://acme.test/jobs/apply/abc-1", ("acme.test",)))


class WorkableHostTests(unittest.TestCase):
    def test_the_search_board_is_not_an_apply_host_but_account_forms_are(self):
        self.assertFalse(ats.host_allowed("https://jobs.workable.com/view/abc/remote-dev"))
        self.assertTrue(ats.host_allowed("https://apply.workable.com/huzzle/j/F28355FB21/apply/"))


if __name__ == "__main__":
    unittest.main()
