"""cc_app_results — post-result action methods for TranslatorApp.

Mixed into TranslatorApp as ResultActionsMixin. Pure mechanical extraction from
translator.pyw of the methods that operate on an already-shown translation
popup: the explain-code / result-actions buttons and menu, retranslate-to-language,
tone/length transforms (concise / formal / summary), copy (plain + bilingual),
and in-place code explanation.

Follow-up actions (retranslation and rewrites) append their output below the
existing translation with a labelled divider rather than replacing it, always
transforming the primary result snapshot so chained actions never compound.
These appended sections are annotations, not new translations, so they are not
written to history.

Imports only leaf modules (cc_core / i18n / pyperclip / stdlib), never translator,
so there is no import cycle.
"""

import html
import threading
import tkinter as tk

import pyperclip
import i18n
from win32util import get_monitor_rect
from cc_core import (
    CFG, DIRECTION_MODES, LANGUAGES,
    SYSTEM_SUFFIX, DICTIONARY_SUPPLEMENT_PROMPT,
    DICTIONARY_SUPPLEMENT_REVISION, CODE_EXPLAIN_APPEND_PROMPT,
    RESULT_ACTION_PROMPTS,
    is_single_word, log_error,
)
from cc_dictionary_cache import DictionaryAiCacheError
from cc_dictionary_format import format_dictionary_result
from cc_result_content import ResultBlock, ResultDocument
from cc_app_sections import bind_copy_menu
from cc_app_lookup import WordLookup
from cc_app_review import prepare_review, ReviewPanel
from cc_app_terms import prepare_terms, term_action
from cc_text_options import text_options


def _dictionary_supplement_payload(src, base):
    return "<query>%s</query>\n<local_result>%s</local_result>" % (
        html.escape(src), html.escape(base))

# Optional v2 renderer (needs Pillow). Guarded so a missing Pillow never breaks
# the result actions; every v2 path also gates on getattr(win, "_v2", False).
try:
    import cc_ui_v2 as ccv2
except Exception:
    ccv2 = None


class ResultActionsMixin:
    def _prepare_result_content(self, win, message, document=None):
        """Attach copy scopes once per completed translation, never per stream delta."""
        if (getattr(win, "_v2", False) is not True or
                getattr(self, "_last_class", "text") == "code" or
                getattr(self, "_last_dictionary_local", False) or
                (win._source_text and is_single_word(win._source_text))):
            return
        if document is None:
            document = ResultDocument.from_response(message, summarized=win._summarized)
        if not getattr(win, "_document", None):
            bind_copy_menu(self, win._text, lambda content: self._copy_card_text(win, content),
                           add_term=term_action(self, win, source=False))
            win._text.configure(takefocus=1)
            prepare_review(self, win, document)
        win._document = win._text._document = document
        prepare_terms(self, win, document)
        win._primary_result = document.primary.text
        label = i18n.get("result.copy_all" if document.multiple else "result.copy")
        win._copy_label = label
        if win._copy_btn.cget("text") != label:
            if win._copy_set:
                win._copy_set(label)
            else:
                win._copy_btn.configure(text=label)

    def _copy_card_text(self, win, content):
        if self.popup is not win or not content:
            return
        key = "result.copied" if self._copy_text_content(content) else "result.copy_failed"
        self._flash_popup_button("_copy_btn", i18n.get(key), i18n.get("result.copy"))

    def _add_result_controls(self, win, ok, *, pending=False):
        self._maybe_add_explain_button(win)
        if ok:
            self._maybe_add_as_text_button(win)
            self._maybe_add_ai_dictionary_button(win)
            self._maybe_add_result_actions_button(win)
            if pending or getattr(win, "_awaiting_final", False):
                win._awaiting_final = pending
                for attr in ("_copy_btn", "_actions_btn", "_explain_btn",
                             "_as_text_btn", "_ai_dictionary_btn"):
                    button = getattr(win, attr, None)
                    if button is not None:
                        button.config(state="disabled" if pending else "normal",
                                      takefocus=not pending, cursor="arrow" if pending else "hand2")

    def _set_result_actions_busy(self, win, busy):
        """Update both legacy text buttons and v2 image-backed action chips."""
        if win:
            win._action_busy = busy
            if getattr(win, "_term_badge", None):
                win._term_badge.configure(state="disabled" if busy else "normal")
        btn = getattr(win, "_actions_btn", None) if win else None
        if btn is None:
            return
        if busy and getattr(win, "_action_error", None) is not None:
            win._action_error.destroy()
            win._action_error = None
        label = i18n.get("result.processing" if busy else "result.actions")
        try:
            chip_set = getattr(btn, "_chip_set", None)
            chip_set_enabled = getattr(btn, "_chip_set_enabled", None)
            if chip_set is not None and chip_set_enabled is not None:
                chip_set(label)
                chip_set_enabled(not busy)
                btn.config(
                    text=label, cursor="watch" if busy else "hand2")
            else:
                btn.config(
                    text=label,
                    state="disabled" if busy else "normal",
                    cursor="watch" if busy else "hand2")
        except tk.TclError as exc:
            log_error("result_action_state", exc)

    def _show_action_error(self, win):
        if win is not self.popup or not getattr(win, "_v2", False):
            return
        if getattr(win, "_action_error", None) is not None:
            return
        t = self._v2_window_theme()
        notice = tk.Button(
            win._bar, text=i18n.get("result.action_failed"),
            command=self.open_diagnostics, cursor="hand2", relief="flat",
            bd=0, bg=t["bg"], fg=t["status_err"], activebackground=t["list_bg"],
            activeforeground=t["status_err"], font=("Microsoft YaHei UI", 9),
            wraplength=max(100, win.winfo_width() - 60), justify="left", anchor="w")
        notice.pack(fill="x", padx=16, pady=(0, 6))
        win._action_error = notice
        self._set_popup_text(win._text._raw_message, resize=True, append=True)

    def _maybe_add_explain_button(self, win):
        """For a mixed prose+code selection, add a one-shot '解释代码' button to
        the result popup's title bar. Clicking it explains the code portion in
        Chinese and appends that below the existing translation (which is left
        untouched)."""
        if self._last_class != "mixed":
            return
        if not win or getattr(win, "_has_explain_btn", False):
            return
        bar = getattr(win, "_btn_bar", None)
        mk = getattr(win, "_mk_bar_btn", None)
        if bar is None or mk is None:
            return
        try:
            btn = mk(i18n.get("result.explain"), self._explain_code_in_result)
            # Sit to the left of 复制 / ✕ (packed right-to-left).
            btn.pack(side="right", padx=(0, 4))
            win._explain_btn = btn
            win._has_explain_btn = True
        except Exception:
            pass

    def _maybe_add_as_text_button(self, win):
        """For a selection detected as code, add a '作为文字翻译' escape-hatch
        button to the code-explanation popup. Clicking it re-runs the original
        input as a plain-text translation, overriding the code heuristic — the
        one-click fix for a sentence that was wrongly explained as code."""
        if self._last_class != "code":
            return
        if not win or getattr(win, "_has_as_text_btn", False):
            return
        bar = getattr(win, "_btn_bar", None)
        mk = getattr(win, "_mk_bar_btn", None)
        if bar is None or mk is None:
            return
        try:
            btn = mk(i18n.get("result.as_text"), self._translate_as_text)
            # Sit to the left of 复制 / ✕ (packed right-to-left).
            btn.pack(side="right", padx=(0, 4))
            win._as_text_btn = btn
            win._has_as_text_btn = True
        except Exception:
            pass

    def _maybe_add_ai_dictionary_button(self, win):
        if not getattr(self, "_last_dictionary_local", False):
            return
        if not win or getattr(win, "_has_ai_dictionary_btn", False):
            return
        bar = getattr(win, "_btn_bar", None)
        mk = getattr(win, "_mk_bar_btn", None)
        if bar is None or mk is None:
            return
        try:
            btn = mk(
                i18n.get("result.query_ai"), self._query_dictionary_with_ai)
            btn.pack(side="right", padx=(0, 4))
            win._ai_dictionary_btn = btn
            win._has_ai_dictionary_btn = True
        except Exception:
            return

    def _query_dictionary_with_ai(self):
        src = self._last_input
        if not src:
            return
        self._show_loading(
            src, origin=self._last_origin, use_cache=False, force_ai=True,
            **self._partial_metadata())

    def _start_ai_dictionary_supplement(
            self, src, job_id, cached_result=None, base_result=None):
        """Append AI detail asynchronously after an instant local first paint."""
        if not src or not self._job_is_current(job_id):
            return
        win = self.popup
        if not win or not getattr(win, "_text", None):
            return
        base = base_result or self._current_popup_text()
        if not base:
            return
        win._dictionary_base_result = base
        win._dictionary_supplement_pending = False
        win._dictionary_ai_supplement = ""
        if cached_result:
            self._apply_ai_dictionary_supplement(
                True, cached_result, job_id, win, base)
            return

        pending = base + "\n\n*" + i18n.get(
            "result.ai_supplement_loading") + "*"
        win._dictionary_supplement_pending = True
        if getattr(win._text, "_rich", False):
            win._text._rich_highlight = True
        self._set_popup_text(pending, resize=True, append=True)

        selection = self._provider_selection()
        cache_signature = self._ai_dictionary_supplement_signature()
        cancel_event = getattr(self, "_provider_cancel_event", None)
        snapshot = self._request_snapshot(
            _dictionary_supplement_payload(src, base),
            DICTIONARY_SUPPLEMENT_PROMPT, selection, source_text=src,
            kind="dict", sig=cache_signature, action="dictionary_supplement")
        threading.Thread(
            target=self._do_ai_dictionary_supplement,
            args=(src, job_id, win, base, selection, cancel_event,
                  cache_signature, snapshot),
            daemon=True,
        ).start()

    def _do_ai_dictionary_supplement(
            self, src, job_id, expected_win, base, selection, cancel_event,
            cache_signature, snapshot=None):
        payload = _dictionary_supplement_payload(src, base)
        if snapshot is not None:
            src, cache_signature = snapshot.input, snapshot.sig
            payload = snapshot.request.user_text
        try:
            ok, result = self._call_model(
                payload, DICTIONARY_SUPPLEMENT_PROMPT,
                selection, cancel_event,
                **({"snapshot": snapshot} if snapshot is not None else {}))
        except Exception as exc:
            log_error("ai_dictionary_supplement", exc)
            ok, result = False, ""
        if cancel_event is not None and cancel_event.is_set():
            return
        if ok and (result or "").strip():
            self._store_ai_dictionary_supplement(
                src, cache_signature, result)
        self.root.after(
            0, lambda: self._apply_ai_dictionary_supplement(
                ok, result, job_id, expected_win, base))

    def _ai_dictionary_supplement_signature(self):
        return "%s|%s" % (
            self._cache_signature(route="ai"),
            DICTIONARY_SUPPLEMENT_REVISION,
        )

    def _get_ai_dictionary_supplement(self, src):
        try:
            return self._dictionary_ai_cache.get(
                src, self._ai_dictionary_supplement_signature())
        except DictionaryAiCacheError as exc:
            log_error("read_ai_dictionary_cache", exc)
            return None

    def _store_ai_dictionary_supplement(
            self, src, signature, result):
        try:
            self._dictionary_ai_cache.put(src, signature, result)
        except DictionaryAiCacheError as exc:
            log_error("write_ai_dictionary_cache", exc)

    def _apply_ai_dictionary_supplement(
            self, ok, result, job_id, expected_win, base):
        if not self._job_is_current(job_id):
            return
        current_base = getattr(expected_win, "_dictionary_base_result", base)
        if isinstance(current_base, str) and current_base:
            base = current_base
        expected_win._dictionary_supplement_pending = False
        if not ok or not (result or "").strip():
            expected_win._dictionary_ai_supplement = ""
            if self.popup is expected_win and getattr(
                    expected_win, "_text", None):
                self._set_popup_text(base, resize=True, append=True)
            self._remember_result(True, self._result_title(True), base)
            return
        divider = i18n.get("result.section_divider").format(
            label=i18n.get("result.ai_supplement"))
        addition = (result or "").strip()
        expected_win._dictionary_ai_supplement = addition
        combined = base + divider + addition
        if self.popup is expected_win and getattr(expected_win, "_text", None):
            if getattr(expected_win._text, "_rich", False):
                expected_win._text._rich_highlight = True
            self._set_popup_text(combined, resize=True, append=True)
        self._remember_result(True, self._result_title(True), combined)

    def _expand_local_dictionary_senses(self, expanded_base=""):
        result = getattr(self, "_last_local_dictionary_result", None)
        win = self.popup
        if not win or not getattr(win, "_text", None):
            return
        if expanded_base:
            base = expanded_base
        elif result is not None:
            base = format_dictionary_result(result, expanded=True)
        else:
            return
        win._dictionary_base_result = base
        supplement = getattr(win, "_dictionary_ai_supplement", "")
        if not supplement:
            raw = getattr(win._text, "_raw_message", "")
            divider = i18n.get("result.section_divider").format(
                label=i18n.get("result.ai_supplement"))
            if divider in raw:
                supplement = raw.split(divider, 1)[1].strip()
        if supplement:
            divider = i18n.get("result.section_divider").format(
                label=i18n.get("result.ai_supplement"))
            combined = base + divider + supplement
        elif getattr(win, "_dictionary_supplement_pending", False):
            combined = base + "\n\n*" + i18n.get(
                "result.ai_supplement_loading") + "*"
        else:
            combined = base
        self._set_popup_text(combined, resize=True, append=True)
        # A recalled window no longer owns a pending supplement request.
        self._remember_result(True, self._result_title(True), combined if supplement else base)

    def _translate_as_text(self):
        """Re-translate the current input as plain text, overriding the code
        classification. The escape hatch behind the code-explain popup's
        '作为文字翻译' button; never on the hot path, so it adds no latency."""
        src = self._last_input
        if not src:
            return
        self._show_loading(src, origin=self._last_origin, force_class="text",
                           **self._partial_metadata())

    def _maybe_add_result_actions_button(self, win):
        """Add a compact post-result actions menu for successful translations.

        The menu groups together alternate target-language retranslation,
        bilingual copy, and one-click rewrites (more concise / more formal /
        key-point summary) so the title bar stays compact even as we add more
        useful follow-up actions."""
        if not win or getattr(win, "_has_actions_btn", False):
            return
        if self._last_class == "code":
            return
        if self._last_input and is_single_word(self._last_input):
            return
        bar = getattr(win, "_btn_bar", None)
        mk = getattr(win, "_mk_bar_btn", None)
        if bar is None or mk is None:
            return
        try:
            win_v2 = bool(getattr(win, "_v2", False)) and ccv2 is not None
            if not win_v2:
                items = self._build_result_action_items()
                win._actions_items = items
                t = self.theme
                menu = tk.Menu(
                    win, tearoff=0,
                    bg=t.get("popup_bg", t["bg"]), fg=t["fg"],
                    activebackground=t["accent"], activeforeground="#ffffff",
                    bd=0, relief="flat",
                    font=("Microsoft YaHei UI", 9))
                for kind, label, cmd in items:
                    if kind == "sep":
                        menu.add_separator()
                    else:
                        menu.add_command(label=label, command=cmd)
                win._actions_menu = menu
            btn = mk(i18n.get("result.actions"), lambda: self._show_result_actions_menu(win))
            if win_v2:
                btn.pack(side="right", before=win._copy_btn, padx=(0, 4))
                win.bind("<Alt-Down>", lambda _e: (
                    btn.invoke() if not getattr(win, "_comparison", None) else "break"))
            else:
                btn.pack(side="right", padx=(0, 4))
            win._actions_btn = btn
            win._has_actions_btn = True
        except tk.TclError as exc:
            log_error("result_actions", exc)

    def _language_items(self):
        return {
            code: ("cmd", i18n.get("result.retranslate_to").format(
                language=self._language_display_name(code, *names)),
                lambda c=code: self._retranslate_to(c))
            for code, names in LANGUAGES.items()
        }

    def _build_result_action_items(self, win=None):
        """Legacy keeps a flat native menu. V2 uses a separate language page."""
        items = []
        if self._last_input:
            languages = self._language_items()
            if win is None:
                items.extend(languages.values())
                items.append(("sep", None, None))
            else:
                items.append(("cmd", i18n.get("result.compare"),
                              lambda: self._open_comparison(win)))
            document = getattr(win, "_document", None)
            multiple = document and document.multiple
            primary = multiple and document.primary.role == "translation"
            items.append(("cmd", i18n.get("result.bilingual_main" if primary
                                          else "result.copy_bilingual"),
                          self._copy_bilingual_result))
            if multiple:
                items.append(("cmd", i18n.get("result.bilingual_all"),
                              lambda: self._copy_bilingual_result(include_all=True)))
            items.append(("sep", None, None))
            if win is not None:
                recent = getattr(self, "_recent_retranslation", None)
                if recent in languages:
                    items.append(languages[recent])
                items.append(("languages", i18n.get("result.more_languages"), None))
                items.append(("sep", None, None))
        for mode in ("concise", "formal", "summary"):
            label_key = RESULT_ACTION_PROMPTS[mode][0]
            items.append((
                "cmd", i18n.get(label_key),
                (lambda m=mode: self._transform_result(m))))
        return items

    def _open_comparison(self, win):
        """Expand the same card without starting a job or touching its Text widget."""
        if win is not self.popup or not win._source_text or getattr(win, "_comparison", None):
            return
        source = win._source_text
        result = self._result_primary_text(win)
        document = getattr(win, "_document", None)
        unknown = document and document.primary.role == "unstructured"
        t = self._v2_window_theme()
        scale = self._ui_scale()
        pad = round(16 * scale)
        x, y = self._window_xy(win)
        rect = get_monitor_rect((x, y))
        mw, mh = ((rect[2] - rect[0], rect[3] - rect[1]) if rect else
                  (win.winfo_screenwidth(), win.winfo_screenheight()))
        w = min(mw - 12, round(760 * scale))
        stacked = w < round(640 * scale)
        short = len(source) < 100 and len(result) < 100
        height = round((448 if stacked else 376) * scale)
        if short:
            # A short paragraph can still wrap to several lines, especially
            # with a larger reading font. Reserve four lines per pane.
            line_h = win._text_font.metrics("linespace") + round(3 * scale)
            height = min(height, round((216 if stacked else 156) * scale)
                         + (8 if stacked else 4) * line_h)
        issues = getattr(win, "_issues", ())
        note = getattr(win, "_review_note", "")
        if issues or note:
            height += round((80 if issues else 34) * scale)
        h = min(mh - 16, max(win.winfo_height(), height))
        nx, ny = self._clamp_to_monitor(x, y, w, h, ref=(x, y))
        win._comparison_geometry = (win.winfo_width(), win.winfo_height(), x, y, nx, ny)
        win._v2_resizable = False
        panel = win._comparison = tk.Frame(win._bar.master, bg=t["bg"])
        panel.place(x=0, y=0, relwidth=1, relheight=1)
        header = tk.Frame(panel, bg=t["bg"])
        header.pack(fill="x", padx=pad, pady=(8, 6))
        logo = self._v2_logo_image(20)
        if logo:
            tk.Label(header, image=logo, bg=t["bg"], bd=0).pack(side="left", padx=(0, 8))
        title = self._v2_title_label(
            header, i18n.get("result.compare"), bg=t["bg"], accent=t["accent"],
            scale=scale, cache_tag="compare")
        title.pack(side="left")
        self._make_draggable((header, title), win)
        dismiss = self._v2_ghost_button(
            header, lambda: self._user_close_popup(win), icon="close", danger=True,
            tooltip=i18n.get("settings.label.close"))
        dismiss.pack(side="right")
        close = self._v2_soft_button(
            header, i18n.get("result.collapse"), lambda: self._close_comparison(win),
            ghost=True, tooltip="Esc")
        close.pack(side="right")
        tk.Frame(panel, bg=t["popup_border"], height=1).pack(fill="x", padx=pad)
        footer = tk.Frame(panel, bg=t["bg"])
        footer.pack(side="bottom", fill="x", padx=pad, pady=(6, 12))
        slot = tk.Frame(panel, bg=t["bg"], height=1)
        slot.pack(side="bottom", fill="x", padx=pad)
        columns = tk.Frame(panel, bg=t["bg"])
        columns.pack(fill="both", expand=True, padx=pad, pady=pad // 2)
        source_label = i18n.partial_label(i18n.get("result.source_label"), source,
                                          win._original_length)
        readers = []
        headings = []
        target_label = i18n.get("result.output_label" if unknown else "result.title")
        for index, (label, content) in enumerate(((source_label, source), (target_label, result))):
            row, col = (index, 0) if stacked else (0, index)
            columns.rowconfigure(row, weight=1, uniform="rows")
            columns.columnconfigure(col, weight=1, uniform="columns")
            pane = tk.Frame(columns, bg=t["bg"])
            pane.grid(row=row, column=col, sticky="nsew",
                      padx=(pad if col else 0, 0), pady=(pad if row else 0, 0))
            heading = tk.Frame(pane, bg=t["bg"])
            heading.pack(fill="x", pady=(0, 4))
            headings.append(heading)
            tk.Label(heading, text=label, anchor="w", bg=t["bg"], fg=t["accent"],
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
            text = tk.Text(pane, wrap="word", width=1, height=1, relief="flat",
                           bg=t["bg"], fg=t["fg"] if index else t["popup_hint"],
                           font=("Microsoft YaHei UI", self.cfg[CFG.FONT_SIZE]),
                           spacing2=round(3 * scale), highlightthickness=1, bd=0,
                           highlightcolor=t["accent"], highlightbackground=t["bg"], takefocus=1,
                           selectbackground=t["sel_bg"], selectforeground=t["fg"],
                           exportselection=False)
            readers.append(text)
            text.pack(fill="both", expand=True)
            text.insert("1.0", content)
            text.config(state="disabled")
            self._auto_text_scrollbar(text)

        def copy(button, content):
            label = button._copy_label
            key = "result.copied" if self._copy_text_content(content) else "result.copy_failed"
            set_label = getattr(button, "_chip_set", None) or (
                lambda value: button.configure(text=value))
            set_label(i18n.get(key))
            if getattr(button, "_reset", None):
                self.root.after_cancel(button._reset)

            def restore():
                button._reset = None
                if self.popup is win and button.winfo_exists():
                    set_label(label)

            button._reset = self.root.after(1200, restore)

        def add_copy(key, content, primary):
            label = i18n.get(key)
            button = self._v2_soft_button(
                footer, label, lambda: copy(button, content), primary=primary, ghost=not primary)
            button._copy_label = label
            button.pack(side="right", padx=(8, 0))
            return button

        copy_key = "history.copy_result" if unknown else "result.copy_translation"
        panel._translation = add_copy(copy_key, result, True)
        panel._bilingual = add_copy("result.copy_bilingual",
                                    self._bilingual_text(source, result, win._original_length), False)
        panel._source, panel._target = readers
        panel._review = (ReviewPanel(self, win, panel, slot, t, w - 2 * pad)
                         if issues or note else None)
        lookup = panel._lookup = WordLookup(
            self, win, panel, readers[0], headings[0], slot, t, scale, stacked, mh - 16)
        for index, reader in enumerate(readers):
            value = result if index else source
            block = (document.primary if index and document else
                     ResultBlock("plain", "", ((value, None),)))
            reader._paragraphs = [(1, block)]
            bind_copy_menu(self, reader, lambda value: copy(panel._translation, value),
                           lookup=None if index else lookup.button,
                           add_term=term_action(self, win, source=not index))

        # The original toolbar stays mapped under the comparison. Do not let
        # Tab activate an invisible button behind the reader.
        focus_order = [close, readers[0], lookup.button, readers[1]]
        if panel._review:
            focus_order.extend(panel._review.controls)
        last = [panel._translation, panel._bilingual, dismiss]

        def cycle_focus(event):
            visible = [w for w in (*focus_order, *lookup.controls, *last) if w.winfo_ismapped() and
                       (isinstance(w, tk.Text) or str(w.cget("state")) != "disabled")]
            if event.widget not in visible:
                close.focus_set()
                return "break"
            index = visible.index(event.widget)
            offset = -1 if event.state & 1 else 1
            visible[(index + offset) % len(visible)].focus_set()
            return "break"

        def bind_focus(widgets):
            for widget in widgets:
                widget.bind("<Tab>", cycle_focus)
                widget.bind("<Shift-Tab>", cycle_focus)

        panel._bind_focus = bind_focus
        bind_focus(focus_order + last)
        self._record_v2_size(win, w, h)
        win.geometry(f"{w}x{h}+{nx}+{ny}")
        self._remember_window_xy(win, nx, ny)
        self._apply_window_rounding(win)
        panel.lift()
        panel.update_idletasks()
        if issues:
            panel._review.show()
        close.focus_force()

    def _close_comparison(self, win):
        panel = getattr(win, "_comparison", None)
        if not panel or win is not self.popup:
            return
        if panel._lookup.word:
            panel._lookup.close()
        for button in (panel._translation, panel._bilingual):
            if getattr(button, "_reset", None):
                self.root.after_cancel(button._reset)
        w, h, ox, oy, nx, ny = win._comparison_geometry
        x, y = self._window_xy(win)
        if (x, y) == (nx, ny):
            x, y = ox, oy
        x, y = self._clamp_to_monitor(x, y, w, h, ref=(x, y))
        panel.destroy()
        win._comparison = None
        win._v2_resizable = True
        self._record_v2_size(win, w, h)
        win.geometry(f"{w}x{h}+{x}+{y}")
        self._remember_window_xy(win, x, y)
        self._apply_window_rounding(win)
        win._actions_btn.focus_set()

    def _show_result_actions_menu(self, win):
        # v2 gets a modern rounded dropdown; legacy keeps the native tk.Menu.
        if bool(getattr(win, "_v2", False)) and ccv2 is not None:
            self._show_v2_actions_menu(win)
            return
        menu = getattr(win, "_actions_menu", None)
        btn = getattr(win, "_actions_btn", None)
        if menu is None or btn is None:
            return
        try:
            x = btn.winfo_rootx()
            y = btn.winfo_rooty() + btn.winfo_height()
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _show_v2_actions_menu(self, win):
        btn = getattr(win, "_actions_btn", None)
        if btn is not None and win is self.popup:
            self._show_v2_menu(btn, self._build_result_action_items(win))

    def _show_v2_menu(self, anchor, items, *, line_anchor=None):
        """Shared toolbar and context menu. Keep the clicked text line unobscured."""
        existing = getattr(self, "_v2_actions_menu_win", None)
        if existing is not None and existing.winfo_exists():
            toggle = line_anchor is None and existing.master is anchor
            existing.destroy()
            if toggle:
                return
        if not items or not anchor.winfo_exists():
            return
        win = anchor.winfo_toplevel()

        pal = self._v2_palette()
        scale = self._ui_scale()
        colors = self._v2_tk_colors()
        panel = colors["panel"]
        sep_col = colors["border"]
        fg = ccv2.rgb_to_hex(pal["fg"])
        hover_bg = ccv2.rgb_to_hex(pal["menu_hover"])

        # Parenting to the invoking widget also retires the menu when a
        # comparison pane is collapsed without destroying the outer popup.
        menu = tk.Toplevel(anchor)
        menu.withdraw()
        menu.overrideredirect(True)
        menu.transient(win)
        menu._v2 = True
        menu._v2_resizable = False
        menu._v2_ring_draggable = False
        self._v2_actions_menu_win = menu

        def _close(restore=True):
            if self._v2_actions_menu_win is not menu:
                return "break"
            self._v2_actions_menu_win = None
            menu.destroy()
            if restore and anchor.winfo_exists() and anchor.winfo_ismapped():
                anchor.focus_force()
            return "break"

        def _on_destroy(_e=None):
            if _e.widget is menu and getattr(self, "_v2_actions_menu_win", None) is menu:
                self._v2_actions_menu_win = None
        menu.bind("<Destroy>", _on_destroy, add="+")

        radius = ccv2.scaled(14, scale)
        card = self._rounded_shell(menu, radius, panel, sep_col)
        inner = tk.Frame(card, bg=panel, bd=0, highlightthickness=0)
        inner.pack(fill="both", expand=True,
                   padx=ccv2.scaled(6, scale), pady=ccv2.scaled(6, scale))
        FONT = ("Microsoft YaHei UI", 10)

        ipadx = ccv2.scaled(12, scale)
        ipady = ccv2.scaled(6, scale)
        rows = []
        active = 0
        languages = False

        def select(index):
            nonlocal active
            active = index % len(rows)
            for i, (row, _, _) in enumerate(rows):
                row.config(bg=hover_bg if i == active else panel)
            return "break"

        def invoke(index):
            if self._v2_actions_menu_win is not menu:
                return "break"
            _, kind, cmd = rows[index]
            if kind in ("languages", "back"):
                render(kind == "languages")
            else:
                _close()
                if anchor.winfo_exists() and (line_anchor is not None or self.popup is win):
                    cmd()
            return "break"

        def render(language_page):
            nonlocal languages
            languages = language_page
            for item in inner.winfo_children():
                item.destroy()
            rows.clear()
            choices = ([("back", "‹  " + i18n.get("result.back"), None),
                        ("sep", None, None), *self._language_items().values()]
                       if languages else items)
            for kind, label, cmd in choices:
                if kind == "sep":
                    tk.Frame(inner, bg=sep_col, height=1).pack(
                        fill="x", padx=ipadx, pady=ccv2.scaled(4, scale))
                    continue
                if kind == "languages":
                    label += "    ›"
                row = tk.Label(inner, text=label, bg=panel, fg=fg, anchor="w",
                               font=FONT, padx=ipadx, pady=ipady, cursor="hand2",
                               bd=0, highlightthickness=0)
                index = len(rows)
                rows.append((row, kind, cmd))
                row.pack(fill="x")
                row.bind("<Enter>", lambda e, i=index: select(i))
                row.bind("<Motion>", lambda e, i=index: select(i))
                row.bind("<Button-1>", lambda e, i=index: invoke(i))
            select(1 if languages else 0)
            menu.update_idletasks()
            ci = int(getattr(menu, "_card_inset", radius))
            w = max(card.winfo_reqwidth() + 2 * ci, round(188 * scale))
            h = card.winfo_reqheight() + 2 * ci
            if line_anchor is None:
                ref = anchor.winfo_rootx(), anchor.winfo_rooty()
                x = ref[0] + anchor.winfo_width() - w
                y = ref[1] + anchor.winfo_height() + round(6 * scale)
            else:
                left, top, bottom = line_anchor
                ref = (left, top)
                gap = round(4 * scale)
                bounds = get_monitor_rect(ref)
                x, y = left + gap, bottom + gap
                if bounds and x + w > bounds[2]:
                    x = left - gap - w
                if bounds and y + h > bounds[3]:
                    y = top - gap - h
            x, y = self._clamp_to_monitor(x, y, w, h, ref=ref)
            self._record_v2_size(menu, w, h)
            menu.geometry(f"{w}x{h}+{x}+{y}")
            menu.update_idletasks()
            menu._round_redraw()
            return "break"

        render(False)
        menu.deiconify()
        menu.update_idletasks()
        menu._round_redraw()
        menu.attributes("-topmost", True)
        menu.lift()
        menu.focus_force()
        menu.bind("<Up>", lambda e: select(active - 1))
        menu.bind("<Down>", lambda e: select(active + 1))
        menu.bind("<Home>", lambda e: select(0))
        menu.bind("<End>", lambda e: select(-1))
        menu.bind("<Right>", lambda e: render(True) if rows[active][1] == "languages" else "break")
        menu.bind("<Left>", lambda e: render(False) if languages else "break")
        menu.bind("<Return>", lambda e: invoke(active))
        menu.bind("<KP_Enter>", lambda e: invoke(active))
        menu.bind("<space>", lambda e: invoke(active))
        menu.bind("<Tab>", lambda e: _close())
        menu.bind("<Escape>", lambda e: render(False) if languages else _close())
        menu.bind("<FocusOut>", lambda e: _close(False) if e.widget is menu else None)

    def _retranslate_to(self, code, *, label=None, ignore_terms=False):
        win = self.popup
        src = getattr(win, "_source_text", self._last_input)
        prompt = DIRECTION_MODES.get(f"to_{code}")
        if not win or not src or not prompt or getattr(win, "_action_busy", False) is True:
            return
        if label is None:
            self._recent_retranslation = code
            names = LANGUAGES.get(code, (code, code))
            label = i18n.get("result.retranslate_to").format(
                language=self._language_display_name(code, *names))
        options = text_options(
            getattr(self, "_glossary", None), src, direction=f"to_{code}",
            language=i18n.get_language(), content_class=self._last_class,
            origin=self._last_origin, proofread=getattr(self, "_last_proofread", False),
            action="retranslate", ignore_terms=ignore_terms)
        win._pending_terms = options
        prompt += SYSTEM_SUFFIX + options.instructions
        self._set_result_actions_busy(win, True)
        selection = self._provider_selection()
        snapshot = self._request_snapshot(
            src, prompt, selection, source_text=src, action="retranslate",
            direction=f"to_{code}")
        threading.Thread(
            target=self._do_retranslate,
            args=(src, prompt, label, selection, win, snapshot),
            kwargs={"cancel_event": getattr(self, "_provider_cancel_event", None)},
            daemon=True).start()

    def _do_retranslate(self, src, prompt, label, selection=None,
                        expected_win=None, snapshot=None, *, cancel_event=None):
        try:
            ok, result = self._call_model(
                src, prompt, selection,
                cancel_event=cancel_event,
                **({"snapshot": snapshot} if snapshot is not None else {}))
        except Exception as e:
            ok, result = False, i18n.get("error.unexpected").format(error=e)
        if cancel_event is not None and cancel_event.is_set():
            return
        self.root.after(
            0, lambda: self._apply_retranslation(
                ok, result, label, expected_win))

    def _apply_retranslation(self, ok, result, label, expected_win=None):
        if expected_win is not None and self.popup is not expected_win:
            return
        win = expected_win or self.popup
        if not win or not getattr(win, "_text", None):
            return
        options = getattr(win, "_pending_terms", None)
        win._pending_terms = None
        if ok:
            # Append below the existing translation with a labelled divider,
            # preserving the original result (like the code-explanation flow).
            if expected_win is None:
                self._append_result_section(label, result)
            else:
                self._append_result_section(label, result, win, options=options)
        else:
            self._show_action_error(win)
        self._set_result_actions_busy(win, False)

    def _current_popup_text(self):
        if self.popup and getattr(self.popup, "_text", None):
            document = getattr(self.popup, "_document", None)
            if isinstance(document, ResultDocument):
                return document.text
            return self.popup._text.get("1.0", "end-1c")
        return ""

    def _result_primary_text(self, win):
        """The main translation, snapshotted before any follow-up section is
        appended. Rewrites always transform this original result rather than the
        growing popup text, so chaining actions never compounds earlier output.
        Captured lazily on first use."""
        val = getattr(win, "_primary_result", None)
        if val is None:
            val = self._current_popup_text()
            win._primary_result = val
        return val

    def _language_display_name(self, code, zh_name, en_name):
        """The menu-facing name for a target language, honouring the app UI
        language (Chinese shown as 中文/Chinese, others by their own name)."""
        if i18n.get_language() == "en_US":
            return i18n.get("result.language_chinese") if code == "zh" else en_name
        return zh_name

    def _append_result_section(self, label, addition, expected_win=None, *, options=None):
        """Append a follow-up section (rewrite / retranslation) below the current
        result with a labelled divider, mirroring the code-explanation flow: the
        existing translation is preserved and the new output is added beneath it.
        Follow-up sections are annotations, so they are not written to history."""
        if expected_win is not None and self.popup is not expected_win:
            return
        win = expected_win or self.popup
        if not win or not getattr(win, "_text", None):
            return
        # Snapshot the primary result before mutating the visible text so later
        # rewrites still transform the original translation.
        self._result_primary_text(win)
        divider = i18n.get("result.section_divider").format(label=label)
        document = getattr(win, "_document", None)
        if isinstance(document, ResultDocument):
            document = document.append(label, addition or "", divider, options=options)
            combined = document.raw
            self._prepare_result_content(win, combined, document)
        else:
            base = getattr(win._text, "_raw_message", None) or self._current_popup_text()
            combined = base + divider + (addition or "")
        if getattr(win._text, "_rich", False):
            win._text._rich_highlight = True
        self._set_popup_text(combined, resize=True, append=True)
        self._remember_result(True, self._result_title(True), combined)

    def _copy_text_content(self, content):
        try:
            pyperclip.copy(content)
            return True
        except Exception as e:
            log_error("copy_text", e)
            return False

    def _flash_popup_button(self, attr, busy_text, reset_text, delay=1200):
        win = self.popup
        btn = getattr(win, attr, None) if win else None
        if btn is None:
            return
        show = getattr(btn, "_chip_set", None) or (lambda label: btn.config(text=label))
        show(busy_text)
        token = getattr(btn, "_feedback_job", None)
        if token:
            self.root.after_cancel(token)

        def reset():
            btn._feedback_job = None
            if self.popup is win and btn.winfo_exists():
                show(getattr(win, "_copy_label", reset_text) if attr == "_copy_btn" else reset_text)

        btn._feedback_job = self.root.after(delay, reset)

    @staticmethod
    def _bilingual_text(source, result, original_length=None, *, include_all=False):
        if not source:
            return result
        label = i18n.partial_label(i18n.get("result.source_label"), source, original_length)
        target = i18n.get("result.all_results" if include_all else "result.output_label")
        return f"{label}:\n{source}\n\n{target}:\n{result}"

    def _copy_bilingual_result(self, *, include_all=False):
        win = self.popup
        if win is None:
            return
        result = self._current_popup_text() if include_all else self._result_primary_text(win)
        if result:
            self._copy_card_text(win, self._bilingual_text(
                getattr(win, "_source_text", self._last_input), result,
                getattr(win, "_original_length", None), include_all=include_all))

    def _transform_result(self, mode):
        item = RESULT_ACTION_PROMPTS.get(mode)
        win = self.popup
        if not item or not win or not getattr(win, "_text", None):
            return
        # Rewrites transform the original translation (primary snapshot), not the
        # growing popup text, so chaining actions never compounds earlier output.
        primary = self._result_primary_text(win)
        if not primary:
            return
        label = i18n.get(item[0])
        self._set_result_actions_busy(win, True)
        selection = self._provider_selection()
        snapshot = self._request_snapshot(
            primary, item[1], selection, source_text=primary, action="rewrite:" + mode)
        threading.Thread(target=self._do_transform_result,
                         args=(mode, primary, label, selection, win, snapshot),
                         daemon=True).start()

    def _do_transform_result(self, mode, current, label, selection=None,
                             expected_win=None, snapshot=None):
        prompt = snapshot.request.system_prompt if snapshot is not None else (
            RESULT_ACTION_PROMPTS.get(mode, ("", ""))[1])
        try:
            ok, result = self._call_model(
                current, prompt, selection,
                **({"snapshot": snapshot} if snapshot is not None else {}))
        except Exception as e:
            ok, result = False, i18n.get("error.unexpected").format(error=e)
        self.root.after(
            0, lambda: self._apply_result_transform(
                ok, result, label, expected_win))

    def _apply_result_transform(self, ok, result, label, expected_win=None):
        if expected_win is not None and self.popup is not expected_win:
            return
        win = expected_win or self.popup
        if not win or not getattr(win, "_text", None):
            return
        if ok:
            # Append below the existing translation with a labelled divider,
            # preserving the original result (like the code-explanation flow).
            if expected_win is None:
                self._append_result_section(label, result)
            else:
                self._append_result_section(label, result, win)
        else:
            self._show_action_error(win)
        self._set_result_actions_busy(win, False)

    def _explain_code_in_result(self):
        """Button handler: explain the code in the current result. Runs the
        model off the main thread so the UI stays responsive; this is a
        user-initiated action, not on the translation hot path, so it never
        affects translation speed."""
        win = self.popup
        if not win or not getattr(win, "_text", None):
            return
        btn = getattr(win, "_explain_btn", None)
        if btn is not None:
            try:
                btn.config(text=i18n.get("result.explaining"), state="disabled", cursor="watch")
            except Exception:
                pass
        self._result_primary_text(win)
        base = getattr(win._text, "_raw_message", None) or win._text.get("1.0", "end-1c")
        src = self._last_input or base
        selection = self._provider_selection()
        snapshot = self._request_snapshot(
            src, CODE_EXPLAIN_APPEND_PROMPT, selection, source_text=src,
            content_class="mixed", action="explain_code")
        threading.Thread(
            target=self._do_explain_code,
            args=(src, base, selection, win, snapshot),
            daemon=True).start()

    def _do_explain_code(self, src, base, selection=None,
                         expected_win=None, snapshot=None):
        try:
            ok, explanation = self._call_model(
                src, CODE_EXPLAIN_APPEND_PROMPT, selection,
                **({"snapshot": snapshot} if snapshot is not None else {}))
        except Exception as e:
            ok, explanation = False, i18n.get("error.unexpected").format(error=e)
        self.root.after(
            0, lambda: self._append_code_explanation(
                ok, base, explanation, expected_win))

    def _append_code_explanation(self, ok, base, explanation,
                                 expected_win=None):
        if expected_win is not None and self.popup is not expected_win:
            return
        win = expected_win or self.popup
        if not win or not getattr(win, "_text", None):
            return
        btn = getattr(win, "_explain_btn", None)
        if not ok:
            if btn is not None:
                try:
                    btn.config(text=i18n.get("result.explain"), state="normal",
                               cursor="hand2")
                except Exception:
                    pass
            self._show_action_error(win)
            return
        self._append_result_section(i18n.get("result.title_code"), explanation, win)
        if btn is not None:
            try:
                btn.config(text=i18n.get("result.explained"), state="disabled",
                           cursor="arrow")
            except Exception:
                pass

    # ---------- Popup ----------
