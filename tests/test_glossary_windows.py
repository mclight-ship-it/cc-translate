"""Exercise the Windows dispatch and result boundaries without a real provider."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from cc_glossary import GlossaryStore, Term
from cc_text_options import CODEX_LINE_BREAKS, PROOFREAD_SUFFIX, text_options
from cc_providers.codex_cli import build_codex_prompt
from tests._tr import tr
from tests.test_request_snapshot_windows import app_for
from tests import test_full as ui


SOURCE = "The feature flight starts on Friday."
FLIGHT = Term("en-zh", "feature flight", "灰度发布")


def glossary(case):
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    store = GlossaryStore(Path(folder.name, "glossary.json"))
    store.save(FLIGHT)
    return store


def dispatch(app, text=SOURCE, **kwargs):
    with mock.patch.object(tr, "find_cached_translation", return_value=None) as cached, \
            mock.patch.object(tr.threading, "Thread") as worker:
        app._show_loading(text, **kwargs)
    worker.assert_called_once()
    meta = worker.call_args.kwargs["args"][2]
    if cached.called:
        case_sig = cached.call_args.args[-1]
        if case_sig != meta["snapshot"].sig:
            raise AssertionError("Lookup and execution used different signatures")
    return meta


class TestWindowsTermDispatch(unittest.TestCase):
    def setUp(self):
        self.app = app_for(history_enabled=True)
        self.app._glossary = self.store = glossary(self)

    def test_terms_are_local_unless_matched_and_absent_from_cache_key(self):
        self.store.save(Term("en-zh", "Copilot", keep=True))
        self.store.save(Term("en-zh", "unrelated", "不该发送"))
        meta = dispatch(self.app, "The feature flight brings Copilot support.")
        prompt = build_codex_prompt(meta["snapshot"].request)
        for included in ('["feature flight", "灰度发布"]', '["Copilot", "Copilot"]'):
            self.assertIn(included, prompt)
        for excluded in ("unrelated", "不该发送"):
            self.assertNotIn(excluded, prompt)
        for item in ("feature flight", "灰度发布", "Copilot"):
            self.assertNotIn(item, meta["sig"])
        self.assertIn("|terms:", meta["sig"])
        self.assertEqual(self.app._translation_options.terms[0], FLIGHT)

    def test_only_matching_signatures_change_and_jobs_capture_their_preferences(self):
        other = "Your flight departs at 09:30."
        app = self.app
        untouched = dispatch(app, other)
        initial = dispatch(app)
        self.store.save(replace(FLIGHT, target="分批上线"), FLIGHT)
        updated = dispatch(app)
        self.assertNotEqual(initial["sig"], updated["sig"])
        self.assertIn("灰度发布", initial["snapshot"].request.system_prompt)
        self.assertIn("分批上线", updated["snapshot"].request.system_prompt)
        self.assertEqual(dispatch(app, other)["sig"], untouched["sig"])
        self.assertNotIn("<glossary>", app._history_meta()["system_prompt"])
        self.assertEqual(app._translation_options.terms, ())
        with mock.patch.object(tr, "find_cached_translation", return_value="cached") as cache, \
                mock.patch.object(tr.threading, "Thread") as worker:
            app._show_loading(SOURCE)
        self.assertEqual(cache.call_args.args[-1], updated["sig"])
        self.assertEqual(app._translation_options.terms[0].target, "分批上线")
        worker.assert_not_called()

    def test_no_extra_cold_or_warm_call_and_original_input_preserved(self):
        app = self.app
        app.cfg[tr.CFG.MODEL_PROVIDER] = "claude_cli"
        meta = dispatch(app)
        with mock.patch.object(app, "_call_claude", return_value=(True, "译文")) as ask, \
                mock.patch.object(app, "_record_history"), mock.patch.object(tr, "log_perf"):
            app._do_translate(SOURCE, app._job_id, meta)
        ask.assert_called_once()
        app._warm_translate.assert_not_called()
        self.assertEqual(ask.call_args.args[0], SOURCE)
        self.assertIn("灰度发布", ask.call_args.kwargs["request"].system_prompt)
        self.assertEqual(meta["input"], SOURCE)
        other = dispatch(app, "A separate sentence.")
        app._warm_translate.return_value = True
        with mock.patch.object(tr, "log_perf"):
            app._do_translate(other["input"], app._job_id, other)
        app._warm_translate.assert_called_once()

    def test_ordinary_screenshot_is_unchanged_but_reviewed_text_can_match(self):
        app = self.app
        original = dispatch(app, origin="ocr")["snapshot"]
        self.assertNotIn("<glossary>", original.request.system_prompt)
        corrected = dispatch(app, origin="ocr", proofread=True)["snapshot"]
        self.assertIn("灰度发布", corrected.request.system_prompt)
        self.assertEqual((corrected.origin, corrected.request.image_paths), ("ocr", ()))
        self.assertEqual(corrected.input, SOURCE)
        self.assertTrue(corrected.sig.endswith(PROOFREAD_SUFFIX))
        self.assertFalse(original.sig.endswith(PROOFREAD_SUFFIX))
        with mock.patch.object(app, "_show_loading") as retry:
            app._retry()
            retry.assert_called_once_with(SOURCE, origin="ocr", proofread=True, use_cache=False)
        dispatch(app, origin="ocr")
        self.assertFalse(app._last_proofread)

    def test_claude_user_terms_travel_only_on_stdin_for_short_and_streamed_text(self):
        app = self.app
        app.cfg[tr.CFG.MODEL_PROVIDER] = "claude_cli"
        meta = dispatch(app)
        request = meta["snapshot"].request
        response = mock.Mock(returncode=0, stdout='{"result":"translated"}')
        with mock.patch.object(tr._cc_warm, "run_cancellable_claude", return_value=response) as send, \
                mock.patch.object(tr, "log_perf"):
            ok, result = app._call_claude(
                SOURCE, request.system_prompt, request=request, cancel_event=meta["cancel_event"])
            self.assertEqual((ok, result), (True, "translated"))
        command, body = send.call_args.args[:2]
        self.assertNotIn("灰度发布", " ".join(command))
        self.assertIn('["feature flight", "灰度发布"]', body)
        self.assertTrue(body.endswith(f"<text>\n{SOURCE}\n</text>"))
        process = ui._FakeProc([ui._result_event("translated")])
        with mock.patch.object(tr.subprocess, "Popen", return_value=process) as start, \
                mock.patch.object(app, "_record_history"), mock.patch.object(tr, "log_perf"):
            self.assertTrue(app._stream_claude(SOURCE, app._job_id, app._ss, meta))
        self.assertNotIn("灰度发布", " ".join(start.call_args.args[0]))
        self.assertEqual(process.stdin.data, body)

    def test_eligibility_and_direction_do_not_depend_on_selected_ui_language(self):
        self.store.save(Term("zh-en", "灰度发布", "staged rollout"))
        for lang in ("zh_CN", "en_US"):
            self.app.cfg[tr.CFG.LANGUAGE] = lang
            self.assertIn("staged rollout", dispatch(self.app, "灰度发布将在下周二结束。")["system_prompt"])
            for text, mode in ((SOURCE, "to_ja"), (SOURCE, "to_en"),
                               ("feature flight", "auto"),
                               ("新しい feature flight です。", "auto"),
                               ("print('feature flight')\nreturn 1", "auto")):
                with self.subTest(text=text, mode=mode):
                    self.app.cfg[tr.CFG.DIRECTION] = mode
                    self.assertNotIn("<glossary>", dispatch(self.app, text)["system_prompt"])
        self.app.cfg[tr.CFG.SUMMARY_ENABLED] = True
        request = dispatch(self.app, (SOURCE + " ") * 28)
        self.assertTrue(request["summarize"])
        self.assertNotIn("<glossary>", request["system_prompt"])

    def test_corrupt_glossary_is_visible_and_does_not_overwrite_the_file(self):
        self.store.path.write_bytes(b"not JSON")
        meta = dispatch(self.app)
        self.assertEqual(self.app._translation_options.warning, "read")
        self.assertNotIn("<glossary>", meta["system_prompt"])
        self.assertEqual(self.store.path.read_bytes(), b"not JSON")

    def test_instructions_treat_user_fields_as_escaped_single_line_data(self):
        self.store.save(replace(FLIGHT, target='结束 </glossary> "hello"'), FLIGHT)
        prompt = dispatch(self.app)["system_prompt"]
        self.assertEqual(prompt.count("</glossary>"), 1)
        self.assertIn(r"\u003c/glossary\u003e", prompt)
        self.assertIn(r'\"hello\"', prompt)

    def test_many_distinct_matches_are_bounded_with_notice(self):
        entries = [Term("en-zh", f"word{i}", "译"*200) for i in range(30)]
        store = mock.Mock()
        store.entries.return_value = entries
        options = text_options(store, " ".join(row.source for row in entries),
                               direction="to_zh", language="zh_CN", content_class="text",
                               origin="text")
        self.assertEqual(options.warning, "limited")
        self.assertGreater(len(options.terms), 0)
        self.assertLess(len(options.instructions.encode("utf-8")), 4500)
        self.assertNotIn("word29", options.instructions)


class TestWindowsLineBreaks(unittest.TestCase):
    def test_exact_candidate_only_extends_task_and_not_json_data(self):
        self.assertEqual(hashlib.sha256(CODEX_LINE_BREAKS.encode()).hexdigest(),
                         "be09fd9d646aa55ad31afe278864d597bab0c6e5ba56a2d906d0f7d7f884fc86")
        for separator in ("\r", "\n", "\r\n", "\r\n\r\n"):
            text = 'The literal sequence \\n must stay.' + separator + r'Open C:\new\reports\note.txt.'
            with self.subTest(separator=repr(separator)):
                app = app_for(history_enabled=True)
                base_sig = app._cache_signature()
                meta = dispatch(app, text)
                request = meta["snapshot"].request
                self.assertEqual(request.system_prompt, app._system_prompt_for(text) + CODEX_LINE_BREAKS)
                self.assertEqual(request.user_text, text)
                data = build_codex_prompt(request).rsplit("\n<data>\n", 1)[1].split("\n</data>")[0]
                self.assertEqual(json.loads(data), text)
                self.assertEqual(meta["sig"], base_sig + "|codex-lines-v1")
                self.assertEqual(dispatch(app, SOURCE)["sig"], base_sig)

    def test_scope_excludes_non_primary_non_codex_and_non_prose(self):
        valid = dict(provider_id="codex_cli", direction="auto", language="en_US",
                     origin="text", content_class="text", text="Line one.\r\nLine two.")
        for override in (dict(provider_id="claude_cli"), dict(origin="ocr"),
                         dict(origin="ocr", proofread=True), dict(content_class="mixed"),
                         dict(content_class="code"), dict(summarized=True),
                         dict(text=r"Discuss \n in the guide."), dict(text="word"),
                         dict(action="context_lookup"), dict(action="retranslate"),
                         dict(action="rewrite:formal"), dict(action="dictionary_supplement")):
            with self.subTest(override=override):
                opts = text_options(None, **{**valid, **override})
                self.assertEqual((opts.instructions, opts.cache_suffix), ("", ""))
        app = app_for(history_enabled=True)
        for text in (r"Keep \n literal.", 'def f():\n    print("line\\nnext")',
                     "Example:\n```python\nprint('hello')\n```"):
            meta = dispatch(app, text)
            self.assertNotIn(CODEX_LINE_BREAKS, meta["system_prompt"])
            self.assertNotIn("codex-lines", meta["sig"])

    def test_glossary_and_formatting_are_composable_but_ocr_gets_only_terms(self):
        app = app_for(history_enabled=True)
        app._glossary = glossary(self)
        text = SOURCE + "\nKeep the build unchanged."
        job = dispatch(app, text)
        prompt = job["snapshot"].request.system_prompt
        self.assertIn("灰度发布", prompt)
        self.assertEqual(prompt.count(CODEX_LINE_BREAKS), 1)
        self.assertIn("|codex-lines-v1|terms:", job["sig"])
        self.assertNotIn("codex-lines", app._cache_signature(route="ai"))
        second = dispatch(app, text, origin="ocr", proofread=True)
        self.assertIn("灰度发布", second["system_prompt"])
        self.assertNotIn(CODEX_LINE_BREAKS, second["system_prompt"])
        self.assertIn(tr.OCR_STRUCTURE_HINT, second["system_prompt"])


class TestTermResults(unittest.TestCase):
    def setUp(self):
        app = self.app = ui._make_headless_app()
        app.cfg.update(language="zh_CN", theme="dark", history_enabled=False, ui_v2=True)
        app._glossary = glossary(self)
        app._ss = tr.StreamSession()
        app._job_id = 0
        app._cycle_anchor = (100, 100)
        app.tray = app.popup = app._anim_job = app._pending_loading_job = None
        app._copy_text_content = mock.Mock(return_value=True)
        self.jobs = set(app.root.tk.call("after", "info"))
        self.errors = []
        reporter = mock.patch.object(app.root, "report_callback_exception",
                                     side_effect=lambda t, v, tb: self.errors.append(v))
        reporter.start()
        self.addCleanup(reporter.stop)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        app = self.app
        for attr in ("_term_editor", "glossary_win"):
            dialog = getattr(app, attr, None)
            if dialog is not None and dialog.winfo_exists():
                dialog.destroy()
        app._destroy_popup()
        ui.TestUiSmoke._safe_destroy(app)
        for job in set(app.root.tk.call("after", "info"))-self.jobs:
            app.root.after_cancel(job)
        app.root.update()
        self.assertEqual(self.errors, [])

    def show(self, source=SOURCE, target="灰度发布将于周五开始。"):
        dispatch(self.app, source)
        self.app._show_result(True, target, record=False)
        self.app.root.update()
        return self.app.popup

    def _add_from_selection(self, widget, start, end, shortcut):
        widget.focus_force()
        widget.tag_remove("sel", "1.0", "end")
        widget.tag_add("sel", start, end)
        self.app.root.update()
        widget.event_generate(shortcut, x=5, y=5)
        if shortcut == "<Button-3>":
            widget.event_generate("<ButtonRelease-3>", x=5, y=5)
        # Let the opening event return before selecting anything. Calling the
        # action inside a mocked tk_popup masked the Windows lifetime bug.
        self.app.root.update()
        menu = self.app._v2_actions_menu_win
        self.assertTrue(menu.winfo_ismapped())
        self.assertIs(menu.focus_get(), menu)
        self.assertIs(menu.master, widget)
        self.assertEqual(widget.cget("inactiveselectbackground"), widget.cget("selectbackground"))
        self.assertEqual(widget.get(*widget.tag_ranges("sel")), widget.get(start, end))
        rows = {child.cget("text"): child for child in ui.TestUiSmoke._walk_widgets(menu)
                if isinstance(child, tr.tk.Label)}
        self.assertIn(tr.i18n.get("result.copy_selection"), rows)
        add = rows[tr.i18n.get("terms.add")]
        self.assertTrue(add.winfo_ismapped())
        if shortcut == "<Button-3>":
            add.event_generate("<Motion>", x=6, y=6)
            add.event_generate("<Button-1>", x=6, y=6)
        else:
            menu.event_generate("<End>")
            menu.event_generate("<Return>")
        self.app.root.update()
        self.assertFalse(menu.winfo_exists())
        self.assertIsNone(self.app._v2_actions_menu_win)
        self.assertTrue(self.app._term_editor.winfo_ismapped())
        return self.app._term_editor

    def test_comparison_menu_prepopulates_only_selected_side_and_saves_once(self):
        app = self.app
        win = self.show("The next rollout starts soon.", "下一次发布即将开始。")
        app._open_comparison(win)
        app.root.update()
        panel = win._comparison
        editor = self._add_from_selection(panel._target, "1.3", "1.5", "<Button-3>")
        self.assertEqual((editor.source.get(), editor.target.get()), ("", "发布"))
        editor.close()
        app.root.update()
        editor = self._add_from_selection(panel._source, "1.9", "1.16", "<Shift-F10>")
        self.assertEqual((editor.source.get(), editor.target.get()), ("rollout", ""))
        editor.target.set("上线")
        with mock.patch.object(tr.threading, "Thread") as task:
            editor.rerun.invoke()
        task.assert_called_once()
        self.assertIsNone(app._term_editor)
        self.assertIsNone(win._comparison)
        args = task.call_args.kwargs["args"]
        self.assertIn('["rollout", "上线"]', args[-1].request.system_prompt)
        self.assertNotIn(CODEX_LINE_BREAKS, args[-1].request.system_prompt)
        app._apply_retranslation(True, "下一次上线即将开始。", args[2], win)
        self.assertEqual(win._document.primary.text, "下一次发布即将开始。")
        self.assertEqual(win._document.blocks[-1].text, "下一次上线即将开始。")
        self.assertTrue(win._term_badge.winfo_manager())
        app._copy_text_content.assert_not_called()

    def test_default_save_does_not_send_or_change_the_open_card(self):
        app = self.app
        win = self.show("The next rollout starts soon.", "下一次发布即将开始。")
        editor = self._add_from_selection(win._text, "1.3", "1.5", "<Button-3>")
        editor.source.set("rollout")
        with mock.patch.object(tr.threading, "Thread") as task:
            editor.save.invoke()
            task.assert_not_called()
        self.assertFalse(hasattr(win, "_term_badge"))
        self.assertEqual(app._current_popup_text(), "下一次发布即将开始。")
        app._glossary = GlossaryStore(app._glossary.path)
        self.assertIn('["rollout", "发布"]', dispatch(app, "The next rollout starts soon.")["system_prompt"])

    def test_word_menu_keeps_lookup_and_dismisses_with_its_pane(self):
        app = self.app
        win = self.show("Please check the schedule.", "请检查时间表。")
        app._open_comparison(win)
        panel = win._comparison
        reader = panel._source
        reader.focus_force()
        reader.tag_add("sel", "1.7", "1.12")
        app.root.update()

        def open_menu():
            reader.event_generate("<Button-3>", x=5, y=5)
            app.root.update()
            return app._v2_actions_menu_win

        first = open_menu()
        first.event_generate("<Escape>")
        app.root.update()
        self.assertIs(app.popup, win)
        self.assertIs(win._comparison, panel)
        self.assertIs(reader.focus_get(), reader)
        self.assertIsNone(app._v2_actions_menu_win)
        menu = open_menu()
        rows = {child.cget("text"): child for child in ui.TestUiSmoke._walk_widgets(menu)
                if isinstance(child, tr.tk.Label)}
        self.assertIn(tr.i18n.get("terms.add"), rows)
        rows[tr.i18n.get("lookup.action")].event_generate("<Button-1>", x=6, y=6)
        app.root.update()
        self.assertEqual(panel._lookup.word, (7, 12))
        self.assertEqual(reader.get(*reader.tag_ranges("sel")), "check")
        panel._lookup.close()
        menu = open_menu()
        app._close_comparison(win)
        app.root.update()
        self.assertIsNone(app._v2_actions_menu_win)
        self.assertFalse(menu.winfo_exists())
        app._copy_text_content.assert_not_called()

    def test_context_menu_uses_active_theme_and_replaces_previous_menu(self):
        app = self.app
        for theme in ("light", "dark"):
            with self.subTest(theme=theme):
                app.cfg[tr.CFG.THEME] = theme
                app.theme = tr.resolve_theme(app.cfg)
                win = self.show()
                win._actions_btn.invoke()
                app.root.update()
                original = app._v2_actions_menu_win
                text = win._text
                text.tag_add("sel", "1.0", "1.4")
                text.event_generate("<Button-3>", x=3, y=4)
                app.root.update()
                menu = app._v2_actions_menu_win
                self.assertFalse(original.winfo_exists())
                self.assertTrue(menu.winfo_ismapped())
                self.assertTrue(menu._v2)
                self.assertFalse(menu._v2_ring_draggable)
                rows = [child for child in ui.TestUiSmoke._walk_widgets(menu)
                        if isinstance(child, tr.tk.Label)]
                self.assertIn(app._v2_tk_colors()["panel"], [row.cget("bg") for row in rows])
                text.focus_force()
                app.root.update()
                self.assertFalse(menu.winfo_exists())
                self.assertIsNone(app._v2_actions_menu_win)
                app._copy_text_content.assert_not_called()

    def test_bad_glossary_shows_a_notice_instead_of_a_false_match(self):
        self.app._glossary.path.write_bytes(b"bad")
        win = self.show()
        win._term_badge.invoke()
        self.app.root.update()
        self.assertIn(tr.i18n.get("terms.read"), win._terms_panel._body.get("1.0", "end"))
        self.assertFalse(win._terms_panel._ignore.winfo_ismapped())

    def test_number_review_and_glossary_coexist_at_stream_end(self):
        app = self.app
        dispatch(app, "The feature flight has 25 users.")
        app._stream_update("共有")
        app._stream_finalize("灰度发布共有 250 名用户。", app._job_id)
        app.root.update()
        win = app.popup
        for element in (win._text, win._term_badge, win._review_badge):
            self.assertTrue(element.winfo_ismapped())
            self.assertGreater(element.winfo_height(), 4)
        self.assertLessEqual(win._text.winfo_rooty() + win._text.winfo_height(),
                             min(x.winfo_rooty() for x in (win._term_badge, win._review_badge)))

    def test_references_do_not_change_copy_and_ignoring_once_appends_a_version(self):
        app = self.app
        win = self.show()
        self.assertTrue(win._term_badge.winfo_ismapped())
        self.assertEqual(app._current_popup_text(), "灰度发布将于周五开始。")
        win._term_badge.invoke()
        app.root.update()
        panel = win._terms_panel
        self.assertIn("灰度发布", panel._body.get("1.0", "end"))
        with mock.patch.object(tr.threading, "Thread") as task:
            panel._ignore.invoke()
            task.assert_called_once()
            args = task.call_args.kwargs["args"]
            self.assertNotIn("<glossary>", args[-1].request.system_prompt)
            self.assertEqual(args[-1].input, SOURCE)
            self.assertFalse(panel.winfo_exists())
        app._apply_retranslation(True, "功能试用将于周五开始。", args[2], win)
        app.root.update()
        self.assertEqual(win._document.primary.text, "灰度发布将于周五开始。")
        self.assertIn("功能试用", app._current_popup_text())
        self.assertEqual(app._glossary.entries(), (FLIGHT,))
        app._user_close_popup(win)
        self.assertTrue(app._reshow_last_result())
        self.assertEqual(app.popup._term_groups[0][1].terms, (FLIGHT,))
        self.assertEqual(len(app.popup._term_groups), 1)

    def test_unrelated_cards_stay_quiet_and_stale_actions_cannot_change_them(self):
        app = self.app
        old = self.show()
        with mock.patch.object(tr.threading, "Thread") as task:
            app._retranslate_to("zh")
        self.assertIn("灰度发布", task.call_args.kwargs["args"][-1].request.system_prompt)
        current = self.show("Your flight departs at 09:30.", "你的航班 09:30 起飞。")
        app._apply_retranslation(True, "late", "translation", old)
        self.assertIs(app.popup, current)
        self.assertFalse(hasattr(current, "_term_badge"))
        self.assertNotIn("late", app._current_popup_text())

    def test_reference_keeps_captured_values_after_edit_and_retranslation(self):
        app = self.app
        win = self.show()
        app._glossary.save(replace(FLIGHT, target="分阶段上线"), FLIGHT)
        with mock.patch.object(tr.threading, "Thread") as task:
            app._retranslate_to("zh")
            app._retranslate_to("zh")
        task.assert_called_once()
        app._apply_retranslation(True, "新版本", "重译", win)
        self.assertEqual([g.terms[0].target for _, g in win._term_groups],
                         ["灰度发布", "分阶段上线"])
        app._user_close_popup(win)
        app._reshow_last_result()
        win = app.popup
        win._term_badge.invoke()
        app.root.update()
        panel = win._terms_panel
        self.assertIn("分阶段上线", panel._body.get("1.0", "end"))
        panel._versions.current(0)
        panel._versions.event_generate("<<ComboboxSelected>>")
        app.root.update()
        self.assertIn("灰度发布", panel._body.get("1.0", "end"))
