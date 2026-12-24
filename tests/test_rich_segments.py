"""Tests for the markdown-lite parser iter_rich_segments and its helper
_iter_inline_segments.

Key guarantees under test:
- inline spans (code / bold / italic / url) parse to the right tags
- block elements (headings, bullets) parse to the right tags
- markers are stripped, so the reconstructed text is clean (copy/history)
- an unclosed marker is left as literal text (stream-safe, no crash)
- highlight=True syntax-highlights closed fenced blocks; highlight=False keeps
  code single-colour line-by-line (the streaming hot path)
"""
import unittest

from tests._tr import tr
from cc_rich import (
    decode_more_senses_text, decode_pronunciation, decode_source_details,
    encode_more_senses, encode_pronunciation, encode_source_details,
)


def tags(segs):
    return [t for _, t in segs if t]


def reconstruct(segs):
    return "".join(c for c, _ in segs)


class TestInlineSpans(unittest.TestCase):
    def test_bold_code_italic(self):
        segs = tr.iter_rich_segments("普通 **加粗** 和 `code` 还有 *斜体*")
        self.assertIn("rich_bold", tags(segs))
        self.assertIn("rich_code", tags(segs))
        self.assertIn("rich_italic", tags(segs))

    def test_url(self):
        segs = tr.iter_rich_segments("看 https://example.com 这个")
        self.assertIn("rich_url", tags(segs))
        # The URL text itself is preserved verbatim.
        self.assertTrue(any(c == "https://example.com" for c, t in segs
                            if t == "rich_url"))

    def test_markers_stripped_for_clean_copy(self):
        # What Text.get() would yield (copy/history) must have no markup left.
        segs = tr.iter_rich_segments("普通 **加粗** 和 `code`")
        self.assertEqual(reconstruct(segs), "普通 加粗 和 code")


class TestBlocks(unittest.TestCase):
    def test_numbered_items_keep_indentation_punctuation_and_jumps(self):
        for source in ("1. one\n  3. three\n7. seven", "02) second\n05) fifth",
                       "3.\nNext line\n4. Last", "1. a\n\n2. b"):
            self.assertEqual(reconstruct(tr.iter_rich_segments(source)), source)

    def test_dictionary_history_is_readable_and_expands_hidden_senses(self):
        from cc_rich import readable_segments
        sources = encode_source_details([{
            "id": "example", "label": "Fixture", "version": "2", "license": "Test license",
        }])
        full = "## spring [[cc-instant]]\n- season\n- water\n" + sources
        collapsed = "## spring [[cc-instant]]\n- season\n" + encode_more_senses(1, full) + "\n" + sources
        text = reconstruct(readable_segments(collapsed + "\n\n### AI\nMore context"))
        self.assertNotIn("[[cc-", text)
        self.assertEqual(text.count("season"), 1)
        self.assertIn("water", text)
        self.assertEqual(text.count("Fixture 2 (Test license)"), 1)
        self.assertTrue(text.endswith("AI\nMore context"))

    def test_heading(self):
        segs = tr.iter_rich_segments("# 标题行")
        self.assertEqual(segs[0], ("标题行", "rich_h1"))

    def test_instant_marker_becomes_non_text_badge_segment(self):
        segs = tr.iter_rich_segments("## hello [[cc-instant]]")
        self.assertEqual(segs[0], ("hello", "rich_h2"))
        self.assertEqual(segs[1], ("", "rich_instant_badge"))
        self.assertEqual(reconstruct(segs), "hello")

    def test_legacy_prefix_instant_marker_still_renders(self):
        segs = tr.iter_rich_segments("## [[cc-instant]] hello")
        self.assertEqual(segs[0], ("", "rich_instant_badge"))
        self.assertEqual(segs[1], ("hello", "rich_h2"))

    def test_source_details_marker_is_structured_and_hidden(self):
        details = [{
            "id": "fixture", "label": "Fixture", "version": "1",
            "license": "Test license",
        }]
        marker = encode_source_details(details)
        segs = tr.iter_rich_segments(marker)
        self.assertEqual(segs[0][1], "rich_sources_button")
        self.assertEqual(decode_source_details(segs[0][0]), details)
        self.assertEqual(decode_source_details("[[cc-sources:broken]]"), [])

    def test_more_senses_marker_becomes_embedded_control(self):
        marker = encode_more_senses(4, "expanded")
        segs = tr.iter_rich_segments("before\n%s\nafter" % marker)
        self.assertIn((marker, "rich_more_senses"), segs)
        self.assertEqual(decode_more_senses_text(marker), "expanded")

    def test_pronunciation_marker_uses_dedicated_text_tag(self):
        marker = encode_pronunciation("Zhōng guó")
        segs = tr.iter_rich_segments(marker)
        self.assertEqual(segs[0], ("Zhōng guó", "rich_pronunciation"))
        self.assertEqual(decode_pronunciation(marker), "Zhōng guó")

    def test_bullet(self):
        segs = tr.iter_rich_segments("- 列表项一")
        self.assertIn("rich_bullet", tags(segs))
        self.assertIn("列表项一", reconstruct(segs))

    def test_empty_marker_absorbs_orphaned_text_line(self):
        # Regression: the model sometimes emits a bare marker ("- ") and puts
        # the item's text on the FOLLOWING line with no marker. That used to
        # render a lone "•" with its text orphaned on a plain, un-indented line
        # below it. The empty marker must absorb the continuation so it reads as
        # one normal bullet.
        md = "- 第一项\n- \n通过添加辅助函数删除了平行逻辑\n- 第三项"
        segs = tr.iter_rich_segments(md)
        # Exactly three bullets, none of them empty.
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 3)
        # The orphaned text is now rendered as the second bullet's content,
        # immediately after a bullet marker (not as a stray plain line).
        idx = next(i for i, (c, _) in enumerate(segs)
                   if c == "通过添加辅助函数删除了平行逻辑")
        self.assertEqual(segs[idx - 1][1], "rich_bullet",
                         "orphaned line should follow a bullet marker")

    def test_genuinely_empty_marker_is_dropped(self):
        # A bare marker with nothing following (e.g. a mid-stream frame that has
        # the "- " but not yet its text) must NOT render a lone bullet dot.
        segs = tr.iter_rich_segments("- 第一项\n- ")
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 1, "trailing empty marker must be dropped")

    def test_normal_bullets_unchanged(self):
        # The absorption must not touch well-formed bullets.
        md = "- 一\n- 二\n- 三"
        segs = tr.iter_rich_segments(md)
        self.assertEqual([c for c, t in segs if t == "rich_bullet"],
                         ["•  ", "•  ", "•  "])
        self.assertIn("一", reconstruct(segs))
        self.assertIn("二", reconstruct(segs))
        self.assertIn("三", reconstruct(segs))

    def test_unicode_bullet_empty_marker_absorbs_orphaned_text(self):
        # The model often emits U+2022 bullets ("•"), sometimes as a bare marker
        # with the text on the next line. Treat it exactly like "- ".
        md = "• \n移除了“极光线”视觉元素\n• 调整了布局结构"
        segs = tr.iter_rich_segments(md)
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 2)
        idx = next(i for i, (c, _) in enumerate(segs)
                   if c == "移除了“极光线”视觉元素")
        self.assertEqual(segs[idx - 1][1], "rich_bullet")

    def test_unicode_bullet_without_space_is_supported(self):
        segs = tr.iter_rich_segments("•\n通过添加白色框自动检测器修复问题")
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 1)
        idx = next(i for i, (c, _) in enumerate(segs)
                   if c == "通过添加白色框自动检测器修复问题")
        self.assertEqual(segs[idx - 1][1], "rich_bullet")

    def test_empty_marker_absorbs_across_blank_lines(self):
        # Regression (the recurring "a lone dot on its own line" bug): the model
        # emits a bare marker, then a BLANK line, then the item's text. The
        # blank line must not orphan the text on an un-bulleted line (nor leave
        # a lone "•"). The marker absorbs the text across the blank gap so the
        # first item renders exactly like the well-formed bullets after it.
        md = "步骤:\n\n- \n\n视觉设计升级：改成圆角芯片\n- 复用现有技术\n- 颜色方案"
        segs = tr.iter_rich_segments(md)
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 3, "all three items must keep a bullet")
        idx = next(i for i, (c, _) in enumerate(segs)
                   if c == "视觉设计升级：改成圆角芯片")
        self.assertEqual(segs[idx - 1][1], "rich_bullet",
                         "text after a blank-separated marker must be bulleted")

    def test_unicode_empty_marker_absorbs_across_multiple_blanks(self):
        # Same as above with a U+2022 marker and two blank lines of separation.
        md = "• \n\n\n视觉设计升级：改成圆角芯片\n• 复用现有技术"
        segs = tr.iter_rich_segments(md)
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 2)
        idx = next(i for i, (c, _) in enumerate(segs)
                   if c == "视觉设计升级：改成圆角芯片")
        self.assertEqual(segs[idx - 1][1], "rich_bullet")

    def test_empty_marker_before_blank_then_block_is_dropped(self):
        # A bare marker followed only by blank line(s) and then a NEW block
        # (another bullet) is genuinely empty: it must be dropped, not absorb
        # the next block, and must not leave a lone dot.
        md = "- \n\n- 复用现有技术\n- 颜色方案"
        segs = tr.iter_rich_segments(md)
        bullets = [c for c, t in segs if t == "rich_bullet"]
        self.assertEqual(len(bullets), 2, "empty marker dropped; blocks kept")
        self.assertIn("复用现有技术", reconstruct(segs))
        self.assertIn("颜色方案", reconstruct(segs))


class TestStreamSafety(unittest.TestCase):
    def test_unclosed_bold_is_literal(self):
        # A half-streamed "**" must render literally, not crash or eat text.
        segs = tr.iter_rich_segments("这是 **未闭合")
        self.assertNotIn("rich_bold", tags(segs))
        self.assertEqual(reconstruct(segs), "这是 **未闭合")

    def test_plain_text_roundtrips(self):
        text = "just plain text, nothing special"
        self.assertEqual(reconstruct(tr.iter_rich_segments(text)), text)


class TestFencedCodeBlocks(unittest.TestCase):
    CODE_MD = "前言\n```python\ndef f():\n    return 1\n```\n后语"

    def test_streaming_path_no_token_tags(self):
        # highlight=False (streaming): code stays single-colour, no lexer runs.
        segs = tr.iter_rich_segments(self.CODE_MD, highlight=False)
        tok = [t for t in tags(segs) if t.startswith("rich_tok_")]
        self.assertEqual(tok, [])
        self.assertIn("rich_codeblock", tags(segs))

    def test_final_path_highlights_when_available(self):
        # highlight=True: closed fence gets Pygments token tags (if installed).
        segs = tr.iter_rich_segments(self.CODE_MD, highlight=True)
        tok = [t for t in tags(segs) if t.startswith("rich_tok_")]
        if tr._PYGMENTS_OK:
            self.assertTrue(tok, "expected token tags when Pygments is present")
        else:
            # Graceful degradation: single-colour code block, no crash.
            self.assertIn("rich_codeblock", tags(segs))

    def test_unterminated_fence_does_not_highlight(self):
        # A still-open fence must render literally, never lex a partial block.
        segs = tr.iter_rich_segments("开始\n```python\ndef g():", highlight=True)
        tok = [t for t in tags(segs) if t.startswith("rich_tok_")]
        self.assertEqual(tok, [])


if __name__ == "__main__":
    unittest.main()
