"""ATS prober: slug guesses, strict name verification, rate limits, and what gets written to companies.yaml."""
import contextlib
import io
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

from tools import ats_prober as prober
from tools.ats_prober import Hit, RateLimited, choose, names_match, probe_company, slug_candidates


class SlugTests(unittest.TestCase):
    def test_variants_cover_joined_hyphenated_and_trimmed_names(self):
        self.assertEqual(slug_candidates("IonQ"), ["ionq"])
        slugs = slug_candidates("Alice & Bob")
        self.assertIn("aliceandbob", slugs)
        self.assertIn("alice-and-bob", slugs)
        terra = slug_candidates("Terra Quantum Inc.")
        self.assertEqual(terra[0], "terraquantum")
        self.assertIn("terra", terra)
        self.assertEqual(len(slugs), len(set(slugs)))


class NameMatchTests(unittest.TestCase):
    def test_same_company_matches(self):
        self.assertTrue(names_match("Terra Quantum", "Terra Quantum "))
        self.assertTrue(names_match("Oxford Quantum Circuits", "Oxford  Quantum circuits"))
        self.assertTrue(names_match("Acme Inc.", "Acme"))

    def test_a_shorter_or_different_board_name_does_not_match(self):
        for company, board in [("Quantum Motion", "Motion"), ("Terra Quantum", "Terra"), ("Alpine Quantum Technologies", "Alpine Nederland B.V"),
                               ("1QBit", "Workable"), ("", "Anything")]:
            with self.subTest(company=company, board=board):
                self.assertFalse(names_match(company, board))


class ProbeTests(unittest.TestCase):
    def test_first_existing_slug_per_provider_and_rate_limit_is_reported_not_hidden(self):
        calls = []

        def greenhouse(slug):
            calls.append(slug)
            return (5, "Acme Labs") if slug == "acme-labs" else None

        def lever(slug):
            raise RateLimited(slug)

        hits, limited = probe_company("Acme Labs", {"greenhouse": greenhouse, "lever": lever})
        self.assertEqual([(h.provider, h.slug, h.postings, h.verified) for h in hits], [("greenhouse", "acme-labs", 5, True)])
        self.assertEqual(limited, ["lever"])
        self.assertEqual(calls, ["acmelabs", "acme-labs"], "stops at the first slug that exists")

    def test_choose_prefers_verified_with_postings_and_ignores_empty_boards(self):
        verified_empty = Hit("A", "workable", "a", 0, "A", True)
        unverified_busy = Hit("A", "ashby", "quantum", 22, "", False)
        verified = Hit("A", "recruitee", "a", 3, "A", True)
        self.assertEqual(choose([verified_empty, unverified_busy, verified]), verified)
        self.assertIsNone(choose([verified_empty, unverified_busy]))
        self.assertEqual(choose([verified_empty, unverified_busy], accept_unverified=True), unverified_busy)


class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.interval = unittest.mock.patch.dict(prober.MIN_INTERVAL, {"workable": 0.0})
        self.interval.start()

    def tearDown(self):
        self.interval.stop()
        prober.reset_breakers()

    def test_a_provider_that_keeps_rate_limiting_is_left_alone_for_the_rest_of_the_run(self):
        prober.reset_breakers()
        calls = []

        def blocked(slug):
            calls.append(slug)
            raise RateLimited(slug)

        for name in ("Alpha Co", "Beta Co", "Gamma Co", "Delta Co"):
            hits, limited = probe_company(name, {"workable": blocked})
            self.assertEqual((hits, limited), ([], ["workable"]))
        self.assertEqual(len(calls), prober.BREAKER_STRIKES, "no more calls once the breaker opens")

    def test_a_success_resets_the_strikes(self):
        prober.reset_breakers()
        answers = iter([RateLimited("x"), (1, "Alpha Co"), RateLimited("y"), RateLimited("z")])

        def flaky(slug):
            value = next(answers)
            if isinstance(value, Exception):
                raise value
            return value

        probe_company("Alpha Co", {"workable": flaky})
        probe_company("Alpha Co", {"workable": flaky})
        self.assertFalse(prober.provider_blocked("workable") and prober._STRIKES["workable"] > prober.BREAKER_STRIKES)


class MainTests(unittest.TestCase):
    PROBES = {
        "greenhouse": lambda slug: {"newco": (4, "NewCo"), "lookalike": (9, "Different Name")}.get(slug),
        "lever": lambda slug: (7, "") if slug == "lookalike" else None,
    }

    POSTINGS = {"newco": [{"title": "Backend Engineer", "is_remote": True}, {"title": "Sales Lead", "is_remote": True}],
                "lookalike": [{"title": "Backend Engineer", "is_remote": False}]}
    FETCH = staticmethod(lambda provider, slug: MainTests.POSTINGS[slug])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "companies.yaml"
        self.path.write_text('# header\ncompanies:\n  - {name: "Existing Co", ats_provider: "lever", slug: "existing", domain: "e.com"}\n', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def names(self):
        return [c["name"] for c in yaml.safe_load(self.path.read_text())["companies"]]

    def run_main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return prober.main([*args, "--workers", "1"], probes=self.PROBES, companies_path=self.path, fit_fetch=self.FETCH)

    def test_dry_run_writes_nothing(self):
        before = self.path.read_text()
        self.run_main("NewCo")
        self.assertEqual(self.path.read_text(), before)

    def test_add_appends_only_verified_new_companies_and_keeps_the_file_valid(self):
        self.run_main("NewCo", "Lookalike", "Existing Co", "--add")
        self.assertEqual(self.names(), ["Existing Co", "NewCo"])
        text = self.path.read_text()
        self.assertTrue(text.startswith("# header"))
        entry = next(c for c in yaml.safe_load(text)["companies"] if c["name"] == "NewCo")
        self.assertEqual((entry["ats_provider"], entry["slug"]), ("greenhouse", "newco"))

    def test_unverified_boards_are_added_only_when_accepted(self):
        self.run_main("Lookalike", "--add", "--accept-unverified", "--min-fit", "0")
        self.assertIn("Lookalike", self.names())

    def test_boards_without_remote_software_postings_are_not_added_unless_asked(self):
        self.run_main("Lookalike", "--add", "--accept-unverified")
        self.assertNotIn("Lookalike", self.names())
        self.run_main("Lookalike", "--add", "--accept-unverified", "--min-fit", "0")
        self.assertIn("Lookalike", self.names())

    def test_the_entry_records_how_many_remote_software_postings_it_had(self):
        self.run_main("NewCo", "--add")
        notes = next(c["notes"] for c in yaml.safe_load(self.path.read_text())["companies"] if c["name"] == "NewCo")
        self.assertIn("1 remote software", notes)

    def test_measure_fit_counts_remote_software_titles_only(self):
        hit = prober.measure_fit(Hit("A", "greenhouse", "newco", 2, "NewCo", True), self.FETCH)
        self.assertEqual((hit.remote, hit.fit), (2, 1))
        unmeasured = prober.measure_fit(Hit("A", "greenhouse", "x", 2, "A", True), lambda p, s: 1 / 0)
        self.assertEqual(unmeasured.fit, -1)

    def test_nameless_boards_are_verified_from_their_postings(self):
        about = lambda name: {"title": "Backend Engineer", "is_remote": True, "raw_description": f"About {name}: we build things."}
        self.assertTrue(prober.verified_by_postings("PostHog", [about("PostHog"), about("PostHog"), about("someone")]))
        self.assertFalse(prober.verified_by_postings("PostHog", [about("Acme"), about("Acme"), about("PostHog")]))
        self.assertFalse(prober.verified_by_postings("Recall.ai", [about("Recall.ai"), about("Recall")]), "'Recall' is a common word: needs the domain")
        self.assertTrue(prober.verified_by_postings("Recall.ai", [about("Recall.ai at recall.ai"), about("Recall")], "https://www.recall.ai"))
        self.assertFalse(prober.verified_by_postings("PostHog", [{"title": "x", "raw_description": ""}]))

    def test_short_generic_names_also_need_the_website_domain(self):
        posts = [{"title": "Engineer", "raw_description": "Join Flex, the payments app."}]
        self.assertFalse(prober.verified_by_postings("Flex", posts, "https://flex.one"))
        self.assertTrue(prober.verified_by_postings("Flex", [{"title": "Engineer", "raw_description": "Join Flex at flex.one today."}], "https://www.flex.one"))
        self.assertFalse(prober.verified_by_postings("Flex", [{"title": "Engineer", "raw_description": "Join Flex at flex.one."}], ""))

    def test_running_twice_does_not_duplicate(self):
        self.run_main("NewCo", "--add")
        self.run_main("NewCo", "--add")
        self.assertEqual(self.names().count("NewCo"), 1)

    def test_provider_selection_limits_what_is_probed(self):
        seen = []
        probes = {"greenhouse": lambda s: seen.append(("greenhouse", s)), "lever": lambda s: seen.append(("lever", s))}
        with contextlib.redirect_stdout(io.StringIO()):
            prober.main(["Zed", "--providers", "lever", "--workers", "1"], probes=probes, companies_path=self.path)
        self.assertTrue(seen and all(p == "lever" for p, _ in seen))

    def test_seed_file_ignores_comments_and_blank_lines(self):
        seeds = Path(self.tmp.name) / "seeds.txt"
        seeds.write_text("# comment\n\nNewCo\n  \n", encoding="utf-8")
        self.assertEqual(prober.read_names(seeds), ["NewCo"])


if __name__ == "__main__":
    unittest.main()


class RestrictedSearchTest(unittest.TestCase):
    def test_generic_single_word_slugs_are_not_guessed(self):
        self.assertNotIn("quantum", slug_candidates("Quantum Machines"))
        self.assertNotIn("machines", slug_candidates("Quantum Machines"))
        self.assertEqual(slug_candidates("IonQ"), ["ionq"])

    def test_board_name_with_a_corporate_word_matches(self):
        self.assertTrue(names_match("Maybell Quantum", "Maybell Quantum Industries"))
        self.assertFalse(names_match("Quantum Motion", "Motion"))

    def test_board_matched_by_several_companies_is_dropped_unless_verified(self):
        from tools.ats_prober import drop_shared_boards
        shared = lambda name: Hit(name, "ashby", "quantum", 9, "", False)
        own = Hit("Quantum Source", "greenhouse", "quantumsource", 3, "Quantum Source", True)
        with unittest.mock.patch("builtins.print"):
            out = drop_shared_boards([("Quantum X", ([shared("Quantum X")], [])),
                                      ("Quantum Source", ([shared("Quantum Source"), own], []))])
        self.assertEqual(out[0][1][0], [])
        self.assertEqual(out[1][1][0], [own])
