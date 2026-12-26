"""One local, non-modal Windows OCR draft. Only Translate enters the pipeline."""

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import cc_ocr
import i18n
import win32util
from cc_core import V2_CORNER_RADIUS, log_error

try:
    from PIL import Image, ImageTk
except Exception:
    Image = ImageTk = None


def _recognize(image, reply):
    """The worker owns no Tk objects, translation state or callback handles."""
    try:
        text = cc_ocr.extract_text(image)
        reply.put((text, None if text.strip() else "extract.no_text"))
    except cc_ocr.OcrLanguageMissing:
        reply.put(("", "extract.no_language"))
    except cc_ocr.OcrUnavailable:
        reply.put(("", "extract.unavailable"))
    except Exception as exc:
        log_error("extract_local", exc)
        reply.put(("", "extract.failed"))


class ExtractReview(tk.Toplevel):
    def __init__(self, app, image):
        super().__init__(app.root)
        self.withdraw()
        self.app = app
        app._ocr_review_win = self
        self._image = image
        self._original = None
        self._reply = None
        self._confirming = False
        self.bind("<Destroy>", self._disposed, add="+")
        self.bind("<Escape>", self._close)
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._v2 = app._v2_popup_on()
        self._v2_resizable = False
        self._theme = t = app._v2_window_theme() if self._v2 else app.theme
        self._bg = bg = t["settings_bg"]
        scale = app._ui_scale()
        w, h, x, y = app._scaled_centered_box(592, 484)
        compact = h < 400 * scale or w < 440 * scale
        pad = round((9 if compact else 16) * scale)
        self._gap = gap = round((4 if compact else 8) * scale)
        title = i18n.get("extract.title")
        if self._v2:
            self.overrideredirect(True)
            card = app._rounded_shell(self, V2_CORNER_RADIUS, bg, t["popup_border"])
        else:
            card = self
            self.configure(bg=bg)
            self.geometry(f"{w}x{h}+{x}+{y}")
        app._apply_taskbar_identity(self, title)
        self._inner_width = w - 2 * (pad + getattr(self, "_card_inset", 0))
        privacy = i18n.get("extract.local" if w < 285 * scale else "extract.privacy")
        if self._v2:
            bar = tk.Frame(card, bg=bg)
            bar.pack(fill="x", padx=pad, pady=gap)
            self._close_btn = app._v2_brand_header(
                bar, self, title=title, subtitle=privacy, bg=bg, hint=t["popup_hint"],
                accent=t["accent"], font="Microsoft YaHei UI", scale=scale,
                cache_tag="extract", on_close=self._close)
        else:
            tk.Label(card, text=privacy, bg=bg, fg=t["popup_hint"],
                     font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=pad, pady=gap)

        self._actions = tk.Frame(card, bg=bg)
        self._actions.pack(side="bottom", fill="x", padx=pad, pady=(gap, pad))
        self._actions.columnconfigure(1, weight=1)
        self._reselect = self._button(
            self._actions, "extract.reselect", app._extract_from_menu, ghost=True)
        self._reselect.grid(row=0, column=0, sticky="w")
        self._body = tk.Frame(card, bg=bg)
        self._body.pack(fill="both", expand=True, padx=pad)
        self._message = tk.Label(
            self._body, text=i18n.get("extract.reading"), justify="left",
            bg=bg, fg=t["settings_fg"], font=("Microsoft YaHei UI", 11),
            wraplength=max(1, self._inner_width - 2 * pad))
        self._message.pack(expand=True)

        self.update_idletasks()
        if self._v2:
            win32util.set_taskbar_presence(self.winfo_id(), True, detach_owner=False)
        self._can_preview = (ImageTk is not None and
                             win32util.exclude_window_from_capture(self.winfo_id()))
        if self._v2:
            app._reveal_rounded_window(self, w, h, x, y)
        else:
            app._bring_to_front(self)
        if image is None:
            self._message.configure(text=i18n.get("extract.capture_failed"))
            return

        self._reply = queue.SimpleQueue()
        try:
            threading.Thread(target=_recognize, args=(image, self._reply),
                             daemon=True).start()
        except RuntimeError as exc:
            log_error("extract_start", exc)
            self._reply.put(("", "extract.failed"))
        self._poll()

    def _button(self, parent, key, command, **style):
        text = i18n.get(key)
        if self._v2:
            return self.app._v2_soft_button(parent, text, command, **style)
        return ttk.Button(parent, text=text, command=command)

    def _disposed(self, event):
        if event.widget is self:
            if self.app._ocr_review_win is self:
                self.app._ocr_review_win = None
            self._image = self._preview_photo = self._original = self._reply = None

    def _poll(self):
        if self.app._ocr_review_win is not self or self._reply is None:
            return
        try:
            text, error = self._reply.get_nowait()
        except queue.Empty:
            self.app._window_after(self, 35, self._poll)
            return
        self._reply = None
        if error:
            self._image = None
            self._message.configure(text=i18n.get(error))
            return
        self._message.destroy()
        self._original = text
        self._build_editor()

    def _build_editor(self):
        body, bg, t, gap = self._body, self._bg, self._theme, self._gap
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=2)
        tools = tk.Frame(body, bg=bg)
        tools.grid(row=1, column=0, sticky="ew", pady=gap)
        self._restore = self._button(tools, "extract.restore", self._restore_text, ghost=True)
        self._restore.pack(side="right")
        if self._can_preview:
            self._build_preview(tools)
        else:
            # As in the selector, never paint desktop pixels if Windows could
            # not exclude this window from subsequent screen captures.
            self._image = None
            tk.Label(tools, text=i18n.get("extract.no_preview"), bg=bg,
                     fg=t["popup_hint"]).pack(side="left")

        if self._v2:
            field, editor = self.app._v2_editor(
                body, t, 11, self.app._ui_scale(), multiline=True)
        else:
            field = tk.Frame(body, bg=bg)
            editor = tk.Text(field, width=1, height=1, wrap="word", undo=True,
                             bg=t["list_bg"], fg=t["fg"], insertbackground=t["fg"],
                             selectbackground=t["sel_bg"], relief="flat",
                             padx=gap, pady=gap, font=("Microsoft YaHei UI", 11))
            editor.pack(fill="both", expand=True)
            self.app._auto_text_scrollbar(editor)
        field.grid(row=2, column=0, sticky="nsew")
        # The shared range dialog returns focus to this field on cancellation.
        self._editor = self._quick_input_text = editor
        editor.insert("1.0", self._original)
        editor.edit_reset()
        editor.mark_set("insert", "1.0")

        info = tk.Frame(body, bg=bg)
        info.grid(row=3, column=0, sticky="ew", pady=(gap, 0))
        label = dict(bg=bg, fg=t["popup_hint"], font=("Microsoft YaHei UI", 9))
        self._count = tk.Label(info, **label)
        self._count.pack(side="right")
        self._status = tk.Label(info, **label)
        self._status.pack(side="left")
        self._copy = self._button(self._actions, "extract.copy", self._copy_text)
        self._translate = self._button(
            self._actions, "quick_input.translate", self._submit, primary=True)
        required = sum(b.winfo_reqwidth() for b in (self._copy, self._translate, self._reselect))
        row = int(required + 2 * gap > self._inner_width)
        if row:
            self._reselect.grid_configure(columnspan=4, pady=(0, gap))
        self._copy.grid(row=row, column=2, padx=(0, gap))
        self._translate.grid(row=row, column=3)

        editor.bind("<<Modified>>", self._changed)
        editor.bind("<Control-Return>", self._submit)
        editor.bind("<Control-KP_Enter>", self._submit)
        editor.bind("<Tab>", lambda e: (editor.tk_focusNext().focus_set(), "break")[1])
        editor.bind("<Shift-Tab>", lambda e: (editor.tk_focusPrev().focus_set(), "break")[1])
        editor.bind("<FocusIn>", lambda e: self.app._apply_ime_composition_font(
            editor, "Microsoft YaHei UI", 11), add="+")
        self._changed()
        self.bind("<FocusIn>", lambda e: editor.focus_set() if e.widget is self else None)
        if self.focus_displayof() is self:
            editor.focus_set()

    def _build_preview(self, tools):
        self._expanded = False
        self._expand = self._button(tools, "extract.expand", self._toggle_image, ghost=True)
        self._expand.pack(side="left")
        self._body.rowconfigure(0, weight=1)
        pane = tk.Frame(self._body, bg=self._bg)
        pane.grid(row=0, column=0, sticky="nsew")
        pane.rowconfigure(0, weight=1)
        pane.columnconfigure(0, weight=1)
        pane.grid_propagate(False)
        canvas = self._preview = tk.Canvas(
            pane, bg=self._theme["list_bg"], bd=0, highlightthickness=0,
            cursor="hand2", takefocus=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        self._scroll_x = ttk.Scrollbar(pane, orient="horizontal", command=canvas.xview,
                                      style="CC.Horizontal.TScrollbar")
        self._scroll_y = ttk.Scrollbar(pane, orient="vertical", command=canvas.yview,
                                      style="CC.Vertical.TScrollbar")
        canvas.configure(xscrollcommand=self._scroll_x.set, yscrollcommand=self._scroll_y.set)
        canvas.bind("<Configure>", self._draw_image)
        canvas.bind("<Button-1>", self._toggle_image)
        canvas.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-e.delta // 120, "units"))
        canvas.bind("<Shift-MouseWheel>", lambda e: canvas.xview_scroll(-e.delta // 120, "units"))

    def _toggle_image(self, _event=None):
        self._expanded = not self._expanded
        label = i18n.get("result.collapse" if self._expanded else "extract.expand")
        if hasattr(self._expand, "_chip_set"):
            self._expand._chip_set(label)
        else:
            self._expand.configure(text=label)
        self._body.rowconfigure(0, weight=3 if self._expanded else 1)
        if self._expanded:
            self._scroll_x.grid(row=1, column=0, sticky="ew")
            self._scroll_y.grid(row=0, column=1, sticky="ns")
        else:
            self._scroll_x.grid_remove()
            self._scroll_y.grid_remove()
        self._preview.xview_moveto(0)
        self._preview.yview_moveto(0)
        self._draw_image()

    def _draw_image(self, _event=None):
        canvas = self._preview
        w, h = canvas.winfo_width(), canvas.winfo_height()
        if min(w, h) < 2 or self._image is None:
            return
        image = self._image
        fit = min(w / image.width, h / image.height)
        ratio = max(1, min(2, fit)) if self._expanded else min(1, fit)
        width, height = max(1, round(image.width * ratio)), max(1, round(image.height * ratio))
        # Do not put a capture in the app-wide v2 image cache.
        photo = getattr(self, "_preview_photo", None)
        if photo is None or (photo.width(), photo.height()) != (width, height):
            if ratio != 1:
                image = image.resize((width, height), Image.Resampling.LANCZOS)
            self._preview_photo = ImageTk.PhotoImage(image, master=canvas)
        canvas.delete("all")
        canvas.create_image(max(0, (w - width) // 2), max(0, (h - height) // 2),
                            image=self._preview_photo, anchor="nw")
        canvas.configure(scrollregion=(0, 0, max(w, width), max(h, height)))

    def _text(self):
        return self._editor.get("1.0", "end-1c")

    def _changed(self, event=None):
        if event is not None and not self._editor.edit_modified():
            return
        self._editor.edit_modified(False)
        text = self._text()
        self._count.configure(text=i18n.get("extract.count").format(count=len(text)))
        hint = i18n.get("extract.keys")
        self._status.configure(text=hint, fg=self._theme["popup_hint"])
        if self._status.winfo_reqwidth() + self._count.winfo_reqwidth() > self._inner_width:
            self._status.configure(text=i18n.get("extract.keys_short"))
        enabled = bool(text.strip())
        for button in (self._translate, self._copy):
            button.configure(state="normal" if enabled else "disabled", takefocus=enabled)

    def _restore_text(self):
        self._editor.edit_separator()
        self._editor.replace("1.0", "end-1c", self._original)
        self._editor.edit_separator()
        self._editor.see("1.0")
        self._editor.focus_set()
        self._changed()

    def _copy_text(self):
        text = self._text()
        if not text.strip():
            return
        ok = self.app._copy_text_content(text)
        self._status.configure(text=i18n.get("result.copied" if ok else "result.copy_failed"),
                               fg=self._theme["status_ok" if ok else "status_err"])

    def _submit(self, _event=None):
        text = self._text()
        if text.strip():
            if len(text) > self.app._text_limit():
                self.app._review_long_text(text, self._send, parent=self)
            else:
                self._send(text)
        return "break"

    def _send(self, text, original_length=None):
        if self.app._ocr_review_win is not self:
            return
        # Leave the editor available for a manual retry. Don't let a temporary
        # activation pulse keep it in front of the loading/result window.
        self.attributes("-topmost", False)
        try:
            self.app._show_loading(text, origin="ocr", use_cache=False,
                                   proofread=True, original_length=original_length)
        except Exception as exc:
            log_error("extract_submit", exc)
            self._status.configure(text=i18n.get("extract.submit_failed"),
                                   fg=self._theme["status_err"])
        else:
            self._status.configure(text=i18n.get("extract.submitted"),
                                   fg=self._theme["popup_hint"])

    def confirm_discard(self, *, reselect):
        if self._confirming or self.app._ocr_review_win is not self:
            return False
        review = getattr(self.app, "_length_review_win", None)
        if review is not None and review.master is self:
            self.app._bring_to_front(review)
            return False
        if self._original is None or self._text() == self._original:
            return True
        key = "extract.discard_reselect" if reselect else "extract.discard_close"
        self._confirming = True
        try:
            ok = messagebox.askokcancel(i18n.get("extract.title"), i18n.get(key),
                                        parent=self, default=messagebox.CANCEL)
            return ok and self.app._ocr_review_win is self
        finally:
            self._confirming = False

    def _close(self, _event=None):
        if self.confirm_discard(reselect=False):
            self.destroy()
        return "break"
