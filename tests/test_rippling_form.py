"""Rippling forms label their upload boxes only 'Drop or select (...)': the first document box is the resume, the second the cover letter."""
import unittest

from tools.browser_apply import plan_fills

DOC = "Drop or select (.doc / .docx / .pdf)"


def upload(index, label):
    return {"index": index, "tag": "input", "type": "file", "descriptor": label, "value": "", "role": "", "required": False}


class DropZoneTests(unittest.TestCase):
    def test_first_document_box_is_the_resume_and_the_second_the_cover_letter(self):
        fields = [upload(0, DOC), upload(12, DOC), upload(13, "Drop or select (*)"), upload(14, "Drop or select (*)")]
        fills, left = plan_fills(fields, {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual([(f["index"], f["key"], f["value"]) for f in fills], [(0, "resume_file", "/tmp/cv.pdf"), (12, "cover_letter_file", "/tmp/letter.pdf")])
        self.assertEqual(len(left), 2, "the job-specific writing samples stay for the human")

    def test_a_form_that_names_its_uploads_is_unaffected(self):
        fields = [upload(0, "Resume/CV"), upload(1, "Cover letter"), upload(2, DOC)]
        fills, left = plan_fills(fields, {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual([(f["index"], f["key"]) for f in fills], [(0, "resume_file"), (1, "cover_letter_file")])
        self.assertEqual(len(left), 1)

    def test_other_wildcard_boxes_are_never_filled(self):
        fills, left = plan_fills([upload(5, "Drop or select (*)")], {}, "/tmp/cv.pdf", "/tmp/letter.pdf")
        self.assertEqual(fills, [])
        self.assertEqual(len(left), 1)


if __name__ == "__main__":
    unittest.main()
