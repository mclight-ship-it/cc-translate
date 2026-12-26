"""Exercise the glossary with real Tk widgets and a private, disposable store."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests._headless import hide_test_windows

from cc_glossary import GlossaryError, GlossaryStore, Term
import i18n


@unittest.skipUnless(hide_test_windows(), "Requires a hidden Windows desktop")
class TestGlossaryDialogs(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.get_language())
        with tempfile.NamedTemporaryFile(dir=".", suffix=".json") as profile:
            path = Path(profile.name)
            self.enterContext(mock.patch.dict(os.environ, APPDATA=profile.name,
                                              LOCALAPPDATA=profile.name, CC_UI_V2="1"))
            # cc_core normally creates a profile directory at import. Only the
            # explicit glossary path below should be touched by these tests.
            with mock.patch("os.makedirs"):
                from tests.test_full import _make_headless_app
                import cc_app_glossary as dialogs
            self.ui = dialogs
            self.app = _make_headless_app()
        self.addCleanup(path.unlink, missing_ok=True)
        self.app._glossary = self.store = GlossaryStore(path)
        self.app.popup = None
        self.confirm = self.enterContext(mock.patch.object(
            dialogs.messagebox, "askokcancel", return_value=False))
        self.errors = self.enterContext(mock.patch.object(
            self.app.root, "report_callback_exception"))
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for name in ("_term_editor", "glossary_win", "popup"):
            win = getattr(self.app, name, None)
            if win is not None and win.winfo_exists():
                win.destroy()
        self.errors.assert_not_called()

    def _events(self):
        # Let Windows deliver pending Configure/Focus events before sending a key.
        root = self.app.root
        ready = self.ui.tk.BooleanVar(root)
        root.after_idle(ready.set, True)
        root.wait_variable(ready)

    def _result(self):
        app = self.app
        app._last_origin = app._last_class = "text"
        app._last_dictionary_local = False
        app._last_input = "The feature flight starts on Friday. See https://example.com/demo."
        app.popup = app._make_popup("本周五开始灰度发布。", result_actions=True)
        return app.popup

    def test_manager_search_edit_toggle_delete_and_reopen(self):
        self.store.save(Term("zh-en", "星期五", "Friday"))
        win = self.ui.open_glossary(self.app)
        self.assertIs(win, self.ui.open_glossary(self.app))
        win.add.invoke()
        draft = self.app._term_editor
        self.assertIsNone(draft.rerun)
        draft.source_field.insert(0, "Copilot")
        draft.keep.set(True)
        self.assertEqual(draft.target_field.cget("state"), "disabled")
        draft.save.invoke()
        win.search.insert(0, "cOPi")
        self.assertEqual(win.visible, [Term("en-zh", "Copilot", keep=True)])
        win.toggle.invoke()
        self.assertFalse(win.visible[0].enabled)
        self.assertEqual(win.toggle.cget("text"), i18n.get("glossary.enable"))
        win.edit.invoke()
        edit = self.app._term_editor
        edit.keep.set(False)
        edit.target_field.insert(0, "副驾驶")
        edit.save.invoke()
        self.assertEqual(win.visible, [Term("en-zh", "Copilot", "副驾驶", enabled=False)])
        win.toggle.invoke()
        win.query.set("驾驶")
        self.assertTrue(win.visible[0].enabled)
        win.delete.invoke()
        self.assertIn("Copilot", self.confirm.call_args.args[1])
        self.assertEqual(len(self.store.entries()), 2)
        self.confirm.return_value = True
        win.delete.invoke()
        self.assertEqual(win.listbox.size(), 0)
        self.assertEqual(win.edit.cget("state"), "disabled")
        win.destroy()
        self.assertIsNone(self.app.glossary_win)
        self.assertFalse(win.query.trace_info())
        self.assertEqual(self.ui.open_glossary(self.app).visible,
                         [Term("zh-en", "星期五", "Friday")])

    def test_comparison_target_prefill_and_default_save_leave_result_intact(self):
        owner = self._result()
        self._events()
        self.app._open_comparison(owner)
        self._events()
        panel = owner._comparison
        callback = mock.Mock()
        editor = self.ui.edit_term(self.app, direction="en-zh", target="灰度发布",
                                   owner=owner, on_retranslate=callback)
        self.assertIsNone(editor.grab_current())
        self.assertEqual((editor.source.get(), editor.target.get()), ("", "灰度发布"))
        self.assertIs(editor.focus_lastfor(), editor.source_field)
        self.assertEqual(editor.rerun.cget("state"), "disabled")
        editor.source_field.insert(0, "feature flight")
        self.assertEqual(editor.rerun.cget("state"), "normal")
        self._events()
        editor.source_field.event_generate("<Return>")
        self._events()
        callback.assert_not_called()
        self.assertIsNone(self.app._term_editor)
        self.assertIs(owner._comparison, panel)
        self.assertIs(owner.focus_lastfor(), panel._target)
        self.assertEqual(self.store.entries(), (Term("en-zh", "feature flight", "灰度发布"),))

    def test_keyboard_cancel_returns_to_manager_without_saving(self):
        win = self.ui.open_glossary(self.app)
        self._events()
        win.search.event_generate("<Control-n>")
        self._events()
        editor = self.app._term_editor
        editor.source_field.insert(0, "Friday")
        editor.source_field.event_generate("<Escape>")
        self._events()
        self.assertIsNone(self.app._term_editor)
        self.assertFalse(editor.source.trace_info())
        self.assertIs(win.focus_get(), win.listbox)
        self.assertFalse(self.store.entries())

    def test_retranslate_requires_a_real_match_and_a_confirmed_successful_save(self):
        old = self.store.save(Term("en-zh", "feature flight", "功能试用"))
        calls = []
        editor = self.ui.edit_term(
            self.app, direction="en-zh", source="feature flight", owner=self._result(),
            on_retranslate=lambda term: calls.append((term, self.store.entries(),
                                                      self.app._term_editor)))
        self.assertEqual(editor.target.get(), "")
        self.assertIs(editor.focus_lastfor(), editor.target_field)
        editor.target_field.insert(0, " 灰度发布 ")
        for source in ("demo", "feat", "unknown"):
            editor.source.set(source)
            self.assertEqual(editor.rerun.cget("state"), "disabled")
        editor.source.set(" feature flight ")
        editor.direction.set("zh-en")
        editor.rerun.invoke()
        self.assertFalse(self.confirm.called)
        editor.direction.set("en-zh")
        editor.rerun.invoke()
        self.assertIn(old.target, self.confirm.call_args.args[1])
        self.assertEqual(self.store.entries(), (old,))
        self.confirm.return_value = True
        with mock.patch("cc_glossary.atomic_write_json", side_effect=PermissionError):
            editor.rerun.invoke()
        self.assertEqual(editor.status.cget("text"), i18n.get("glossary.write_error"))
        self.assertEqual(editor.target.get(), " 灰度发布 ")
        self.assertEqual(self.store.entries(), (old,))
        self.assertFalse(calls)
        editor.rerun.invoke()
        saved = Term("en-zh", "feature flight", "灰度发布")
        self.assertEqual(calls, [(saved, (saved,), None)])

    def test_result_replaced_during_confirmation_never_gets_a_callback(self):
        owner = self._result()
        self.addCleanup(owner.destroy)
        self.store.save(Term("en-zh", "Friday", "周五"))
        callback = mock.Mock()
        editor = self.ui.edit_term(self.app, direction="en-zh", source="Friday",
                                   owner=owner, on_retranslate=callback)
        editor.keep.set(True)
        self.assertIs(self.ui.edit_term(self.app, direction="zh-en"), editor)
        self.assertEqual(editor.source.get(), "Friday")
        self.confirm.side_effect = lambda *_a, **_kw: bool(self._result())
        editor.rerun.invoke()
        callback.assert_not_called()
        self.assertEqual(self.store.entries(), (Term("en-zh", "Friday", keep=True),))

    def test_invalid_and_unreadable_preserve_draft_and_last_good_list(self):
        old = self.store.save(Term("zh-en", "周五", "Friday"))
        win = self.ui.open_glossary(self.app)
        win.edit.invoke()
        editor = self.app._term_editor
        editor.source.set("two\nlines")
        editor.save.invoke()
        self.assertEqual(editor.status.cget("text"), i18n.get("glossary.invalid"))
        editor.source.set("星期五")
        with mock.patch.object(self.store, "entries", side_effect=GlossaryError("read")):
            win.reload()
            editor.save.invoke()
        for dialog in (win, editor):
            self.assertEqual(dialog.status.cget("text"), i18n.get("glossary.read_error"))
        self.assertEqual(win.visible, [old])
        self.assertEqual(win.delete.cget("state"), "disabled")
        self.assertEqual(editor.source.get(), "星期五")
        editor.save.invoke()
        self.assertEqual(win.visible, [Term("zh-en", "星期五", "Friday")])
        self.assertEqual(win.delete.cget("state"), "normal")

    def test_stale_delete_does_not_remove_a_newer_value(self):
        old = self.store.save(Term("zh-en", "术语", "word"))
        win = self.ui.open_glossary(self.app)
        updated = self.store.save(Term("zh-en", "术语", "term"), previous=old)
        self.confirm.return_value = True
        win.delete.invoke()
        self.assertEqual(win.status.cget("text"), i18n.get("glossary.conflict_error"))
        self.assertEqual(self.store.entries(), (updated,))
        win.reload()
        self.assertEqual(win.visible, [updated])

    def test_localized_narrow_windows_fit_scaled_actions(self):
        from tests._tr import tr
        for lang, theme, scale, title in (("zh_CN", "dark", 1.5, "个人术语表"),
                                         ("en_US", "light", 2, "Personal glossary")):
            with self.subTest(lang=lang), mock.patch.object(self.app, "_ui_scale", return_value=scale), \
                    mock.patch.object(self.ui, "get_monitor_rect", return_value=(0, 0, 576, 540)):
                i18n.set_language(lang)
                self.app.cfg[tr.CFG.THEME] = theme
                self.app.theme = tr.resolve_theme(self.app.cfg)
                win = self.ui.open_glossary(self.app)
                self.assertEqual(win.title(), title)
                editor = self.ui.edit_term(self.app, direction="en-zh", source="Friday",
                                           owner=self._result(), on_retranslate=mock.Mock())
                self._events()
                editor.save.invoke()  # Missing translation: make room for the localized error.
                self._events()
                editor.update_idletasks()
                self.assertEqual(editor.status.cget("text"), i18n.get("glossary.invalid"))
                self.assertGreaterEqual(editor.status.winfo_height(), editor.status.winfo_reqheight())
                target = editor.target_field
                self.assertLessEqual(target.winfo_rooty() + target.winfo_height(),
                                     editor.status.winfo_rooty())
                for window in (win, editor):
                    self.assertLessEqual(window.winfo_width(), 576)
                    self.assertLessEqual(window.winfo_height(), 540)
                for b in (win.add, win.edit, win.delete, win.toggle, editor.save, editor.rerun):
                    self.assertTrue(b.winfo_ismapped())
                    self.assertGreaterEqual(b.winfo_width(), b.winfo_reqwidth())
                    self.assertGreaterEqual(b.winfo_height(), b.winfo_reqheight())
                editor.destroy()
                win.destroy()
                self.app.popup.destroy()
