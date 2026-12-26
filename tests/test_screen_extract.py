"""R4–R6: local screenshot extraction with synthetic pixels, never a screen grab."""

import os
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from tests._headless import hide_test_windows

import cc_ocr
import i18n

try:
    from PIL import Image
except ImportError:
    Image = None


class TestLocalExtraction(unittest.TestCase):
    def setUp(self):
        self.engine = mock.Mock()
        self.sdk = {
            "Language": str,
            "OcrEngine": SimpleNamespace(
                available_recognizer_languages=[SimpleNamespace(language_tag="en-US")],
                try_create_from_language=lambda tag: self.engine),
            "FileAccessMode": SimpleNamespace(READ=1),
            "StorageFile": mock.AsyncMock(),
            "BitmapDecoder": mock.AsyncMock(),
        }
        self.sdk_import = self.enterContext(mock.patch.object(
            cc_ocr, "_import_winsdk", return_value=self.sdk))
        self.bitmap = self.enterContext(mock.patch.object(cc_ocr, "_software_bitmap"))
        self.enterContext(mock.patch.object(cc_ocr, "_log_error"))

    def test_line_order_and_blank_line_only_in_extraction(self):
        lines = ["RQ-1O80", "", "09:30", r"C:\new\report"]
        result = SimpleNamespace(lines=[SimpleNamespace(text=t) for t in lines],
                                 text="Windows flattened these lines")
        self.engine.recognize_async = mock.AsyncMock(return_value=result)
        self.assertEqual(cc_ocr.extract_text(object()), "\n".join(lines))
        self.bitmap.return_value.close.assert_called_once_with()
        self.sdk["StorageFile"].get_file_from_path_async.assert_not_called()
        self.assertEqual(cc_ocr.ocr_local("synthetic.png"), result.text)
        self.sdk["StorageFile"].get_file_from_path_async.assert_awaited_once()

    def test_text_fallback_and_empty_recognition(self):
        for text in ("one line", ""):
            self.engine.recognize_async = mock.AsyncMock(return_value=SimpleNamespace(text=text))
            self.assertEqual(cc_ocr.extract_text(object()), text)

    def test_extract_prefers_english_ticket_over_fullwidth_colon_but_keeps_cjk(self):
        en = "The feature flight starts on Friday.\nBooking: RQ-1080 Departure: 09:30"
        zh = "The feature flight starts 0 n Friday.\nBooking: RQ-1080 Departure: 09 ： 30"
        self.sdk["OcrEngine"].available_recognizer_languages.append(
            SimpleNamespace(language_tag="zh-Hans-CN"))
        for alternative, expected in ((zh, en), ("出发时间：09:30", "出发时间：09:30")):
            self.engine.recognize_async = mock.AsyncMock(side_effect=[
                SimpleNamespace(text=en), SimpleNamespace(text=alternative)])
            self.assertEqual(cc_ocr.extract_text(object()), expected)
        self.assertEqual(cc_ocr.pick_ocr_result([("en-US", en), ("zh-Hans-CN", zh)]), zh)

    def test_missing_component_pack_and_engine_failure_are_not_empty_text(self):
        self.sdk_import.return_value = None
        with self.assertRaises(cc_ocr.OcrUnavailable):
            cc_ocr.extract_text(object())
        self.sdk_import.return_value = self.sdk
        with mock.patch.object(cc_ocr, "available_ocr_languages", return_value=[]):
            with self.assertRaises(cc_ocr.OcrLanguageMissing):
                cc_ocr.extract_text(object())
        self.bitmap.assert_not_called()
        self.engine.recognize_async = mock.AsyncMock(side_effect=OSError("test failure"))
        with self.assertRaisesRegex(RuntimeError, "recognition failed"):
            cc_ocr.extract_text(object())
        self.bitmap.return_value.close.assert_called_once_with()
        self.engine = None
        with self.assertRaises(cc_ocr.OcrLanguageMissing):
            cc_ocr.extract_text(object())

    def test_translations_present_in_both_languages(self):
        zh, en = (i18n.TRANSLATIONS[lang] for lang in ("zh_CN", "en_US"))
        self.assertEqual((zh["extract.title"], en["extract.title"]), ("截图取字", "Extract text"))
        self.assertEqual({k for k in zh if k.startswith("extract.")},
                         {k for k in en if k.startswith("extract.")})

    def test_oversize_crop_rejected_before_bitmap_allocation(self):
        self.sdk["OcrEngine"].max_image_dimension = 100
        with self.assertRaises(ValueError):
            cc_ocr.extract_text(SimpleNamespace(size=(100, 101)))
        self.bitmap.assert_not_called()


@unittest.skipUnless(Image and hide_test_windows(), "Needs Pillow and a hidden Windows desktop")
class TestScreenExtract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        profile = os.path.abspath(os.path.join("tests", "extract-profile"))
        cls.enterClassContext(mock.patch.dict(os.environ, {
            "APPDATA": profile, "LOCALAPPDATA": profile, "CC_TRANSLATE_ISOLATED_PREVIEW": "1",
        }))
        # Standalone test imports mustn't create a profile or migrate old data.
        with mock.patch("os.makedirs"):
            from tests import test_full as fixtures
            import cc_app_extract
            import win32util
        cls.fixtures = fixtures
        cls.tr = fixtures.tr
        cls.extract = cc_app_extract
        cls.win32 = win32util
        if fixtures._SHARED_ROOT is None:
            cls.addClassCleanup(fixtures.tearDownModule)

    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.get_language())
        app = self.app = self.fixtures._make_headless_app()
        tr = self.tr
        app.cfg[tr.CFG.UI_V2] = True
        app.cfg[tr.CFG.OCR_ENGINE] = "claude"
        app.cfg[tr.CFG.POPUP_LAYOUT] = "centered"
        app.cfg[tr.CFG.DIRECTION] = "to_zh"
        app._ocr_selecting = False
        app._ocr_overlay = app._ocr_review_win = app._length_review_win = None
        app._ocr_queue = queue.Queue()
        app._ss, app._job_id = tr.StreamSession(), 8
        app._provider_cancel_event = threading.Event()
        app.popup = app.tray = app._pending_loading_job = app._anim_job = None
        app._last_input, app._last_origin, app._last_class = "Prior request.", "text", "text"
        app._last_dictionary_local = app._last_proofread = False
        app._add_history = mock.Mock()
        app._capture_and_translate = mock.Mock()
        app._ocr_translate_vision = mock.Mock()
        app._virtual_screen_rect = lambda: (-320, -50, 960, 540)
        self.screen = Image.new("RGB", (960, 540), "#274375")
        self.screen.paste("#ab7212", (280, 80, 380, 180))
        self.crop = self.screen.crop((120, 60, 720, 310))
        self.grab = self.enterContext(mock.patch.object(cc_ocr, "grab_region",
                                                        return_value=self.screen))
        self.enterContext(mock.patch.object(Image.Image, "save", side_effect=AssertionError))
        self.enterContext(mock.patch.object(self.win32, "activate_foreground", return_value=True))
        self.enterContext(mock.patch.object(self.win32, "get_monitor_rect",
                                            return_value=(-320, -50, 320, 490)))
        self.affinity = self.enterContext(mock.patch.object(
            self.win32, "exclude_window_from_capture", return_value=True))
        self.clipboard = self.enterContext(mock.patch("cc_app_results.pyperclip.copy"))
        self.confirm = self.enterContext(mock.patch.object(
            self.extract.messagebox, "askokcancel", return_value=False))
        self.enterContext(mock.patch("cc_app_results.log_error"))
        self.enterContext(mock.patch.object(self.extract, "log_error"))
        self.original = "Booking: RQ-1O80\nDeparture: 09:30"
        self.ocr = self.enterContext(mock.patch.object(
            cc_ocr, "extract_text", return_value=self.original))
        self.requests = []
        self.enterContext(mock.patch.object(threading, "Thread", side_effect=self._thread))
        self.errors = []
        self.enterContext(mock.patch.object(
            app.root, "report_callback_exception",
            side_effect=lambda kind, value, trace: self.errors.append(value)))
        self.initial_jobs = set(app.root.tk.call("after", "info"))
        self.initial_windows = set(app.root.winfo_children())
        self.addCleanup(self._cleanup)

    def _thread(self, *, target, args, daemon):
        # Run the local handoff synchronously, stop translation at dispatch.
        if target is self.extract._recognize:
            return SimpleNamespace(start=lambda: target(*args))
        self.assertEqual(target, self.app._do_translate)
        return SimpleNamespace(start=lambda: self.requests.append(args))

    def _cleanup(self):
        root = self.app.root
        for win in set(root.winfo_children()) - self.initial_windows:
            win.destroy()
        for token in set(root.tk.call("after", "info")) - self.initial_jobs:
            root.after_cancel(token)
        root.update()
        self.assertEqual(self.errors, [])
        self.app._ocr_translate_vision.assert_not_called()

    def _draft(self):
        self.app._capture_and_extract(-200, 10, 600, 250, image=self.crop)
        win = self.app._ocr_review_win
        win.update()
        return win

    @staticmethod
    def _key(widget, key):
        widget.focus_force()
        widget.update()
        widget.event_generate(key)
        widget.update()

    def _edit(self, win, text):
        win._editor.replace("1.0", "end-1c", text)
        win.update()

    def test_tray_two_corners_locked_and_next_hotkey_direct_across_monitors(self):
        app = self.app
        app.paused = True
        app.popup = prior = self.tr.tk.Toplevel(app.root)
        stream, cancel = app._ss, app._provider_cancel_event
        app._extract_from_menu()
        overlay = app._ocr_overlay
        self.assertEqual(overlay.title(), i18n.get("extract.title"))
        self.assertIn("Tab", overlay._ocr_mode_hint["text"])
        overlay._ocr_click_point(720, 310)
        self._key(overlay, "<Tab>")
        self.assertNotIn("Tab", overlay._ocr_mode_hint["text"])
        overlay._ocr_click_point(120, 60)
        app.root.update()
        win = app._ocr_review_win
        self.assertTrue(win._v2)
        self.assertEqual(win._text(), self.original)
        self.assertEqual(win._image.tobytes(), self.crop.tobytes())
        self.ocr.assert_called_once_with(win._image)
        self.grab.assert_called_once_with(-320, -50, 960, 540)
        self.assertIsNone(overlay._ocr_source_image)
        self.assertIs(app.popup, prior)
        self.assertIs(app._ss, stream)
        self.assertEqual((app._job_id, app._last_input), (8, "Prior request."))
        self.assertFalse(cancel.is_set())
        self.assertFalse(self.requests)
        self.clipboard.assert_not_called()
        app._add_history.assert_not_called()
        app._capture_and_translate.assert_not_called()

        app.paused = False
        app._ocr_queue.put(1)
        app._pump_ocr()
        overlay = app._ocr_overlay
        self.assertEqual(overlay.title(), i18n.get("tray.screenshot"))
        overlay._ocr_accept_selection(120, 60, 720, 310)
        app.root.update()
        self.assertEqual(app._capture_and_translate.call_args.args, (-200, 10, 600, 250))
        self.assertIs(app._ocr_review_win, win)

    def test_tab_before_drag_only_and_escape_discards_nothing(self):
        app = self.app
        app._ocr_from_menu()
        overlay = app._ocr_overlay
        self._key(overlay, "<Tab>")
        self.assertEqual(overlay.title(), i18n.get("extract.title"))
        canvas = overlay._ocr_canvas
        canvas.event_generate("<ButtonPress-1>", x=120, y=60)
        self._key(overlay, "<Tab>")
        canvas.event_generate("<B1-Motion>", x=720, y=310)
        canvas.event_generate("<ButtonRelease-1>", x=720, y=310)
        app.root.update()
        self.assertEqual(app._ocr_review_win._image.tobytes(), self.crop.tobytes())
        app._extract_from_menu()
        self._key(app._ocr_overlay, "<Tab>")
        self.assertEqual(app._ocr_overlay.title(), i18n.get("tray.screenshot"))
        self._key(app._ocr_overlay, "<Escape>")
        self.assertFalse(app._ocr_selecting)
        self.ocr.assert_called_once()
        self.clipboard.assert_not_called()
        app._capture_and_translate.assert_not_called()

    def test_tab_into_extract_does_not_bypass_an_existing_edited_draft(self):
        app = self.app
        win = self._draft()
        self._edit(win, "Keep this.")
        app._ocr_from_menu()
        self._key(app._ocr_overlay, "<Tab>")
        app._ocr_overlay._ocr_accept_selection(120, 60, 720, 310)
        app.root.update()
        self.confirm.assert_called_once()
        self.assertIs(app._ocr_review_win, win)
        self.assertEqual(win._text(), "Keep this.")
        self.ocr.assert_called_once()
        self.assertFalse(self.requests)

    def test_corrected_text_only_reaches_clipboard_glossary_request_and_history(self):
        from cc_glossary import Term
        app = self.app
        app._glossary = mock.Mock()
        app._glossary.entries.return_value = (Term("en-zh", "booking number", "预订编号"),)
        win = self._draft()
        self.assertTrue(app._is_busy())
        first = "The booking number is RQ-1080."
        second = "Departure is at 09:30."
        self._edit(win, first)
        win._editor.mark_set("insert", "end-1c")
        self._key(win._editor, "<Return>")
        win._editor.insert("insert", second)
        text = first + "\n" + second
        win._copy.invoke()
        self.clipboard.assert_called_once_with(text)
        app._add_history.assert_not_called()
        self.assertEqual(self.requests, [])
        self._key(win._editor, "<Control-Return>")
        (submitted, job, meta), = self.requests
        request = meta["snapshot"].request
        self.assertEqual((submitted, meta["input"], meta["origin"]), (text, text, "ocr"))
        self.assertEqual((request.user_text, request.image_paths, request.task), (text, (), "text"))
        self.assertTrue(app._last_proofread)
        self.assertIn("预订编号", request.system_prompt)
        self.assertNotIn("1O80", request.system_prompt)
        self._edit(win, "A different draft.")
        app._show_result(True, "Synthetic translation.", job, history_meta=meta)
        self.assertEqual(app._add_history.call_args.args[0], text)
        self.assertEqual(app._add_history.call_args.kwargs["kind"], "ocr")
        self.assertEqual(app.popup._source_text, text)
        self.assertFalse(win.attributes("-topmost"))
        self.assertEqual(win._text(), "A different draft.")
        app._reset_ocr_source()
        self.assertFalse(app._last_proofread)
        self.assertIsNone(app._translation_options)

    def test_empty_restore_copy_failure_and_manual_translation_retry(self):
        app = self.app
        win = self._draft()
        self._edit(win, " \n")
        for button in (win._copy, win._translate):
            self.assertEqual(str(button["state"]), "disabled")
            button.invoke()
        self._key(win._editor, "<Control-Return>")
        self.clipboard.assert_not_called()
        self.assertFalse(self.requests)
        win._restore.invoke()
        self.assertEqual(win._text(), self.original)
        text = self.original.replace("1O80", "1080")
        self._edit(win, text)
        self.clipboard.side_effect = OSError("clipboard busy")
        win._copy.invoke()
        self.assertEqual(win._status["text"], i18n.get("result.copy_failed"))
        win._translate.invoke()
        (submitted, job, meta), = self.requests
        self.assertEqual(submitted, text)
        app._show_result(False, "Synthetic failure.", job, history_meta=meta)
        win.update()
        self.assertEqual(win._text(), text)
        self.assertEqual(len(self.requests), 1)
        app._add_history.assert_not_called()
        win._translate.invoke()
        self.assertEqual([r[0] for r in self.requests], [text, text])

    def test_synchronous_submit_error_keeps_draft_and_never_retries(self):
        win = self._draft()
        self._edit(win, "Submit this line.\nAnd this one.")
        with mock.patch.object(self.app, "_show_loading", side_effect=RuntimeError) as submit:
            win._translate.invoke()
            win.update()
            submit.assert_called_once_with("Submit this line.\nAnd this one.", origin="ocr",
                                           use_cache=False, original_length=None, proofread=True)
        self.assertEqual(win._status["text"], i18n.get("extract.submit_failed"))
        self.assertEqual(win._text(), "Submit this line.\nAnd this one.")

    def test_over_limit_full_copy_cancel_then_explicit_prefix(self):
        app = self.app
        app.cfg[self.tr.CFG.MAX_CHARS] = 500
        win = self._draft()
        prefix = "A\n" + "x" * 497 + "🙂"
        text = prefix + "NOT SENT"
        self._edit(win, text)
        win._copy.invoke()
        self.clipboard.assert_called_once_with(text)
        win._translate.invoke()
        app._extract_from_menu()
        self.assertIs(app.root.grab_current(), app._length_review_win)
        self.grab.assert_not_called()
        app._length_review_win._cancel.invoke()
        self.assertEqual(win._text(), text)
        self.assertFalse(self.requests)
        self.assertEqual(app._job_id, 8)
        win._translate.invoke()
        app._length_review_win._translate.invoke()
        (submitted, job, meta), = self.requests
        self.assertEqual(submitted, prefix)
        self.assertEqual(meta["snapshot"].request.user_text, prefix)
        self.assertNotIn("NOT SENT", str(meta))
        self.assertTrue(app._last_proofread)
        app._record_history(job, meta, "Partial.", False)
        self.assertEqual(app._add_history.call_args.args[0], prefix)
        self.assertEqual(app._add_history.call_args.kwargs["original_length"], len(text))
        self.assertEqual(win._text(), text)

    def test_dirty_focus_close_cancel_reselect_and_replace(self):
        app = self.app
        win = self._draft()
        self._edit(win, "Edited.")
        win._editor.event_generate("<FocusOut>")
        win.update()
        self.confirm.assert_not_called()
        self._key(win._editor, "<Escape>")
        win._close_btn.invoke()
        win._reselect.invoke()
        self.assertEqual(self.confirm.call_count, 3)
        self.grab.assert_not_called()
        self.confirm.return_value = True
        win._reselect.invoke()
        self.assertEqual(win.state(), "withdrawn")
        self._key(app._ocr_overlay, "<Escape>")
        self.assertEqual(win._text(), "Edited.")
        self.assertTrue(win.winfo_viewable())
        win._reselect.invoke()
        self.ocr.return_value = "Fresh OCR."
        app._ocr_overlay._ocr_accept_selection(10, 10, 70, 80)
        app.root.update()
        self.assertEqual(app._ocr_review_win._text(), "Fresh OCR.")
        self.assertEqual(app._ocr_review_win._image.size, (60, 70))
        self.assertIsNone(win._image)
        self.assertIsNone(win._preview_photo)
        win._send("stale")
        self.assertFalse(self.requests)
        self._key(app._ocr_review_win, "<Escape>")
        self.assertIsNone(app._ocr_review_win)

    def test_unavailable_empty_and_failed_never_fall_back_or_retry(self):
        self.ocr.side_effect = [cc_ocr.OcrUnavailable, cc_ocr.OcrLanguageMissing,
                                "", RuntimeError("synthetic")]
        for key in ("unavailable", "no_language", "no_text", "failed"):
            win = self._draft()
            self.assertEqual(win._message["text"], i18n.get("extract." + key))
            self.assertFalse(hasattr(win, "_editor"))
            win._reselect.invoke()
            self._key(self.app._ocr_overlay, "<Escape>")
            self.assertIs(self.app._ocr_review_win, win)
            win.destroy()
        self.assertEqual(self.ocr.call_count, 4)
        self.assertFalse(self.requests)
        self.app._capture_and_translate.assert_not_called()
        self.app._add_history.assert_not_called()
        self.clipboard.assert_not_called()

    def test_failed_capture_never_reuses_old_pixels_or_sends_an_image(self):
        self.grab.return_value = None
        self.app._capture_and_extract(-200, 10, 600, 250)
        self.grab.assert_called_once_with(-200, 10, 600, 250)
        win = self.app._ocr_review_win
        self.assertEqual(win._message["text"], i18n.get("extract.capture_failed"))
        self.ocr.assert_not_called()
        self.app._capture_and_translate.assert_not_called()
        self.assertFalse(self.requests)

    def test_escaped_pending_worker_cannot_write_into_new_edited_draft(self):
        with mock.patch.object(threading, "Thread") as thread:
            old = self._draft()
            info = thread.call_args.kwargs
            timers = set(old._window_jobs)
            self._key(old, "<Escape>")
        self.assertTrue(timers.isdisjoint(self.app.root.tk.call("after", "info")))
        new = self._draft()
        self._edit(new, "New edit.")
        self.ocr.return_value = "Late OCR."
        info["target"](*info["args"])
        old._poll()
        self.assertIs(self.app._ocr_review_win, new)
        self.assertEqual(new._text(), "New edit.")
        self.assertFalse(self.requests)

    def test_fallback_delayed_capture_invalidated_by_new_selector(self):
        app = self.app
        app.cfg[self.tr.CFG.UI_V2] = False
        app._extract_from_menu()
        with mock.patch.object(app.root, "after") as after:
            app._ocr_overlay._ocr_accept_selection(120, 60, 720, 310)
        delay, stale = after.call_args.args
        self.assertEqual(delay, 120)
        app._extract_from_menu()
        stale()
        self.grab.assert_not_called()
        self.grab.return_value = self.crop
        self.affinity.return_value = False
        with mock.patch.object(app.root, "after") as after:
            app._ocr_overlay._ocr_accept_selection(120, 60, 720, 310)
        after.call_args.args[1]()
        stale()
        self.grab.assert_called_once_with(-200, 10, 600, 250)
        self.ocr.assert_called_once_with(self.crop)
        self.assertEqual(app._ocr_review_win._text(), self.original)
        self.assertIsNone(app._ocr_review_win._image)

    def test_narrow_themed_editor_thumbnail_and_keyboard(self):
        app = self.app
        old_scale = app.root.tk.call("tk", "scaling")
        self.addCleanup(app.root.tk.call, "tk", "scaling", old_scale)
        app._scaled_centered_box = lambda *args: (600, 560, -180, 30)
        for lang, theme, scale in (("en_US", "light", 2.0), ("zh_CN", "dark", 1.5)):
            i18n.set_language(lang)
            app.cfg[self.tr.CFG.THEME] = theme
            app.theme = self.tr.resolve_theme(app.cfg)
            app.root.tk.call("tk", "scaling", scale * 96 / 72)
            win = self._draft()
            self.assertEqual(win.title(), i18n.get("extract.title"))
            self.assertEqual(win._editor["fg"], app._v2_window_theme()["fg"])
            thumbnail = win._preview_photo.width()
            self.assertLess(thumbnail, self.crop.width)
            win._expand.invoke()
            win.update()
            self.assertGreaterEqual(win._preview_photo.width(), self.crop.width)
            self.assertGreater(win._editor.winfo_height(), 20)
            for button in (win._translate, win._copy, win._reselect, win._restore, win._expand):
                self.assertTrue(button.winfo_ismapped())
                self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                     win.winfo_rootx() + win.winfo_width())
            win._expand.invoke()
            win.update()
            self.assertEqual(win._preview_photo.width(), thumbnail)
            self._key(win._editor, "<Tab>")
            self.assertIsNot(win.focus_get(), win._editor)
            self.assertEqual(win._text(), self.original)
            win.destroy()
