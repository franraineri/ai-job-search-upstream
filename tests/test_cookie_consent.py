"""Cookie banners are accepted without a model, and nothing outside a consent banner is ever clicked."""
import unittest

from tools.browser_apply import accept_cookies

BANNER = """<div id="cookie-banner" class="consent">We use cookies to improve your experience.
  <button onclick="this.parentElement.remove(); window.clicked='accept'">Accept all cookies</button>
  <button onclick="window.clicked='settings'">Cookie settings</button></div>"""
ONETRUST = """<div id="onetrust-banner-sdk"><p>Privacy</p><button id="onetrust-accept-btn-handler" onclick="window.clicked='onetrust'">I Accept</button></div>"""
FORM_ONLY = """<form><label>Email <input type="email"></label><button onclick="window.clicked='form'">Accept</button>
  <p>By applying you agree to our privacy policy.</p></form>"""
NOT_COOKIES = """<div class="offer">Your offer is ready. <button onclick="window.clicked='offer'">Accept</button></div>"""
SUBMIT_NEAR_COOKIES = """<div class="cookie-note">cookies <button onclick="window.clicked='submit'">Submit application</button></div>"""


class CookieTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            raise unittest.SkipTest(f"Chrome not available: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def run_page(self, html):
        page = self.browser.new_page()
        page.set_content(f"<html><body>{html}</body></html>")
        label = accept_cookies(page)
        clicked = page.evaluate("() => window.clicked || null")
        page.close()
        return label, clicked

    def test_generic_banner_is_accepted(self):
        label, clicked = self.run_page(BANNER)
        self.assertEqual((label, clicked), ("Accept all cookies", "accept"))

    def test_known_consent_manager_is_accepted(self):
        self.assertEqual(self.run_page(ONETRUST)[1], "onetrust")

    def test_buttons_outside_a_consent_banner_are_never_clicked(self):
        for html in (FORM_ONLY, NOT_COOKIES, SUBMIT_NEAR_COOKIES, "<p>No banner here</p>"):
            with self.subTest(html=html[:30]):
                self.assertEqual(self.run_page(html), (None, None))


if __name__ == "__main__":
    unittest.main()
