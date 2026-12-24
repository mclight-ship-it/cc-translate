"""Integration tests for the Phase 1 v2 result-popup skin (cc_app_popup + cc_ui_v2).

These build the REAL result popup on the hidden test desktop (see tests/_headless
via test_full's shared root) with the UI_V2 flag ON, and assert:
  * the flag gates correctly (OFF -> byte-for-byte legacy, no v2 attributes),
  * the v2 shell wires up the GradientBackground and paints a face photo,
  * the header shows the gradient title + app-mark tile images,
  * the shared geometry/streaming engine still runs (popup grows downward as it
  streams), and v2 no longer inflates the window with a wide glow margin
  (the frame is now a thin baked brand hairline).

The class is skipped when Pillow (the v2 renderer) or Tk is unavailable, since
the v2 skin degrades to legacy in exactly that case.
"""
import ctypes
from ctypes import wintypes
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

from tests._tr import tr
import tests.test_full as tf  # reuse its shared-root + headless-app helpers
import cc_app_ocr
import cc_app_popup
import cc_app_settings
from cc_rich import encode_more_senses, encode_source_details
from cc_rich import encode_pronunciation
from cc_providers.base import ProviderResult

try:
    import cc_ui_v2 as ccv2
    _V2_OK = ccv2.ui_v2_available()
except Exception:
    ccv2 = None
    _V2_OK = False


class TestSourceCardPosition(unittest.TestCase):
    def test_card_stays_on_negative_coordinate_secondary_monitor(self):
        position = cc_app_popup._source_card_position(
            (-1500, 400, 120, 20),
            (320, 240),
            (-1920, 0, 0, 1040),
        )
        self.assertEqual(position, (-1500, 426))

    def test_card_flips_above_anchor_near_monitor_bottom(self):
        position = cc_app_popup._source_card_position(
            (2100, 980, 120, 24),
            (320, 240),
            (1920, 0, 3840, 1040),
        )
        self.assertEqual(position, (2100, 734))


@unittest.skipUnless(os.name == "nt" and _V2_OK, "Windows Tk and Pillow required")
class TestWindowsTaskbarIcon(unittest.TestCase):
    def setUp(self):
        self.app = tf._make_headless_app()

    def _assert_smile(self, win, pixels, *, inherited=False):
        """Compare the actual Windows bitmap, not just the size of its handle."""
        from PIL import Image

        class IconInfo(ctypes.Structure):
            _fields_ = [("icon", wintypes.BOOL), ("x", wintypes.DWORD),
                        ("y", wintypes.DWORD), ("mask", wintypes.HBITMAP),
                        ("color", wintypes.HBITMAP)]

        user = ctypes.WinDLL("user32")
        gdi = ctypes.WinDLL("gdi32")
        hwnd = wintypes.HWND(tr.win32util.get_toplevel_hwnd(win.winfo_id()))
        if inherited:
            get_class_icon = getattr(user, "GetClassLongPtrW", user.GetClassLongW)
            get_class_icon.restype = wintypes.HICON
            handle = get_class_icon(hwnd, -14)  # GCLP_HICON
        else:
            user.SendMessageW.restype = wintypes.HICON
            handle = user.SendMessageW(hwnd, 0x007F, 1, 0)  # WM_GETICON, ICON_BIG
        info = IconInfo()
        self.assertTrue(user.GetIconInfo(wintypes.HICON(handle), ctypes.byref(info)))
        try:
            color = wintypes.HBITMAP(info.color)
            count = gdi.GetBitmapBits(color, 0, None)
            self.assertEqual(count, pixels * pixels * 4)
            data = ctypes.create_string_buffer(count)
            self.assertEqual(gdi.GetBitmapBits(color, count, data), count)
        finally:
            # GetIconInfo copies these bitmaps. The icon itself belongs to Tk.
            for bitmap in (info.color, info.mask):
                if bitmap:
                    gdi.DeleteObject(wintypes.HBITMAP(bitmap))
        with Image.open(os.path.join(tr.APP_DIR, "assets", "icon-dark.png")) as src:
            expected = src.convert("RGBA").resize((pixels, pixels), Image.Resampling.LANCZOS)
        self.assertTrue(data.raw == expected.tobytes("raw", "BGRA"),
                        f"expected full-resolution {pixels}px CC smile")

    def test_result_exposes_native_smile_not_upscaled_first_ico_frame(self):
        win = self.app._make_popup("Sample translation")
        self.addCleanup(win.destroy)
        win.update()
        user = ctypes.WinDLL("user32")
        dpi = user.GetDpiForWindow(wintypes.HWND(win.winfo_id()))
        self._assert_smile(win, user.GetSystemMetricsForDpi(11, dpi))

    def test_default_icon_and_dpi_changes_reuse_original_artwork(self):
        app = self.app
        with mock.patch.object(tr.win32util, "window_icon_size", return_value=48) as size:
            app._apply_taskbar_identity(app.root)
            child = tk.Toplevel(app.root)
            self.addCleanup(child.destroy)
            child.update()
            self._assert_smile(child, 48, inherited=True)
            app._apply_taskbar_identity(child, "Sample")
            with mock.patch.object(child, "iconphoto", wraps=child.iconphoto) as apply:
                for px in (32, 40, 48, 56, 64, 48):
                    size.return_value = px
                    child.event_generate("<Configure>")
                    child.update()
                    self._assert_smile(child, px)
                self.assertEqual(apply.call_count, 6)
                self.assertIs(apply.call_args_list[2].args[1], apply.call_args.args[1])
                self.assertEqual(child.title(), "Sample")


@unittest.skipUnless(_V2_OK, "cc_ui_v2 renderer (Pillow) unavailable")
class TestV2ResultPopup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            tf._get_shared_root()
        except Exception as e:
            raise unittest.SkipTest(f"Tk not available: {e}")

    def _app(self, v2=True, layout="dynamic"):
        app = tf._make_headless_app()
        app.cfg[tr.CFG.UI_V2] = bool(v2)
        app.cfg[tr.CFG.POPUP_LAYOUT] = layout
        self.addCleanup(lambda: self._destroy(app))
        return app

    def _destroy(self, app):
        win = getattr(app, "popup", None) or getattr(self, "_win", None)
        for w in (win,):
            try:
                if w is not None and tr.tk.Toplevel.winfo_exists(w):
                    w.destroy()
            except Exception:
                pass

    def _kill_later(self, win):
        self._win = win
        self.addCleanup(lambda: self._safe(win))

    @staticmethod
    def _safe(win):
        try:
            if tr.tk.Toplevel.winfo_exists(win):
                win.destroy()
        except Exception:
            pass

    @staticmethod
    def _source_button(win):
        return next(
            badge for badge in win._text._rich_badges
            if isinstance(badge, tk.Button)
            and badge.cget("text")
            == tr.i18n.get("result.sources_and_licenses")
        )

    @staticmethod
    def _press_button(button):
        # Deliver native Map events before injecting synchronous pointer input.
        button.update()
        x = max(1, button.winfo_width() // 2)
        y = max(1, button.winfo_height() // 2)
        button.event_generate("<Enter>", x=x, y=y)
        button.event_generate("<ButtonPress-1>", x=x, y=y)
        button.update()
        return x, y

    @staticmethod
    def _release_button(button, x, y):
        button.event_generate("<ButtonRelease-1>", x=x, y=y)
        button.update()

    # -- gating -------------------------------------------------------------
    def test_flag_off_is_legacy(self):
        app = self._app(v2=False)
        self.assertFalse(app._v2_popup_on())
        self.assertEqual(app._v2_margin(), 0)
        win = app._make_popup("hello world")
        app.popup = win
        self._kill_later(win)
        self.assertFalse(getattr(win, "_v2", False),
                         "flag off must build the legacy popup")
        self.assertFalse(hasattr(win, "_v2_gb"),
                         "legacy popup must not create a GradientBackground")

    def test_flag_on_activates_v2(self):
        app = self._app(v2=True)
        self.assertTrue(app._v2_popup_on())
        # v2 no longer reserves a wide glow-halo margin — the frame is a thin
        # brand hairline baked at the perimeter, so no extra window inset.
        self.assertEqual(app._v2_margin(), 0)

    # -- shell --------------------------------------------------------------
    def test_v2_shell_paints_gradient_face(self):
        app = self._app(v2=True)
        win = app._make_popup("你好，世界")
        app.popup = win
        self._kill_later(win)
        self.assertTrue(getattr(win, "_v2", False))
        self.assertIsInstance(getattr(win, "_v2_gb", None),
                              ccv2.GradientBackground)
        # Rounded colour-key card is still used (the "black corners" guard).
        self.assertTrue(hasattr(win, "_round_redraw"))
        self.assertEqual(
            str(win.wm_attributes("-transparentcolor")).lower(),
            tr.ROUND_KEY_COLOR.lower())
        # Force a redraw at the real size and confirm a face photo was baked.
        win.update_idletasks()
        win._round_redraw()
        face = getattr(win, "_v2_face", None)
        self.assertIsNotNone(face, "v2 shell should paint a gradient face image")
        self.assertGreater(face.width(), 0)
        self.assertGreater(face.height(), 0)

    def test_v2_header_keeps_native_title_name_with_brand_gradient_and_logo(self):
        app = self._app(v2=True)
        title = tr.i18n.get("result.auto")
        win = app._make_popup("译文", title=title)
        app.popup = win
        self._kill_later(win)
        bar = getattr(win, "_btn_bar", None)
        self.assertIsNotNone(bar)
        image_labels = [c for c in bar.winfo_children()
                        if isinstance(c, tk.Label) and c.cget("image")]
        self.assertEqual(len(image_labels), 2)
        self.assertIn(win._header_title, image_labels)
        self.assertEqual(win._header_title.cget("text"), title)
        self.assertEqual(win._header_title.cget("fg"), app._v2_tk_colors()["accent"])
        self.assertEqual(win._text.cget("fg"), app.theme["fg"])

    def test_gradient_title_falls_back_to_its_readable_text(self):
        app = self._app(v2=True)
        with mock.patch.object(ccv2, "gradient_text", return_value=None):
            win = app._make_popup("Text", title="Auto translate")
        self._kill_later(win)
        self.assertEqual(win._header_title.cget("text"), "Auto translate")
        self.assertFalse(win._header_title.cget("image"))
        self.assertEqual(win._header_title.cget("fg"), app._v2_tk_colors()["accent"])

    def test_local_dictionary_word_has_inline_lightning_badge(self):
        app = self._app(v2=True)
        win = app._make_popup("## 本地释义 [[cc-instant]]")
        app.popup = win
        self._kill_later(win)
        holders = getattr(win._text, "_rich_badges", ())
        self.assertEqual(len(holders), 1)
        badge = holders[0]._badge_icon
        self.assertTrue(badge.cget("image"))
        self.assertEqual(badge.winfo_reqwidth(), badge.winfo_reqheight())
        self.assertGreater(holders[0].winfo_reqwidth(), badge.winfo_reqwidth())
        self.assertEqual(win._text.get("1.0", "end-1c"), "本地释义")

    def test_regular_result_has_no_inline_lightning_badge(self):
        app = self._app(v2=True)
        win = app._make_popup("AI 结果")
        app.popup = win
        self._kill_later(win)
        self.assertEqual(getattr(win._text, "_rich_badges", ()), [])

    def test_dictionary_pronunciation_is_colored_upright_text(self):
        app = self._app(v2=True)
        win = app._make_popup(encode_pronunciation("Zhōng guó"))
        app.popup = win
        self._kill_later(win)
        font = tkfont.Font(
            root=win,
            font=win._text.tag_cget("rich_pronunciation", "font"))
        self.assertEqual(font.actual("slant"), "roman")
        self.assertEqual(
            win._text.tag_cget("rich_pronunciation", "foreground"),
            app._v2_window_theme()["popup_hint"])

    def test_dictionary_bullets_are_neutral_normal_weight(self):
        app = self._app(v2=True)
        win = app._make_popup("- definition")
        app.popup = win
        self._kill_later(win)
        font = tkfont.Font(
            root=win, font=win._text.tag_cget("rich_bullet", "font"))
        self.assertEqual(font.actual("weight"), "normal")
        self.assertEqual(
            win._text.tag_cget("rich_bullet", "foreground"),
            app.theme["fg"])

    def test_dictionary_sources_are_collapsed_but_preserved_for_copy(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        win = app._make_popup(encode_source_details(details))
        app.popup = win
        self._kill_later(win)
        button = win._text._rich_badges[0]
        self.assertIn("Fixture source 1", win._text._source_copy_text)
        app._copy_text_content = mock.Mock(return_value=True)
        app._copy_result()
        copied = app._copy_text_content.call_args.args[0]
        self.assertIn("Sources / 来源: Fixture source 1", copied)
        app._show_dictionary_sources_menu(button, details)
        card = button._sources_card
        labels = [label.cget("text") for label in card._source_labels]
        self.assertIn(tr.i18n.get("result.sources_title"), labels)
        self.assertNotIn("result.sources_title", labels)
        self.assertIn("Fixture source 1", labels)
        self.assertIn("Test license", labels)
        self.assertEqual(
            card._notices_button.cget("text"),
            tr.i18n.get("about.third_party_notices"))
        self.assertGreaterEqual(card.winfo_width(), 440)
        self.assertTrue(all(
            int(label.cget("wraplength")) == card._source_content_width
            for label in card._source_labels))
        card.destroy()

    def test_dictionary_sources_open_from_first_interactive_frame(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        win = app._make_popup(
            "## word [[cc-instant]]\n- meaning\n\n"
            + encode_source_details(details))
        app.popup = win
        self._kill_later(win)
        button = self._source_button(win)

        x, y = self._press_button(button)
        self._release_button(button, x, y)

        card = getattr(button, "_sources_card", None)
        self.assertIsNotNone(card)
        self.assertTrue(card.winfo_exists())
        self.assertIn(
            "Fixture source 1",
            [label.cget("text") for label in card._source_labels],
        )
        card.destroy()

    def test_dictionary_source_click_survives_async_rebuild(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        base = (
            "## word [[cc-instant]]\n- meaning\n\n"
            + encode_source_details(details)
        )
        win = app._make_popup(base)
        app.popup = win
        self._kill_later(win)
        button = self._source_button(win)
        x, y = self._press_button(button)

        app._set_popup_text(
            base + "\n\n*"
            + tr.i18n.get("result.ai_supplement_loading") + "*",
            resize=True,
            append=True,
        )

        self.assertIs(self._source_button(win), button)
        self._release_button(button, x, y)
        card = getattr(button, "_sources_card", None)
        self.assertIsNotNone(card)
        self.assertTrue(card.winfo_exists())
        card.destroy()

    def test_open_dictionary_sources_stay_open_during_async_rebuild(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        base = (
            "## word [[cc-instant]]\n- meaning\n\n"
            + encode_source_details(details)
        )
        win = app._make_popup(base)
        app.popup = win
        self._kill_later(win)
        button = self._source_button(win)
        x, y = self._press_button(button)
        self._release_button(button, x, y)
        card = button._sources_card

        app._set_popup_text(
            base + "\n\n*"
            + tr.i18n.get("result.ai_supplement_loading") + "*",
            resize=True,
            append=True,
        )

        self.assertIs(self._source_button(win), button)
        self.assertTrue(card.winfo_exists())
        card.destroy()

    def test_dictionary_source_control_survives_result_lifecycle(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        sources = encode_source_details(details)
        expanded = "## word [[cc-instant]]\n- first\n- second\n\n" + sources
        states = (
            ("initial", "## word [[cc-instant]]\n- first\n\n" + sources, True),
            (
                "pending",
                "## word [[cc-instant]]\n- first\n\n" + sources
                + "\n\n*"
                + tr.i18n.get("result.ai_supplement_loading") + "*",
                True,
            ),
            (
                "streaming redraw",
                "## word [[cc-instant]]\n- first\n\n" + sources
                + "\n\n*"
                + tr.i18n.get("result.ai_supplement_loading") + " 1*",
                False,
            ),
            (
                "completed",
                "## word [[cc-instant]]\n- first\n\n" + sources
                + tr.i18n.get("result.section_divider").format(
                    label=tr.i18n.get("result.ai_supplement"))
                + "Extra detail",
                True,
            ),
            (
                "collapsed",
                "## word [[cc-instant]]\n- first\n\n"
                + encode_more_senses(1, expanded) + "\n\n" + sources,
                True,
            ),
            ("expanded", expanded, True),
        )
        win = app._make_popup(states[0][1])
        app.popup = win
        self._kill_later(win)
        original = self._source_button(win)

        for name, state, resize in states[1:]:
            with self.subTest(state=name):
                app._set_popup_text(state, resize=resize, append=True)
                self.assertIs(self._source_button(win), original)

        win.geometry(
            f"{win.winfo_width()}x{win.winfo_height()}"
            f"+{win.winfo_x() + 20}+{win.winfo_y() + 20}")
        win.focus_force()
        win._round_redraw()
        win.update()
        x, y = self._press_button(original)
        self._release_button(original, x, y)
        card = getattr(original, "_sources_card", None)
        self.assertIsNotNone(card)
        self.assertTrue(card.winfo_exists())
        card.destroy()

    def test_result_without_source_marker_has_no_source_control(self):
        app = self._app(v2=True)
        win = app._make_popup("AI dictionary result")
        app.popup = win
        self._kill_later(win)
        self.assertFalse(any(
            isinstance(badge, tk.Button)
            and badge.cget("text")
            == tr.i18n.get("result.sources_and_licenses")
            for badge in win._text._rich_badges
        ))

    def test_removing_sources_removes_control_and_open_card(self):
        app = self._app(v2=True)
        details = [{
            "id": "fixture", "label": "Fixture source", "version": "1",
            "license": "Test license",
        }]
        win = app._make_popup(encode_source_details(details))
        app.popup = win
        self._kill_later(win)
        button = self._source_button(win)
        x, y = self._press_button(button)
        self._release_button(button, x, y)
        card = button._sources_card

        app._set_popup_text("AI dictionary result", resize=True, append=True)

        self.assertFalse(button.winfo_exists())
        self.assertFalse(card.winfo_exists())
        self.assertEqual(win._text._rich_badges, [])

    def test_dictionary_source_names_and_licenses_wrap_inside_card(self):
        app = self._app(v2=True)
        owner = tk.Toplevel(app.root)
        button = tk.Button(owner, text="Sources")
        button.pack()
        owner.update_idletasks()
        self._kill_later(owner)
        details = [{
            "id": "fixture",
            "label": (
                "Chinese Open Wordnet / Open Multilingual Wordnet "
                "alignment supplement"),
            "version": "2.0",
            "license": (
                "A deliberately long license description that must wrap "
                "inside the source card instead of being clipped."),
        }]

        app._show_dictionary_sources_menu(button, details)
        card = button._sources_card
        card.update_idletasks()
        content_width = card._source_content_width
        detail_labels = [
            label for label in card._source_labels
            if label.cget("text") != tr.i18n.get("result.sources_title")
        ]
        self.assertTrue(detail_labels)
        self.assertTrue(all(
            int(label.cget("wraplength")) == content_width
            for label in detail_labels))
        self.assertTrue(all(
            label.winfo_reqwidth() <= content_width
            for label in detail_labels))
        card.destroy()

    def test_more_senses_is_an_embedded_control(self):
        app = self._app(v2=True)
        app._expand_local_dictionary_senses = mock.Mock()
        win = app._make_popup(encode_more_senses(4, "expanded result"))
        app.popup = win
        self._kill_later(win)
        button = win._text._rich_badges[0]
        self.assertIn("4", button.cget("text"))
        button.invoke()
        app._expand_local_dictionary_senses.assert_called_once_with(
            "expanded result")

    def test_copy_includes_senses_hidden_by_collapsed_view(self):
        app = self._app(v2=True)
        expanded = "## word [[cc-instant]]\n- visible\n- hidden"
        win = app._make_popup(
            "## word [[cc-instant]]\n- visible\n"
            + encode_more_senses(1, expanded))
        app.popup = win
        self._kill_later(win)
        app._copy_text_content = mock.Mock(return_value=True)

        app._copy_result()

        copied = app._copy_text_content.call_args.args[0]
        self.assertIn("visible", copied)
        self.assertIn("hidden", copied)
        self.assertNotIn("[[cc-", copied)

    def test_error_popup_keeps_plain_title(self):
        # Error popups must stay plain text (never gradient) so a raw error
        # string is legible and never mis-rendered.
        app = self._app(v2=True)
        win = app._make_popup("boom", is_error=True, title="Error")
        app.popup = win
        self._kill_later(win)
        bar = getattr(win, "_btn_bar", None)
        text_titles = [c for c in bar.winfo_children()
                       if isinstance(c, tk.Label) and c.cget("text")]
        self.assertTrue(any("Error" in c.cget("text") for c in text_titles),
                        "error popup title should remain plain text")
        self.assertFalse(win._header_title.cget("image"))
        self.assertEqual(win._header_title.cget("fg"), app._v2_window_theme()["status_err"])

    # -- geometry / streaming ----------------------------------------------
    def test_v2_does_not_inflate_window_vs_legacy(self):
        # Same message: the v2 popup must NOT be substantially wider than legacy
        # any more — the old wide glow margin (~2x the halo inset) is gone, the
        # frame is now a thin baked hairline that adds no window width.
        # Isolate shell padding from the two skins' different toolbar widths.
        msg = "This result is wider than either toolbar."
        legacy = self._app(v2=False)
        lw = legacy._make_popup(msg)
        legacy.popup = lw
        self.addCleanup(lambda: self._safe(lw))
        lw.update_idletasks(); lw.update()
        legacy_w = lw.winfo_width()

        v2app = self._app(v2=True)
        vw = v2app._make_popup(msg)
        v2app.popup = vw
        self._kill_later(vw)
        vw.update_idletasks(); vw.update()
        v2_w = vw.winfo_width()

        # Allow a small delta for the gradient-title image vs plain-text title
        # metrics, plus the intentional bigger v2 corner radius (the content card
        # is inset by the radius on each side, so a larger radius legitimately
        # widens the window a little) — but nothing like the old ~2x halo margin.
        radius_delta = 2 * (tr.V2_CORNER_RADIUS - tr.POPUP_CORNER_RADIUS)
        self.assertLessEqual(
            v2_w, legacy_w + 12 + radius_delta,
            "v2 popup should no longer be widened by a glow-halo margin")

    def test_v2_streaming_grows_downward(self):
        app = self._app(v2=True)
        app._ss = tr.StreamSession()
        win = app._make_popup("摘要", anchor=(300, 300), reveal=False)
        app.popup = win
        self._kill_later(win)

        app._set_popup_text("## 摘要\n第一段内容", stream_grow=True)
        win.update_idletasks(); win.update()
        self.assertTrue(app._ss.placed)
        h0 = win.winfo_height()

        big = "## 摘要\n" + "\n".join("这是第%d行流式内容" % i
                                     for i in range(1, 30))
        app._set_popup_text(big, stream_grow=True)
        win.update_idletasks(); win.update()
        h1 = win.winfo_height()

        self.assertGreater(h1, h0,
                           "v2 streaming popup should grow downward with content")
        # The v2 shell repainted at the grown size without error.
        self.assertIsNotNone(getattr(win, "_v2_face", None))

    def test_v2_redraw_uses_target_size_when_canvas_is_stale(self):
        # Regression: after a programmatic geometry() grow, Tk leaves
        # canvas.winfo_width/height reporting the OLD size until a full
        # update() runs. A manual redraw at that moment must paint the
        # gradient face at the INTENDED size (win._v2_size), otherwise the
        # grown edge shows a transparent colour-key strip ("black halo") and
        # the content card is too short (last streamed line clipped).
        app = self._app(v2=True)
        app._ss = tr.StreamSession()
        win = app._make_popup("摘要", anchor=(300, 300), reveal=False)
        app.popup = win
        self._kill_later(win)

        big = "## 摘要\n" + "\n".join("这是第%d行流式内容" % i
                                     for i in range(1, 40))
        # stream_grow deliberately avoids a settling update() per frame, so the
        # canvas size is stale right after this call -- exactly the bad frame.
        app._set_popup_text(big, stream_grow=True)

        target = getattr(win, "_v2_size", None)
        self.assertIsNotNone(target, "resize sites must record win._v2_size")
        cv = win._round_canvas
        # Prove the canvas really is stale (smaller than target) at this point.
        self.assertLess(cv.winfo_height(), target[1],
                        "precondition: canvas height should lag the grow")
        # Manual redraw (event=None path) -- must consume _v2_size, not winfo.
        win._round_redraw()
        face = getattr(win, "_v2_face", None)
        self.assertIsNotNone(face)
        self.assertEqual((face.width(), face.height()), tuple(target),
                         "v2 face must be painted at the target size, not the "
                         "stale canvas size")

    # -- quick-input (Phase 2) ---------------------------------------------
    def test_v2_quick_input_uses_v2_skin(self):
        app = self._app(v2=True)
        app._open_quick_input()
        win = app.quick_input_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertTrue(getattr(win, "_v2", False),
                        "quick-input should build the v2 skin when the flag is on")
        btn = getattr(win, "_quick_input_submit_btn", None)
        self.assertIsNotNone(btn)
        self.assertTrue(str(btn.cget("image")))
        self.assertEqual(btn.cget("text"), tr.i18n.get("quick_input.translate"))
        self.assertEqual(str(btn.cget("takefocus")), "1")
        self.assertEqual(
            win._quick_input_hint.cget("text"),
            tr.i18n.get("quick_input.hint"))
        self.assertIn("Enter", win._quick_input_hint.cget("text"))

    def test_v2_quick_input_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._open_quick_input()
        win = app.quick_input_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertFalse(getattr(win, "_v2", False),
                         "flag off must build the legacy quick-input window")
        # Legacy Translate button is a plain text pill (no image).
        btn = getattr(win, "_quick_input_submit_btn", None)
        self.assertIsNotNone(btn)
        self.assertTrue(str(btn.cget("text")),
                        "legacy quick-input Translate button is a text pill")

    # -- concept polish (glow logo / chip buttons / no divider / 1-line) ----
    def test_v2_header_buttons_are_image_chips(self):
        # The result popup's top-right Copy/pin/close become modern baked chip
        # buttons (image-based), not plain text pills.
        app = self._app(v2=True)
        win = app._make_popup("译文")
        app.popup = win
        self._kill_later(win)
        bar = getattr(win, "_btn_bar", None)
        chips = [c for c in bar.winfo_children()
                 if isinstance(c, tk.Button) and str(c.cget("image"))]
        self.assertGreaterEqual(
            len(chips), 3, "Copy/pin/close should be image chip buttons")

    def test_v2_header_has_no_divider(self):
        # The concept has no hairline between the title row and the body: the
        # header frame should hold only the bar (no extra 1px separator frame).
        app = self._app(v2=True)
        win = app._make_popup("译文")
        app.popup = win
        self._kill_later(win)
        header = getattr(win, "_bar", None)
        frames = [c for c in header.winfo_children()
                  if isinstance(c, tk.Frame)]
        self.assertEqual(len(frames), 1,
                         "v2 header must not add a divider frame")

    def test_v2_copy_feedback_swaps_chip(self):
        # Copy feedback must still work with the image chip (re-bakes the label
        # into a new chip image instead of setting button text).
        app = self._app(v2=True)
        win = app._make_popup("hello")
        app.popup = win
        self._kill_later(win)
        self.assertTrue(hasattr(win, "_copy_set"))
        self.assertEqual(
            win._copy_btn.cget("text"), tr.i18n.get("result.copy"))
        before = str(win._copy_btn.cget("image"))
        with unittest.mock.patch.object(
                app, "_copy_text_content", return_value=True) as copy_text:
            app._copy_result()
        self.assertEqual(
            win._copy_btn.cget("text"), tr.i18n.get("result.copied"))
        copy_text.assert_called_once_with("hello")
        after = str(win._copy_btn.cget("image"))
        self.assertNotEqual(before, after,
                            "copy feedback should swap the chip image")

    def test_v2_follow_up_shows_processing_in_action_chip(self):
        app = self._app(v2=True)
        app._last_input = "a complete source sentence"
        app._last_class = "text"
        win = app._make_popup("translated sentence")
        app.popup = win
        self._kill_later(win)
        app._maybe_add_result_actions_button(win)
        btn = win._actions_btn
        before = str(btn.cget("image"))
        original_command = str(btn.cget("command"))

        app._set_result_actions_busy(win, True)

        self.assertEqual(
            btn.cget("text"), tr.i18n.get("result.processing"))
        self.assertEqual(str(btn.cget("state")), "normal")
        self.assertFalse(btn._chip_enabled)
        self.assertEqual(str(btn.cget("command")), original_command)
        self.assertNotEqual(
            before, str(btn.cget("image")),
            "processing feedback should be baked into a new action-chip image")

        app._set_result_actions_busy(win, False)
        self.assertEqual(btn.cget("text"), tr.i18n.get("result.actions"))
        self.assertEqual(str(btn.cget("state")), "normal")
        self.assertTrue(btn._chip_enabled)

    def test_v2_quick_input_starts_one_line_and_grows_with_a_draft(self):
        app = self._app(v2=True)
        app._open_quick_input()
        win = app.quick_input_win
        self._kill_later(win)
        ed = getattr(win, "_quick_input_text", None)
        self.assertIsNotNone(ed)
        self.assertEqual(str(ed.cget("wrap")), "word")
        self.assertEqual(int(ed.cget("height")), 1)
        self.assertTrue(ed.bind("<Return>"),
                        "single-line field should submit on Enter")

        def _walk(w):
            for c in w.winfo_children():
                yield c
                yield from _walk(c)
        scrolls = [c for c in _walk(win)
                   if isinstance(c, tr.ttk.Scrollbar)]
        self.assertEqual(len(scrolls), 0,
                         "v2 single-line quick-input must have no scrollbar")
        win.update()
        before = win.winfo_height()
        ed.focus_force()
        ed.insert("1.0", "First line.")
        ed.event_generate("<Shift-Return>")
        ed.insert("insert", "Second line.")
        win.update()
        self.assertEqual(ed.get("1.0", "end-1c"), "First line.\nSecond line.")
        self.assertGreater(win.winfo_height(), before)
        ed.insert("end", "\nAnother line" * 80)
        win.update()
        self.assertLess(win.winfo_height(), before * 3)
        ed.delete("1.0", "end")
        win.update()
        self.assertEqual(win.winfo_height(), before)
        win.destroy()
        app._open_quick_input()
        self._kill_later(app.quick_input_win)
        self.assertEqual(app.quick_input_win._quick_input_hint.cget("text"),
                         tr.i18n.get("quick_input.hint_short"))

    def test_v2_quick_input_enter_submits(self):
        app = self._app(v2=True)
        app._show_loading = unittest.mock.Mock()
        app._open_quick_input()
        win = app.quick_input_win
        self._kill_later(win)
        editor = win._quick_input_text
        editor.insert("1.0", "translate this")
        win.update()
        editor.focus_force()

        editor.event_generate("<KeyPress-Return>")
        win.update()

        app._show_loading.assert_called_once_with("translate this")


    # -- history window v2 skin --------------------------------------------
    def test_v2_history_uses_v2_skin(self):
        app = self._app(v2=True)
        app._open_history()
        win = app.history_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertTrue(getattr(win, "_v2", False),
                        "history window should build the v2 skin when the flag "
                        "is on")
        # Fixed-size card: its whole ring drags rather than resizing.
        self.assertFalse(getattr(win, "_v2_resizable", True),
                         "v2 history card is a fixed-size (ring-drag) window")

        def _walk(w):
            for c in w.winfo_children():
                yield c
                yield from _walk(c)
        image_btns = [c for c in _walk(win)
                      if isinstance(c, tk.Button) and str(c.cget("image"))]
        self.assertGreaterEqual(
            len(image_btns), 1,
            "v2 history chrome uses baked image buttons (soft pills / ghost "
            "close)")

    def test_v2_history_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._open_history()
        win = app.history_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertFalse(getattr(win, "_v2", False),
                         "flag off must build the legacy history window")

    def test_v2_history_uses_card_list_not_listbox(self):
        # The roomy POC redesign draws entries as canvas cards, so the v2 body
        # must NOT contain a tk.Listbox — while the legacy body still does.
        def _walk(w):
            for c in w.winfo_children():
                yield c
                yield from _walk(c)

        app = self._app(v2=True)
        app._open_history()
        win = app.history_win
        self._kill_later(win)
        listboxes = [c for c in _walk(win) if isinstance(c, tk.Listbox)]
        self.assertEqual(
            listboxes, [],
            "v2 history should use the canvas card list, not a Listbox")

        app2 = self._app(v2=False)
        app2._open_history()
        win2 = app2.history_win
        self._kill_later(win2)
        legacy_listboxes = [c for c in _walk(win2) if isinstance(c, tk.Listbox)]
        self.assertGreaterEqual(
            len(legacy_listboxes), 1,
            "legacy history should still use a Listbox")

    def test_v2_history_collapses_secondary_actions(self):
        app = self._app(v2=True)
        app._open_history()
        win = app.history_win
        self._kill_later(win)

        def _walk(w):
            for child in w.winfo_children():
                yield child
                yield from _walk(child)

        button_texts = {
            child.cget("text")
            for child in _walk(win)
            if isinstance(child, tk.Button)
        }
        self.assertIn(tr.i18n.get("history.copy_result"), button_texts)
        self.assertIn(tr.i18n.get("history.more"), button_texts)
        self.assertNotIn(tr.i18n.get("history.copy_bilingual"), button_texts)
        self.assertNotIn(tr.i18n.get("history.rerun"), button_texts)
        self.assertNotIn(tr.i18n.get("history.clear"), button_texts)

    def test_v2_settings_uses_v2_skin(self):
        app = self._app(v2=True)
        app._open_settings()
        win = app.settings_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertTrue(getattr(win, "_v2", False),
                        "settings window should build the v2 skin when the flag "
                        "is on")
        # Fixed-size card: its whole ring drags rather than resizing.
        self.assertFalse(getattr(win, "_v2_resizable", True),
                         "v2 settings card is a fixed-size (ring-drag) window")

        def _walk(w):
            for c in w.winfo_children():
                yield c
                yield from _walk(c)
        image_btns = [c for c in _walk(win)
                      if isinstance(c, tk.Button) and str(c.cget("image"))]
        self.assertGreaterEqual(
            len(image_btns), 1,
            "v2 settings chrome uses a baked image button (ghost close)")
        close_btn = next(
            c for c in image_btns
            if c.cget("text") == tr.i18n.get("settings.label.close"))
        self.assertNotEqual(close_btn.cget("text"), "result.close")

    def test_small_settings_scrolls_focused_fields_but_not_footer_or_values(self):
        app = self._app(v2=True)
        with mock.patch.object(cc_app_settings, "get_monitor_rect",
                               return_value=(0, 0, 800, 520)):
            app._open_settings()
        win = app.settings_win
        self._kill_later(win)
        win.update()
        view = win._settings_viewport
        widgets = list(tf.TestUiSmoke._walk_widgets(win))
        combo = next(w for w in widgets if isinstance(w, ttk.Combobox))
        buttons = {w.cget("text"): w for w in widgets if isinstance(w, tk.Button)}
        save = buttons[tr.i18n.get("ui.save")]
        cancel = buttons[tr.i18n.get("settings.label.cancel")]
        check = buttons[tr.i18n.get("settings.label.check_update_action")]
        footer = [(w.winfo_rootx(), w.winfo_rooty()) for w in (save, cancel)]
        for button in (save, cancel):
            self.assertTrue(button.winfo_ismapped())
            self.assertEqual(button.winfo_width(), button.winfo_reqwidth())
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(),
                                 win.winfo_rooty() + win.winfo_height() - 8)
        initial = combo.get()
        combo.event_generate("<MouseWheel>", delta=-120)
        win.update()
        self.assertGreater(view.yview()[0], 0)
        self.assertEqual(combo.get(), initial)
        for widget in (check, combo, check):
            widget.focus_force()
            win.update()
            dx = widget.winfo_rootx() - view.winfo_rootx()
            dy = widget.winfo_rooty() - view.winfo_rooty()
            self.assertGreaterEqual(dx, 0)
            self.assertGreaterEqual(dy, 0)
            self.assertLessEqual(dx + widget.winfo_width(), view.winfo_width())
            self.assertLessEqual(dy + widget.winfo_height(), view.winfo_height())
        self.assertEqual(footer, [(w.winfo_rootx(), w.winfo_rooty()) for w in (save, cancel)])
        self.assertEqual(combo.get(), initial)

    def test_v2_settings_only_title_header_is_draggable(self):
        app = self._app(v2=True)
        app._open_settings()
        win = app.settings_win
        self._kill_later(win)

        def _walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from _walk(child)

        win.update()
        canvas = win._round_canvas
        start = (win.winfo_x(), win.winfo_y())
        canvas.event_generate("<Button-1>", x=3, y=win.winfo_height() // 2)
        canvas.event_generate(
            "<B1-Motion>", x=23, y=win.winfo_height() // 2 + 12)
        win.update_idletasks()
        self.assertEqual((win.winfo_x(), win.winfo_y()), start)

        title = next(
            child for child in _walk(win)
            if isinstance(child, tk.Label)
            and child.cget("text") == tr.i18n.get("settings.title"))
        title.event_generate("<Button-1>", x=3, y=3)
        title.event_generate("<B1-Motion>", x=23, y=15)
        win.update_idletasks()
        self.assertEqual(
            (win.winfo_x(), win.winfo_y()),
            (start[0] + 20, start[1] + 12))

    def test_v2_settings_form_fields_use_rounded_chrome(self):
        app = self._app(v2=True)
        app._open_settings()
        win = app.settings_win
        self._kill_later(win)
        style = ttk.Style(app.root)
        self.assertNotIn(
            "CC.RoundedField", str(style.layout("CC.TCombobox")))
        self.assertNotIn(
            "CC.RoundedField", str(style.layout("CC.TSpinbox")))
        field_bg = app._settings_form_theme["list_bg"]
        for style_name in ("CC.TCombobox", "CC.TSpinbox"):
            self.assertEqual(
                style.lookup(style_name, "lightcolor", ("focus",)),
                field_bg)
            self.assertEqual(
                style.lookup(style_name, "bordercolor", ("focus",)),
                field_bg)
        def _walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from _walk(child)

        combos = [child for child in _walk(win)
                  if isinstance(child, ttk.Combobox)]
        self.assertTrue(combos)
        self.assertTrue(all(
            isinstance(combo._settings_host, tk.Canvas) for combo in combos))
        self.assertTrue(all(
            hasattr(combo._settings_host, "_field_photo") for combo in combos))
        self.assertTrue(all(
            hasattr(combo, "_settings_dropdown_toggle") for combo in combos))
        self.assertLessEqual(
            max(combo._settings_host.winfo_reqheight() for combo in combos), 50)
        combo = combos[0]
        combo._settings_dropdown_toggle()
        self.assertIsNotNone(combo._settings_dropdown_state["win"])
        combo._settings_dropdown_toggle()
        self.assertIsNone(combo._settings_dropdown_state["win"])

    def test_v2_settings_groups_labs_and_version_actions(self):
        app = self._app(v2=True)
        app.cfg[tr.CFG.PLAIN_TEXT_PASTE_ENABLED] = True
        app._plain_paste_hotkey_available = False
        app._open_settings()
        win = app.settings_win
        self._kill_later(win)

        def _walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from _walk(child)

        widgets = list(_walk(win))
        texts = {
            str(widget.cget("text"))
            for widget in widgets
            if "text" in widget.keys()
        }
        self.assertIn(tr.i18n.get("settings.label.labs_section"), texts)
        self.assertIn(tr.i18n.get("settings.label.summary_enabled"), texts)
        self.assertIn(
            tr.i18n.get("settings.label.clipboard_protection"), texts)
        self.assertIn(
            tr.i18n.get("settings.label.plain_text_paste"), texts)
        self.assertNotIn("Ctrl+Shift+K", texts)
        self.assertIn(
            tr.i18n.get("settings.label.plain_text_paste_unavailable"),
            texts)
        plain_paste_toggle = next(
            widget for widget in widgets
            if isinstance(widget, tk.Checkbutton)
            and widget.cget("text")
            == tr.i18n.get("settings.label.plain_text_paste"))
        self.assertTrue(plain_paste_toggle.get())
        self.assertIn(tr.i18n.get("settings.label.language_field"), texts)
        self.assertNotIn("Codex 流式输出 (Beta)", texts)
        self.assertNotIn("Codex streaming output (Beta)", texts)

        labs_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.labs_section"))
        update_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.update_section"))
        system_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.system_section"))
        max_chars_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.max_chars"))
        screenshot_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.screenshot_section"))
        double_press_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.double_press_window"))
        win.update_idletasks()
        self.assertGreater(
            labs_label.winfo_rootx(), win.winfo_rootx() + win.winfo_width() // 2,
            "Labs should be in the right Settings column")
        self.assertLess(
            labs_label.winfo_rooty(), update_label.winfo_rooty(),
            "Update should be the last section in the right Settings column")
        self.assertLess(
            max_chars_label.winfo_rootx(),
            win.winfo_rootx() + win.winfo_width() // 2,
            "Maximum characters should be in the left Translation section")
        self.assertLess(
            max_chars_label.winfo_rooty(), screenshot_label.winfo_rooty(),
            "Maximum characters should remain inside the Translation section")
        self.assertGreater(
            system_label.winfo_rootx(),
            win.winfo_rootx() + win.winfo_width() // 2,
            "System should be in the right Settings column")
        self.assertGreater(
            double_press_label.winfo_rootx(),
            win.winfo_rootx() + win.winfo_width() // 2,
            "Double-click interval should be grouped under System")
        self.assertNotIn(
            tr.i18n.get("settings.label.behavior_section"), texts)

        check_button = next(
            widget for widget in widgets
            if isinstance(widget, tk.Button)
            and widget.cget("text")
            == tr.i18n.get("settings.label.check_update_action"))
        auto_update_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text") == tr.i18n.get("settings.label.auto_update"))
        current_version_label = next(
            widget for widget in widgets
            if isinstance(widget, tk.Label)
            and widget.cget("text")
            == tr.i18n.get("settings.label.current_version"))
        version_labels = [
            child for child in current_version_label.master.winfo_children()
            if isinstance(child, tk.Label)
            and child.cget("text") == tr.version_string()
        ]
        self.assertEqual(len(version_labels), 1)
        self.assertLess(
            auto_update_label.grid_info()["row"],
            current_version_label.master.grid_info()["row"])
        self.assertEqual(
            check_button.grid_info()["row"],
            current_version_label.master.grid_info()["row"])
        app._begin_update = lambda *, check_only, on_status: on_status(
            tr.i18n.get("update.no_update"), "ok")
        app._settings_check()
        win.update_idletasks()
        self.assertEqual(
            check_button.cget("text"), tr.i18n.get("update.no_update"))
        self.assertEqual(check_button.cget("state"), "disabled")

        combo_widths = {
            int(widget.cget("width"))
            for widget in widgets
            if isinstance(widget, ttk.Combobox)
        }
        self.assertEqual(
            len(combo_widths), 1,
            "All Settings dropdowns should match the Model dropdown width")
        self.assertEqual(
            cc_app_settings._expanded_settings_combo_width(20), 22)

    def test_tooltip_is_singleton_and_closes_with_owner(self):
        app = self._app(v2=True)
        owner = tk.Toplevel(app.root)
        button = tk.Button(owner, text="Close")
        button.pack()
        owner.deiconify()
        owner.update()
        self._kill_later(owner)
        before = set(app.root.winfo_children())

        app._make_tooltip(button, "Close", delay_ms=0)
        button.event_generate("<Enter>")
        app.root.update()
        tooltips = set(app.root.winfo_children()) - before
        self.assertEqual(len(tooltips), 1)

        button.event_generate("<FocusIn>")
        button.event_generate("<Enter>")
        app.root.update()
        self.assertEqual(set(app.root.winfo_children()) - before, tooltips)

        button.event_generate("<ButtonPress-1>")
        app.root.update()
        self.assertEqual(set(app.root.winfo_children()) - before, set())

        button.event_generate("<Enter>")
        app.root.update()
        self.assertEqual(len(set(app.root.winfo_children()) - before), 1)
        owner.destroy()
        app.root.update()
        self.assertEqual(set(app.root.winfo_children()) - before, set())

    def test_tooltip_anchors_below_icon_and_clamps_to_its_monitor(self):
        app = self._app(v2=True)
        owner = tk.Toplevel(app.root)
        owner.geometry("200x120+220+160")
        button = tk.Button(owner, text="?")
        button.place(x=80, y=30, width=30, height=30)
        owner.deiconify()
        owner.update()
        self._kill_later(owner)
        before = set(app.root.winfo_children())

        app._make_tooltip(button, "Helpful text", delay_ms=0)
        with unittest.mock.patch(
                "cc_app_popup.get_monitor_rect",
                return_value=(100, 50, 700, 500)):
            button.event_generate("<Enter>")
            app.root.update()

        tooltip = (set(app.root.winfo_children()) - before).pop()
        self.assertGreaterEqual(
            tooltip.winfo_y(),
            button.winfo_rooty() + button.winfo_height())
        self.assertGreaterEqual(tooltip.winfo_x(), 104)
        self.assertLessEqual(
            tooltip.winfo_x() + tooltip.winfo_width(), 696)

    def test_tooltip_flips_above_near_monitor_bottom(self):
        app = self._app(v2=True)
        owner = tk.Toplevel(app.root)
        owner.geometry("200x120+220+350")
        button = tk.Button(owner, text="?")
        button.place(x=80, y=80, width=30, height=30)
        owner.deiconify()
        owner.update()
        self._kill_later(owner)
        before = set(app.root.winfo_children())

        app._make_tooltip(button, "Helpful text", delay_ms=0)
        with unittest.mock.patch(
                "cc_app_popup.get_monitor_rect",
                return_value=(100, 50, 700, 500)):
            button.event_generate("<Enter>")
            app.root.update()

        tooltip = (set(app.root.winfo_children()) - before).pop()
        self.assertLessEqual(
            tooltip.winfo_y() + tooltip.winfo_height(),
            button.winfo_rooty())
        self.assertGreaterEqual(tooltip.winfo_y(), 54)

    def test_v2_settings_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._open_settings()
        win = app.settings_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertFalse(getattr(win, "_v2", False),
                         "flag off must build the legacy settings window")

    def test_v2_diagnostics_uses_v2_skin(self):
        app = self._app(v2=True)
        app._last_input = "Synthetic input"
        app._last_origin = "text"
        app._refresh_diagnostics_window = lambda _win=None: None
        app._open_diagnostics()
        win = app.diagnostics_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertTrue(getattr(win, "_v2", False))
        self.assertFalse(getattr(win, "_v2_resizable", True))
        self.assertEqual(
            win._diag_theme["settings_bg"],
            app._v2_window_theme()["settings_bg"])
        self.assertEqual(win.title(), tr.i18n.get("diagnostics.title"))
        self.assertIsInstance(win._diag_body, tk.Canvas)
        self.assertTrue(getattr(win._diag_body, "_diag_rounded", False))
        self.assertEqual(
            win._diag_summary.cget("background"),
            win._diag_theme["settings_bg"])
        self.assertEqual(
            win._diag_summary_wrap.cget("background"),
            win._diag_theme["settings_bg"])
        self.assertEqual(
            int(win._diag_summary_wrap.cget("highlightthickness")), 0)
        self.assertEqual(
            tuple(win._diag_summary_wrap.pack_info()["pady"]), (2, 16))

        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)

        self.assertTrue(any(
            isinstance(widget, tk.Label)
            and widget.cget("text") == tr.i18n.get("diagnostics.title")
            for widget in walk(win)))
        win.update_idletasks()
        for button in (
                win._diag_retry_btn, win._diag_copy_btn,
                win._diag_close_btn, win._diag_refresh_btn):
            self.assertGreater(button.winfo_height(), 1)
            self.assertLessEqual(
                button.winfo_y() + button.winfo_height(),
                button.master.winfo_height())
        self.assertEqual(
            [
                win._diag_retry_btn,
                win._diag_copy_btn,
                win._diag_close_btn,
                win._diag_refresh_btn,
            ],
            list(win._diag_retry_btn.master.winfo_children()))
        self.assertEqual(str(win._diag_copy_btn.cget("takefocus")), "1")
        self.assertEqual(str(win._diag_close_btn.cget("takefocus")), "1")
        self.assertTrue(win._diag_copy_btn.bind("<FocusIn>"))
        self.assertTrue(win._diag_copy_btn.bind("<FocusOut>"))
        app._set_diagnostics_button(win._diag_copy_btn, enabled=False)
        self.assertEqual(str(win._diag_copy_btn.cget("takefocus")), "0")
        app._set_diagnostics_button(win._diag_copy_btn, enabled=True)
        self.assertEqual(str(win._diag_copy_btn.cget("takefocus")), "1")

        callbacks = []
        copied = []
        app._copy_text_content = lambda text: copied.append(text) or True
        private = "private translation\nC:\\private-path\\logs\nprivate error"
        app._apply_diagnostics_report(win, "CLI OK", private, "share preview", "next step")
        self.assertEqual(win._diag_text.get("1.0", "end-1c"), "share preview")
        self.assertEqual(win._diag_action.cget("text"), "next step")
        win._diag_toggle.invoke()
        self.assertEqual(win._diag_text.get("1.0", "end-1c"), private)
        win.after = lambda _delay, callback: callbacks.append(callback)
        win._diag_copy_btn.invoke()
        self.assertEqual(copied, ["share preview"])
        self.assertEqual(str(win._diag_copy_btn.cget("takefocus")), "1")
        self.assertEqual(
            win._diag_copy_btn.cget("text"),
            tr.i18n.get("diagnostics.copied"))
        callbacks[0]()
        self.assertEqual(
            win._diag_copy_btn.cget("text"),
            tr.i18n.get("diagnostics.copy"))
        win._diag_toggle.invoke()
        self.assertEqual(win._diag_text.get("1.0", "end-1c"), "share preview")
        app._apply_diagnostics_report(win, "Failed", private, "", "try again")
        app._copy_diagnostics_report(win)
        self.assertEqual(copied, ["share preview"])
        self.assertEqual(str(win._diag_copy_btn.cget("takefocus")), "0")
        self.assertNotIn("private", win._diag_text.get("1.0", "end"))

    def test_diagnostics_suggests_a_next_step_without_repeating_the_error(self):
        from diagnostics import translation_failure_action
        for reason, key in (("429", "retry_after_rate_limit"), ("timeout", "retry_after_timeout"),
                            ("authentication", "check_codex_backend"), ("other", "retry_generic")):
            self.assertEqual(translation_failure_action(reason + " PRIVATE-FIXTURE", codex=True),
                             tr.i18n.get("diagnostics.action." + key))

    def test_diagnostics_share_uses_only_app_labels_versions_and_status_flags(self):
        app = self._app(v2=True)
        marker = "PRIVATE-FIXTURE"
        snapshot = {
            "app": {"version": "5.7.299", "app_dir": marker, "config_path": marker},
            "selected_provider": {
                "id": "codex_cli", "label": marker, "model": marker,
                "status": {"installed": True, "authenticated": None, "command": marker,
                           "version": "codex-cli 0.146.0", "backend": marker,
                           "error_code": marker, "error_detail": marker},
                "streaming": {"last_route": {"mode": marker, "reason": marker}},
            },
            "last_result": {"preview": marker, "detail": marker, "title": marker},
            "runtime_env": {"USER": marker}, "settings_sources": [{"path": marker}],
            "local_dictionary": {"enabled": True, "path": marker, "error": marker},
            "backend": {"label": marker, "mode": marker},
            "recent_errors": marker, "actions": [marker], "advice": [marker],
            "claude_cli": {"ok": True, "version": "2.1.12\n" + marker},
            "endpoint_probe": {"ok": False, "summary": marker},
        }
        preview = app._format_diagnostics_share(snapshot)
        self.assertIn("5.7.299", preview)
        self.assertIn("0.146.0", preview)
        self.assertIn(tr.i18n.get("diagnostics.summary.backend_unverified"), preview)
        self.assertNotIn(marker, preview)
        snapshot["selected_provider"]["id"] = "claude_cli"
        snapshot["app"]["version"] = marker
        preview = app._format_diagnostics_share(snapshot)
        self.assertNotIn(marker, preview)
        self.assertNotIn("2.1.12", preview)
        self.assertIn(tr.i18n.get("diagnostics.unreachable"), preview)
        self.assertNotIn(marker, app._diagnostics_summary_text(snapshot))

    def test_v2_diagnostics_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._refresh_diagnostics_window = lambda _win=None: None
        app._open_diagnostics()
        win = app.diagnostics_win
        self._kill_later(win)
        self.assertIsNotNone(win)
        self.assertFalse(getattr(win, "_v2", False))

    def test_v2_support_author_uses_v2_skin(self):
        app = self._app(v2=True)
        app._open_support_author()
        win = app.support_win
        self._kill_later(win)
        self.assertTrue(getattr(win, "_v2", False))
        self.assertFalse(getattr(win, "_v2_resizable", True))
        self.assertTrue(win.bind("<Escape>"))
        self.assertIsNotNone(getattr(win, "_support_image_label", None))
        self.assertTrue(str(win._support_image_label.cget("image")))
        self.assertEqual(
            win._support_close_btn.cget("text"),
            tr.i18n.get("settings.label.close"))
        self.assertTrue(win._support_close_btn.bind("<FocusIn>"))

    def test_v2_support_author_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._open_support_author()
        win = app.support_win
        self._kill_later(win)
        self.assertFalse(getattr(win, "_v2", True))

    def test_v2_uninstall_uses_safe_default_and_preserves_behavior(self):
        app = self._app(v2=True)
        app._perform_uninstall = unittest.mock.Mock(return_value=False)
        app._confirm_and_uninstall()
        win = app._uninstall_win
        self._kill_later(win)
        self.assertTrue(getattr(win, "_v2", False))
        self.assertFalse(getattr(win, "_v2_resizable", True))
        self.assertTrue(win._uninstall_keep_toggle.get())
        self.assertIsInstance(win._uninstall_keep_toggle, tk.Checkbutton)
        self.assertEqual(
            win._uninstall_keep_toggle.cget("text"),
            tr.i18n.get("uninstall.keep_data"))
        self.assertEqual(
            str(win._uninstall_keep_toggle.cget("takefocus")), "1")
        self.assertTrue(win._uninstall_keep_toggle.bind("<space>"))
        self.assertTrue(win._uninstall_keep_toggle.bind("<Return>"))
        self.assertTrue(win._uninstall_cancel_btn.bind("<FocusIn>"))
        self.assertTrue(win.bind("<Escape>"))
        self.assertFalse(win._uninstall_status.winfo_manager())

        win._uninstall_confirm_btn.invoke()
        self.assertTrue(win._uninstall_status.winfo_manager())
        win._uninstall_keep_toggle.set(False)
        win._uninstall_confirm_btn.invoke()

        self.assertEqual(
            app._perform_uninstall.call_args_list,
            [unittest.mock.call(remove_data=False),
             unittest.mock.call(remove_data=True)])
        self.assertEqual(
            win._uninstall_status.cget("text"),
            tr.i18n.get("uninstall.failed"))

    def test_v2_uninstall_flag_off_is_legacy(self):
        app = self._app(v2=False)
        app._perform_uninstall = unittest.mock.Mock(return_value=False)
        app._confirm_and_uninstall()
        win = app._uninstall_win
        self._kill_later(win)
        self.assertFalse(getattr(win, "_v2", True))

    def test_v2_ocr_overlay_dims_screen_and_restores_selected_pixels(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (0, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))

        with unittest.mock.patch.object(
                cc_app_ocr.win32util, "get_monitor_rect",
                return_value=(0, 0, 640, 360)):
            app._open_region_selector(screen_image=screen)
        win = app._ocr_overlay
        self._kill_later(win)
        self.assertTrue(getattr(win, "_v2", False))
        self.assertEqual(win._ocr_capture_mode, "image")
        self.assertEqual(win.title(), tr.i18n.get("tray.screenshot"))
        self.assertEqual(
            win._ocr_accessible_hint.cget("text"),
            tr.i18n.get("ocr.drag_select_hint"))
        self.assertEqual(
            str(win._ocr_accessible_hint.cget("takefocus")), "0")
        self.assertEqual(win._ocr_hint_position, (320, 30))
        self.assertTrue(win.bind("<Escape>"))
        self.assertTrue(win._ocr_canvas.bind("<Button-3>"))
        self.assertEqual(len(win._ocr_selection_items), 3)

        win._ocr_set_selection(90, 70, 520, 260)
        win.update_idletasks()
        self.assertIsNotNone(win._ocr_selection_state["selection_photo"])
        self.assertEqual(
            win._ocr_selection_state["selection_photo"].width(), 430)
        self.assertEqual(
            win._ocr_selection_state["selection_photo"].height(), 190)
        for item in win._ocr_selection_items:
            self.assertEqual(
                win._ocr_canvas.itemcget(item, "state"), "normal")
        widths = [
            int(float(win._ocr_canvas.itemcget(item, "width")))
            for item in win._ocr_selection_items
        ]
        self.assertGreater(widths[0], widths[1])
        self.assertGreater(widths[1], widths[2])

    def test_ocr_hint_uses_top_center_of_cursor_monitor(self):
        virtual_rect = (-1920, -200, 5760, 1400)

        self.assertEqual(
            cc_app_ocr._region_hint_position(
                virtual_rect, (-1920, 0, 0, 1040)),
            (960, 230))
        self.assertEqual(
            cc_app_ocr._region_hint_position(
                virtual_rect, (0, 0, 1920, 1040)),
            (2880, 230))
        self.assertEqual(
            cc_app_ocr._region_hint_position(virtual_rect, None),
            (2880, 30))
        def placement(selection):
            return cc_app_ocr._region_hint_position(
                virtual_rect, (-1920, 0, 0, 1040),
                size=(500, 40), selection=selection, margin=8)

        self.assertEqual(placement((0, 200, 300, 1240)), (960, 230))
        self.assertEqual(placement((800, 200, 1000, 800)), (960, 1210))
        self.assertIsNone(placement((0, 0, 1920, 1240)))

    def test_ocr_hint_avoids_the_selection_and_never_enters_the_crop(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._virtual_screen_rect = lambda: (-640, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (102, 144, 180))
        with mock.patch.object(cc_app_ocr.win32util, "get_monitor_rect",
                               return_value=(-640, 0, 0, 360)):
            app._open_region_selector(screen_image=screen)
        win = app._ocr_overlay
        self._kill_later(win)
        top = win._ocr_hint_position
        win._ocr_click_point(320, top[1])
        self.assertGreater(win._ocr_hint_position[1], 180)
        win._ocr_set_selection(640, 360, 0, 0)
        self.assertIsNone(win._ocr_hint_position)
        self.assertIsNone(win._ocr_canvas.bbox("hint"))
        win._ocr_set_selection(80, 110, 600, 320)
        self.assertEqual(win._ocr_hint_position, top)
        self.assertLess(win._ocr_canvas.bbox("hint")[3], 110)
        self.assertEqual(win._ocr_source_image.tobytes(), screen.tobytes())

    def test_v2_ocr_overlay_normalizes_virtual_screen_selection(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (-200, 30, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))
        app._open_region_selector(screen_image=screen)
        win = app._ocr_overlay
        self._kill_later(win)
        captures = []
        callbacks = []
        app._capture_and_translate = (
            lambda *args, **kwargs: captures.append((args, kwargs)))

        with unittest.mock.patch.object(
                app.root, "after",
                side_effect=lambda delay, callback: callbacks.append(
                    (delay, callback))):
            win._ocr_accept_selection(520, 260, 90, 70)

        self.assertFalse(app._ocr_selecting)
        self.assertEqual(callbacks[0][0], 0)
        callbacks[0][1]()
        self.assertEqual(captures[0][0], (-110, 100, 430, 190))
        self.assertEqual(captures[0][1]["image"].size, (430, 190))

    def test_v2_ocr_overlay_supports_two_click_selection(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (0, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))
        app._open_region_selector(screen_image=screen)
        win = app._ocr_overlay
        self._kill_later(win)
        callbacks = []
        app._capture_and_translate = lambda *args, **kwargs: None

        self.assertFalse(win._ocr_click_point(90, 70))
        self.assertEqual(
            win._ocr_selection_state["click_anchor"], (90, 70))
        self.assertTrue(all(
            win._ocr_canvas.itemcget(item, "state") == "normal"
            for item in win._ocr_anchor_marker))
        with unittest.mock.patch.object(
                app.root, "after",
                side_effect=lambda delay, callback: callbacks.append(
                    (delay, callback))):
            self.assertTrue(win._ocr_click_point(520, 260))
        self.assertFalse(app._ocr_selecting)
        self.assertEqual(callbacks[0][0], 0)

    def test_v2_ocr_overlay_excludes_real_desktop_preview_from_capture(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (0, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))

        with unittest.mock.patch.object(
                cc_app_ocr.cc_ocr, "grab_region", return_value=screen), \
                unittest.mock.patch.object(
                    cc_app_ocr.win32util, "exclude_window_from_capture",
                    return_value=True) as exclude:
            app._open_region_selector()

        win = app._ocr_overlay
        self._kill_later(win)
        self.assertEqual(win._ocr_capture_mode, "image")
        exclude.assert_called_once()

    def test_v2_ocr_overlay_fails_closed_when_capture_exclusion_fails(self):
        app = self._app(v2=True)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (0, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))

        with unittest.mock.patch.object(
                cc_app_ocr.cc_ocr, "grab_region", return_value=screen), \
                unittest.mock.patch.object(
                    cc_app_ocr.win32util, "exclude_window_from_capture",
                    return_value=False):
            app._open_region_selector()

        win = app._ocr_overlay
        self._kill_later(win)
        self.assertFalse(getattr(win, "_v2", False))
        self.assertNotEqual(win._ocr_capture_mode, "image")

    def test_v2_ocr_overlay_flag_off_keeps_legacy_selector(self):
        app = self._app(v2=False)
        app._ocr_selecting = False
        app._ocr_overlay = None
        app._virtual_screen_rect = lambda: (0, 0, 640, 360)
        screen = ccv2.Image.new("RGB", (640, 360), (110, 135, 170))

        app._open_region_selector(screen_image=screen)
        win = app._ocr_overlay
        self._kill_later(win)
        self.assertFalse(getattr(win, "_v2", False))
        self.assertNotEqual(win._ocr_capture_mode, "image")

    def test_ocr_partial_preview_save_is_deleted(self):
        app = self._app(v2=True)
        app._destroy_popup = lambda: None
        app._make_popup = lambda *args, **kwargs: object()

        class PartialImage:
            @staticmethod
            def save(path, _format):
                with open(path, "wb") as partial:
                    partial.write(b"partial screenshot")
                raise OSError("simulated save failure")

        with tempfile.TemporaryDirectory() as temp_dir, \
                unittest.mock.patch.object(
                    cc_app_ocr, "DATA_DIR", temp_dir), \
                unittest.mock.patch.object(cc_app_ocr, "log_error"):
            app._capture_and_translate(
                0, 0, 100, 100, image=PartialImage())
            self.assertEqual(os.listdir(temp_dir), [])


@unittest.skipUnless(_V2_OK, "cc_ui_v2 renderer (Pillow) unavailable")
class TestPopupLifecycle(unittest.TestCase):
    def setUp(self):
        self.app = tf._make_headless_app()
        app = self.app
        app.popup = None
        app.tray = None
        app._ss = tr.StreamSession()
        app._job_id = 1
        app._anim_job = None
        app._pending_loading_job = None
        app._resize_mode = None
        app._resize_start = None
        app._cycle_anchor = (120, 120)
        app._last_input = "Synthetic original text."
        app._last_origin = "text"
        app._last_class = "text"
        app._last_dictionary_local = False
        app._last_result_ok = None
        app._last_result_title = ""
        app._last_result_text = ""
        self.initial_after_jobs = set(app.root.tk.call("after", "info"))
        self.created = []
        self.callback_errors = []
        for patcher in (
                mock.patch.object(tr, "log_perf"),
                mock.patch.object(cc_app_popup, "log_perf"),
                mock.patch.object(
                    app.root, "report_callback_exception",
                    side_effect=lambda kind, value, trace: self.callback_errors.append(value))):
            patcher.start()
            self.addCleanup(patcher.stop)
        original_make = app._make_popup

        def make(*args, **kwargs):
            win = original_make(*args, **kwargs)
            self.created.append(win)
            return win

        app._make_popup = make
        self.addCleanup(self._cleanup_windows)

    def _cleanup_windows(self):
        # Let the owning widgets unregister their Tcl commands first.
        for win in self.created:
            if win.winfo_exists():
                win.destroy()
        for job in set(self.app.root.tk.call("after", "info")) - self.initial_after_jobs:
            self.app.root.after_cancel(job)
        self.app.root.update()
        self.assertEqual(self.callback_errors, [])

    def _alive(self):
        return [win for win in self.created if win.winfo_exists()]

    @staticmethod
    def _close_button(win):
        return next(widget for widget in win._btn_bar.winfo_children()
                    if isinstance(widget, tk.Button))

    def test_recall_after_cancel_keeps_source_actions_and_primary_translation(self):
        app = self.app
        source = app._last_input
        app._show_result(True, "First translation.", record=False)
        app._apply_retranslation(True, "Bonjour.", "French", app.popup)
        app._user_close_popup(app.popup)

        with mock.patch.object(tr.threading, "Thread"):
            app._show_loading("Another request.", use_cache=False)
        cancelled = app._job_id
        app._stream_update("Not yet done")
        app._user_close_popup(app.popup)
        self.assertTrue(app._reshow_last_result())
        app._stream_finalize("Too late.", cancelled)
        self.assertIn("Bonjour.", app._current_popup_text())
        with mock.patch.object(app, "_copy_text_content") as copy:
            app._copy_bilingual_result()
        self.assertIn(source, copy.call_args.args[0])
        self.assertNotIn("Another request", copy.call_args.args[0])
        with mock.patch.object(tr.threading, "Thread") as worker:
            app._retranslate_to("fr")
            self.assertEqual(worker.call_args.kwargs["args"][0], source)
            app._transform_result("formal")
            self.assertEqual(worker.call_args.kwargs["args"][1], "First translation.")

    def test_recall_supersedes_pending_job_and_restores_dictionary_context(self):
        app = self.app
        app._last_input = "spring"
        app._last_dictionary_local = True
        result = app._last_local_dictionary_result = object()
        app._show_result(True, "Spring.", record=False)
        with mock.patch.object(tr.threading, "Thread"):
            app._show_loading("def f(): pass", use_cache=False)
        pending, event = app._job_id, app._provider_cancel_event
        self.assertTrue(app._reshow_last_result())
        self.assertTrue(event.is_set())
        self.assertFalse(app._job_is_current(pending))
        self.assertIsNone(app._pending_loading_job)
        app._stream_finalize("Wrong.", pending)
        self.assertEqual(app._current_popup_text(), "Spring.")
        self.assertEqual(app._last_input, "spring")
        self.assertIs(app._last_local_dictionary_result, result)
        self.assertTrue(app.popup._has_ai_dictionary_btn)
        self.assertFalse(getattr(app.popup, "_has_as_text_btn", False))

    def _assert_header_fits(self, win):
        self.app.root.update()
        for button in win._btn_bar.winfo_children():
            if isinstance(button, tk.Button):
                self.assertTrue(button.winfo_ismapped(), button.cget("text"))
                self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth(),
                                        button.cget("text"))
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                     win.winfo_rootx() + win.winfo_width())

    def test_tiny_cached_recalled_and_error_popups_fit_all_controls(self):
        app = self.app
        for skin in (True, False):
            for layout in ("dynamic", "centered"):
                with self.subTest(skin=skin, layout=layout):
                    app.cfg[tr.CFG.UI_V2] = skin
                    app.cfg[tr.CFG.POPUP_LAYOUT] = layout
                    with mock.patch.object(tr, "find_cached_translation", return_value="OK"), \
                            mock.patch.object(tr.threading, "Thread") as worker:
                        app._show_loading("A very short answer.")
                    worker.assert_not_called()
                    self.assertTrue(app.popup._has_actions_btn)
                    self._assert_header_fits(app.popup)
                    app._user_close_popup(app.popup)
                    app._reshow_last_result()
                    self._assert_header_fits(app.popup)
                    app._show_result(False, "Oops.", record=False)
                    self._assert_header_fits(app.popup)
                    app._user_close_popup(app.popup)

    def test_short_followup_and_streamed_result_keep_toolbar_visible(self):
        app = self.app
        app._last_class = "mixed"
        app._stream_update("OK")
        app._stream_finalize("OK", app._job_id)
        self._assert_header_fits(app.popup)
        self.assertTrue(app.popup._has_explain_btn)
        app._append_result_section("FR", "Oui.")
        self._assert_header_fits(app.popup)

    def test_toolbar_survives_copy_and_processing_feedback(self):
        app = self.app
        self.addCleanup(tr.i18n.initialize, tr.i18n.get_language())
        for language in ("en_US", "zh_CN"):
            tr.i18n.initialize(language)
            app._show_result(True, "OK", record=False)
            win = app.popup
            self._assert_header_fits(win)
            width = win.winfo_width()
            app._set_result_actions_busy(win, True)
            for succeeded in (True, False):
                with mock.patch.object(app, "_copy_text_content", return_value=succeeded):
                    win._copy_btn.invoke()
                self._assert_header_fits(win)
                self.assertEqual(win.winfo_width(), width)
            app._user_close_popup(win)

    def test_short_card_first_frame_cache_and_recall_have_the_same_size(self):
        app = self.app
        self.addCleanup(tr.i18n.initialize, tr.i18n.get_language())
        for language in ("en_US", "zh_CN"):
            tr.i18n.initialize(language)
            app.cfg[tr.CFG.UI_V2] = True
            source = "Please check the agenda before the meeting."
            result = "请在会议前确认议程。"
            with mock.patch.object(tr.threading, "Thread"):
                app._show_loading(source, use_cache=False)
            app._stream_update("请在")
            self._assert_header_fits(app.popup)
            win = app.popup
            self.assertEqual(win._actions_btn.cget("state"), "disabled")
            size = win.winfo_width(), win.winfo_height()
            app._stream_finalize(result, app._job_id)
            self._assert_header_fits(win)
            self.assertEqual(win._actions_btn.cget("state"), "normal")
            self.assertEqual((win.winfo_width(), win.winfo_height()), size)
            app._user_close_popup(win)
            for cached in (False, True):
                if cached:
                    with mock.patch.object(tr, "find_cached_translation", return_value=result):
                        app._show_loading(source)
                else:
                    app._reshow_last_result()
                self._assert_header_fits(app.popup)
                self.assertEqual((app.popup.winfo_width(), app.popup.winfo_height()), size)
                app._user_close_popup(app.popup)

    def test_compare_uses_primary_text_and_collapses_without_retranslation(self):
        app = self.app
        app._show_result(True, "Answer.", record=False)
        win = app.popup
        app._apply_retranslation(True, "Autre réponse.", "French", win)
        win.update()
        size = win.winfo_width(), win.winfo_height()
        with mock.patch.object(app, "_copy_text_content", return_value=True) as copy, \
                mock.patch.object(tr.threading, "Thread") as worker, \
                mock.patch.object(tr, "add_history") as add:
            win._actions_btn.invoke()
            win.update()
            menu = app._v2_actions_menu_win
            menu.focus_force()
            menu.event_generate("<Return>")
            win.update()
            self.assertIsNone(app._v2_actions_menu_win)
            for key in ("Tab",) * 7 + ("Shift-Tab",) * 7:
                focus = win.focus_get()
                self.assertIsNotNone(focus)
                self.assertTrue(str(focus).startswith(str(win._comparison) + "."))
                focus.event_generate(f"<{key}>")
                win.update()
            win._comparison._translation.invoke()
            copy.assert_called_once_with("Answer.")
            win._comparison._bilingual.invoke()
            self.assertIn(app._last_input, copy.call_args.args[0])
            self.assertNotIn("Autre", copy.call_args.args[0])
            win.event_generate("<Escape>")
            win.update()
            self.assertIsNone(win._comparison)
            self.assertEqual(size, (win.winfo_width(), win.winfo_height()))
            self.assertIn("Autre réponse.", app._current_popup_text())
            worker.assert_not_called()
            add.assert_not_called()

    def test_short_comparison_has_room_for_wrapping(self):
        app = self.app
        app._last_input = ("The next guided tour starts at 2:30 p.m.\n"
                           "Please meet at the east entrance ten minutes early.")
        app._show_result(True, "下午两点半开始。请提前十分钟在东门集合。", record=False)
        win = app.popup
        win.update()
        app._open_comparison(win)
        win.update()
        readers = [widget for widget in tf.TestUiSmoke._walk_widgets(win._comparison)
                   if isinstance(widget, tk.Text)]
        self.assertEqual(len(readers), 2)
        for reader in readers:
            self.assertEqual(reader.yview(), (0.0, 1.0))

    def test_compare_summary_excludes_only_the_recognized_summary(self):
        app = self.app
        app._result_summarized = True
        app._show_result(True, "## Summary\n- Main point.\n\n## Translation\nFull text.", record=False)
        app.root.update()
        win = app.popup
        app._open_comparison(win)
        with mock.patch.object(app, "_copy_text_content", return_value=True) as copy:
            win._comparison._translation.invoke()
            copy.assert_called_once_with("Full text.")
        app._close_comparison(win)
        self.assertIn("Main point.", app._current_popup_text())

    def test_compare_never_drops_unmarked_or_ambiguous_sections(self):
        app = self.app
        app._result_summarized = True
        examples = (
            "Summary\nThe original story.\nTranslation\nA chapter title.",
            "## Summary\nA story.\n\n```\n## Translation\ncode\n```",
            "## Summary\nA story.\n## Translation\nA.\n## Translation\nB.",
            "## Summary\nA story.\n## Translation",
        )
        with mock.patch.object(app, "_copy_text_content", return_value=True) as copy:
            for message in examples:
                app._show_result(True, message, record=False)
                win = app.popup
                win.update()
                expected = app._current_popup_text()
                app._open_comparison(win)
                win._comparison._translation.invoke()
                self.assertEqual(copy.call_args.args, (expected,))
                app._user_close_popup(win)

    def test_heading_heights_leave_the_complete_last_line_visible(self):
        app = self.app
        sample = "## Intro\nFirst line.\n## Second section\nLast line."
        for stream in (False, True):
            if stream:
                app._stream_update(sample)
                app._stream_finalize(sample, app._job_id)
            else:
                app._show_result(True, sample, record=False)
            win = app.popup
            win.update()
            self.assertFalse(win._scroll.winfo_ismapped())
            self.assertEqual(win._text.yview(), (0.0, 1.0))
            self.assertIsNotNone(win._text.dlineinfo("end-1c"))
            app._user_close_popup(win)

    def test_large_font_stream_reserves_the_scrollbar_before_text(self):
        app = self.app
        app.cfg[tr.CFG.FONT_SIZE] = 20
        app._last_input = "Check the train schedule before you leave. " * 20
        message = "\n".join(f"{i}. Check the train schedule." for i in range(150))
        app._stream_update(message)
        win = app.popup
        win.update()
        self.assertTrue(win._scroll.winfo_ismapped())
        self.assertEqual(win._scroll.winfo_width(), win._scroll.winfo_reqwidth())
        win._text.yview_moveto(0.35)
        app._ss.user_scrolled = True
        win.update()
        before = win._text.index("@0,0").split(".")[0]
        app._stream_finalize(message + "\nNext line.", app._job_id)
        win.update()
        self.assertEqual(win._text.index("@0,0").split(".")[0], before)
        self.assertTrue(win._scroll.winfo_ismapped())

    def test_actions_language_page_keyboard_and_recent_selection(self):
        app = self.app
        app._show_result(True, "Result.", record=False)
        win = app.popup
        win._actions_btn.invoke()
        win.update()
        menu = app._v2_actions_menu_win
        menu.focus_force()
        with mock.patch.object(tr.threading, "Thread") as worker:
            for key in ("Home", "Down", "Down", "Right", "Down", "Return"):
                menu.event_generate(f"<KeyPress-{key}>")
                win.update()
            worker.assert_called_once()
        self.assertIsNone(app._v2_actions_menu_win)
        self.assertEqual(app._recent_retranslation, "en")
        self.assertIn(app._language_items()["en"][1],
                      [label for _, label, _ in app._build_result_action_items(win)])
        app._apply_retranslation(False, "Test failure", "EN", win)
        self.assertEqual(app._current_popup_text(), "Result.")
        self.assertEqual(win._action_error.cget("text"), tr.i18n.get("result.action_failed"))
        win._actions_btn.invoke()
        win.update()
        menu = app._v2_actions_menu_win
        menu.focus_force()
        menu.event_generate("<Escape>")
        win.update()
        self.assertIsNone(app._v2_actions_menu_win)
        self.assertTrue(win.winfo_exists())

    def test_loading_cancel_invalidates_job_but_focus_dismissal_does_not(self):
        app = self.app
        for cancel in (False, True):
            job = app._begin_job()
            app.popup = app._make_loading_popup()
            self.addCleanup(TestV2ResultPopup._safe, app.popup)
            if cancel:
                app.popup._cancel_btn.invoke()
            else:
                app._dismiss_loading_popup()
            self.assertEqual(app._job_is_current(job), not cancel)
            self.assertIsNone(app.popup)

    def test_fast_close_cancels_pending_presentation_timers(self):
        app = self.app
        with mock.patch.object(tr.win32util, "activate_foreground", return_value=False):
            win = app.popup = app._make_loading_popup()
        self.addCleanup(TestV2ResultPopup._safe, win)
        timers = set(win._window_jobs)
        self.assertTrue(timers)
        self.assertTrue(timers.issubset(app.root.tk.call("after", "info")))
        app._user_close_popup(win)
        self.assertTrue(timers.isdisjoint(app.root.tk.call("after", "info")))
        self.assertFalse(win._window_jobs)

    def test_tab_to_cancel_is_not_focus_dismissal(self):
        app = self.app
        job = app._begin_job()
        win = app.popup = app._make_loading_popup()
        self.addCleanup(TestV2ResultPopup._safe, win)
        win.focus_force()
        win.update()
        win._dismiss_armed = True
        win.event_generate("<Tab>")
        win.update()
        self.assertIs(app.popup, win)
        self.assertIs(win.focus_get(), win._cancel_btn)
        win._cancel_btn.event_generate("<Return>")
        win.update()
        self.assertFalse(app._job_is_current(job))
        self.assertIsNone(app.popup)

    def test_image_error_offers_to_recapture_instead_of_retrying_missing_text(self):
        app = self.app
        app._reset_ocr_source()
        app._show_result(False, "Try again.", record=False)
        self.assertEqual(app.popup._retry_btn.cget("text"), tr.i18n.get("result.recapture"))
        with mock.patch.object(app, "_ocr_from_menu") as start, \
                mock.patch.object(app, "_show_loading") as send:
            app.popup._retry_btn.invoke()
            start.assert_called_once_with()
            send.assert_not_called()

    def test_history_keyboard_search_refresh_and_copy_match_the_readable_entry(self):
        import translator
        app = self.app
        app.cfg[tr.CFG.UI_V2] = True
        sources = encode_source_details([{
            "id": "test", "label": "Example", "version": "2", "license": "CC BY 4.0",
        }])
        title = "## spring [[cc-instant]]\n- season\n"
        full = title + "- water\n" + sources
        collapsed = title + encode_more_senses(1, full) + "\n" + sources
        code = "```python\nprint('**literal**')\n```"
        entries = [
            {"input": "check", "output": code, "kind": "code"},
            {"input": "spring", "output": collapsed, "kind": "dict"},
        ]
        with mock.patch.object(translator, "load_history", return_value=entries) as load:
            app._open_history()
            win = app.history_win
            self.addCleanup(TestV2ResultPopup._safe, win)
            win.update()
            search, rows, detail = win._history_search, win._history_list, win._history_detail
            widgets = list(tf.TestUiSmoke._walk_widgets(win))
            button = next(w for w in widgets if isinstance(w, tk.Button)
                          and w.cget("text") == tr.i18n.get("history.copy_result"))
            menu = next(w for w in widgets if isinstance(w, tk.Menu)
                        and w.entrycget(0, "label") == tr.i18n.get("history.copy_bilingual"))
            copied = []
            app._copy_text_content = lambda data: copied.append(data) or True
            button.invoke()
            self.assertEqual(copied[0], code)
            search.focus_force()
            win.update()
            self.assertEqual(search.get(), "")
            search.event_generate("<Down>")
            win.update()
            self.assertEqual(rows.selected_index(), 1)
            search.event_generate("<Return>")
            win.update()
            self.assertEqual(win.focus_get(), detail)
            button.invoke()
            menu.invoke(0)
            for text in (detail.get("1.0", "end"), *copied[1:]):
                self.assertIn("water", text)
                self.assertIn("Example 2 (CC BY 4.0)", text)
                self.assertNotIn("[[cc-", text)
            self.assertIn(tr.i18n.get("result.source_label"), copied[-1])
            detail.event_generate("<Control-f>")
            win.update()
            self.assertEqual(win.focus_get(), search)
            search.insert(0, "water")
            self.assertEqual(len(rows.entries), 1)
            entries.insert(0, {"input": "water", "output": "new result"})
            app._open_history()
            load.assert_called_with(strict=True)
            self.assertEqual(search.get(), "water")
            self.assertEqual(len(rows.entries), 2)
            self.assertEqual(rows.selected_index(), 1)
            self.assertEqual(entries[-1]["output"], collapsed)
            load.side_effect = translator.HistoryReadError
            app._open_history()
            with mock.patch.object(translator, "clear_history") as clear, \
                    mock.patch("tkinter.messagebox.askokcancel", return_value=True):
                menu.invoke("end")
                clear.assert_not_called()
            self.assertEqual(rows.selected_index(), 1)
            self.assertIn("water", detail.get("1.0", "end"))

    def test_history_clear_failure_keeps_the_selected_row_and_reports_failure(self):
        import translator
        app = self.app
        app.cfg[tr.CFG.UI_V2] = True
        entries = [{"input": "Example input", "output": "Example result",
                    "kind": "text", "original_length": 7000}]
        with mock.patch.object(translator, "load_history", return_value=entries):
            app._open_history()
        win = app.history_win
        self.addCleanup(TestV2ResultPopup._safe, win)

        def walk(w):
            for child in w.winfo_children():
                yield child
                yield from walk(child)

        widgets = list(walk(win))
        menu = next(w for w in widgets if isinstance(w, tk.Menu)
                    and w.entrycget("end", "label") == tr.i18n.get("history.clear"))
        detail = next(w for w in widgets if isinstance(w, tk.Text))
        self.assertIn("7000", detail.get("1.0", "end"))
        with mock.patch("tkinter.messagebox.askokcancel", side_effect=[False, True, True]), \
                mock.patch.object(translator, "clear_history", side_effect=[False, True]) as clear:
            menu.invoke("end")
            clear.assert_not_called()
            menu.invoke("end")
            self.assertIn("Example result", detail.get("1.0", "end"))
            self.assertTrue(any(isinstance(w, tk.Label) and
                                w.cget("text") == tr.i18n.get("history.clear_failed")
                                for w in widgets))
            menu.invoke("end")
            self.assertNotIn("Example result", detail.get("1.0", "end"))
            self.assertEqual(clear.call_count, 2)

    def test_quick_input_over_limit_keeps_draft_until_explicit_choice(self):
        app = self.app
        app.cfg[tr.CFG.MAX_CHARS] = 500
        app._open_quick_input()
        win = app.quick_input_win
        self.addCleanup(TestV2ResultPopup._safe, win)
        source = "x" * 500 + "last sentence"
        win._quick_input_text.insert("1.0", source)
        with mock.patch.object(app, "_show_loading") as show:
            win._quick_input_submit_btn.invoke()
            show.assert_not_called()
            review = app._length_review_win
            self.addCleanup(TestV2ResultPopup._safe, review)
            self.assertEqual(review._editor.get("1.0", "end-1c"), source)
            review._cancel.invoke()
            self.assertEqual(win._quick_input_text.get("1.0", "end-1c"), source)
            win._quick_input_submit_btn.invoke()
            review = app._length_review_win
            self.addCleanup(TestV2ResultPopup._safe, review)
            review._editor.delete("1.0", "end")
            review._editor.insert("1.0", "Edited input.")
            app.root.update()
            review._translate.invoke()
            show.assert_called_once_with("Edited input.")
        self.assertFalse(win.winfo_exists())

    def test_selection_limit_requires_consent_and_records_only_the_prefix(self):
        app = self.app
        source = "a" * 5000 + " DO NOT SEND"
        with mock.patch.object(tr.pyperclip, "paste", return_value=source), \
                mock.patch.object(app, "_clipboard_sequence", return_value=2), \
                mock.patch.object(app, "_focused_control_has_selection", return_value=True), \
                mock.patch.object(tr.threading, "Thread") as worker:
            app._trigger(tr.ClipboardTrigger(None, 1, False))
            worker.assert_not_called()
            review = app._length_review_win
            self.addCleanup(TestV2ResultPopup._safe, review)
            self.assertTrue(app._is_busy())
            self.assertIn("5000", review._translate.cget("text"))
            review._translate.invoke()
            worker.assert_called_once()
            prefix, job, meta = worker.call_args.kwargs["args"]
        self.assertEqual(prefix, source[:5000])
        self.assertEqual(meta["snapshot"].request.user_text, prefix)
        self.assertEqual(meta["input"], prefix)
        self.assertEqual(meta["original_length"], len(source))
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(tr, "HISTORY_PATH", os.path.join(directory, "history.json")):
            app._record_history(job, meta, "Partial.", False)
            entry, = tr.load_history()
            self.assertEqual(entry["original_length"], len(source))
            self.assertNotIn("DO NOT SEND", str(entry))
            app._show_result(True, "Partial.", job, record=False)
            self.assertIn(str(len(source)), app._last_result_title)
            app._user_close_popup(app.popup)
            app._reshow_last_result()
            self.assertIn(str(len(source)), app._result_title())
            self._assert_header_fits(app.popup)

    def test_local_ocr_over_limit_can_cancel_without_sending(self):
        app = self.app
        app._last_origin = "ocr"
        app.popup = app._make_loading_popup()
        self.addCleanup(TestV2ResultPopup._safe, app.popup)
        with mock.patch.object(tr.threading, "Thread") as worker:
            app._finish_ocr_local("x" * 5001, app._job_id)
            worker.assert_not_called()
            review = app._length_review_win
            self.addCleanup(TestV2ResultPopup._safe, review)
            self.assertIsNone(app.popup)
            review._cancel.invoke()
            worker.assert_not_called()

    def test_review_shell_highlight_is_the_exact_omitted_suffix(self):
        app = self.app
        app.cfg[tr.CFG.MAX_CHARS] = 500
        prefix = "A\n" + "x" * 497 + "\U0001f642"
        send = mock.Mock()
        app._review_long_text("  " + prefix + "tail", send)
        win = app._length_review_win
        self.addCleanup(TestV2ResultPopup._safe, win)
        win.update()
        self.assertTrue(win._v2 and win.overrideredirect())
        self.assertIsNotNone(win._round_canvas)
        self.assertEqual(win._count.cget("text"), "504 / 500")
        win._jump.invoke()
        self.assertEqual(win._editor.index("insert"), win._editor.index("omitted.first"))
        self.assertEqual(win._editor.get("omitted.first", "end-1c"), "tail")
        send.assert_not_called()
        win._editor.delete("omitted.first", "end")
        win.update()
        self.assertFalse(win._jump.winfo_ismapped())
        self.assertFalse(win._editor.tag_ranges("omitted"))
        win._translate.invoke()
        send.assert_called_once_with(prefix, None)

    def test_no_review_for_text_at_or_below_limit(self):
        app = self.app
        with mock.patch.object(app, "_review_long_text") as review, \
                mock.patch.object(tr.threading, "Thread") as worker:
            for size in (4999, 5000):
                text = "x" * (size - 3) + "END"
                app._show_loading(text, use_cache=False)
                self.assertEqual(worker.call_args.kwargs["args"][0], text)
                self.assertNotIn("original_length", worker.call_args.kwargs["args"][2])
                app._open_quick_input()
                win = app.quick_input_win
                self.addCleanup(TestV2ResultPopup._safe, win)
                win._quick_input_text.insert("1.0", text)
                win._quick_input_submit_btn.invoke()
                self.assertEqual(worker.call_args.kwargs["args"][0], text)
            review.assert_not_called()
            self.assertEqual(worker.call_count, 4)
        app._destroy_popup()

    def _during_layout(self, callback):
        original_layout = self.app._layout_popup_offscreen
        queued = False

        def layout(*args):
            nonlocal queued
            if not queued:
                queued = True
                self.app.root.after(0, callback)
            return original_layout(*args)

        return mock.patch.object(self.app, "_layout_popup_offscreen", side_effect=layout)

    def test_final_during_first_frame_keeps_one_closable_window(self):
        app = self.app
        for v2 in (False, True):
            for layout in ("dynamic", "centered"):
                with self.subTest(v2=v2, layout=layout):
                    app.cfg[tr.CFG.UI_V2] = v2
                    app.cfg[tr.CFG.POPUP_LAYOUT] = layout
                    app._ss = tr.StreamSession()
                    job_id = app._begin_job()
                    with self._during_layout(
                            lambda: app._stream_finalize("Complete result.", job_id)):
                        app._stream_update("First chunk.")
                    app.root.update()
                    self.assertEqual(self._alive(), [app.popup])
                    self.assertEqual(app.popup._text.get("1.0", "end-1c"), "Complete result.")
                    self._close_button(app.popup).invoke()
                    app.root.update()
                    self.assertEqual(self._alive(), [])
                    self.assertIsNone(app.popup)
        self.assertEqual(self.callback_errors, [])

    def test_close_during_first_frame_prevents_late_final_reopening(self):
        app = self.app
        for v2 in (False, True):
            with self.subTest(v2=v2):
                app.cfg[tr.CFG.UI_V2] = v2
                app._ss = tr.StreamSession()
                job_id = app._begin_job()
                with self._during_layout(app._user_close_popup):
                    app._stream_update("First chunk.")
                app.root.update()
                app._stream_finalize("Late result.", job_id)
                app.root.update()
                self.assertEqual(self._alive(), [])
                self.assertIsNone(app.popup)
        self.assertEqual(self.callback_errors, [])

    def test_new_request_during_creation_keeps_only_new_result(self):
        app = self.app

        def new_result():
            app._show_result(True, "New result.", app._begin_job(), record=False)

        with self._during_layout(new_result):
            app._show_result(True, "Old result.", 1, record=False)
        app.root.update()
        self.assertEqual(self._alive(), [app.popup])
        self.assertEqual(app.popup._text.get("1.0", "end-1c"), "New result.")
        self._close_button(app.popup).invoke()
        self.assertEqual(self._alive(), [])
        self.assertEqual(self.callback_errors, [])

    def test_unmanaged_window_close_does_not_cancel_current_result(self):
        app = self.app
        for v2 in (False, True):
            with self.subTest(v2=v2):
                app.cfg[tr.CFG.UI_V2] = v2
                old = app._make_popup("Old result.")
                current = app._make_popup("Current result.")
                app.popup = current
                job_id = app._job_id
                self._close_button(old).invoke()
                app.root.update()
                self.assertFalse(old.winfo_exists())
                self.assertIs(app.popup, current)
                self.assertEqual(app._job_id, job_id)
                self._close_button(current).invoke()
                self.assertEqual(self._alive(), [])
        self.assertEqual(self.callback_errors, [])

    def test_escape_and_window_manager_close_cancel_current_job(self):
        app = self.app
        for event in ("escape", "window_manager"):
            with self.subTest(event=event):
                app.popup = app._make_popup("Current result.")
                job_id = app._job_id
                if event == "escape":
                    app.popup.focus_force()
                    app.root.update()
                    app.popup.event_generate("<Escape>")
                else:
                    app.popup.tk.call(app.popup.protocol("WM_DELETE_WINDOW"))
                app.root.update()
                self.assertFalse(app._job_is_current(job_id))
                self.assertIsNone(app.popup)
                self.assertEqual(self._alive(), [])
        self.assertEqual(self.callback_errors, [])

    def test_close_is_processed_after_stream_resize_not_inside_it(self):
        app = self.app
        app._stream_update("First chunk.")
        app.root.after(0, lambda: self._close_button(app.popup).invoke())
        app._set_popup_text("A longer streamed result.\n" * 20, stream_grow=True)
        app.root.update()
        self.assertIsNone(app.popup)
        self.assertEqual(self._alive(), [])
        self.assertEqual(self.callback_errors, [])

    def test_immediate_codex_completion_through_real_worker_keeps_one_window(self):
        app = self.app
        app.cfg[tr.CFG.UI_V2] = True
        app._last_provider_route = {}
        app._record_history = mock.Mock()
        provider = mock.Mock()
        app._provider_registry = mock.Mock()
        app._provider_registry.get.return_value = provider

        def stream(request, on_delta, cancel_event):
            on_delta("First chunk.")
            return ProviderResult(ok=True, text="Complete result.")

        provider.stream.side_effect = stream
        for repeat in range(3):
            with self.subTest(repeat=repeat):
                app._ss = tr.StreamSession()
                job_id = app._begin_job()
                results = []
                errors = []

                def worker():
                    try:
                        results.append(app._stream_codex(
                            app._last_input, job_id, app._ss,
                            {"system_prompt": "Synthetic instructions.",
                             "input": app._last_input},
                            tr.ProviderSelection("codex_cli", "auto-fast")))
                    except Exception as error:
                        errors.append(error)

                thread = threading.Thread(target=worker, daemon=True)

                def finish_when_ready():
                    if thread.is_alive():
                        app.root.after(10, finish_when_ready)
                    else:
                        app.root.after(0, app.root.quit)

                app.root.after(0, thread.start)
                app.root.after(10, finish_when_ready)
                timeout = app.root.after(5000, app.root.quit)
                app.root.mainloop()
                app.root.after_cancel(timeout)
                thread.join(timeout=1)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(results, [True])
                self.assertEqual(self._alive(), [app.popup])
                self.assertEqual(app.popup._text.get("1.0", "end-1c"), "Complete result.")
                self._close_button(app.popup).invoke()
                self.assertEqual(self._alive(), [])
        self.assertEqual(provider.stream.call_count, 3)
        provider.complete.assert_not_called()
        self.assertEqual(self.callback_errors, [])

    def test_destroy_failure_is_logged_without_losing_window_reference(self):
        app = self.app
        app.popup = app._make_popup("Current result.")
        win = app.popup
        with mock.patch.object(win, "destroy", side_effect=tk.TclError("synthetic failure")), \
                mock.patch.object(cc_app_popup, "log_error") as log:
            app._user_close_popup(win)
        self.assertIs(app.popup, win)
        self.assertTrue(win.winfo_exists())
        self.assertEqual(log.call_args.args[0], "destroy_popup")
        app._user_close_popup(win)
        self.assertEqual(self._alive(), [])


if __name__ == "__main__":
    unittest.main()
