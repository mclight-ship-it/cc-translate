"""cc_app_quickinput — the quick-input translation window for CC Translate.

QuickInputMixin holds the three methods behind the tray's "Quick input" entry:
open_quick_input (marshal to the Tk thread), _open_quick_input (build the
rounded editor window), and _apply_ime_composition_font (push a matching LOGFONT
into the Windows IME so the in-progress pinyin pre-edit text matches the editor
font).

Extracted verbatim from ``TranslatorApp`` in translator.pyw (bodies unchanged).
Like the other cc_app_* mixins this imports only leaf modules (tkinter, ctypes,
i18n) and the shared foundation (cc_core); it never imports translator.pyw, so
there is no import cycle. ``self`` resolves at runtime against the assembled
``TranslatorApp`` instance, so calls into shared window/pipeline helpers
(``self._rounded_shell``, ``self._show_loading`` …) keep working.
"""

import ctypes
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

import i18n
from cc_app_sections import text_index
from win32util import get_monitor_rect

from cc_core import (
    CFG, DEFAULT_CONFIG, log_error, POPUP_CORNER_RADIUS, V2_CORNER_RADIUS,
    QUICK_INPUT_WINDOW_W, QUICK_INPUT_WINDOW_H,
)

# The v2 skin (cc_ui_v2) is optional (needs Pillow). Import it guarded so a
# missing Pillow never breaks the quick-input window; every v2 path also gates
# on self._v2_popup_on(), which requires BOTH the UI_V2 flag AND a working
# renderer. Flag off -> the legacy window below is built byte-for-byte.
try:
    import cc_ui_v2 as ccv2
except Exception:
    ccv2 = None


class QuickInputMixin:
    """Quick-input translation window (mixed into TranslatorApp)."""

    # ---------- Quick input window ----------
    def open_quick_input(self):
        self.root.after(0, self._open_quick_input)

    def _text_limit(self):
        return self.cfg.get(CFG.MAX_CHARS, DEFAULT_CONFIG[CFG.MAX_CHARS])

    def _review_long_text(self, text, send, parent=None):
        """Keep the entire draft local until the user explicitly chooses a scope."""
        current = getattr(self, "_length_review_win", None)
        if current is not None and current.winfo_exists():
            self._bring_to_front(current)
            return

        win = tk.Toplevel(parent or self.root)
        self._length_review_win = win
        win.withdraw()
        v2 = win._v2 = self._v2_popup_on()
        win._v2_resizable = False
        if v2:
            win.overrideredirect(True)
        self._apply_taskbar_identity(win, i18n.get("length.title"))
        if parent is not None:
            win.transient(parent)
        t = self._v2_window_theme() if v2 else self.theme
        bg, fg = t["settings_bg"], t["settings_fg"]
        scale = self._ui_scale() if v2 else 1.0
        pad = round(16 * scale)
        w, h, x, y = self._scaled_centered_box(616, 424) if v2 else self._scaled_centered_box(560, 340)

        def close():
            self._length_review_win = None
            win.destroy()
            if parent is not None and parent.winfo_exists():
                parent._quick_input_text.focus_set()

        if v2:
            card = self._rounded_shell(win, V2_CORNER_RADIUS, bg, t["popup_border"])
            header = tk.Frame(card, bg=bg)
            header.pack(fill="x", padx=pad, pady=(round(9 * scale), round(6 * scale)))
            self._v2_brand_header(
                header, win, title=i18n.get("length.title"), subtitle=None,
                bg=bg, hint=t["popup_hint"], accent=t["accent"], font="Microsoft YaHei UI",
                scale=scale, cache_tag="length", on_close=close)
            win._count = tk.Label(header, bg=bg, fg=t["popup_hint"], font=("Segoe UI", 10))
            win._count.pack(side="right", padx=pad)
        else:
            card = win
            win.configure(bg=bg)
            win.geometry(f"{w}x{h}+{x}+{y}")
            win.minsize(min(w, 420), min(h, 240))
        hint = tk.Label(card, bg=bg, fg=fg, anchor="w", justify="left",
                        wraplength=w - 4 * pad, font=("Microsoft YaHei UI", 10))
        hint.pack(fill="x", padx=pad, pady=(0 if v2 else 12, round(10 * scale)))
        footer = tk.Frame(card, bg=bg)
        footer.pack(side="bottom", fill="x", padx=pad, pady=round(12 * scale))
        if v2:
            field, editor = self._v2_editor(card, t, 11, scale, multiline=True)
            field.pack(fill="both", expand=True, padx=pad)
            dark = self._v2_palette()["is_dark"]
            editor.tag_configure("omitted", background="#513b25" if dark else "#fff0cd",
                                 foreground="#ffe0a6" if dark else "#744109")
            editor.tag_raise("sel")

            def jump_to_cutoff():
                editor.tag_remove("sel", "1.0", "end")
                editor.mark_set("insert", "omitted.first")
                editor.see("insert")
                editor.focus_set()

            win._jump = self._v2_soft_button(
                footer, i18n.get("length.jump"), jump_to_cutoff, ghost=True)
        else:
            field = tk.Frame(card, bg=bg)
            field.pack(fill="both", expand=True, padx=pad)
            editor = tk.Text(field, wrap="word", undo=True, relief="flat", padx=10, pady=8,
                             bg=t["list_bg"], fg=fg, insertbackground=fg,
                             selectbackground=t["sel_bg"], font=("Microsoft YaHei UI", 11))
            scroll = ttk.Scrollbar(field, orient="vertical", command=editor.yview)
            scroll.pack(side="right", fill="y")
            editor.configure(yscrollcommand=scroll.set)
            editor.pack(fill="both", expand=True)
        editor.insert("1.0", text)
        editor.edit_reset()
        win._editor = editor

        def update_hint(_event=None):
            if _event is not None and not editor.edit_modified():
                return
            editor.edit_modified(False)
            raw = editor.get("1.0", "end-1c")
            total = len(raw.strip())
            limit = self._text_limit()
            over = total > limit > 0
            key = ("length.invalid" if limit <= 0 else
                   "length.review" if total > limit else "length.ready")
            if v2:
                win._count.configure(text=f"{total:,} / {limit:,}",
                                     fg=t["status_err"] if over else t["popup_hint"])
                editor.tag_remove("omitted", "1.0", "end")
                if over:
                    key = "length.omitted"
                    # Preserve the dispatch boundary even for astral characters
                    # on Tk 8.6, where columns are measured in UTF-16 units.
                    cutoff = text_index(editor, raw, len(raw) - len(raw.lstrip()) + limit)
                    editor.tag_add("omitted", cutoff, "end-1c")
                    if not win._jump.winfo_manager():
                        win._jump.pack(side="left")
                else:
                    win._jump.pack_forget()
                    if not total:
                        key = "quick_input.empty"
            hint.config(text=i18n.get(key).format(total=total, limit=limit),
                        fg=t["status_err"] if limit <= 0 else t["popup_hint"])
            label = (i18n.get("length.prefix").format(limit=limit)
                     if total > limit > 0 else i18n.get("quick_input.translate"))
            if label != win._translate.cget("text"):
                setter = getattr(win._translate, "_chip_set", None)
                if setter:
                    setter(label)
                else:
                    win._translate.config(text=label)
            win._translate.config(state="normal" if total and limit > 0 else "disabled")

        def submit():
            content = editor.get("1.0", "end-1c").strip()
            limit = self._text_limit()
            if not content or limit <= 0:
                update_hint()
                return
            close()
            send(content[:limit], len(content) if len(content) > limit else None)

        if v2:
            win._translate = self._v2_soft_button(
                footer, i18n.get("quick_input.translate"), submit, primary=True)
            win._cancel = self._v2_soft_button(footer, i18n.get("ui.cancel"), close)
        else:
            win._translate = ttk.Button(footer, command=submit)
            win._cancel = ttk.Button(footer, text=i18n.get("ui.cancel"), command=close)
        win._translate.pack(side="right")
        win._cancel.pack(side="right", padx=(0, 10))
        editor.bind("<<Modified>>", update_hint)
        win.bind("<Escape>", lambda _e: close())
        win.protocol("WM_DELETE_WINDOW", close)
        update_hint()
        if v2:
            self._reveal_rounded_window(win, w, h, x, y)
        else:
            win.deiconify()
            self._bring_to_front(win)
        win.grab_set()
        editor.focus_set()

    def _v2_editor(self, parent, theme, font_size, scale, *, multiline=False):
        pal = self._v2_palette()
        bg = ccv2.rgb_to_hex(pal["field"])
        pad = ccv2.scaled(12, scale)
        canvas = tk.Canvas(parent, bg=theme["settings_bg"], width=1, height=1,
                           bd=0, highlightthickness=0, takefocus=0)
        frame = tk.Frame(canvas, bg=bg)
        slot = canvas.create_window(pad, pad, anchor="nw", window=frame)
        editor = tk.Text(frame, wrap="word", undo=True, width=1, height=1,
                         bg=bg, fg=theme["fg"], bd=0, relief="flat",
                         highlightthickness=0, padx=0, pady=0,
                         font=("Microsoft YaHei UI", font_size),
                         insertbackground=theme["fg"], selectbackground=theme["sel_bg"])
        editor.pack(fill="both", expand=True)
        if multiline:
            self._auto_text_scrollbar(editor)
        canvas.configure(height=editor.winfo_reqheight() + 2 * pad)

        def paint(_event=None):
            width, height = canvas.winfo_width(), canvas.winfo_height()
            if min(width, height) <= 2:
                return
            focused = editor.focus_displayof() == editor
            img, _ = ccv2.bake_input_field(width, height, round(8 * scale), pal,
                                           scale, focused, inset=0)
            canvas._field_photo = ccv2.to_photo(img, master=canvas)
            canvas.delete("field")
            canvas.create_image(0, 0, anchor="nw", image=canvas._field_photo, tags="field")
            canvas.tag_lower("field")
            canvas.itemconfigure(slot, width=max(1, width - 2 * pad), height=max(1, height - 2 * pad))

        canvas.bind("<Configure>", paint)
        editor.bind("<FocusIn>", paint)
        editor.bind("<FocusOut>", paint)
        return canvas, editor

    def _apply_ime_composition_font(self, widget, family, point_size):
        """Best-effort override for Windows IME pre-edit font on this widget.

        The in-progress pinyin string is drawn by the IME composition layer,
        not by Tk's normal text rendering, so it may ignore the Text widget
        font unless we push a matching LOGFONT into the current IME context.

        We compute lfHeight from the widget's actual DPI (GetDpiForWindow) and
        the font's point size so the pre-edit glyph matches the committed text
        regardless of display scaling.
        """
        hwnd = None
        himc = None
        try:
            class LOGFONTW(ctypes.Structure):
                _fields_ = [
                    ("lfHeight", wintypes.LONG),
                    ("lfWidth", wintypes.LONG),
                    ("lfEscapement", wintypes.LONG),
                    ("lfOrientation", wintypes.LONG),
                    ("lfWeight", wintypes.LONG),
                    ("lfItalic", ctypes.c_ubyte),
                    ("lfUnderline", ctypes.c_ubyte),
                    ("lfStrikeOut", ctypes.c_ubyte),
                    ("lfCharSet", ctypes.c_ubyte),
                    ("lfOutPrecision", ctypes.c_ubyte),
                    ("lfClipPrecision", ctypes.c_ubyte),
                    ("lfQuality", ctypes.c_ubyte),
                    ("lfPitchAndFamily", ctypes.c_ubyte),
                    ("lfFaceName", ctypes.c_wchar * 32),
                ]

            hwnd = int(widget.winfo_id())
            himc = ctypes.windll.imm32.ImmGetContext(hwnd)
            if not himc:
                return False

            # Resolve font family and point size from the widget's actual font.
            face = str(family)
            pts = float(point_size)
            try:
                f = tkfont.Font(font=widget.cget("font"))
                actual = f.actual()
                face = str(actual.get("family") or face)
                sz = actual.get("size", 0)
                if sz and sz > 0:
                    pts = float(sz)          # positive = points in Tk
                elif sz and sz < 0:
                    # Tk negative size = pixels; back-convert via 96 dpi base
                    pts = abs(sz) * 72.0 / 96.0
            except Exception:
                pass

            # Get the window's actual DPI so we convert points → pixels
            # correctly under Per-Monitor V2 DPI awareness.
            dpi = 96
            try:
                dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
                if dpi <= 0:
                    dpi = 96
            except Exception:
                pass

            # lfHeight < 0 means "character height" (ascent+descent) in pixels.
            px = int(round(pts * dpi / 72.0))

            lf = LOGFONTW()
            lf.lfHeight = -px
            lf.lfWeight = 400
            lf.lfCharSet = 1  # DEFAULT_CHARSET
            lf.lfQuality = 5  # CLEARTYPE_QUALITY
            lf.lfFaceName = face[:31]

            ok = ctypes.windll.imm32.ImmSetCompositionFontW(
                himc, ctypes.byref(lf))
            return bool(ok)
        except Exception as e:
            log_error("ime_comp_font", e)
            return False
        finally:
            if hwnd and himc:
                try:
                    ctypes.windll.imm32.ImmReleaseContext(hwnd, himc)
                except Exception:
                    pass

    def _open_quick_input(self):
        if self.quick_input_win and tk.Toplevel.winfo_exists(self.quick_input_win):
            self._bring_to_front(self.quick_input_win)
            text_widget = getattr(self.quick_input_win, "_quick_input_text", None)
            if text_widget and text_widget.winfo_exists():
                text_widget.focus_set()
            return

        t = self.theme
        bg = t["settings_bg"]
        fg = t["settings_fg"]
        border = t["popup_border"]
        hint = t["popup_hint"]
        accent = t["accent"]
        FONT = "Microsoft YaHei UI"

        v2on = self._v2_popup_on()
        scale = self._ui_scale() if v2on else 1.0
        if v2on:
            t = self._v2_window_theme()
            bg, fg = t["settings_bg"], t["settings_fg"]
            border, hint, accent = t["popup_border"], t["popup_hint"], t["accent"]
        else:
            field_bg = t["list_bg"]
            field_frame_bg = border

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.lift()
        win.focus_force()
        self.quick_input_win = win

        def _on_destroy(_e=None):
            if self.quick_input_win is win:
                self.quick_input_win = None
        win.bind("<Destroy>", _on_destroy, add="+")

        win._v2 = v2on
        # The quick-input window is a fixed-size card, so its whole ring drags
        # (never resizes); _resize_hit reads this flag.
        win._v2_resizable = False
        _radius = V2_CORNER_RADIUS if v2on else POPUP_CORNER_RADIUS
        card = self._rounded_shell(win, _radius, bg, border)

        bar = tk.Frame(card, bg=bg, bd=0, highlightthickness=0)
        pad = round(16 * scale) if v2on else 12
        bar.pack(fill="x", padx=pad, pady=(round(9 * scale), round(8 * scale)))
        title_text = i18n.get("quick_input.title")
        if v2on:
            self._v2_brand_header(
                bar, win, title=title_text, subtitle=None, bg=bg, hint=hint,
                accent=accent, font=FONT, scale=scale, cache_tag="quick_input")
        else:
            logo_img = self._logo_image(18)
            drag_targets = [bar]
            if logo_img:
                logo_lbl = tk.Label(bar, image=logo_img, bg=bg, bd=0,
                                    highlightthickness=0)
                logo_lbl.image = logo_img
                logo_lbl.pack(side="left", padx=(0, 8), anchor="center")
                drag_targets.append(logo_lbl)
            title_lbl = tk.Label(bar, text=title_text, bg=bg,
                                 fg=accent, font=(FONT, 11, "bold"))
            title_lbl.pack(side="left", anchor="center")
            drag_targets.append(title_lbl)
            close_btn = tk.Label(bar, text="✕", bg=bg, fg=hint,
                                 font=(FONT, 11), cursor="hand2", padx=6)
            close_btn.pack(side="right")
            close_btn.bind("<Button-1>", lambda e: win.destroy())
            close_btn.bind("<Enter>",
                           lambda e: close_btn.config(fg=t["status_err"]))
            close_btn.bind("<Leave>", lambda e: close_btn.config(fg=hint))
            self._make_draggable(tuple(drag_targets), win)
            tk.Frame(card, bg=border, height=1).pack(fill="x", padx=16)

        body = tk.Frame(card, bg=bg, bd=0, highlightthickness=0)
        body.pack(fill="both", expand=True, padx=pad, pady=(2, 2))

        # Keep quick-input font aligned with app font settings to avoid an
        # oversized editor, while keeping a readable lower bound.
        editor_font_size = max(10, int(self.cfg[CFG.FONT_SIZE]))

        if v2on:
            fcanvas, editor = self._v2_editor(body, t, editor_font_size, scale)
            fcanvas.pack(fill="x")
            win._quick_input_text = editor
        else:
            editor_shell = tk.Frame(body, bg=field_frame_bg, bd=0,
                                    highlightthickness=0)
            editor_shell.pack(fill="both", expand=True)
            editor_bg = field_bg
            editor = tk.Text(
                editor_shell, bg=editor_bg, fg=fg, wrap="word", relief="flat",
                bd=0, width=1, height=1,
                padx=10, pady=8, font=(FONT, editor_font_size),
                highlightthickness=0,
                insertbackground=fg, selectbackground=t["sel_bg"])
            scroll = ttk.Scrollbar(
                editor_shell, orient="vertical", style="CC.Vertical.TScrollbar",
                command=editor.yview)
            editor.config(yscrollcommand=scroll.set)
            editor.pack(side="left", fill="both", expand=True, padx=(1, 0),
                        pady=1)
            scroll.pack(side="right", fill="y", padx=(0, 1), pady=1)
            win._quick_input_text = editor

        def _sync_ime_font(_e=None):
            self._apply_ime_composition_font(editor, FONT, editor_font_size)

        # Re-apply when focus changes: some IMEs reset composition style when
        # context hops between widgets/windows.
        editor.bind("<FocusIn>", _sync_ime_font, add="+")
        editor.bind("<Button-1>", _sync_ime_font, add="+")

        bottom = tk.Frame(card, bg=bg, bd=0, highlightthickness=0)
        _foot_pad = pad if v2on else 16
        bottom.pack(side="bottom", fill="x", padx=_foot_pad,
                    pady=(6, 12) if v2on else (6, 14))

        # One label serves double duty: the subtle usage hint by default, and the
        # red "please enter text" error on an empty submit (reverting as soon as
        # the user types). Kept small + dim so it never competes with the field.
        first_use = not getattr(self, "_quick_input_introduced", False)
        hint_text = i18n.get("quick_input.hint" if first_use else "quick_input.hint_short")
        info_lbl = tk.Label(
            bottom, text=hint_text if v2on else "", bg=bg,
            fg=hint if v2on else t["status_err"], anchor="w",
            font=(FONT, 8) if v2on else (FONT, 9))
        status = info_lbl  # legacy code paths below reference `status`
        win._quick_input_hint = info_lbl

        def send(text, original_length=None):
            win.destroy()
            if original_length is None:
                self._show_loading(text)
            else:
                self._show_loading(text, use_cache=False, original_length=original_length)

        def submit(_e=None):
            text = editor.get("1.0", "end-1c").strip()
            if not text:
                status.config(text=i18n.get("quick_input.empty"),
                              fg=t["status_err"])
                editor.focus_set()
                return "break"
            status.config(text=hint_text if v2on else "",
                          fg=hint if v2on else t["status_err"])
            if len(text) > self._text_limit():
                self._review_long_text(text, send, parent=win)
            else:
                send(text)
            return "break"

        if v2on:
            # Revert the error back to the neutral hint as soon as the user types.
            def _reset_info(_e=None):
                if status.cget("text") != hint_text:
                    status.config(text=hint_text, fg=hint)
            editor.bind("<Key>", _reset_info, add="+")

        translate_text = i18n.get("quick_input.translate")
        if v2on:
            submit_btn = self._v2_soft_button(
                bottom, translate_text, submit, primary=True, min_w=round(92 * scale))
        else:
            submit_btn = self._pill_button(
                bottom, translate_text, submit,
                bg=accent, fg="#ffffff",
                hover_bg=accent, hover_fg="#ffffff",
                active_bg=accent, active_fg="#ffffff",
                font=(FONT, 10), padx=20, pady=6)
        submit_btn.pack(side="right")
        info_lbl.pack(side="left", fill="x", expand=True, padx=(0, 10))
        if v2on and not first_use:
            self._make_tooltip(info_lbl, i18n.get("quick_input.hint"))
        win._quick_input_submit_btn = submit_btn

        editor.bind("<Control-Return>", submit)
        if v2on:
            editor.bind("<Return>", submit)
            def newline(_event):
                editor.tk.call("tk::TextInsert", editor, "\n")
                return "break"
            editor.bind("<Shift-Return>", newline)
        win.bind("<Escape>", lambda e: win.destroy())

        if v2on:
            # Size the window to the card's own requested height (plus the two
            # card insets) instead of a fixed guess, so nothing is clipped (the
            # Translate pill was being squeezed) and there is no top/bottom
            # slack band. Width stays a comfortable fixed value; the field is
            # fill="x".
            win.update_idletasks()
            card.update_idletasks()
            ci = int(getattr(win, "_card_inset", _radius))
            w, _h_guess, x, _y_guess = self._scaled_centered_box(
                QUICK_INPUT_WINDOW_W, 150, min_w=440, min_h=120)
            content_h = card.winfo_reqheight() + 2 * ci
            rect = get_monitor_rect()
            if rect:
                mon_top, mon_h = rect[1], rect[3] - rect[1]
            else:
                mon_top, mon_h = 0, self.root.winfo_screenheight()
            h = min(content_h, mon_h - 40)
            y = mon_top + (mon_h - h) // 2
        else:
            w, h, x, y = self._scaled_centered_box(
                QUICK_INPUT_WINDOW_W, QUICK_INPUT_WINDOW_H, min_w=420,
                min_h=260)
        self._reveal_rounded_window(win, w, h, x, y)
        if v2on:
            self._quick_input_introduced = True
            initial = fcanvas.winfo_reqheight()
            line_height = tkfont.Font(font=editor.cget("font")).metrics("linespace")

            def fit_draft(_event):
                if not editor.edit_modified():
                    return
                editor.edit_modified(False)
                count = editor.count("1.0", "end", "displaylines")
                lines = max(1, min(6, count[0] if count else 1))
                extra = min((lines - 1) * line_height, max(0, mon_h - 40 - h))
                if initial + extra != fcanvas.winfo_reqheight():
                    fcanvas.configure(height=initial + extra)
                    cx, cy = self._window_xy(win)
                    cx, cy = self._clamp_to_monitor(cx, cy, w, h + extra, ref=(cx, cy))
                    self._record_v2_size(win, w, h + extra)
                    win.geometry(f"{w}x{h + extra}+{cx}+{cy}")
                editor.see("insert")

            editor.bind("<<Modified>>", fit_draft)
        editor.focus_set()
        self.root.after(0, _sync_ime_font)
