import tempfile
import unittest
from pathlib import Path

from tools.db import (
    confirm_application,
    confirm_from_evidence,
    find_prior_application,
    get_ready_application,
    mark_needs_human,
    mark_submit_unconfirmed,
    needs_human_queue,
    record_tailored_documents,
    reopen_application,
    get_db,
    init_db,
    record_application,
    record_application_event,
    upsert_job,
)


class ApplicationRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "jobs.db"
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, conn, title, url, company="Acme"):
        job_id, _ = upsert_job(conn, title=title, company=company, url=url, portal="greenhouse:acme",
                               canonical_key=url)
        return job_id

    def test_repost_of_an_applied_position_is_recognised(self):
        with get_db(self.db) as conn:
            sent = self._job(conn, "Senior Python Engineer", "https://x/1")
            record_application(conn, sent, cv_path="cv.pdf", cooldown_days=0)
            conn.execute("INSERT INTO jobs (canonical_key, title, company_id, url, portal) "
                         "SELECT 'k2', 'Senior Python Engineer (m/f/d)', company_id, 'https://x/2', portal FROM jobs WHERE id = ?",
                         (sent,))
            repost = conn.execute("SELECT id FROM jobs WHERE canonical_key = 'k2'").fetchone()["id"]
            other = self._job(conn, "Junior Python Engineer", "https://x/3")
            other_company = self._job(conn, "Senior Python Engineer", "https://y/1", company="Globex")
            self.assertEqual(find_prior_application(conn, repost)["job_id"], sent)
            self.assertIsNone(find_prior_application(conn, other))
            self.assertIsNone(find_prior_application(conn, other_company))

    def test_sent_application_gets_a_timeline(self):
        with get_db(self.db) as conn:
            job = self._job(conn, "Quantum Software Engineer", "https://x/9")
            app_id = record_application(conn, job, cv_path="cv.pdf", cooldown_days=0)
            record_application_event(conn, app_id, "interview", notes="first call")
            stages = [r["stage"] for r in conn.execute(
                "SELECT stage FROM application_events WHERE application_id = ? ORDER BY id", (app_id,))]
            self.assertEqual(stages, ["SUBMITTED", "INTERVIEW"])
            self.assertIsNotNone(find_prior_application(conn, job))
            with self.assertRaises(ValueError):
                record_application_event(conn, app_id, "ghosted")

    def test_unconfirmed_submit_blocks_a_second_click_until_reopened_or_confirmed(self):
        with get_db(self.db) as conn:
            job = self._job(conn, "Frontend Engineer", "https://x/20")
            record_tailored_documents(conn, job, "cv.pdf", "cl.pdf", ats_verified=True, layout_verified=True)
            mark_submit_unconfirmed(conn, job, notes="no confirmation")
            self.assertIsNone(get_ready_application(conn, job), "no run may submit it again")
            self.assertIsNotNone(find_prior_application(conn, job))
            reopen_application(conn, job)
            self.assertIsNotNone(get_ready_application(conn, job))
            self.assertIsNone(find_prior_application(conn, job))
            mark_submit_unconfirmed(conn, job)
            confirm_application(conn, job, cooldown_days=0)
            stages = [r["stage"] for r in conn.execute("SELECT stage FROM application_events WHERE job_id = ? ORDER BY id", (job,))]
            self.assertEqual(stages, ["UNCONFIRMED", "REOPENED", "UNCONFIRMED", "SUBMITTED"])

    def test_needs_human_queue_holds_the_job_until_you_submit(self):
        with get_db(self.db) as conn:
            job = self._job(conn, "Backend Engineer", "https://x/30")
            conn.execute("UPDATE jobs SET status = 'READY_TO_APPLY' WHERE id = ?", (job,))
            record_tailored_documents(conn, job, "cv.pdf", "cl.pdf", ats_verified=True, layout_verified=True)
            mark_needs_human(conn, job, "CAPTCHA")
            self.assertEqual([r["job_id"] for r in needs_human_queue(conn)], [job])
            self.assertIsNotNone(find_prior_application(conn, job), "no automatic run picks it again")
            reopen_application(conn, job)
            self.assertEqual(needs_human_queue(conn), [])
            confirm_application(conn, job, cooldown_days=0)
            stages = [r["stage"] for r in conn.execute("SELECT stage FROM application_events WHERE job_id = ? ORDER BY id", (job,))]
            self.assertEqual(stages, ["NEEDS_HUMAN", "REOPENED", "SUBMITTED"])

    def test_employer_email_marks_a_queued_application_as_sent(self):
        with get_db(self.db) as conn:
            job_id = self._job(conn, "Quantum Engineer", "https://x/9")
            app_id = record_application(conn, job_id, cv_path="cv.pdf", stage="READY_TO_APPLY")
            mark_needs_human(conn, job_id, "captcha")
            self.assertTrue(confirm_from_evidence(conn, app_id, notes="ack"))
            self.assertEqual(conn.execute("SELECT stage FROM applications WHERE id = ?", (app_id,)).fetchone()[0], "SUBMITTED")
            self.assertEqual(conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()[0], "APPLIED")
            self.assertFalse(confirm_from_evidence(conn, app_id))

class ConfidentialityFooterTest(unittest.TestCase):
    def test_footer_asking_to_reply_is_not_a_request(self):
        from tools.gmail_inbox import ACK, classify
        body = ("Thank you for applying.\nPlease know that we have received your application successfully.\n"
                "The content of this email is confidential and intended for the recipient only. If you received this message by\n"
                "mistake, please reply to this message and follow with its deletion.")
        self.assertEqual(classify("Role - Acme", body, True), ACK)

if __name__ == "__main__":
    unittest.main()
