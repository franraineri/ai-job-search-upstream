"""Fuzzy title dedupe: near-identical titles merge, different levels or roles never do."""
import tempfile
import unittest
from pathlib import Path

from tools.db import get_db, init_db, upsert_job
from tools.dedupe import normalize_title, titles_match


class TitleMatchTests(unittest.TestCase):
    def test_same_role_written_differently_matches(self):
        for a, b in [
            ("Senior Python Engineer (m/f/d)", "Python Engineer, Senior"),
            ("Quantum Software Engineer", "Quantum Software Engineer - Remote"),
            ("Data Scientist (Remote)", "Data Scientist"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertTrue(titles_match(a, b))

    def test_different_level_or_role_never_matches(self):
        for a, b in [
            ("Software Engineer I", "Software Engineer II"),
            ("Senior Software Engineer", "Junior Software Engineer"),
            ("Backend Engineer", "Frontend Engineer"),
            ("Software Engineer", "Software Engineer, Quantum Compiler"),
            ("Quantum Researcher", "Quantum Research Engineer"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertFalse(titles_match(a, b))

    def test_empty_titles_do_not_match(self):
        self.assertFalse(titles_match("", "Engineer"))
        self.assertEqual(normalize_title("(m/f/d)"), "")


class UpsertDedupeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "t.db"
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cross_source_near_duplicate_is_not_stored_twice(self):
        with get_db(self.db) as conn:
            first, new_first = upsert_job(conn, "Senior Python Engineer", "Acme", "https://boards.greenhouse.io/acme/1", "greenhouse:acme", raw_description="d" * 200)
            second, new_second = upsert_job(conn, "Python Engineer, Senior (m/f/d)", "Acme Inc", "https://remoteok.com/x", "remoteok", raw_description="other")
            other, new_other = upsert_job(conn, "Junior Python Engineer", "Acme", "https://remoteok.com/y", "remoteok", raw_description="z")
            total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            kept_portal = conn.execute("SELECT portal FROM jobs WHERE id = ?", (first,)).fetchone()[0]
        self.assertTrue(new_first)
        self.assertEqual((second, new_second), (first, False))
        self.assertTrue(new_other)
        self.assertEqual(total, 2)
        self.assertEqual(kept_portal, "greenhouse:acme", "the original posting is not overwritten by the board copy")

    def test_same_title_at_different_companies_stays_separate(self):
        with get_db(self.db) as conn:
            a, _ = upsert_job(conn, "Software Engineer", "Acme", "https://a.io/1", "p")
            b, new_b = upsert_job(conn, "Software Engineer", "Beta", "https://b.io/1", "p")
        self.assertNotEqual(a, b)
        self.assertTrue(new_b)


if __name__ == "__main__":
    unittest.main()
