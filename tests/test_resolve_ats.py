"""Resolving board postings to the company's own ATS, and parsing company names from Wikipedia."""
import tempfile
import unittest
from pathlib import Path

from tools import ats_providers as ats
from tools import company_sources
from tools import resolve_ats as ra
from tools.ats_prober import Hit
from tools.db import get_db, init_db, resolved_source, upsert_job


class LinkTests(unittest.TestCase):
    def test_finds_an_ats_link_among_other_urls_and_decodes_html_entities(self):
        text = 'See <a href="https:&#x2F;&#x2F;acme.io&#x2F;about">us</a> and apply at https:&#x2F;&#x2F;jobs.ashbyhq.com&#x2F;acme&#x2F;1234abcd.'
        self.assertEqual(ra.extract_ats_link(text), ("https://jobs.ashbyhq.com/acme/1234abcd", "ashby:acme"))

    def test_no_ats_link_returns_none(self):
        self.assertIsNone(ra.extract_ats_link("Apply at https://www.linkedin.com/jobs/view/1 or https://acme.io/jobs"))
        self.assertIsNone(ra.extract_ats_link(""))


class BoardTests(unittest.TestCase):
    POSTINGS = [
        {"title": "Senior Backend Engineer", "url": "https://boards.greenhouse.io/acme/jobs/1", "portal": "greenhouse:acme"},
        {"title": "Product Designer", "url": "https://boards.greenhouse.io/acme/jobs/2", "portal": "greenhouse:acme"},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = ra.BoardCache(db_path=Path(self.tmp.name) / "cache.db", now=lambda: 1000.0)
        self.probed = []

    def tearDown(self):
        self.tmp.cleanup()

    def probe(self, company):
        self.probed.append(company)
        return [Hit(company, "greenhouse", "acme", 2, "Acme", True)], []

    def fetch(self, provider, slug):
        return self.POSTINGS

    def test_resolves_by_matching_the_title_on_the_companys_board(self):
        found = ra.resolve("Acme", "Backend Engineer, Senior (Remote)", "no links", self.cache, self.probe, self.fetch)
        self.assertEqual((found.url, found.portal, found.how), ("https://boards.greenhouse.io/acme/jobs/1", "greenhouse:acme", "board"))

    def test_a_title_that_is_no_longer_on_the_board_stays_unresolved(self):
        self.assertIsNone(ra.resolve("Acme", "Staff Data Scientist", "", self.cache, self.probe, self.fetch))

    def test_a_link_in_the_text_wins_and_needs_no_probing(self):
        found = ra.resolve("Acme", "Anything", "apply https://jobs.lever.co/acme/abc-123", self.cache, self.probe, self.fetch)
        self.assertEqual((found.how, found.portal), ("link", "lever:acme"))
        self.assertEqual(self.probed, [])

    def test_the_board_lookup_is_cached_including_misses(self):
        ra.resolve("Acme", "Backend Engineer", "", self.cache, self.probe, self.fetch)
        ra.resolve("Acme", "Designer", "", self.cache, self.probe, self.fetch)
        self.assertEqual(self.probed, ["Acme"])
        ra.find_board("Ghost", self.cache, lambda c: ([], []))
        self.assertIsNone(ra.find_board("Ghost", self.cache, lambda c: 1 / 0), "a remembered miss is not probed again")

    def test_a_rate_limited_lookup_is_not_remembered_as_a_miss(self):
        self.assertIsNone(ra.find_board("Slowco", self.cache, lambda c: ([], ["workable"])))
        self.assertIsNone(self.cache.get("Slowco"))

    def test_an_expired_cache_entry_is_probed_again(self):
        ra.find_board("Acme", self.cache, self.probe)
        later = ra.BoardCache(db_path=self.cache.db_path, now=lambda: 1000.0 + 15 * 86400)
        ra.find_board("Acme", later, self.probe)
        self.assertEqual(self.probed, ["Acme", "Acme"])


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)
        self.cache = ra.BoardCache(db_path=Path(self.tmp.name) / "cache.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolve_pending_rewrites_only_shortlisted_board_jobs_and_survives_reingest(self):
        with get_db(self.db) as conn:
            job, _ = upsert_job(conn, "Backend Engineer", "Acme", "https://remoteok.com/x", "remoteok", "Remote", True, "d" * 50, "d" * 50)
            conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (job,))
            other, _ = upsert_job(conn, "Designer", "Beta", "https://remoteok.com/y", "remoteok")
            ats_job, _ = upsert_job(conn, "Engineer", "Gamma", "https://boards.greenhouse.io/gamma/jobs/9", "greenhouse:gamma")
            conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (ats_job,))
        postings = [{"title": "Backend Engineer", "url": "https://jobs.lever.co/acme/1", "portal": "lever:acme"}]
        stats = ra.resolve_pending(self.db, cache=self.cache, probe=lambda c: ([Hit(c, "lever", "acme", 1, "Acme", True)], []), fetch=lambda p, s: postings)
        self.assertEqual((stats["checked"], stats["resolved"], stats["by_board"]), (1, 1, 1), "the already-ATS and the non-shortlisted job are left alone")
        with get_db(self.db) as conn:
            self.assertEqual(tuple(conn.execute("SELECT url, portal FROM jobs WHERE id = ?", (job,)).fetchone()), ("https://jobs.lever.co/acme/1", "lever:acme"))
            self.assertEqual(conn.execute("SELECT url FROM jobs WHERE id = ?", (other,)).fetchone()[0], "https://remoteok.com/y")
            self.assertEqual(resolved_source(conn, "Acme", "Backend Engineer", "https://remoteok.com/x"), ("https://jobs.lever.co/acme/1", "lever:acme"))
            self.assertIsNone(resolved_source(conn, "Beta", "Designer", "https://remoteok.com/y"))

    def test_dry_run_changes_nothing(self):
        with get_db(self.db) as conn:
            job, _ = upsert_job(conn, "Backend Engineer", "Acme", "https://remoteok.com/x", "remoteok")
            conn.execute("UPDATE jobs SET status = 'SHORTLISTED' WHERE id = ?", (job,))
        postings = [{"title": "Backend Engineer", "url": "https://jobs.lever.co/acme/1", "portal": "lever:acme"}]
        stats = ra.resolve_pending(self.db, dry_run=True, cache=self.cache, probe=lambda c: ([Hit(c, "lever", "acme", 1, "Acme", True)], []), fetch=lambda p, s: postings)
        self.assertEqual(stats["resolved"], 1)
        with get_db(self.db) as conn:
            self.assertEqual(conn.execute("SELECT portal FROM jobs WHERE id = ?", (job,)).fetchone()[0], "remoteok")

    def test_a_resolved_url_passes_the_approved_host_check(self):
        self.assertTrue(ats.host_allowed("https://jobs.lever.co/acme/1"))
        self.assertFalse(ra.needs_resolution("https://jobs.lever.co/acme/1", "lever:acme"))
        self.assertTrue(ra.needs_resolution("https://remoteok.com/x", "remoteok"))


WIKITEXT = """{| class="wikitable"
|-
! Company !! Date initiated !! Area !! Technology
|-
|AbaQus
|2021
|Applications
|Algorithms
|-
| [[Accenture]]|| 2017 || Computing
| ||
|-
|[[Quantum Machines|Quantum Machines Ltd]]
|2018
|Computing/Communication
|<ref>x</ref>
|-
|AEGIQ
|2019
|Communication
|Photonics
|}"""


YC = [
    {"name": "Remote SaaS", "status": "Active", "isHiring": True, "regions": ["America / Canada", "Fully Remote"], "tags": ["SaaS"], "industry": "B2B"},
    {"name": "Office Only", "status": "Active", "isHiring": True, "regions": ["United States of America"], "tags": ["SaaS"], "industry": "B2B"},
    {"name": "Robot Co", "status": "Active", "isHiring": True, "regions": ["Remote"], "tags": ["Hardware", "Robotics"], "industry": "Industrials"},
    {"name": "Clinic AI", "status": "Active", "isHiring": True, "regions": ["Remote"], "tags": ["AI"], "industry": "Healthcare"},
    {"name": "Qubit Labs", "status": "Active", "isHiring": True, "regions": ["United States of America"], "tags": ["Quantum Computing"], "industry": "B2B"},
    {"name": "Gone Inc", "status": "Inactive", "isHiring": True, "regions": ["Remote"], "tags": [], "industry": "B2B"},
    {"name": "LatAm Pay", "status": "Active", "isHiring": True, "regions": ["Latin America"], "tags": ["Fintech"], "industry": "Fintech"},
]


class YCTests(unittest.TestCase):
    def test_keeps_remote_or_latam_software_startups_and_quantum_ones_first(self):
        self.assertEqual(company_sources.yc_startups(lambda: YC), ["Qubit Labs", "Remote SaaS", "LatAm Pay"])


class WikipediaTests(unittest.TestCase):
    def test_names_are_cleaned_and_filtered_by_area(self):
        self.assertEqual(company_sources.parse_companies(WIKITEXT), ["Accenture", "Quantum Machines Ltd"])
        self.assertEqual(len(company_sources.parse_companies(WIKITEXT, area_filter=None)), 4)

    def test_fetch_is_injectable(self):
        self.assertEqual(company_sources.wikipedia_quantum_companies(lambda: WIKITEXT), ["Accenture", "Quantum Machines Ltd"])


if __name__ == "__main__":
    unittest.main()


class ResolverEvidenceTest(unittest.TestCase):
    def test_a_renamed_posting_is_found_by_its_description(self):
        from tools.resolve_ats import match_posting
        letters = lambda prefix, n: [prefix + "".join(chr(97 + int(d)) for d in str(i)) for i in range(n)]
        body = " ".join(letters("alpha", 80))
        other = " ".join(letters("omega", 80))
        postings = [{"title": "Backend Engineer, GitLab Orbit", "raw_description": body, "url": "u1"},
                    {"title": "Backend Engineer, Core", "raw_description": other, "url": "u2"}]
        self.assertEqual(match_posting(postings, "Backend Engineer, Knowledge Graph", body)["url"], "u1")
        self.assertIsNone(match_posting(postings, "Backend Engineer, Knowledge Graph", "short text"))

    def test_company_names_lose_batch_tags_and_suffixes(self):
        from tools.resolve_ats import clean_company
        self.assertEqual(clean_company("MixRank (YC S11)"), "MixRank")
        self.assertEqual(clean_company("Fluence International, Inc."), "Fluence International")
        self.assertEqual(clean_company("Lemon.io"), "Lemon")

    def test_the_company_site_link_to_its_ats_is_used(self):
        from tools.resolve_ats import website_board
        pages = {"https://acme.example/careers": '<a href="https://jobs.lever.co/acme/123">Jobs</a>'}
        self.assertEqual(website_board("Apply at http://acme.example today", get=lambda u: pages.get(u, "")), ("lever", "acme"))
        self.assertIsNone(website_board("See https://weworkremotely.com/x", get=lambda u: ""))
