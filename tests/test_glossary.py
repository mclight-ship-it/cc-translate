import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from cc_glossary import (
    DuplicateTerm, GlossaryError, GlossaryStore, InvalidTerm, Term, match_terms,
)


class TestGlossaryStore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "glossary.json")
        self.store = GlossaryStore(self.path)
        self.term = Term("en-zh", "feature flight", "灰度发布")

    def test_only_explicit_terms_are_persisted_and_reverse_is_independent(self):
        self.assertEqual(self.store.entries(), ())
        self.assertFalse(self.path.exists())
        self.assertEqual(self.store.save(Term("en-zh", " feature flight ", " 灰度发布 ")),
                         self.term)
        reverse = self.store.save(Term("zh-en", "灰度发布", "staged rollout"))
        name = self.store.save(Term("en-zh", "Copilot", "ignored", keep=True))
        self.assertEqual(name.preferred, "Copilot")
        self.assertNotIn("ignored", self.path.read_text(encoding="utf-8"))
        self.assertEqual(GlossaryStore(self.path).entries(), (self.term, reverse, name))
        self.store.save(replace(self.term, enabled=False), previous=self.term)
        self.store.remove(reverse)
        self.assertEqual(GlossaryStore(self.path).entries(), (replace(self.term, enabled=False), name))

    def test_duplicate_needs_confirmation_and_stale_edit_does_not_replace_newer_data(self):
        self.store.save(self.term)
        updated = replace(self.term, target="分阶段发布")
        with self.assertRaises(DuplicateTerm) as duplicate:
            self.store.save(updated)
        self.assertEqual(duplicate.exception.existing, self.term)
        second = GlossaryStore(self.path)
        second.save(updated, overwrite=True)
        with self.assertRaises(GlossaryError) as stale:
            self.store.save(self.term, previous=self.term)
        self.assertEqual(stale.exception.code, "conflict")
        with self.assertRaises(GlossaryError):
            self.store.remove(self.term)
        self.assertEqual(self.store.entries(), (updated,))
        renamed = replace(updated, source="flight launch")
        self.assertEqual(self.store.save(renamed, updated), renamed)
        self.assertEqual(self.store.entries(), (renamed,))

    def test_validation_does_not_create_a_data_file(self):
        for kw in (dict(direction="auto"), dict(source=" "), dict(source="a\nb"),
                   dict(source="a"*121), dict(target=""), dict(target="a"*241),
                   dict(target="a\x00"), dict(keep=1), dict(enabled="false")):
            with self.subTest(kw=kw), self.assertRaises(InvalidTerm):
                self.store.save(replace(self.term, **kw))
        self.assertFalse(self.path.exists())

    def test_read_failed_never_overwrites_and_can_retry(self):
        for raw in [b"not json", b"[]", b'{"version":1,"entries":[{}]}',
                    b'{"version":2,"entries":[]}', b"\xff",
                    json.dumps(dict(version=1, entries=[vars(self.term)]*2)).encode()]:
            self.path.write_bytes(raw)
            with self.assertRaises(GlossaryError) as failed:
                self.store.save(self.term)
            self.assertEqual(failed.exception.code, "read")
            self.assertEqual(self.path.read_bytes(), raw)
        self.path.unlink()
        self.assertEqual(self.store.save(self.term), self.term)

    def test_failed_replace_preserves_active_and_persisted_rules(self):
        self.store.save(self.term)
        saved = self.path.read_bytes()
        with mock.patch("cc_storage.os.replace", side_effect=PermissionError):
            with self.assertRaises(GlossaryError) as failed:
                self.store.remove(self.term)
        self.assertEqual(failed.exception.code, "write")
        self.assertEqual(self.store.entries(), (self.term,))
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class TestTermMatching(unittest.TestCase):
    def test_longest_phrase_wins_only_inside_the_phrase(self):
        short = Term("en-zh", "feature", "功能")
        long = Term("en-zh", "feature flight", "灰度发布")
        inside = Term("en-zh", "flight", "航班")
        entries = (inside, short, long)
        text = "The feature flight starts. The feature flight ends."
        self.assertEqual(match_terms(text, "en-zh", entries), (long,))
        self.assertEqual(match_terms(text + " The flight leaves.", "en-zh", entries), (long, inside))
        self.assertEqual(match_terms("Your flight leaves.", "en-zh", (long,)), ())

    def test_english_case_whole_word_and_protected_spans(self):
        term = Term("en-zh", "release", "发布")
        for text in ("releases prelease release_id prerelease release9 Release",
                     "https://example.com/release www.example.com/release",
                     "release@example.com {{release}} ${release} %(release)s %release%",
                     r"Use C:\apps\release\file.txt or /tmp/release and data/release.txt",
                     "`release` and ```text\nrelease\n```", "see <release>"):
            with self.subTest(text=text):
                self.assertEqual(match_terms(text, "en-zh", (term,)), ())
        self.assertEqual(match_terms("🗓 release, release!", "en-zh", (term,)), (term,))

    def test_contiguous_chinese_and_directions(self):
        release = Term("zh-en", "发布", "publish")
        rollout = Term("zh-en", "灰度发布", "rollout")
        entries = (release, Term("en-zh", "灰度发布", keep=True), rollout)
        self.assertEqual(match_terms("周五开始灰度发布。", "zh-en", entries), (rollout,))
        self.assertEqual(match_terms("上周发布。", "zh-en", (replace(release, enabled=False),)), ())
