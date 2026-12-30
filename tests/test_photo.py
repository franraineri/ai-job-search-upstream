"""The profile photo: import, CV header, and upload fields in application forms."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import browser_apply, photo, tailor

ROOT = Path(__file__).resolve().parent.parent


def make_image(path: Path, size=(2000, 3000), exif_orientation=None):
    from PIL import Image
    image = Image.new("RGB", size, (30, 60, 120))
    exif = image.getexif()
    if exif_orientation:
        exif[0x0112] = exif_orientation
    image.save(path, "JPEG", exif=exif)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_fits_the_image_inside_the_limit_and_keeps_the_ratio(self):
        from PIL import Image
        make_image(self.root / "big.jpg")
        out = photo.import_photo(self.root / "big.jpg", self.root / "cv" / "photo.jpg")
        with Image.open(out) as image:
            self.assertEqual(image.size, (800, 1200))
            self.assertFalse(image.getexif().get(0x0112), "orientation tag is applied, not kept")

    def test_import_turns_a_rotated_photo_upright(self):
        from PIL import Image
        make_image(self.root / "rot.jpg", size=(1200, 800), exif_orientation=6)
        with Image.open(photo.import_photo(self.root / "rot.jpg", self.root / "p.jpg")) as image:
            self.assertEqual(image.size, (800, 1200))

    def test_form_photo_is_none_without_a_file(self):
        self.assertIsNone(photo.form_photo(self.root / "none.jpg"))
        make_image(self.root / "p.jpg", (10, 10))
        self.assertEqual(photo.form_photo(self.root / "p.jpg"), str(self.root / "p.jpg"))

    def test_cv_photo_follows_the_setting(self):
        make_image(self.root / "p.jpg", (10, 10))
        self.assertEqual(photo.cv_photo(self.root / "p.jpg"), self.root / "p.jpg")
        with mock.patch.dict("os.environ", {"AI_JOB_SEARCH_CV_PHOTO": "off"}):
            self.assertIsNone(photo.cv_photo(self.root / "p.jpg"))
        self.assertIsNone(photo.cv_photo(self.root / "none.jpg"))


class FormFieldTests(unittest.TestCase):
    def test_portrait_fields_are_recognised_in_english_and_spanish(self):
        for label in ("Profile photo", "Upload your photo", "Foto de perfil", "Headshot (optional)", "Upload a picture"):
            with self.subTest(label=label):
                self.assertEqual(browser_apply.classify_field(label, "input", "file"), "photo_file")

    def test_documents_that_mention_a_photo_are_not_the_headshot(self):
        for label in ("Photo ID", "Upload a photo of your passport", "Government ID photo"):
            with self.subTest(label=label):
                self.assertIsNone(browser_apply.classify_field(label, "input", "file"))

    def test_resume_cover_letter_and_certificates_keep_their_keys(self):
        self.assertEqual(browser_apply.classify_field("Resume/CV", "input", "file"), "resume_file")
        self.assertEqual(browser_apply.classify_field("Cover letter", "input", "file"), "cover_letter_file")
        self.assertEqual(browser_apply.classify_field("Certificates", "input", "file"), "certificates_file")

    def test_a_photo_field_gets_the_photo_and_a_text_field_called_photo_is_not_touched(self):
        fields = [{"index": 0, "tag": "input", "type": "file", "descriptor": "Profile photo"},
                  {"index": 1, "tag": "input", "type": "file", "descriptor": "Resume"}]
        with mock.patch("tools.photo.form_photo", return_value="/tmp/photo.jpg"):
            fills, left = browser_apply.plan_fills(fields, {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual(sorted((f["key"], f["value"]) for f in fills), [("photo_file", "/tmp/photo.jpg"), ("resume_file", "/tmp/cv.pdf")])
        self.assertEqual(left, [])

    def test_without_a_photo_the_field_is_left_for_the_person(self):
        fields = [{"index": 0, "tag": "input", "type": "file", "descriptor": "Profile photo"}]
        with mock.patch("tools.photo.form_photo", return_value=None):
            fills, left = browser_apply.plan_fills(fields, {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual(fills, [])
        self.assertEqual(len(left), 1)


class CvHeaderTests(unittest.TestCase):
    def test_header_call_carries_the_photo_only_when_given(self):
        cv = tailor.TailoredCV(name="A B", title="Dev", email="a@b.co", phone="1", location="X", linkedin="", github="",
                               summary="s", skill_groups=[], experience=[], projects=[], education=[])
        self.assertNotIn("photo:", tailor.render_cv(cv))
        self.assertIn('photo: "photo.jpg")', tailor.render_cv(cv, photo="photo.jpg"))

    @unittest.skipUnless(shutil.which("typst"), "typst is not installed")
    def test_cv_compiles_with_the_photo_beside_the_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            shutil.copy(ROOT / "templates/typst/cv_lib.typ", folder / "cv_lib.typ")
            make_image(folder / "photo.jpg", (300, 400))
            cv = tailor.TailoredCV(name="A B", title="Dev | Python", email="a@b.co", phone="1", location="X", linkedin="", github="",
                                   summary="s", skill_groups=[], experience=[], projects=[], education=[])
            (folder / "cv.typ").write_text(tailor.render_cv(cv, photo="photo.jpg"), encoding="utf-8")
            done = subprocess.run(["typst", "compile", "cv.typ", "cv.pdf"], cwd=folder, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue((folder / "cv.pdf").stat().st_size > 5000)


if __name__ == "__main__":
    unittest.main()
