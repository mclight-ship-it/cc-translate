"""Pure Windows result scopes: no Tk, provider, clipboard or user profile."""

import unittest

from cc_result_content import ResultDocument
from cc_summary import SUMMARY_HEADINGS
from cc_word_context import sentence_for, word_span


class ResultContentTests(unittest.TestCase):
    def test_only_requested_unambiguous_headings_split(self):
        for summary, translation in SUMMARY_HEADINGS.values():
            raw = f"## {summary}\r\nBrief.\r\n\r\n## {translation}\r\n**Body**.\n\n  3) Next"
            self.assertFalse(ResultDocument.from_response(raw).multiple)
            doc = ResultDocument.from_response(raw, summarized=True)
            self.assertEqual(doc.blocks[0].text, "Brief.")
            self.assertEqual(doc.primary.text, "Body.\n\n  3) Next")
            self.assertEqual(doc.primary.paragraph(2), "  3) Next")
            self.assertEqual(doc.primary.paragraph(1), "")
            self.assertEqual(doc.primary.role, "translation")

    def test_never_infer_a_version_or_missing_body_from_free_text(self):
        for raw in (
            "Summary\nOne\nTranslation\nTwo",
            "## Summary\nOne\n```\n## Translation\nTwo\n```",
            "## Summary\nOne\n## Translation\nTwo\n## Translation\nThree",
            "## Summary\nOne\n## Translation\n",
            "## Summary\n\n## Translation\nOne",
            "## Summary\nOne\n### Formal\nTwo",
        ):
            with self.subTest(raw=raw):
                doc = ResultDocument.from_response(raw, summarized=True)
                self.assertEqual(doc.primary.role, "unstructured")
                self.assertFalse(doc.multiple)
                self.assertIn("One", doc.primary.text)
                self.assertEqual(doc.primary.text, doc.text)

    def test_identical_version_headings_are_not_keys(self):
        original = ResultDocument.from_response("First.\n\n### Formal\nA literal heading.")
        divider = "\n\n### Formal\n"
        second = original.append("Formal", "One", divider)
        third = second.append("Formal", "Two\n## Translation\nThree", divider)
        self.assertEqual(len(original.blocks), 1)
        self.assertEqual([b.text for b in third.blocks],
                         ["First.\n\nFormal\nA literal heading.", "One", "Two\nTranslation\nThree"])
        self.assertEqual(third.primary, original.primary)
        self.assertEqual(third.raw, original.raw + divider + "One" + divider +
                         "Two\n## Translation\nThree")

    def test_code_and_numbered_lists_do_not_split_on_internal_blank_lines(self):
        code = "def double(x):\n\n    return 2 * x"
        doc = ResultDocument.from_response(
            f"1. First\n\n3. Third\n7. Last\n\n```python\n{code}\n```\n\nThe end.")
        self.assertEqual(doc.primary.paragraph(2), "1. First\n\n3. Third\n7. Last")
        self.assertEqual(doc.primary.paragraph(7), code)
        self.assertTrue(doc.text.endswith("    return 2 * x\n\nThe end."))
        self.assertEqual(len(doc.text), len(doc.primary.check_text()))
        self.assertNotIn("2 * x", doc.primary.check_text())
        self.assertEqual(doc.primary.paragraph(9), "The end.")


class ContextScopeTests(unittest.TestCase):
    def infer(self, source, **options):
        start = source.rindex("bank")
        return sentence_for(source, (start, start + 4), limit=options.pop("limit", 7000),
                            **options)

    def test_only_the_selected_occurrence_in_one_sentence(self):
        source = "Other paragraph.\nWe left the bank and walked to the river bank. Other sentence."
        self.assertEqual(self.infer(source).payload(),
                         "We left the bank and walked to the river <focus>bank</focus>.")
        self.assertEqual(self.infer("Outside! 🙂 The bank pays 3.25% interest. Next?").payload(),
                         "🙂 The <focus>bank</focus> pays 3.25% interest.")
        self.assertIn("&lt;focus&gt;", self.infer("The bank printed <focus> on a sign.").payload())

    def test_no_implicit_scope_expansion_or_silent_truncation(self):
        source = "He met Dr. Mills near the bank. Not this sentence."
        self.assertIsNone(self.infer(source))
        manual = self.infer(source, manual=(0, source.index(" Not")))
        self.assertEqual(manual.sentence, "He met Dr. Mills near the bank.")
        self.assertIsNone(self.infer(source, manual=(0, len(source))))
        self.assertIsNone(self.infer(source, manual=(0, 3)))
        self.assertIsNone(self.infer("The bank near the", partial=True))
        self.assertIsNone(self.infer("Meet me at the bank.", limit=8))
        self.assertIsNone(self.infer("bank."))
        self.assertIsNotNone(self.infer("Meet me at the bank. Tail", partial=True))

    def test_whole_english_words_only(self):
        self.assertEqual(word_span(" a bank here", 2, 8), (3, 7))
        self.assertEqual(word_span("mother-in-law", 0, 13), (0, 13))
        for text in ("banking", "bank_account", "bank2"):
            self.assertIsNone(word_span(text, 0, 4))
        for text in ("the bank", "银行", "12", "", "  ", "…", "check.exe", "check_2",
                     "bank, check.", "bank@example.com"):
            self.assertIsNone(word_span(text, 0, len(text)))

    def test_lookup_ignores_only_punctuation_around_a_selected_word(self):
        for selection, word in (("check.", "check"), ("check, ", "check"),
                                ("  “check.”\n", "check"), ("(check)!", "check"),
                                ("‘don’t’", "don’t"), ("mother-in-law?", "mother-in-law"),
                                ("check。", "check"), ("check…", "check")):
            with self.subTest(selection=selection):
                prefix = "🙂 A "
                source = prefix + selection + " More."
                start = source.index(word)
                self.assertEqual(word_span(source, len(prefix), len(prefix + selection)),
                                 (start, start + len(word)))
