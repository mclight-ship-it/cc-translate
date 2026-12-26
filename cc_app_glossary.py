"""Main-thread Tk windows for the personal glossary. Translation stays with the caller."""

from dataclasses import replace
import tkinter as tk
from tkinter import messagebox, ttk

import i18n
from cc_app_sections import text_action
from cc_app_settings import _SettingsViewport
from cc_core import POPUP_CORNER_RADIUS, V2_CORNER_RADIUS
from cc_glossary import DuplicateTerm, GlossaryError, InvalidTerm, Term, match_terms
from win32util import get_monitor_rect


_FONT = "Microsoft YaHei UI"


def open_glossary(app):
    """Open or refresh the single glossary manager on the Tk thread."""
    win = getattr(app, "glossary_win", None)
    if win is not None and win.winfo_exists():
        win.reload()
        app._bring_to_front(win)
        win.search.focus_set()
        return win
    return _Manager(app)


def edit_term(app, *, direction, source="", target="", owner=None, on_retranslate=None):
    """Start a new entry from just the selected side; never infer the other side."""
    term = Term(direction, source, "" if source else target)
    return _edit(app, term, owner, on_retranslate)


def _edit(app, term, owner, on_retranslate=None, *, previous=None):
    win = getattr(app, "_term_editor", None)
    if win is not None and win.winfo_exists():
        # A second invocation must not reassign a draft (or its callback) to a new result.
        focus = win.focus_lastfor()
        app._bring_to_front(win)
        win.sync()
        focus.focus_force()
        return win
    return _Editor(app, term, previous, owner, on_retranslate)


def _describe(term):
    direction = i18n.get("glossary." + term.direction)
    value = f"[{i18n.get('glossary.keep')}]" if term.keep else term.preferred
    prefix = "" if term.enabled else f"[{i18n.get('glossary.disabled')}]  "
    return f"{prefix}{direction}     {term.source}  →  {value}"


def _confirm(win, message):
    return messagebox.askokcancel(i18n.get("glossary.title"), message, parent=win,
                                  default=messagebox.CANCEL, icon=messagebox.WARNING)


def _key(widget, sequence, action):
    widget.bind(sequence, lambda _event: (action(), "break")[1])


def _enable(button, enabled):
    button.configure(state="normal" if enabled else "disabled", takefocus=enabled,
                     cursor="hand2" if enabled else "arrow")


class _Window(tk.Toplevel):
    def __init__(self, app, ref, title, width, owner=None):
        super().__init__(app.root)
        self.withdraw()
        self.overrideredirect(True)
        self.app, self.owner = app, owner
        setattr(app, ref, self)
        self._traces = []

        def destroyed(event):
            if event.widget is not self:
                return
            for var, token in self._traces:
                var.trace_remove("write", token)
            self._traces.clear()
            if getattr(app, ref, None) is self:
                setattr(app, ref, None)

        self.bind("<Destroy>", destroyed, add="+")
        self.protocol("WM_DELETE_WINDOW", self.close)
        _key(self, "<Escape>", self.close)
        self._v2 = app._v2_popup_on()
        self._v2_resizable = False
        self.scale = app._ui_scale()
        self.theme = t = app._v2_window_theme() if self._v2 else app.theme
        self.bg = t["settings_bg"]
        app._apply_taskbar_identity(self, title)
        center = None
        if owner is not None and owner.winfo_exists() and owner.winfo_ismapped():
            self.transient(owner)
            x, y = app._window_xy(owner)
            center = (x + owner.winfo_width() // 2, y + owner.winfo_height() // 2)
        self.bounds = get_monitor_rect(center) or (
            0, 0, self.winfo_screenwidth(), self.winfo_screenheight())
        left, top, right, bottom = self.bounds
        self.center = center or ((left + right) // 2, (top + bottom) // 2)
        self.width = min(self.px(width), right - left - 12)
        self.pad = self.px(16 if self.width >= self.px(360) else 8)
        self.gap = self.px(4 if bottom - top < self.px(300) else 8)
        radius = V2_CORNER_RADIUS if self._v2 else POPUP_CORNER_RADIUS
        self.card = app._rounded_shell(self, radius, self.bg, t["popup_border"])
        self.inset = getattr(self, "_card_inset", radius)
        self.inner = self.width - 2 * (self.inset + self.pad)
        header = tk.Frame(self.card, bg=self.bg)
        header.pack(fill="x", padx=self.pad, pady=self.gap)
        if self._v2:
            app._v2_brand_header(
                header, self, title=title, subtitle=None, font=_FONT, scale=self.scale,
                bg=self.bg, hint=t["popup_hint"], accent=t["accent"], cache_tag="glossary",
                on_close=self.close)
        else:
            label = tk.Label(header, text=title, bg=self.bg, fg=t["settings_fg"],
                             font=(_FONT, 11, "bold"))
            label.pack(side="left")
            text_action(header, i18n.get("ui.close"), self.close, t).pack(side="right")
            app._make_draggable((header, label), self)
        tk.Frame(self.card, bg=t["popup_border"], height=1).pack(fill="x", padx=self.pad)
        self.footer = tk.Frame(self.card, bg=self.bg)
        self.footer.pack(side="bottom", fill="x", padx=self.pad, pady=self.gap)

    def px(self, size):
        return round(size * self.scale)

    def watch(self, var, callback):
        self._traces.append((var, var.trace_add("write", callback)))

    def show(self, height, focus):
        left, top, right, bottom = self.bounds
        height = min(height, bottom - top - 12)
        x = max(left + 6, min(self.center[0] - self.width // 2, right - self.width - 6))
        y = max(top + 6, min(self.center[1] - height // 2, bottom - height - 6))
        self.app._reveal_rounded_window(self, self.width, height, x, y)
        focus.focus_force()

    def close(self):
        self.destroy()
        owner = self.owner
        if owner is None or not owner.winfo_exists() or not owner.winfo_ismapped():
            return
        if owner is getattr(self.app, "glossary_win", None):
            owner.listbox.focus_force()
        elif owner is getattr(self.app, "popup", None):
            panel = getattr(owner, "_comparison", None)
            if panel is not None:
                (panel._target if self.from_target else panel._source).focus_force()
            else:
                getattr(owner, "_text", owner).focus_force()

    def button(self, parent, key, command, **style):
        if self._v2:
            return self.app._v2_soft_button(parent, i18n.get(key), command, **style)
        return text_action(parent, i18n.get(key), command, self.theme)

    def actions(self, left, middle, right):
        """Keep the primary action visible, even at 200% on a narrow work area."""
        self.footer.columnconfigure(0, weight=1)
        left.grid(row=1, column=0, sticky="w")
        right.grid(row=1, column=2, sticky="e")
        if middle is not None:
            needed = sum(b.winfo_reqwidth() for b in (left, middle, right)) + 2 * self.gap
            if needed > self.inner:
                middle.grid(row=0, column=0, columnspan=3, sticky="e", pady=(0, self.gap))
            else:
                middle.grid(row=1, column=1, padx=self.gap)

    def field(self, parent, var):
        t = self.theme
        options = dict(width=1, textvariable=var, fg=t["fg"], bg=t["list_bg"],
                       insertbackground=t["fg"], selectbackground=t["sel_bg"],
                       selectforeground=t["fg"], disabledbackground=t["list_bg"],
                       disabledforeground=t["popup_hint"], exportselection=False,
                       font=(_FONT, 10), relief="flat", bd=0)
        if self._v2:
            import cc_ui_v2 as ui
            palette = self.app._v2_palette()
            field = ui.rgb_to_hex(palette["field"])
            options.update(bg=field, disabledbackground=field)
            canvas = tk.Canvas(parent, bg=self.bg, width=1, height=self.px(38),
                               highlightthickness=0, bd=0, takefocus=0)
            canvas.pack(fill="x", expand=True)
            entry = tk.Entry(canvas, highlightthickness=0, **options)
            face = canvas.create_image(0, 0, anchor="nw")
            slot = canvas.create_window(self.px(12), self.px(19), anchor="w", window=entry)

            def paint(_event):
                w, h = canvas.winfo_width(), canvas.winfo_height()
                image, _ = ui.bake_input_field(w, h, self.px(7), palette, self.scale,
                                               focused=entry.focus_displayof() is entry)
                canvas.image = ui.to_photo(image, master=canvas)
                canvas.itemconfigure(face, image=canvas.image)
                canvas.itemconfigure(slot, width=max(1, w - self.px(24)))

            canvas.bind("<Configure>", paint)
            canvas.bind("<Button-1>", lambda _event: entry.focus_set())
            entry.bind("<FocusIn>", paint)
            entry.bind("<FocusOut>", paint)
        else:
            entry = tk.Entry(parent, highlightbackground=t["popup_border"],
                             highlightcolor=t["accent"], highlightthickness=1, **options)
            entry.pack(fill="x", expand=True, ipady=self.px(5))
        entry.bind("<FocusIn>", lambda _e: self.app._apply_ime_composition_font(
            entry, _FONT, 10), add="+")
        _key(entry, "<Control-a>", lambda: entry.selection_range(0, "end"))
        return entry

    def note(self, parent, width):
        return tk.Label(parent, bg=self.bg, fg=self.theme["popup_hint"], font=(_FONT, 9),
                        anchor="w", justify="left", wraplength=max(1, width - 4), bd=0)


class _Manager(_Window):
    def __init__(self, app):
        super().__init__(app, "glossary_win", i18n.get("glossary.title"), 632)
        self.rows = self.visible = ()
        self.error = None
        t = self.theme
        top = tk.Frame(self.card, bg=self.bg)
        top.pack(fill="x", padx=self.pad, pady=self.gap)
        self.add = self.button(top, "glossary.add", self._add, primary=True)
        self.add.pack(side="right", padx=(self.gap, 0))
        tk.Label(top, text=i18n.get("ui.search"), bg=self.bg, fg=t["popup_hint"],
                 font=(_FONT, 9)).pack(side="left", padx=(0, self.gap))
        self.query = tk.StringVar(self)
        self.search = self.field(top, self.query)
        self.delete = self.button(self.footer, "glossary.delete", self._delete,
                                  danger=True, ghost=True)
        self.toggle = self.button(self.footer, "glossary.disable", self._toggle)
        self.edit = self.button(self.footer, "glossary.edit", self._edit)
        self.actions(self.delete, self.toggle, self.edit)
        line = tk.Frame(self.card, bg=self.bg)
        line.pack(side="bottom", fill="x", padx=self.pad, pady=(self.gap, 0))
        retry = text_action(line, i18n.get("glossary.reload"), self.reload, t)
        retry.pack(side="right")
        self.status = self.note(line, self.inner - retry.winfo_reqwidth())
        self.status.pack(side="left", fill="x", expand=True)

        body = tk.Frame(self.card, bg=t["list_bg"], padx=self.gap, pady=self.gap)
        body.pack(fill="both", expand=True, padx=self.pad)
        self.listbox = lb = tk.Listbox(
            body, width=1, height=1, activestyle="none", exportselection=False,
            font=(_FONT, 11), bg=t["list_bg"], fg=t["fg"], selectbackground=t["list_sel"],
            selectforeground=t["fg"], selectborderwidth=0, highlightcolor=t["accent"],
            highlightbackground=t["list_bg"], bd=0, highlightthickness=1)

        def autohide(scroll, side, fill):
            def changed(first, last):
                scroll.set(first, last)
                if float(first) <= 0 and float(last) >= 1:
                    scroll.pack_forget()
                elif not scroll.winfo_manager() and lb.winfo_height() > 1:
                    scroll.pack(side=side, fill=fill, before=lb)
            return changed

        for axis, side, fill, view in (("Vertical", "right", "y", lb.yview),
                                       ("Horizontal", "bottom", "x", lb.xview)):
            scroll = ttk.Scrollbar(body, orient=axis.lower(), command=view, takefocus=0,
                                   style=f"CC.{axis}.TScrollbar")
            lb.configure(**{fill + "scrollcommand": autohide(scroll, side, fill)})
        lb.pack(fill="both", expand=True)
        lb.bind("<<ListboxSelect>>", self._buttons)
        _key(lb, "<Double-Button-1>", self._edit)
        _key(lb, "<Return>", self._edit)
        _key(lb, "<Delete>", self._delete)
        _key(self.search, "<Down>", lb.focus_set)
        _key(self.search, "<Return>", self._edit)
        _key(self, "<Control-f>", self._find)
        _key(self, "<Control-n>", self._add)
        _key(self, "<F5>", self.reload)
        self.watch(self.query, self._filter)
        self.reload()
        self.show(self.px(392), self.search)

    def _find(self):
        self.search.focus_set()
        self.search.selection_range(0, "end")

    def _selected(self):
        selection = self.listbox.curselection()
        return self.visible[selection[0]] if selection else None

    def reload(self, select=None):
        try:
            self.rows = self.app._glossary.entries()
            self.error = None
        except GlossaryError as exc:
            self.error = exc.code  # Keep the last good snapshot, but don't edit stale rows.
        self._filter(select=select)

    def _filter(self, *_args, select=None):
        select = select or self._selected()
        query = self.query.get().strip().casefold()
        self.visible = [t for t in self.rows if query in t.source.casefold()
                        or query in t.preferred.casefold()]
        lb = self.listbox
        lb.delete(0, "end")
        if self.visible:
            lb.insert("end", *map(_describe, self.visible))
            index = self.visible.index(select) if select in self.visible else 0
            lb.selection_set(index)
            lb.activate(index)
            lb.see(index)
        self._buttons()

    def _buttons(self, _event=None):
        term = self._selected()
        writable = self.error not in ("read", "conflict")
        _enable(self.add, writable)
        for button in (self.delete, self.toggle, self.edit):
            _enable(button, writable and term is not None)
        label = i18n.get("glossary.enable" if term and not term.enabled else "glossary.disable")
        if self.toggle.cget("text") != label:
            if hasattr(self.toggle, "_chip_set"):
                self.toggle._chip_set(label)
            else:
                self.toggle.configure(text=label)
        if self.error:
            key = self.error + "_error"
        elif not self.rows:
            key = "empty"
        else:
            key = "count" if self.visible else "no_matches"
        self.status.configure(
            text=i18n.get("glossary." + key).format(shown=len(self.visible), total=len(self.rows)),
            fg=self.theme["status_err" if self.error else "popup_hint"])

    def _add(self):
        if self.add.cget("state") != "disabled":
            edit_term(self.app, direction="en-zh", owner=self)

    def _edit(self):
        term = self._selected()
        if term and self.edit.cget("state") != "disabled":
            _edit(self.app, term, self, previous=term)

    def _toggle(self):
        term = self._selected()
        if not term or self.toggle.cget("state") == "disabled":
            return
        try:
            changed = replace(term, enabled=not term.enabled)
            self.reload(self.app._glossary.save(changed, previous=term))
        except GlossaryError as exc:
            self.error = exc.code
            self._buttons()

    def _delete(self):
        term = self._selected()
        if not term or self.delete.cget("state") == "disabled":
            return
        if not _confirm(self, i18n.get("glossary.confirm_delete").format(term=_describe(term))):
            return
        if self.app.glossary_win is not self:
            return
        try:
            self.app._glossary.remove(term)
            self.reload()
        except GlossaryError as exc:
            self.error = exc.code
            self._buttons()


class _Editor(_Window):
    def __init__(self, app, term, previous, owner, on_retranslate):
        title = i18n.get("glossary.edit_title" if previous else "glossary.add")
        super().__init__(app, "_term_editor", title, 466, owner)
        self.previous = previous
        self.from_target = bool(term.target and not term.source)
        self.original = getattr(owner, "_source_text", None)
        self.initial_direction = term.direction
        self.on_retranslate = on_retranslate
        self.saving = False
        self.direction = tk.StringVar(self, term.direction)
        self.keep = tk.BooleanVar(self, term.keep)
        self.source = tk.StringVar(self, term.source)
        self.target = tk.StringVar(self, term.target)

        # Reserve the wrapped error text up front so a failed save cannot scroll
        # the focused field out of the viewport.
        line = tk.Frame(self.card, bg=self.bg)
        line.pack(side="bottom", fill="x", padx=self.pad)
        self.status = self.note(line, self.inner)
        height = 0
        for key in ("invalid", "read_error", "write_error", "conflict_error", "local"):
            self.status.configure(text=i18n.get("glossary." + key))
            height = max(height, self.status.winfo_reqheight())
        line.configure(height=height)
        line.pack_propagate(False)
        self.status.pack(fill="both", expand=True)
        form = _SettingsViewport(self.card, self.bg)
        form.area.pack(fill="both", expand=True, padx=self.pad, pady=self.gap)
        self._choices(form.body, self.direction, (("en-zh", "en-zh"), ("zh-en", "zh-en")))
        label = self.note(form.body, self.inner)
        label.configure(text=i18n.get("glossary.source"))
        label.pack(fill="x", pady=(self.gap, 0))
        self.source_field = self.field(form.body, self.source)
        self._choices(form.body, self.keep, ((False, "translate"), (True, "keep")))
        self.target_field = self.field(form.body, self.target)
        form.bind_controls(self)
        cancel = self.button(self.footer, "ui.cancel", self.close, ghost=True)
        self.rerun = None
        if on_retranslate is not None and self.original:
            self.rerun = self.button(self.footer, "glossary.retranslate",
                                     lambda: self._save(retranslate=True))
        self.save = self.button(self.footer, "ui.save", self._save, primary=True)
        self.actions(cancel, self.rerun, self.save)
        self.footer.lift()  # Tab through the form before its actions.
        for entry in (self.source_field, self.target_field):
            _key(entry, "<Return>", self._save)
        _key(self, "<Control-s>", self._save)
        for var in (self.direction, self.keep, self.source):
            self.watch(var, self.sync)
        self.bind("<FocusIn>", lambda e: self.sync() if e.widget is self else None, add="+")
        self.sync()
        self.update_idletasks()
        height = self.card.winfo_reqheight() + form.body.winfo_reqheight() + 2 * self.inset
        focus = self.target_field if term.source and not previous else self.source_field
        self.show(height, focus)

    def _choices(self, parent, var, options):
        row = tk.Frame(parent, bg=self.bg)
        row.pack(fill="x", pady=(self.gap, self.px(3)))
        t = self.theme
        buttons = []
        for value, key in options:
            button = tk.Radiobutton(
                row, text=i18n.get("glossary." + key), variable=var, value=value,
                font=(_FONT, 10), bg=t["list_bg"], fg=t["fg"], selectcolor=t["list_sel"],
                activeforeground=t["fg"], activebackground=t["btn_active"],
                indicatoron=False, bd=0, relief="flat", offrelief="flat", cursor="hand2",
                padx=self.gap, pady=self.px(5), takefocus=1, highlightthickness=1,
                highlightbackground=self.bg, highlightcolor=t["accent"])
            _key(button, "<Return>", button.invoke)
            buttons.append(button)
        stacked = sum(b.winfo_reqwidth() for b in buttons) > self.inner - self.px(12)
        for button in buttons:
            button.pack(side="top" if stacked else "left", fill="x", expand=True)

    def _can_rerun(self, term):
        return (self.on_retranslate is not None and self.owner is not None
                and self.owner is getattr(self.app, "popup", None) and self.owner.winfo_exists()
                and self.original and self.original == getattr(self.owner, "_source_text", None)
                and term.direction == self.initial_direction
                and bool(match_terms(self.original, term.direction, (term,))))

    def sync(self, *_args):
        keep = self.keep.get()
        self.target_field.configure(state="disabled" if keep else "normal", takefocus=not keep)
        if self.rerun is not None:
            candidate = Term(self.direction.get(), self.source.get().strip(), keep=True)
            _enable(self.rerun, self._can_rerun(candidate))

    def _save(self, retranslate=False):
        if self.saving or self.app._term_editor is not self:
            return
        term = Term(self.direction.get(), self.source.get(), self.target.get(), self.keep.get(),
                    self.previous.enabled if self.previous else True)
        if retranslate and not self._can_rerun(replace(term, source=term.source.strip())):
            self.sync()
            return
        store = self.app._glossary
        self.saving = True
        try:
            try:
                saved = store.save(term, previous=self.previous)
            except DuplicateTerm as exc:
                prompt = i18n.get("glossary.duplicate").format(
                    old=_describe(exc.existing), new=_describe(term))
                if not _confirm(self, prompt) or self.app._term_editor is not self:
                    return
                # The file could have changed while the confirmation was visible.
                if exc.existing not in store.entries():
                    raise GlossaryError("conflict")
                saved = store.save(term, previous=self.previous, overwrite=True)
        except (InvalidTerm, GlossaryError) as exc:
            key = "invalid" if isinstance(exc, InvalidTerm) else exc.code + "_error"
            self.status.configure(text=i18n.get("glossary." + key), fg=self.theme["status_err"])
            return
        finally:
            self.saving = False

        manager = getattr(self.app, "glossary_win", None)
        if manager is not None and manager.winfo_exists():
            manager.reload(saved)
        self.close()
        if retranslate and self._can_rerun(saved):
            self.on_retranslate(saved)
