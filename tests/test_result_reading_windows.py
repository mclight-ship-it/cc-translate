"""Native result tools with synthetic input and isolated provider/clipboard boundaries."""

import os
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

import cc_ui_v2 as v2
import tests.test_full as tf
from tests._tr import tr
from cc_app_sections import paragraph_at, text_index
from cc_providers.base import ProviderResult
from cc_warm import run_cancellable_claude


class ContextPrintTests(unittest.TestCase):
    def test_cancellation_targets_only_the_native_command_in_a_matching_npm_shim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shim = root / "claude.cmd"
            native = root / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
            native.parent.mkdir(parents=True)
            native.touch()
            event = threading.Event()
            process = mock.Mock()
            process.poll.return_value = None

            def cancel(*_args, **_kwargs):
                event.set()
                raise subprocess.TimeoutExpired("test", 0.1)

            process.communicate.side_effect = cancel
            for script, command in (("custom shim", shim), (str(native.relative_to(root)), native)):
                shim.write_text(script, encoding="ascii")
                process.reset_mock()
                event.clear()
                with mock.patch("cc_warm.subprocess.Popen", return_value=process) as start:
                    self.assertIsNone(run_cancellable_claude(
                        [str(shim), "-p"], "one sentence", 10, event))
                self.assertEqual(start.call_args.args[0][0], str(command))
                process.kill.assert_called_once_with()
                process.wait.assert_called_once()
                process.communicate.assert_called_once()

    def test_resume_partial_reads_never_resends_input(self):
        event = threading.Event()
        proc = mock.Mock(returncode=0)
        proc.poll.return_value = 0
        proc.communicate.side_effect = [subprocess.TimeoutExpired("test", .1), ("reply", "")]
        with mock.patch("cc_warm.subprocess.Popen", return_value=proc) as start:
            result = run_cancellable_claude(["claude", "-p"], "sentence", 10, event)
        self.assertEqual(start.call_count, 1)
        self.assertEqual([c.args[0] for c in proc.communicate.call_args_list], ["sentence", None])
        self.assertEqual(result.stdout, "reply")
        proc.kill.assert_not_called()

    def test_deadline_releases_the_owned_print_request(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch("cc_warm.subprocess.Popen", return_value=proc), \
                self.assertRaises(subprocess.TimeoutExpired):
            run_cancellable_claude(["claude", "-p"], "sentence", 0, threading.Event())
        proc.kill.assert_called_once_with()
        self.assertFalse(proc.communicate.called)


@unittest.skipUnless(v2.ui_v2_available(), "V2 renderer unavailable")
class ReadingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            tf._get_shared_root()
        except tk.TclError as exc:
            raise unittest.SkipTest(str(exc))

    def setUp(self):
        app = self.app = tf._make_headless_app()
        self.root = app.root
        app.cfg[tr.CFG.UI_V2] = True
        app._last_input = "Please send the itinerary before Friday."
        app._last_origin, app._last_class = "text", "text"
        app._last_dictionary_local = False
        app._ss = tr.StreamSession()
        app._cycle_anchor = (110, 120)
        app._resize_mode = app._anim_job = app._pending_loading_job = None
        app._job_id = 10
        app.tray = app.popup = None
        app._copy_text_content = mock.Mock(return_value=True)
        app._add_history = mock.Mock()
        self.errors = []
        self.jobs = set(self.root.tk.call("after", "info"))
        handler = mock.patch.object(self.root, "report_callback_exception",
                                    side_effect=lambda t, v, tb: self.errors.append(v))
        handler.start()
        self.addCleanup(handler.stop)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.app._destroy_popup()
        tf.TestUiSmoke._safe_destroy(self.app)
        for job in set(self.root.tk.call("after", "info")) - self.jobs:
            self.root.after_cancel(job)
        self.root.update()
        self.assertEqual(self.errors, [])

    def show(self, text):
        self.app._show_result(True, text, record=False)
        self.root.update()
        return self.app.popup

    def compare(self, source, target):
        self.app._last_input = source
        win = self.show(target)
        self.app._open_comparison(win)
        self.root.update()
        return win._comparison

    def select(self, panel, start, end):
        widget = panel._source
        source = self.app.popup._source_text
        widget.focus_force()
        widget.tag_remove("sel", "1.0", "end")
        widget.tag_add("sel", text_index(widget, source, start), text_index(widget, source, end))
        self.root.update()
        panel._lookup.button.invoke()
        self.root.update()

    def settle(self, lookup):
        until = time.monotonic() + 2
        while lookup.request is not None and time.monotonic() < until:
            self.root.update()
            time.sleep(0.01)
        self.assertIsNone(lookup.request)

    def test_copy_sections_and_both_bilingual_scopes_survive_recall(self):
        app = self.app
        app._result_summarized = True
        win = self.show("## Summary\nBrief\n\n## Translation\n1. First\n3. Next\n\nSecond.")
        for version in ("One.", "Two."):
            app._apply_result_transform(True, version, "Formal", win)
        self.root.update()
        for recall in (False, True):
            if recall:
                app._user_close_popup(win)
                app._reshow_last_result()
                self.root.update()
                win = app.popup
            self.assertEqual(win._copy_btn.cget("text"), tr.i18n.get("result.copy_all"))
            buttons = win._text._section_buttons
            self.assertEqual(len(buttons), 4)
            for button, expected in zip(buttons, ("Brief", "1. First\n3. Next\n\nSecond.",
                                                  "One.", "Two.")):
                button.invoke()
                self.assertEqual(app._copy_text_content.call_args.args, (expected,))
            win._copy_btn.invoke()
            self.assertEqual(app._copy_text_content.call_args.args[0].count("Formal"), 2)
            menu = app._build_result_action_items(win)
            menu[1][2]()
            payload = app._copy_text_content.call_args.args[0]
            self.assertIn("Second.", payload)
            self.assertNotIn("Brief", payload)
            self.assertNotIn("Formal", payload)
            menu[2][2]()
            self.assertIn("Two.", app._copy_text_content.call_args.args[0])
            self.assertIn(app._last_input, app._copy_text_content.call_args.args[0])
            app._open_comparison(win)
            win._comparison._bilingual.invoke()
            self.assertEqual(app._copy_text_content.call_args.args[0], payload)
            app._close_comparison(win)
        app._add_history.assert_not_called()

    def test_paragraph_menu_selects_logical_paragraph_not_wrapped_line(self):
        app = self.app
        raw = "First.\n\n" + "A long line. " * 18 + "\n  7. Last."
        win = self.show(raw)
        text = win._text
        self.assertEqual(paragraph_at(text, "4.0"), raw.split("\n\n")[1])
        text.focus_force()
        text.mark_set("insert", "4.0")
        text.tag_add("sel", "1.0", "1.5")
        self.root.update()
        for key in ("<Home>", "<End>"):
            text.event_generate("<Shift-F10>")
            self.root.update()
            menu = app._v2_actions_menu_win
            self.assertTrue(menu.winfo_ismapped())
            menu.event_generate(key)
            menu.event_generate("<Return>")
            self.root.update()
            self.assertIsNone(app._v2_actions_menu_win)
            self.assertIs(text.focus_get(), text)
        self.assertEqual([call.args[0] for call in app._copy_text_content.call_args_list],
                         ["First", raw.split("\n\n")[1]])

    def test_history_text_uses_the_same_context_menu_without_a_result_popup(self):
        import translator
        with mock.patch.object(translator, "load_history", return_value=[
                {"input": "Example", "output": "A short sentence.", "kind": "text"}]):
            self.app._open_history()
        self.root.update()
        detail = self.app.history_win._history_detail
        start = detail.search("short", "1.0", "end")
        detail.tag_add("sel", start, f"{start}+5c")
        detail.focus_force()
        self.root.update()
        detail.event_generate("<Button-3>", x=12, y=6)
        self.root.update()
        menu = self.app._v2_actions_menu_win
        self.assertTrue(menu.winfo_ismapped())
        rows = {child.cget("text"): child for child in tf.TestUiSmoke._walk_widgets(menu)
                if isinstance(child, tk.Label)}
        self.assertNotIn(tr.i18n.get("terms.add"), rows)
        rows[tr.i18n.get("result.copy_selection")].event_generate("<Button-1>", x=7, y=7)
        self.root.update()
        self.app._copy_text_content.assert_called_once_with("short")
        self.assertIsNone(self.app._v2_actions_menu_win)
        self.assertIs(detail.focus_get(), detail)

    def test_stream_final_only_and_copy_failure_is_local_to_the_clicked_control(self):
        app = self.app
        app._result_summarized = True
        app._stream_update("## Summary\nIncomplete")
        self.assertIsNone(getattr(app.popup, "_document", None))
        app.popup._copy_btn.invoke()
        app._copy_text_content.assert_not_called()
        app._stream_finalize("## Summary\nShort\n## Translation\nFull.", app._job_id)
        self.root.update()
        self.assertEqual(app.popup._copy_btn.cget("state"), "normal")
        first, second = app.popup._text._section_buttons
        before = second.cget("text")
        app._copy_text_content.return_value = False
        first.invoke()
        self.assertEqual(first.cget("text"), tr.i18n.get("result.copy_failed"))
        self.assertEqual(second.cget("text"), before)
        self.assertEqual(app._copy_text_content.call_args.args, ("Short",))

    def test_history_offers_only_reliable_persisted_scopes(self):
        import translator
        entries = [
            {"input": "This is a sentence. " * 28, "kind": "text",
             "sig": "codex_cli|auto|auto|sum1|en_US",
             "output": "## Summary\nBrief.\n\n## Translation\nFull."},
            {"input": "A short note.", "output": "A single sentence."},
        ]
        with mock.patch.object(translator, "load_history", return_value=entries):
            self.app._open_history()
        win = self.app.history_win
        self.root.update()
        detail = win._history_detail
        self.assertEqual(len(detail._section_buttons), 2)
        detail._section_buttons[1].invoke()
        self.app._copy_text_content.assert_called_with("Full.")
        menu = next(w for w in tf.TestUiSmoke._walk_widgets(win) if isinstance(w, tk.Menu)
                    and w.entrycget("end", "label") == tr.i18n.get("history.clear"))
        menu.invoke(0)
        self.assertNotIn("Brief.", self.app._copy_text_content.call_args.args[0])
        menu.invoke(1)
        self.assertIn("Brief.", self.app._copy_text_content.call_args.args[0])
        win._history_list.move(1)
        self.root.update()
        self.assertFalse(detail._section_buttons)
        self.assertEqual(menu.entrycget(0, "label"), tr.i18n.get("history.copy_bilingual"))

    def test_review_marks_exact_values_and_handles_missing_placeholders(self):
        app = self.app
        source = "🙂 Pay USD 1,250 by 09:30.\nInclude {order_id} in the note."
        target = "🙂 请在 9:30 前支付 1,520 美元。\n请在备注中注明订单号。"
        app._last_input = source
        self.app._original_length = len(source) + 100
        app._call_model = mock.Mock()
        win = self.show(target)
        self.assertEqual(len(win._issues), 2)
        self.assertTrue(win._review_badge.winfo_ismapped())
        self.assertIn("2", win._review_badge.cget("text"))
        self.assertEqual(win._text.yview(), (0., 1.))
        win._review_badge.invoke()
        self.root.update()
        panel, review = win._comparison, win._comparison._review
        self.assertIn(tr.i18n.get("review.partial"), review.label.cget("text"))

        def highlighted(reader):
            ranges = reader.tag_ranges("discrepancy")
            return reader.get(*ranges) if ranges else None

        seen = {}
        for _ in range(2):
            seen[win._issues[review.current].kind] = (
                highlighted(panel._source), highlighted(panel._target))
            review.next.invoke()
            self.root.update()
        self.assertIn("1,250", seen["amount"][0])
        self.assertIn("1,520", seen["amount"][1])
        self.assertEqual(seen["placeholder"], ("{order_id}", None))
        review.ignore.invoke()
        self.root.update()
        self.assertIn("1", win._review_badge.cget("text"))
        review.ignore.invoke()
        self.root.update()
        self.assertFalse(win._review_badge.winfo_manager())
        self.assertIsNone(highlighted(panel._source))
        review.restore.invoke()
        self.root.update()
        self.assertIn("2", win._review_badge.cget("text"))
        panel._translation.invoke()
        app._copy_text_content.assert_called_with(target)
        panel._bilingual.invoke()
        payload = app._copy_text_content.call_args.args[0]
        self.assertIn(source, payload)
        self.assertIn(target, payload)
        self.assertIn(f"{len(source)}/{len(source) + 100}", payload)
        app._close_comparison(win)
        self.root.update()
        self.assertTrue(win._review_badge.winfo_ismapped())
        app._call_model.assert_not_called()
        app._add_history.assert_not_called()

    def test_reviews_only_final_primary_never_summary_followup_or_code(self):
        app = self.app
        app._last_input = "The rate was 15% at 09:30. Ignore `x=12`."
        app._result_summarized = True
        app._stream_update("## Summary\n99%\n## Translation\n还在翻译 1.5%")
        self.assertFalse(hasattr(app.popup, "_review_badge"))
        app._stream_finalize("## Summary\n99%\n## Translation\n9:30 的利率为 15%。忽略 `x=42`。",
                             app._job_id)
        win = app.popup
        app._apply_result_transform(True, "增幅为 3%。", "Other", win)
        self.root.update()
        self.assertFalse(win._issues)
        self.assertFalse(hasattr(win, "_review_badge"))
        self.assertNotIn("99%", win._document.primary.text)
        self.assertNotIn("3%", win._document.primary.text)
        app._open_comparison(win)
        self.root.update()
        self.assertFalse(win._comparison._target.tag_ranges("discrepancy"))
        app._user_close_popup(win)
        app._result_summarized = True
        malformed = self.show("Summary\n99%\nTranslation\n金额为 3%。")
        self.assertFalse(malformed._issues)
        self.assertEqual(malformed._review_note, "review.uncertain")

    def test_mismatch_after_stream_and_recall_does_not_use_another_source(self):
        app = self.app
        app._last_input = "The discount is 15%."
        app._stream_update("折扣")
        app._stream_finalize("折扣为 1.5%。", app._job_id)
        self.root.update()
        self.assertEqual(len(app.popup._issues), 1)
        app._user_close_popup(app.popup)
        app._last_input = "Replacement text with 1.5%."
        app._reshow_last_result()
        self.root.update()
        self.assertEqual(len(app.popup._issues), 1)
        self.assertEqual(app.popup._source_text, "The discount is 15%.")

    def test_check_failure_does_not_prevent_reading_comparing_or_copying(self):
        self.app._last_input = "The rate was 15%."
        with mock.patch("cc_app_review.check_translation", side_effect=ValueError("invalid")), \
                mock.patch("cc_app_review.log_error") as logged:
            win = self.show("折扣为 15%。")
        logged.assert_called_once()
        win._copy_btn.invoke()
        self.app._copy_text_content.assert_called_once_with("折扣为 15%。")
        self.app._open_comparison(win)
        self.assertIn(tr.i18n.get("review.unavailable"),
                      win._comparison._review.label.cget("text"))

    def test_a_new_selection_is_previewed_instead_of_sending_stale_context(self):
        source = "We left the bank. We sat on a river bank."
        panel = self.compare(source, "我们离开了银行。我们坐在河岸边。")
        self.app._call_model = mock.Mock()
        start = source.index("bank")
        self.select(panel, start, start + 4)
        panel._source.tag_remove("sel", "1.0", "end")
        start = source.rindex("bank")
        panel._source.tag_add("sel", f"1.{start}", f"1.{start + 4}")
        self.root.update()
        panel._lookup.explain.invoke()
        self.root.update()
        self.app._call_model.assert_not_called()
        self.assertEqual(panel._lookup.context.sentence, "We sat on a river bank.")

    def test_sentence_final_word_can_be_looked_up_first_and_after_another_word(self):
        source = "She left the bank after depositing a check. Later she sat on the bank."
        app = self.app
        app.cfg[tr.CFG.LOCAL_DICTIONARY_ENABLED] = True
        app._local_dictionary = mock.Mock()
        app._local_dictionary.status.available = True
        app._local_dictionary.lookup.return_value = None
        app._call_model = mock.Mock()
        panel = self.compare(source, "她存好支票后离开了银行。后来她坐在河岸上。")
        lookup = panel._lookup
        for selection in ("check.", "bank", "check. "):
            with self.subTest(selection=selection):
                start = source.index(selection)
                self.select(panel, start, start + len(selection))
                word = selection.rstrip(". ")
                self.assertEqual(lookup.button.cget("text"), tr.i18n.get("lookup.action"))
                self.assertTrue(lookup.card.winfo_ismapped())
                app._local_dictionary.lookup.assert_called_with(word)
                self.assertEqual(lookup.context.word, word)
                self.assertEqual(panel._source.get("lookup.first", "lookup.last"), word)
                self.assertEqual(panel._source.get("sel.first", "sel.last"), selection)
                if word == "check":
                    self.assertEqual(lookup.context.payload(),
                                     "She left the bank after depositing a <focus>check</focus>.")
        self.select(panel, source.index("Later"), len(source))
        self.assertEqual(lookup.button.cget("state"), "disabled")
        self.assertEqual(lookup.context.word, "check")
        app._call_model.assert_not_called()

    def test_closing_lookup_restores_both_visible_readers_without_review(self):
        source = "She left the bank after depositing a check. Later she sat on the bank."
        target = "她存好支票后离开了银行。后来她坐在河岸上。"
        panel = self.compare(source, target)
        self.assertIsNone(panel._review)
        win = self.app.popup
        readers = (panel._source, panel._target)
        size = win.winfo_width(), win.winfo_height()
        heights = [reader.winfo_height() for reader in readers]
        for use_escape in (False, True):
            with self.subTest(escape=use_escape):
                start = source.index("bank")
                self.select(panel, start, start + 4)
                self.assertTrue(panel._lookup.card.winfo_ismapped())
                if use_escape:
                    panel._source.event_generate("<Escape>")
                else:
                    panel._lookup.hide.invoke()
                self.root.update()
                self.assertIs(win._comparison, panel)
                self.assertFalse(panel._lookup.card.winfo_ismapped())
                self.assertEqual((win.winfo_width(), win.winfo_height()), size)
                for reader, height, value in zip(readers, heights, (source, target)):
                    self.assertTrue(reader.winfo_ismapped())
                    self.assertEqual(reader.winfo_height(), height)
                    self.assertIsNotNone(reader.dlineinfo("1.0"))
                    self.assertEqual(reader.get("1.0", "end-1c"), value)
                panel._translation.invoke()
                self.app._copy_text_content.assert_called_with(target)

    def test_closing_lookup_keeps_the_current_review_item(self):
        source = "Pay USD 1,250. Include {order_id} in the note."
        panel = self.compare(source, "支付 1,520 美元。请在备注中注明订单号。")
        review = panel._review
        review.next.invoke()
        self.root.update()
        current = review.label.cget("text")
        start = source.index("note")
        self.select(panel, start, start + 4)
        self.assertFalse(review.frame.winfo_ismapped())
        panel._lookup.hide.invoke()
        self.root.update()
        self.assertTrue(review.frame.winfo_ismapped())
        self.assertEqual(review.label.cget("text"), current)
        self.assertTrue(panel._source.winfo_ismapped())
        self.assertTrue(panel._target.winfo_ismapped())

    def test_context_lookup_is_manual_and_uses_only_the_selected_occurrence(self):
        from tools.capture_ui_v2 import synthetic_dictionary_result
        app = self.app
        source = "🙂 The first spring was cold. I saw a spring near the hot spring. No more."
        panel = self.compare(source, "第一年春天很冷。我在温泉附近看见一眼泉水。")
        lookup = panel._lookup
        entry = synthetic_dictionary_result()
        app.cfg[tr.CFG.LOCAL_DICTIONARY_ENABLED] = True
        app._local_dictionary = mock.Mock()
        app._local_dictionary.lookup.return_value = entry
        app._start_ai_dictionary_supplement = mock.Mock()
        app._call_model = mock.Mock(return_value=(True, "这里指温泉中的泉。"))
        remembered = app._last_result_context
        start = source.rindex("spring")
        self.select(panel, start, start + 6)
        app._local_dictionary.lookup.assert_called_once_with("spring")
        app._call_model.assert_not_called()
        self.assertIn("WikDict", lookup.detail)
        self.assertNotIn("first spring", lookup.view.get("1.0", "end"))
        lookup.explain.invoke()
        self.settle(lookup)
        app._call_model.assert_called_once()
        snap = app._call_model.call_args.kwargs["snapshot"]
        self.assertEqual(snap.action, "context_lookup")
        self.assertEqual(snap.request.user_text, "I saw a spring near the hot <focus>spring</focus>.")
        self.assertEqual(snap.input, "I saw a spring near the hot spring.")
        self.assertIn("温泉", lookup.view.get("1.0", "end"))
        panel._translation.invoke()
        app._copy_text_content.assert_called_with("第一年春天很冷。我在温泉附近看见一眼泉水。")
        app._start_ai_dictionary_supplement.assert_not_called()
        app._add_history.assert_not_called()
        self.assertIs(app._last_result_context, remembered)
        self.app.popup.focus_force()
        for expected in ("comparison", "card", "closed"):
            self.root.focus_get().event_generate("<Escape>")
            self.root.update()
            if expected == "comparison":
                self.assertIs(app.popup._comparison, panel)
                self.assertIsNone(lookup.word)
            elif expected == "card":
                self.assertIsNone(app.popup._comparison)
            else:
                self.assertIsNone(app.popup)

    def test_ambiguous_sentence_requires_range_then_failed_call_can_be_retried(self):
        app = self.app
        source = "Friends met Dr. Jones at the bank. Keep this out."
        panel = self.compare(source, "约在银行见面。")
        lookup = panel._lookup
        app._call_model = mock.Mock(side_effect=[(False, "private diagnostic"),
                                                  (True, "银行")])
        start = source.index("bank")
        self.select(panel, start, start + 4)
        self.assertIsNone(lookup.context)
        self.assertFalse(lookup.explain.winfo_ismapped())
        self.select(panel, 0, len(source))
        self.assertIsNone(lookup.context)
        self.select(panel, 0, source.index(" Keep"))
        app._call_model.assert_not_called()
        self.assertTrue(lookup.explain.winfo_ismapped())
        lookup.explain.invoke()
        self.settle(lookup)
        self.assertIn(tr.i18n.get("lookup.failed"), lookup.view.get("1.0", "end"))
        self.assertNotIn("private diagnostic", lookup.view.get("1.0", "end"))
        self.assertEqual(app._call_model.call_count, 1)
        lookup.explain.invoke()
        self.settle(lookup)
        self.assertEqual(app._call_model.call_count, 2)
        self.assertNotIn("Keep this out.", app._call_model.call_args.args[0])

    def test_switch_and_cancel_do_not_accept_a_late_reply(self):
        app = self.app
        source = "We left the bank. Then we reached the river bank."
        panel = self.compare(source, "我们离开银行，来到河岸。")
        lookup = panel._lookup
        app._call_model = mock.Mock(return_value=(True, "late reply"))
        for close in (False, True):
            pos = source.index("bank")
            self.select(panel, pos, pos + 4)
            with mock.patch("cc_app_lookup.threading.Thread") as worker:
                lookup.explain.invoke()
                token = lookup.request
                worker.call_args.kwargs["target"]()
                if close:
                    app._user_close_popup(app.popup)
                else:
                    pos = source.rindex("bank")
                    self.select(panel, pos, pos + 4)
                self.assertTrue(token.is_set())
            time.sleep(0.08)
            self.root.update()
            self.assertNotEqual(lookup.answer, "late reply")
        self.assertIsNone(app.popup)

    def test_lookup_follows_selected_provider_without_fallback_or_persistence(self):
        app = self.app
        panel = self.compare("The bank approved it.", "银行批准了。")
        app.cfg[tr.CFG.LOCAL_DICTIONARY_ENABLED] = False
        app._local_dictionary = mock.Mock()
        app._provider_registry = mock.Mock()
        codex = app._provider_registry.get.return_value
        codex.complete.return_value = ProviderResult(True, text="银行")
        app._call_claude = mock.Mock(return_value=(True, "金融机构"))
        for provider in ("codex_cli", "claude_cli"):
            app.cfg[tr.CFG.MODEL_PROVIDER] = provider
            self.select(panel, 4, 8)
            panel._lookup.explain.invoke()
            self.settle(panel._lookup)
        app._local_dictionary.lookup.assert_not_called()
        codex.complete.assert_called_once()
        app._call_claude.assert_called_once()
        self.assertEqual(app._call_claude.call_args.kwargs["request"].user_text,
                         codex.complete.call_args.args[0].user_text)
        self.assertEqual(panel._lookup.answer, "金融机构")
        app._add_history.assert_not_called()

    def test_slow_lookup_is_bounded_even_if_a_provider_never_returns(self):
        app = self.app
        panel = self.compare("The bank approved it.", "银行批准了。")
        self.select(panel, 4, 8)
        lookup = panel._lookup
        with mock.patch("cc_app_lookup.threading.Thread") as start, \
                mock.patch.object(app, "_window_after") as schedule:
            with mock.patch("cc_app_lookup.time.monotonic", return_value=10):
                lookup.explain.invoke()
            token = lookup.request
            with mock.patch("cc_app_lookup.time.monotonic", return_value=200):
                schedule.call_args.args[2]()
            self.assertEqual(start.call_count, 1)
            self.assertTrue(token.is_set())
            self.assertIsNone(lookup.request)
            self.assertIn(tr.i18n.get("error.translation_timeout"), lookup.view.get("1.0", "end"))
        self.assertEqual(panel._target.get("1.0", "end-1c"), "银行批准了。")
