import unittest
from unittest import mock
from tools import ingest_boards as boards

CFG = {"hn_months": 1}


def comment(first_line: str, rest: str = "We build things.") -> str:
    return f"{first_line}<p>{rest}"


class HnTagTests(unittest.TestCase):
    def tags(self, first_line, rest="We build things."):
        return boards.parse_hn_comment(1, comment(first_line, rest))["tags"]

    def test_contract_and_part_time_are_tagged_with_the_detector_vocabulary(self):
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE | Contract"), "contract")
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE | Part-time"), "part_time")
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE | Contract, part time"), "contract part_time")

    def test_freelance_and_contractor_map_to_contract_without_a_freelance_tag(self):
        for line in ("Acme | Freelance Python developer | REMOTE | $60/h", "Acme | Backend | REMOTE | contractor"):
            self.assertEqual(self.tags(line), "contract", line)

    def test_a_comment_without_a_signal_has_no_tag_not_full_time(self):
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE | Full-time"), "")
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE | $150k"), "")

    def test_internships_are_not_tagged(self):
        self.assertEqual(self.tags("Acme | Software Engineer Intern | REMOTE"), "")
        self.assertEqual(self.tags("Acme | Intern | REMOTE | Contract"), "contract")

    def test_signal_after_the_first_400_characters_is_not_seen(self):
        self.assertEqual(self.tags("Acme | Backend Engineer | REMOTE", "x " * 300 + "This is a contract role."), "")


class HnFilterTests(unittest.TestCase):
    TREE = {"children": [
        {"id": 1, "text": comment("Acme | Backend | REMOTE | Contract")},
        {"id": 2, "text": comment("Beta | Frontend | REMOTE | Full-time")},
        {"id": 3, "text": comment("Gamma | Data | REMOTE | Part-time")},
    ]}

    def fetch(self, cfg):
        stories = {"hits": [{"objectID": "9", "title": "Ask HN: Who is hiring? (January 2027)"}]}
        with mock.patch.object(boards, "_json", side_effect=[stories, self.TREE]):
            return boards.fetch_hackernews({**CFG, **cfg})

    def test_default_keeps_every_posting_and_tags_the_contract_ones(self):
        jobs = self.fetch({})
        self.assertEqual([j["company"] for j in jobs], ["Acme", "Beta", "Gamma"])
        self.assertEqual([j["tags"] for j in jobs], ["contract", "", "part_time"])

    def test_contract_only_keeps_tagged_postings(self):
        jobs = self.fetch({"hn_contract_only": True})
        self.assertEqual([j["company"] for j in jobs], ["Acme", "Gamma"])

    def test_default_config_does_not_filter(self):
        self.assertIs(boards.DEFAULT_CONFIG["hn_contract_only"], False)


FEED = (b'<?xml version="1.0"?><rss version="2.0"><channel><item><title><![CDATA[Backend Engineer at Acme]]></title>'
        b'<link>https://example.test/j/1</link><enclosure url="https://img.test/a.png?s=200&v=4" type="image/png" length="0" /></item></channel></rss>')


class FeedParsingTests(unittest.TestCase):
    def test_a_feed_with_unescaped_ampersands_is_read(self):
        root = boards.parse_feed(FEED)
        self.assertEqual(root.findtext(".//item/title"), "Backend Engineer at Acme")
        self.assertIn("s=200&v=4", root.find(".//enclosure").get("url"))

    def test_well_formed_feed_is_unchanged_and_broken_feed_still_fails(self):
        good = b"<rss><channel><item><title>A &amp; B</title></item></channel></rss>"
        self.assertEqual(boards.parse_feed(good).findtext(".//title"), "A & B")
        with self.assertRaises(boards.ET.ParseError):
            boards.parse_feed(b"<rss><item></rss>")

    def test_fetch_rss_reads_the_feed_and_splits_role_and_company(self):
        response = mock.Mock(content=FEED)
        with mock.patch.object(boards, "_get", return_value=response), mock.patch.object(boards.time, "sleep"):
            jobs = boards.fetch_rss({"rss_feeds": [{"name": "rwfa", "url": "https://example.test/rss.xml", "company": "title_at"}]})
        self.assertEqual([(j["company"], j["title"], j["portal"]) for j in jobs], [("Acme", "Backend Engineer", "rss:rwfa")])


if __name__ == "__main__":
    unittest.main()
