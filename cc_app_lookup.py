"""An opt-in word lookup within a result's comparison reader."""

import queue
import sqlite3
import subprocess
import threading
import time
import tkinter as tk

import i18n
from cc_app_sections import text_action, text_index
from cc_core import CFG, DEFAULT_CONFIG, log_error
from cc_dictionary import DictionaryStoreError
from cc_dictionary_format import format_dictionary_result
from cc_rich import readable_segments
from cc_word_context import CONTEXT_PROMPT, sentence_for, word_span


class WordLookup:
    def __init__(self, app, win, panel, source, heading, slot, theme, scale, stacked, max_h):
        self.app, self.win, self.panel = app, win, panel
        self.slot, self.theme = slot, theme
        self.source, self.original = source, win._source_text
        self.scale, self.stacked, self.max_h = scale, stacked, max_h
        self.word = self.context = self.request = None
        self.expanded = False
        self.button = text_action(heading, i18n.get("lookup.hint"), self.pick, theme)
        self.button.pack(side="right")
        self.button.configure(state="disabled", cursor="arrow")
        source.bind("<<Selection>>", self._selection_changed, add="+")
        source.bind("<Return>", lambda _e: (self.button.invoke(), "break")[1])
        source.tag_configure("lookup", background=theme["list_sel"], foreground=theme["fg"])
        source.tag_raise("sel")
        self.card = None
        self.controls = ()
        panel.bind("<Destroy>", lambda e: self._cancel() if e.widget is panel else None,
                   add="+")

    def _build_card(self):
        app, theme, scale = self.app, self.theme, self.scale
        card = self.card = tk.Frame(self.slot, bg=theme["list_bg"], bd=0)
        card.pack_propagate(False)
        bar = tk.Frame(card, bg=theme["bg"])
        bar.pack(side="bottom", fill="x", pady=(1, 0))
        self.hide = text_action(bar, i18n.get("lookup.hide"), self.close, theme)
        self.hide.pack(side="right")
        self.explain = app._v2_soft_button(
            bar, i18n.get("lookup.explain"), self._explain_or_cancel, primary=True)
        self.more = text_action(bar, i18n.get("lookup.more"), self._toggle_details, theme)
        self.view = tk.Text(
            card, wrap="word", width=1, height=1, relief="flat", bd=0,
            font=("Microsoft YaHei UI", 10), bg=theme["list_bg"], fg=theme["fg"],
            selectbackground=theme["sel_bg"], selectforeground=theme["fg"],
            padx=round(10 * scale), pady=round(6 * scale),
            highlightthickness=1, highlightcolor=theme["accent"],
            highlightbackground=theme["list_bg"], takefocus=1, exportselection=False)
        self.view.pack(fill="both", expand=True)
        app._auto_text_scrollbar(self.view)
        self.view.tag_configure("heading", foreground=theme["accent"],
                                font=("Microsoft YaHei UI", 10, "bold"), spacing3=3)
        self.view.tag_configure("note", foreground=theme["popup_hint"],
                                font=("Microsoft YaHei UI", 9), spacing1=5)
        self.view.tag_configure("error", foreground=theme["status_err"])
        self.view.tag_configure("focus", background=theme["list_sel"],
                                font=("Microsoft YaHei UI", 10, "bold"))
        self.controls = (self.view, self.explain, self.more, self.hide)
        self.panel._bind_focus(self.controls)

    def _selection(self):
        sel = self.source.tag_ranges("sel")
        if not sel:
            return None
        start = len(self.source.get("1.0", sel[0]))
        return start, min(len(self.original), start + len(self.source.get(*sel)))

    def _selection_changed(self, _event=None):
        selection = self._selection()
        word = word_span(self.original, *selection) if selection else None
        manual = (self.word and selection and not word
                  and selection[0] <= self.word[0] and self.word[1] <= selection[1])
        enabled = bool(word or manual)
        if word and word != self.word and self.request is not None:
            self._cancel()
            self._render()
        key = "lookup.use_selection" if manual else "lookup.action" if word else "lookup.hint"
        self.button.configure(text=i18n.get(key), state="normal" if enabled else "disabled",
                              cursor="hand2" if enabled else "arrow")

    def _local_entry(self):
        if not self.app.cfg.get(CFG.LOCAL_DICTIONARY_ENABLED,
                                DEFAULT_CONFIG[CFG.LOCAL_DICTIONARY_ENABLED]):
            return None, i18n.get("lookup.disabled")
        dictionary = getattr(self.app, "_local_dictionary", None)
        if not dictionary or not dictionary.status.available:
            return None, i18n.get("lookup.unavailable")
        try:
            entry = dictionary.lookup(self.original[slice(*self.word)])
        except (DictionaryStoreError, sqlite3.Error, OSError, ValueError) as exc:
            log_error("lookup_dictionary", RuntimeError(type(exc).__name__))
            return None, i18n.get("lookup.unavailable")
        if not entry or not entry.is_high_confidence:
            return None, i18n.get("lookup.no_match")
        full = format_dictionary_result(entry, expanded=True)
        detail = "".join(value for value, _ in readable_segments(full))
        senses = tuple(dict.fromkeys(s.definition for s in entry.senses))
        return detail, "；".join(senses[:3])

    def pick(self):
        selection = self._selection()
        if not selection or self.app.popup is not self.win:
            return
        word = word_span(self.original, *selection)
        if not word and not self.word:
            return
        self._cancel()
        self.answer = self.error = ""
        self.preview_selection = selection
        self.expanded = False
        if word:
            if self.word is None:
                self._open()
            self.word = word
            self.detail, self.gloss = self._local_entry()
        self.context = sentence_for(
            self.original, self.word, limit=self.app._text_limit(),
            partial=bool(self.win._original_length), manual=None if word else selection)
        if not word and not self.context:
            self.error = i18n.get("lookup.invalid_sentence")
        self.source.tag_remove("lookup", "1.0", "end")
        self.source.tag_add("lookup", *(text_index(self.source, self.original, i)
                                       for i in self.word))
        self._render()
        self.card.update_idletasks()
        self.source.see("lookup.first")
        if not self.context:
            self.source.focus_set()

    def _open(self):
        win = self.win
        if self.card is None:
            self._build_card()
        x, y = self.app._window_xy(win)
        w, h = win.winfo_width(), win.winfo_height()
        taller = min(self.max_h, max(h, round((544 if self.stacked else 460) * self.scale)))
        nx, ny = self.app._clamp_to_monitor(x, y, w, taller, ref=(x, y))
        self._previous = (w, h, x, y, nx, ny)
        self._resize(w, taller, nx, ny)
        if self.panel._review:
            self.panel._review.frame.pack_forget()
        reserve = round((262 if self.stacked else 156) * self.scale)
        self.card.configure(height=min(round(162 * self.scale),
                                       max(round(105 * self.scale), taller - reserve)))
        self.card.pack(fill="x")

    def _resize(self, w, h, x, y):
        self.app._record_v2_size(self.win, w, h)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.app._remember_window_xy(self.win, x, y)
        self.app._apply_window_rounding(self.win)

    def close(self):
        self._cancel()
        self.word = self.context = None
        self.answer = self.error = ""
        self.source.tag_remove("lookup", "1.0", "end")
        self.card.pack_forget()
        if self.panel._review:
            self.panel._review.frame.pack(fill="x")
        else:
            # Tk retains the last child's requested height in an empty packer.
            # Restore the collapsed slot before shrinking the comparison window.
            self.slot.configure(height=1)
        w, h, ox, oy, nx, ny = self._previous
        x, y = self.app._window_xy(self.win)
        if (x, y) == (nx, ny):
            x, y = ox, oy
        self._resize(w, h, *self.app._clamp_to_monitor(x, y, w, h, ref=(x, y)))
        self._selection_changed()
        self.source.focus_set()

    def _toggle_details(self):
        self.expanded = not self.expanded
        self._render()

    def _render(self):
        view = self.view
        view.configure(state="normal")
        view.delete("1.0", "end")
        word = self.original[slice(*self.word)]
        self.explain.pack_forget()
        self.more.pack_forget()
        if self.expanded:
            view.insert("end", i18n.get("lookup.local") + "\n", "heading")
            view.insert("end", self.detail, ())
        elif self.answer:
            view.insert("end", word + "  ·  " + i18n.get("lookup.answer") + "\n", "heading")
            view.insert("end", self.answer, ())
        else:
            view.insert("end", word + "  ·  " + i18n.get("lookup.local") + "  ", "heading")
            view.insert("end", self.gloss + "\n", ())
            if self.error:
                view.insert("end", self.error + "\n", "error")
            if self.context:
                ctx = self.context
                note = "lookup.explaining" if self.request else "lookup.scope"
                view.insert("end", i18n.get(note) + "\n", "note")
                view.insert("end", ctx.sentence[:ctx.start], ())
                view.insert("end", ctx.word, "focus")
                view.insert("end", ctx.sentence[ctx.end:], ())
                key = ("lookup.cancel" if self.request else
                       "lookup.retry" if self.error else "lookup.explain")
                if hasattr(self.explain, "_chip_set"):
                    self.explain._chip_set(i18n.get(key))
                else:
                    self.explain.configure(text=i18n.get(key))
                self.explain.pack(side="left", pady=(4, 0))
            elif not self.error:
                view.insert("end", i18n.get("lookup.select_sentence"), "note")
        if self.detail:
            self.more.configure(text=i18n.get("lookup.back" if self.expanded else "lookup.more"))
            self.more.pack(side="left", padx=4)
        view.configure(state="disabled")
        view.yview_moveto(0)

    def _cancel(self):
        if self.request is not None:
            self.request.set()
            self.request = None

    def _explain_or_cancel(self):
        if self.request is not None:
            self._cancel()
            self.error = i18n.get("lookup.cancelled")
            self._render()
            return
        if not self.context or self.answer or self.app.popup is not self.win:
            return
        selection = self._selection()
        if selection and selection != self.preview_selection:
            # A new selection must get its own preview before any model call.
            self.pick()
            return
        context = self.context
        if len(context.sentence) > self.app._text_limit():
            self.context = None
            self.error = i18n.get("lookup.invalid_sentence")
            self._render()
            return
        # Never enter the ordinary dictionary's background supplement/cache path.
        try:
            snapshot = self.app._request_snapshot(
                context.payload(), CONTEXT_PROMPT, source_text=context.sentence,
                kind="dict", action="context_lookup")
        except (KeyError, ValueError, TypeError, RuntimeError) as exc:
            log_error("context_request", RuntimeError(type(exc).__name__))
            self.error = i18n.get("lookup.failed")
            self._render()
            return
        cancel = self.request = threading.Event()
        self.error = ""
        self._render()
        result = queue.Queue()
        job_id = self.app._job_id
        deadline = time.monotonic() + snapshot.request.timeout_seconds

        def work():
            outcome = False, ""
            try:
                if not cancel.is_set():
                    outcome = self.app._call_model(
                        snapshot.request.user_text, snapshot.request.system_prompt,
                        snapshot.selection, cancel_event=cancel, snapshot=snapshot)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
                log_error("context_lookup", RuntimeError(type(exc).__name__))
            finally:
                result.put(outcome)

        def poll():
            if (cancel is not self.request or self.app.popup is not self.win
                    or self.win._comparison is not self.panel or not self.app._job_is_current(job_id)):
                return
            try:
                ok, message = result.get_nowait()
            except queue.Empty:
                if time.monotonic() >= deadline:
                    self._cancel()
                    self.error = i18n.get("error.translation_timeout")
                    self._render()
                    return
                self.app._window_after(self.panel, 60, poll)
                return
            self.request = None
            if ok and message and message.strip():
                self.answer = message.strip()
            else:
                known = ("error.translation_timeout", "error.login_required",
                         "error.rate_limited", "error.codex_not_installed",
                         "error.codex_login_required", "error.codex_model_unavailable")
                self.error = (message if message in {i18n.get(key) for key in known}
                              else i18n.get("lookup.failed"))
            self._render()
            if not self.expanded:
                self.view.focus_set()

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            log_error("start_context_lookup", exc)
            self._cancel()
            self.error = i18n.get("lookup.failed")
            self._render()
            return
        self.app._window_after(self.panel, 60, poll)
