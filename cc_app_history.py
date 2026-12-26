"""cc_app_history — the translation-history window for CC Translate.

Like the other cc_app_* mixins this imports only leaf modules (tkinter, i18n,
cc_rich) and the shared foundation (cc_core) at import time, so there is no
import cycle: translator.pyw imports this module, never the other way round at
module load.

The history *data layer* (load_history/add_history/clear_history, HISTORY_PATH)
and the shared config-label helpers (get_history_filter_labels and the
history_entry_* / filter_history_entries helpers) deliberately stay in
translator.pyw — the unit tests mutate ``tr.HISTORY_PATH`` and patch ``tr.os`` /
``tr.log_error`` against those exact names, and the label helpers belong to a
shared family also used by Settings. The four window methods that need them do a
*lazy* ``import translator as _tr`` at call time (long after both modules have
finished loading, so it is a cheap sys.modules lookup with no cycle) and call
``_tr.load_history()`` etc. This keeps the data/label seam — and every test that
depends on it — exactly where it was.
"""

import tkinter as tk
from tkinter import font as tkfont, messagebox, ttk

import i18n

from cc_rich import INSTANT_RESULT_MARKER, readable_segments
from cc_app_sections import bind_copy_menu, clear_sections, render_document
from cc_result_content import ResultDocument
from cc_text_options import PROOFREAD_SUFFIX
from cc_summary import SUMMARY_MIN_CHARS, is_summarizable_prose
from cc_core import CFG, POPUP_CORNER_RADIUS, V2_CORNER_RADIUS

# The v2 skin (cc_ui_v2) is optional (needs Pillow). Import it guarded so a
# missing renderer never breaks the history window; every v2 path also gates on
# self._v2_popup_on(), which requires BOTH the UI_V2 flag AND a working
# renderer. Flag off -> the legacy window is built byte-for-byte.
try:
    import cc_ui_v2 as ccv2
except Exception:
    ccv2 = None


_HIST_R_CONTROL = 7
_HIST_PAD = 10


def _history_rows(entries):
    """Index the words users can see, not encoded dictionary controls."""
    import translator as _tr
    rows = []
    for entry in entries or ():
        raw = entry.get("output") or ""
        kind = _tr.history_entry_kind(entry)
        if "[[cc-" in raw and (kind == "dict" or (
                kind == "text" and INSTANT_RESULT_MARKER in raw)):
            plain = "".join(chunk for chunk, _ in readable_segments(raw))
            entry = dict(entry, output=plain, _dictionary_markup=raw)
        rows.append(entry)
    return rows


def _history_relative_time(ts):
    """A friendly relative timestamp ("刚刚" / "3 分钟前" / "2 小时前" / "昨天")
    from the stored ``"%Y-%m-%d %H:%M"`` string, falling back to a compact date
    for anything older than a day, or the raw string if it can't be parsed."""
    from datetime import datetime
    if not ts:
        return ""
    try:
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M")
    except Exception:
        return ts
    now = datetime.now()
    delta = (now - dt).total_seconds()
    if delta < 0:
        delta = 0
    if delta < 60:
        return i18n.get("history.time_now")
    if delta < 3600:
        return i18n.get("history.time_min").format(n=int(delta // 60))
    if delta < 86400 and now.date() == dt.date():
        return i18n.get("history.time_hour").format(n=int(delta // 3600))
    if (now.date() - dt.date()).days == 1:
        return i18n.get("history.time_yesterday")
    # Older: compact date. Localised order is not critical for a list subtitle.
    return dt.strftime("%m-%d")


def _bake_round_panel(w, h, r, fill_rgb, border_rgb=None, stroke=1):
    """A rounded-rectangle RGBA image (anti-aliased corners) for a filled panel
    with an optional hairline border. These sit on the OPAQUE content card, so
    the anti-aliased corners blend against a known colour — no colour-key grit —
    giving the search box / filter pill / detail panel real rounded corners
    instead of the ugly square tk frames."""
    from PIL import Image, ImageDraw
    w = max(1, int(w))
    h = max(1, int(h))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    solid = Image.new("RGBA", (w, h), tuple(fill_rgb) + (255,))
    solid.putalpha(ccv2.rounded_mask(w, h, r))
    img.alpha_composite(solid)
    if border_rgb is not None:
        ring = Image.new("L", (w, h), 0)
        ImageDraw.Draw(ring).rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=r, outline=255, width=max(1, int(stroke)))
        st = Image.new("RGBA", (w, h), tuple(border_rgb) + (255,))
        st.putalpha(ring)
        img.alpha_composite(st)
    return img


class _ListboxHistoryList:
    """Adapter that lets the shared history wiring drive the legacy ``Listbox``
    through the same tiny interface the v2 card list exposes."""

    def __init__(self, app, listbox):
        self.app = app
        self.lb = listbox

    def widget(self):
        return self.lb

    def render(self, entries):
        self.lb.delete(0, "end")
        self.app._populate_history_list(self.lb, entries)

    def select(self, i):
        self.lb.selection_clear(0, "end")
        self.lb.selection_set(i)
        self.lb.activate(i)
        self.lb.see(i)

    def selected_index(self):
        sel = self.lb.curselection()
        return sel[0] if sel else None

    def bind_select(self, cb):
        self.lb.bind("<<ListboxSelect>>", lambda _e: cb())


class _CardHistoryList:
    """Two-line history rows with a single movable selection highlight."""

    def __init__(self, app, parent, *, theme, font, scale):
        self.app = app
        self.theme = theme
        self.font = font
        self.scale = scale
        self.entries = []
        self.sel = None
        self._cb = None
        self._previews = {}
        self._laid_w = 0

        S = lambda v: ccv2.scaled(v, scale)
        self.S = S
        self.card_h = S(55)
        self.gap = S(3)
        self.pad_x = S(13)
        self._title_font = tkfont.Font(family=font, size=-S(14))
        self._time_font = tkfont.Font(family=font, size=-S(12))

        panel = theme["bg"]
        wrap = tk.Frame(parent, bg=panel)
        cv = tk.Canvas(wrap, bg=panel, highlightthickness=1, bd=0, takefocus=1,
                       highlightbackground=panel, highlightcolor=theme["accent"])
        cv.pack(side="left", fill="both", expand=True)
        self.wrap, self.cv = wrap, cv
        cv.bind("<Configure>", self._on_configure)
        cv.bind("<Button-1>", self._on_click)
        cv.bind("<MouseWheel>", self._on_wheel)
        cv.bind("<Up>", lambda _e: self.move(-1))
        cv.bind("<Down>", lambda _e: self.move(1))
        cv.bind("<Home>", lambda _e: self.move(-len(self.entries)))
        cv.bind("<End>", lambda _e: self.move(len(self.entries)))

    # -- public adapter interface ------------------------------------------
    def pack(self, **kw):
        self.wrap.pack(**kw)

    def render(self, entries):
        self.entries = list(entries)
        if not self.entries:
            self._previews.clear()
        if self.sel is not None and self.sel >= len(self.entries):
            self.sel = None
        self._relayout(force=True)

    def select(self, i):
        if not self.entries:
            self.sel = None
            return
        i = max(0, min(int(i), len(self.entries) - 1))
        self.sel = i
        self._paint_selection()
        self._scroll_to(i)

    def selected_index(self):
        return self.sel

    def bind_select(self, cb):
        self._cb = cb

    def move(self, delta):
        if self.entries and self._cb:
            self.select((self.sel or 0) + delta)
            self._cb()
        return "break"

    # -- internals ---------------------------------------------------------
    def _on_configure(self, _e=None):
        self._relayout()

    def _on_wheel(self, e):
        self.cv.yview_scroll(int(-1 * (e.delta / 120)), "units")

    def _on_click(self, e):
        y = self.cv.canvasy(e.y)
        step = self.card_h + self.gap
        # Cards start at y=0 (first card hugs the top), so the row index is a
        # plain floor by the row pitch — no leading-gap offset to subtract.
        idx = int(y // step)
        if 0 <= idx < len(self.entries):
            self.cv.focus_set()
            self.select(idx)
            if self._cb:
                self._cb()

    def _ellipsize(self, text, tkf, max_w):
        text = " ".join((text or "").split())
        if not text or tkf.measure(text) <= max_w:
            return text
        ell = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if tkf.measure(text[:mid] + ell) <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + ell

    def _relayout(self, force=False):
        import translator as _tr
        cv = self.cv
        w = cv.winfo_width()
        if w <= 1:
            return
        if not force and w == self._laid_w:
            return
        if w != self._laid_w:
            self._previews.clear()
        self._laid_w = w
        cv.delete("all")
        S = self.S
        self._selection = ccv2.to_photo(_bake_round_panel(
            w, self.card_h, S(_HIST_R_CONTROL), ccv2.hex_to_rgb(self.theme["list_sel"])),
            master=cv)
        cv.create_image(0, 0, anchor="nw", image=self._selection, tags="selected")
        cv.create_rectangle(0, 0, 0, 0, fill=self.theme["accent"], outline="", tags="mark")
        kinds = _tr.get_history_filter_labels()
        y = 0
        for e in self.entries:
            kind = _tr.history_entry_kind(e)
            preview = _tr.history_entry_preview(e, limit=200)
            if preview not in self._previews:
                self._previews[preview] = self._ellipsize(
                    preview, self._title_font, w - 2 * self.pad_x)
            cv.create_text(self.pad_x, y + S(17), anchor="w", text=self._previews[preview],
                           font=self._title_font, fill=self.theme["settings_fg"])
            cv.create_text(self.pad_x, y + S(38), anchor="w",
                           text=_history_relative_time(e.get("ts", "")),
                           font=self._time_font, fill=self.theme["popup_hint"])
            cv.create_text(w - self.pad_x, y + S(38), anchor="e", text=kinds[kind],
                           font=self._time_font, fill=self.theme["popup_hint"])
            y += self.card_h + self.gap
            cv.create_line(self.pad_x, y - 1, w - self.pad_x, y - 1,
                           fill=self.theme["popup_border"])
        cv.configure(scrollregion=(0, 0, w, max(y, cv.winfo_height())))
        self._paint_selection()
        if self.sel is not None:
            self._scroll_to(self.sel)

    def _paint_selection(self):
        if not self._laid_w:
            return
        state = "hidden" if self.sel is None else "normal"
        y = (self.sel or 0) * (self.card_h + self.gap)
        self.cv.itemconfigure("selected", state=state)
        self.cv.itemconfigure("mark", state=state)
        self.cv.coords("selected", 0, y)
        self.cv.coords("mark", 1, y + self.S(10), self.S(3), y + self.card_h - self.S(10))

    def _scroll_to(self, i):
        if not self._laid_w or i >= len(self.entries):
            return
        cv = self.cv
        top = i * (self.card_h + self.gap)
        bottom = top + self.card_h
        vh = cv.winfo_height()
        y0 = cv.canvasy(0)
        total = float(cv.cget("scrollregion").split()[-1] or 1)
        if top < y0:
            cv.yview_moveto(max(0, top - self.gap) / total)
        elif bottom > y0 + vh:
            cv.yview_moveto(max(0, bottom - vh + self.gap) / total)


class HistoryMixin:
    """Translation-history window (mixed into TranslatorApp)."""

    def _build_history_titlebar(self, card, win, *, bg, border, accent, hint,
                                font, v2=False, scale=1.0):
        bar = tk.Frame(card, bg=bg, bd=0, highlightthickness=0)
        if v2 and ccv2 is not None:
            bar.pack(fill="x", padx=24, pady=(20, 14))
        else:
            bar.pack(fill="x", padx=16, pady=(12, 8))
        title_text = i18n.get("history.title")
        drag_targets = [bar]

        if v2 and ccv2 is not None:
            # v2: a roomy brand header mirroring the POC — a larger app-mark tile,
            # the tri-colour gradient title with a calm subtitle stacked beneath
            # it, and a ghost close button. No hairline divider (the concept has
            # none); the generous padding does the separating. Shared with the
            # settings window via _v2_brand_header so the two stay identical.
            self._v2_brand_header(
                bar, win, title=title_text,
                subtitle=i18n.get("history.subtitle"),
                bg=bg, hint=hint, accent=accent, font=font, scale=scale,
                cache_tag="hist_title")
            return

        logo_img = self._logo_image(18)
        if logo_img:
            logo_lbl = tk.Label(bar, image=logo_img, bg=bg, bd=0,
                                highlightthickness=0)
            logo_lbl.image = logo_img
            logo_lbl.pack(side="left", padx=(0, 8))
            drag_targets.append(logo_lbl)
        title_lbl = tk.Label(bar, text=title_text, bg=bg,
                             fg=accent, font=(font, 11, "bold"))
        title_lbl.pack(side="left")
        drag_targets.append(title_lbl)
        close_btn = tk.Label(bar, text="✕", bg=bg, fg=hint,
                             font=(font, 11), cursor="hand2", padx=6)
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>", lambda e: win.destroy())
        close_btn.bind("<Enter>", lambda e: close_btn.config(
            fg=self.theme["status_err"]))
        close_btn.bind("<Leave>", lambda e: close_btn.config(fg=hint))
        self._make_draggable(tuple(drag_targets), win)
        tk.Frame(card, bg=border, height=1).pack(fill="x", padx=16)

    def _build_history_views(self, card, *, width, bg, border, theme, font,
                             v2=False, scale=1.0):
        if v2 and ccv2 is not None:
            return self._build_history_views_v2(
                card, width=width, border=border, theme=theme, font=font,
                scale=scale)
        import translator as _tr
        # Bottom action bar — packed first so it always stays visible, with
        # themed flat buttons matching the rest of the app.
        tk.Frame(card, bg=border, height=1).pack(side="bottom", fill="x")
        bottom = tk.Frame(card, bg=bg)
        bottom.pack(side="bottom", fill="x")

        # Panes container fills everything between the title bar and buttons.
        panes = tk.Frame(card, bg=bg)
        panes.pack(side="top", fill="both", expand=True)

        # Left: entry list (~40% of the window). Right: detail fills the rest.
        list_w = max(150, int(width * 0.30))
        left = tk.Frame(panes, bg=bg, width=list_w)
        left.pack(side="left", fill="y", expand=False)
        left.pack_propagate(False)
        controls = tk.Frame(left, bg=bg)
        controls.pack(fill="x", padx=(12, 0), pady=(8, 4))
        history_filter_labels = _tr.get_history_filter_labels()
        filter_var = tk.StringVar(value=history_filter_labels["all"])
        filt = ttk.Combobox(
            controls, textvariable=filter_var, state="readonly", width=6,
            style="CC.TCombobox", font=(font, 9),
            values=list(history_filter_labels.values()))
        filt.pack(side="right")
        search_wrap = tk.Frame(
            controls, bg=theme["bg"], bd=0, highlightthickness=1,
            highlightbackground=border)
        search_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8))
        search_var = tk.StringVar()
        search = tk.Entry(
            search_wrap, textvariable=search_var,
            bg=theme["bg"], fg=theme["fg"], relief="flat", bd=0,
            insertbackground=theme["fg"], highlightthickness=0,
            font=(font, 9), width=12)
        search.pack(side="left", fill="x", expand=True, ipady=5, padx=(8, 0))
        search_icon = tk.Label(
            search_wrap, text="⌕", bg=theme["bg"], fg=theme["popup_hint"],
            font=("Segoe UI Symbol", 10), padx=8)
        search_icon.pack(side="right")
        listbox = tk.Listbox(
            left, bg=theme["list_bg"], fg=theme["settings_fg"],
            selectbackground=theme["list_sel"],
            selectforeground=theme["settings_fg"],
            relief="flat", highlightthickness=0, activestyle="none",
            font=(font, 10))
        listbox.pack(side="left", fill="both", expand=True, padx=(12, 0), pady=(0, 8))
        lb_scroll = ttk.Scrollbar(
            left, orient="vertical", style="CC.Vertical.TScrollbar",
            command=listbox.yview)
        listbox.config(yscrollcommand=lb_scroll.set)
        lb_scroll.pack(side="left", fill="y", pady=(0, 8))

        right = tk.Frame(panes, bg=bg)
        right.pack(side="left", fill="both", expand=True)
        detail = tk.Text(
            right, bg=theme["bg"], fg=theme["fg"], wrap="word", relief="flat",
            padx=12, pady=10, font=(font, self.cfg[CFG.FONT_SIZE]),
            selectbackground=theme["sel_bg"], highlightthickness=0)
        detail.pack(fill="both", expand=True, padx=(8, 12), pady=8)
        # Reuse the main popup's markdown-lite renderer so history detail looks
        # consistent with the live result window.
        self._configure_rich_tags(detail)
        detail.tag_configure(
            "detail_head",
            font=("Microsoft YaHei UI", int(self.cfg[CFG.FONT_SIZE]), "bold"),
            foreground=theme["rich_heading_fg"], spacing1=2, spacing3=4)
        return (bottom, _ListboxHistoryList(self, listbox), detail, search_wrap,
                search, search_icon, search_var, filter_var)

    def _build_history_views_v2(self, card, *, width, border, theme, font,
                                scale):
        """Keep search and filtering on the list side, leaving the reader clear."""
        import translator as _tr
        S = lambda v: ccv2.scaled(v, scale)
        panel = theme["bg"]

        # Action bar (bottom) — no hairline divider; the padding separates it.
        # The gap above is trimmed to ~75% (S18 -> S12) so the row sits closer to
        # the list/detail boxes; because the body fills with expand, the boxes
        # simply grow DOWNWARD into the reclaimed space while the row keeps its
        # distance from the window floor (bottom pad unchanged).
        bottom = tk.Frame(card, bg=panel)
        bottom.pack(side="bottom", fill="x", padx=S(20), pady=(S(12), S(10)))

        body = tk.Frame(card, bg=panel)
        body.pack(side="top", fill="both", expand=True, padx=S(20), pady=(0, S(4)))

        list_w = min(max(S(272), int(width * 0.41)), int(width * 0.48))
        left = tk.Frame(body, bg=panel, width=list_w)
        left.pack(side="left", fill="y", expand=False)
        left.pack_propagate(False)
        tk.Frame(body, bg=border, width=1).pack(side="left", fill="y", padx=S(14))
        right = tk.Frame(body, bg=panel)
        right.pack(side="left", fill="both", expand=True)

        controls = tk.Frame(left, bg=panel)
        controls.pack(fill="x", pady=(0, S(10)))
        row_h = S(34)
        labels = _tr.get_history_filter_labels()
        filter_var, _filt = self._v2_hist_filter(
            controls, theme=theme, scale=scale, font=font, height=row_h,
            labels=labels, pad_below=0)
        search_wrap, search, search_var, search_icon = self._v2_hist_search(
            controls, theme=theme, scale=scale, font=font, height=row_h,
            pad_below=0)
        hlist = _CardHistoryList(self, left, theme=theme, font=font, scale=scale)
        hlist.pack(side="top", fill="both", expand=True)

        detail = self._v2_hist_detail(right, theme=theme, scale=scale, font=font)
        return (bottom, hlist, detail, search_wrap, search, search_icon,
                search_var, filter_var)

    def _v2_hist_surface(self, theme):
        """Resolve the colours every rounded history control paints with: the
        window panel behind it, the elevated field fill (as both hex + rgb), and
        the hairline border rgb. Centralised so the search field, filter pill and
        detail panel can't drift to different fills/borders."""
        panel = theme["bg"]
        field = theme["list_bg"]
        border = theme.get("popup_border") or theme["list_sel"]
        return panel, field, ccv2.hex_to_rgb(field), ccv2.hex_to_rgb(border)

    def _v2_hist_search(self, parent, *, theme, scale, font, height, pad_below):
        """A rounded search field: a baked rounded panel on a Canvas with a flat
        Entry and a search glyph placed inside. Returns
        ``(canvas, entry, var, icon)`` — the canvas doubles as ``search_wrap`` so
        the shared wiring's click-to-focus binding keeps working."""
        S = lambda v: ccv2.scaled(v, scale)
        panel, field, fill, brd = self._v2_hist_surface(theme)
        cv = tk.Canvas(parent, bg=panel, width=1, height=height, highlightthickness=0,
                       bd=0, takefocus=0)
        cv.pack(side="left", fill="x", expand=True, pady=(0, pad_below))
        var = tk.StringVar()
        entry = tk.Entry(cv, textvariable=var, bg=field, fg=theme["fg"],
                         relief="flat", bd=0, insertbackground=theme["fg"],
                         highlightthickness=0, font=(font, 10))
        icon = tk.Label(cv, text="\uE721", bg=field, fg=theme["popup_hint"],
                        font=("Segoe MDL2 Assets", 10), cursor="xterm")
        prompt = i18n.get("history.search_placeholder")
        prompt_width = tkfont.Font(root=entry, family=font, size=9).measure(prompt)
        placeholder = tk.Label(entry, text=prompt,
                               fg=theme["popup_hint"], bg=field, font=(font, 9),
                               cursor="xterm", anchor="w", padx=0, bd=0)
        placeholder.bind("<Button-1>", lambda _e: entry.focus_set())
        entry._placeholder = placeholder
        state = {"w": 0, "win": None, "iwin": None}

        def paint(_e=None):
            w = cv.winfo_width()
            if w <= 1 or (w == state["w"] and _e is not None):
                return
            state["w"] = w
            focused = entry.focus_displayof() is entry
            ring = ccv2.hex_to_rgb(theme["accent"]) if focused else brd
            img = _bake_round_panel(w, height, S(_HIST_R_CONTROL), fill, ring,
                                    max(1, S(2 if focused else 1)))
            photo = ccv2.to_photo(img, master=cv)
            cv._bg = photo
            cv.delete("bg")
            cv.create_image(0, 0, anchor="nw", image=photo, tags="bg")
            cv.tag_lower("bg")
            if state["iwin"] is None:
                state["iwin"] = cv.create_window(
                    w - S(10), height // 2, anchor="e", window=icon)
            else:
                cv.coords(state["iwin"], w - S(10), height // 2)
            iw = icon.winfo_reqwidth() + S(10)
            tw = max(1, w - S(_HIST_PAD) - iw)
            placeholder.configure(text=prompt if tw >= prompt_width else i18n.get(
                "history.search_short"))
            if state["win"] is None:
                state["win"] = cv.create_window(
                    S(_HIST_PAD), height // 2, anchor="w", window=entry, width=tw)
            else:
                cv.coords(state["win"], S(_HIST_PAD), height // 2)
                cv.itemconfig(state["win"], width=tw)

        cv.bind("<Configure>", paint, add="+")
        cv._paint_search = paint
        return cv, entry, var, icon

    def _v2_hist_filter(self, parent, *, theme, scale, font, height, labels,
                        pad_below):
        """A rounded filter pill: a baked rounded panel with the current label +
        a drawn caret; clicking posts a native menu of the filter options.
        Returns ``(var, canvas)``."""
        S = lambda v: ccv2.scaled(v, scale)
        panel, field, fill, brd = self._v2_hist_surface(theme)
        label_font = tkfont.Font(root=parent, family=font, size=10)
        width = max(S(76), max(map(label_font.measure, labels.values())) + S(40))
        var = tk.StringVar(value=labels["all"])
        cv = tk.Canvas(parent, bg=panel, height=height, width=width,
                       highlightthickness=1, highlightbackground=panel,
                       highlightcolor=theme["accent"], bd=0, takefocus=1)
        cv.pack(side="right", padx=(S(7), 0), pady=(0, pad_below))
        img = _bake_round_panel(width, height, S(_HIST_R_CONTROL), fill, brd,
                                max(1, S(1)))
        photo = ccv2.to_photo(img, master=cv)
        cv._bg = photo
        cv.create_image(0, 0, anchor="nw", image=photo)
        lbl = tk.Label(cv, textvariable=var, bg=field, fg=theme["fg"],
                       font=(font, 10))
        cv.create_window(S(_HIST_PAD), height // 2, anchor="w", window=lbl)
        cw = S(8)
        ch = S(3)
        cx = width - S(13) - cw
        cy = height // 2
        cv.create_polygon(
            cx, cy - ch, cx + cw, cy - ch, cx + cw / 2, cy + ch,
            fill=theme["fg"], outline="")
        # A themed dropdown: tinted to the card (not the stark system-white menu),
        # with an accent-wash active row, so it belongs to the v2 skin.
        menu = tk.Menu(
            cv, tearoff=0, bg=field, fg=theme["fg"],
            activebackground=theme["list_sel"], activeforeground=theme["fg"],
            relief="flat", bd=0, activeborderwidth=0, font=(font, 10))
        for val in labels.values():
            menu.add_command(label=val, command=lambda v=val: var.set(v))

        def popup(_e=None):
            try:
                menu.tk_popup(cv.winfo_rootx(), cv.winfo_rooty() + height + S(4))
            finally:
                menu.grab_release()

        for wdg in (cv, lbl):
            wdg.bind("<Button-1>", popup)
        cv.bind("<Return>", popup)
        cv.bind("<space>", popup)
        return var, cv

    def _v2_hist_detail(self, parent, *, theme, scale, font):
        detail = tk.Text(
            parent, bg=theme["bg"], fg=theme["fg"], wrap="word", relief="flat",
            bd=0, padx=round(5 * scale), pady=0, width=1, height=1,
            font=(font, self.cfg[CFG.FONT_SIZE]), spacing2=round(3 * scale),
            selectbackground=theme["sel_bg"], highlightthickness=1,
            highlightbackground=theme["bg"], highlightcolor=theme["accent"],
            cursor="xterm", takefocus=1)
        detail.pack(fill="both", expand=True)
        self._configure_rich_tags(detail)
        detail.tag_configure("detail_head", font=(font, 9, "bold"),
                             foreground=theme["accent"], spacing1=4, spacing3=7)
        detail.tag_configure("source", foreground=theme["popup_hint"])
        self._auto_text_scrollbar(detail)
        detail.bind(
            "<MouseWheel>",
            lambda e: (detail.yview_scroll(int(-1 * (e.delta / 120)), "units"),
                       "break")[1])
        return detail

    def _populate_history_list(self, listbox, entries):
        import translator as _tr
        for e in entries:
            listbox.insert(
                "end", f"[{_tr.history_entry_tag(e)}] {_tr.history_entry_preview(e)}")

    def _render_history_detail(self, detail, entry):
        import translator as _tr
        detail.config(state="normal")
        clear_sections(detail)
        detail.delete("1.0", "end")
        # Source stays literal (it may be code the user selected); the result is
        # rendered with the rich markdown-lite tags.
        source_label = i18n.partial_label(
            i18n.get("result.source_label"), entry.get("input"), entry.get("original_length"))
        detail.insert("end", source_label + "\n", "detail_head")
        detail.insert("end", (entry.get("input", "") or "") + "\n\n", "source")
        result = entry.get("_dictionary_markup") or entry.get("output") or ""
        document = None
        kind = _tr.history_entry_kind(entry)
        if (getattr(detail, "_copy_sections", False) and kind in ("text", "ocr")
                and "_dictionary_markup" not in entry):
            # A saved summary setting is not proof that this particular result
            # was summarized. Require eligible source prose AND both headings.
            source = entry.get("input") or ""
            requested = (kind == "text" and "sum1" in (entry.get("sig") or "").split("|")
                         and len(source) >= SUMMARY_MIN_CHARS and is_summarizable_prose(source))
            document = ResultDocument.from_response(result, summarized=requested)
        detail._document = document
        if not document or not document.multiple:
            detail.insert("end", f"{i18n.get('result.output_label')}\n", "detail_head")
        if document:
            render_document(self, detail, document, self._v2_window_theme())
        else:
            for chunk, tag in readable_segments(result, highlight=True):
                detail.insert("end", chunk, (tag,) if tag else ())
        detail.config(state="disabled")
        detail.yview_moveto(0)

    def _wire_history_interactions(self, win, hlist, detail, entries,
                                   bottom, theme, font, search_wrap, search,
                                   search_icon, search_var, filter_var,
                                   v2=False, scale=1.0):
        import translator as _tr
        state = {"all": _history_rows(entries), "shown": [], "failed": entries is None}
        kind_by_label = {v: k for k, v in _tr.get_history_filter_labels().items()}
        icon_visible = {"on": True}
        default_border = theme["popup_border"]
        status = tk.Label(bottom, text="", bg=theme["settings_bg"],
                          fg=theme["popup_hint"], font=(font, 9))

        def set_status(text_, colour=None):
            status.config(text=text_, fg=colour or theme["popup_hint"])

        def focus_search(_evt=None):
            search.focus_force()
            return "break"

        def show_search_icon():
            if v2 or icon_visible["on"]:
                return
            icon_visible["on"] = True
            search_icon.pack(side="right")

        def hide_search_icon():
            if v2 or not icon_visible["on"]:
                return
            icon_visible["on"] = False
            search_icon.pack_forget()

        def is_search_widget(widget):
            while widget is not None:
                if widget in (search_wrap, search, search_icon):
                    return True
                widget = getattr(widget, "master", None)
            return False

        def sync_search_adornment():
            if v2:
                if search_var.get() or search.focus_displayof() is search:
                    search._placeholder.place_forget()
                else:
                    search._placeholder.place(x=0, y=0, relwidth=1, relheight=1)
                return
            try:
                focused = (win.focus_get() == search)
            except Exception:
                focused = False
            has_text = bool(search_var.get().strip())
            search_wrap.config(
                highlightbackground=theme["accent"] if focused else default_border)
            if focused or has_text:
                hide_search_icon()
            else:
                show_search_icon()

        def sync_search_ime():
            self._apply_ime_composition_font(search, font, 9)

        def on_search_focus_in(_evt=None):
            if v2:
                search_wrap._paint_search()
            sync_search_adornment()
            win.after_idle(sync_search_ime)

        def on_search_focus_out(_evt=None):
            if v2:
                search_wrap._paint_search()
            win.after_idle(sync_search_adornment)

        def on_window_click(evt=None):
            if evt is not None and is_search_widget(evt.widget):
                return
            if not search_var.get().strip():
                try:
                    evt.widget.focus_set()
                except Exception:
                    try:
                        win.focus_set()
                    except Exception:
                        pass
            win.after_idle(sync_search_adornment)

        def selected_entry():
            idx = hlist.selected_index()
            if idx is None:
                return None
            if idx >= len(state["shown"]):
                return None
            return state["shown"][idx]

        def show_detail(_evt=None):
            entry = selected_entry()
            if entry is None:
                detail.config(state="normal")
                clear_sections(detail)
                detail._document = None
                detail.delete("1.0", "end")
                detail.insert("1.0", i18n.get(
                    "history.load_failed" if state["failed"] else "history.no_match"))
                detail.config(state="disabled")
            else:
                self._render_history_detail(detail, entry)
            if v2:
                multiple = bool(detail._document and detail._document.multiple)
                if multiple != getattr(detail, "_multiple", False):
                    detail._multiple = multiple
                    label = i18n.get("result.copy_all" if multiple else "history.copy_result")
                    if hasattr(copy_btn, "_chip_set"):
                        copy_btn._chip_set(label)
                    else:
                        copy_btn.configure(text=label)
                    more_menu.entryconfigure(0, label=i18n.get(
                        "result.bilingual_main" if multiple else "history.copy_bilingual"))
                    if multiple:
                        more_menu.insert_command(1, label=i18n.get("result.bilingual_all"),
                                                 command=lambda: copy_bilingual(True))
                    else:
                        more_menu.delete(1)

        def refresh_list(*_args):
            current = selected_entry()
            shown = _tr.filter_history_entries(
                state["all"], search_var.get(),
                kind_by_label.get(filter_var.get(), "all"))
            if shown and shown == state["shown"]:
                set_status(i18n.get("history.matches_count").format(
                    shown=len(shown), total=len(state["all"])))
                return
            state["shown"] = shown
            hlist.render(shown)
            if not shown:
                set_status(i18n.get("history.matches_zero"))
                show_detail()
                return
            idx = shown.index(current) if current in shown else 0
            hlist.select(idx)
            set_status(i18n.get("history.matches_count").format(
                shown=len(shown), total=len(state["all"])))
            show_detail()

        def reload_history():
            try:
                fresh = _tr.load_history(strict=True)
            except _tr.HistoryReadError:
                state["failed"] = True
                set_status(i18n.get("history.refresh_failed"), theme["status_err"])
                if not state["shown"]:
                    show_detail()
                return
            state.update(all=_history_rows(fresh), failed=False)
            refresh_list()

        win._reload_history = reload_history

        def do_clear():
            if state["failed"]:
                set_status(i18n.get("history.refresh_failed"), theme["status_err"])
                return
            if not state["all"]:
                return
            if not messagebox.askokcancel(
                    i18n.get("history.clear"), i18n.get("history.clear_confirm"),
                    parent=win, default=messagebox.CANCEL, icon=messagebox.WARNING):
                return
            if not _tr.clear_history():
                set_status(i18n.get("history.clear_failed"), theme["status_err"])
                return
            state["all"].clear()
            refresh_list()
            set_status(i18n.get("history.cleared"), theme["status_ok"])

        def copy_text(content):
            if self._copy_text_content(content):
                set_status(i18n.get("history.copied_result"), theme["status_ok"])
            else:
                set_status(i18n.get("history.copy_failed"), theme["status_err"])

        def copy_output():
            entry = selected_entry()
            if entry is not None:
                doc = detail._document
                copy_text(doc.text if doc else entry.get("output") or "")

        def copy_bilingual(include_all=False):
            entry = selected_entry()
            if entry is None:
                return
            source = (entry.get("input") or "").strip()
            output = (entry.get("output") or "").strip()
            doc = detail._document
            if doc:
                output = doc.text if include_all else doc.primary.text
            payload = self._bilingual_text(source, output, entry.get("original_length"),
                                           include_all=include_all)
            if self._copy_text_content(payload):
                set_status(i18n.get("history.copied_bilingual"), theme["status_ok"])
            else:
                set_status(i18n.get("history.copy_failed"), theme["status_err"])

        def rerun_entry():
            entry = selected_entry()
            if entry is None:
                return
            src = (entry.get("input") or "").strip()
            if not src:
                set_status(i18n.get("history.no_source"), theme["status_err"])
                return
            origin = "ocr" if _tr.history_entry_kind(entry) == "ocr" else "text"
            proofread = origin == "ocr" and (entry.get("sig") or "").endswith(PROOFREAD_SUFFIX)
            win.destroy()
            self._show_loading(src, origin=origin, use_cache=False,
                               original_length=entry.get("original_length"),
                               **({"proofread": True} if proofread else {}))

        min_w = ccv2.scaled(58, scale) if (v2 and ccv2 is not None) else 0

        def hist_btn(text_, cmd, danger=False):
            if v2 and ccv2 is not None:
                primary = text_ == i18n.get("history.copy_result")
                return self._v2_soft_button(bottom, text_, cmd, min_w=min_w,
                                            primary=primary, ghost=not primary)
            hover = theme["btn_close_active"] if danger else theme["btn_active"]
            hover_fg = "#ffffff" if danger else theme["settings_fg"]
            return self._pill_button(
                bottom, text_, cmd,
                bg=theme["list_bg"], fg=theme["settings_fg"],
                hover_bg=hover, hover_fg=hover_fg,
                active_bg=hover, active_fg=hover_fg,
                font=(font, 9), padx=14, pady=6)

        if v2 and ccv2 is not None:
            btn_gap = ccv2.scaled(14, scale)
            more_menu = tk.Menu(
                bottom, tearoff=0, bg=theme["list_bg"],
                fg=theme["settings_fg"],
                activebackground=theme["list_sel"],
                activeforeground=theme["settings_fg"],
                relief="flat", bd=0, activeborderwidth=0,
                font=(font, 10))
            more_menu.add_command(
                label=i18n.get("history.copy_bilingual"),
                command=copy_bilingual)
            more_menu.add_command(
                label=i18n.get("history.rerun"), command=rerun_entry)
            more_menu.add_separator()
            more_menu.add_command(
                label=i18n.get("history.clear"), command=do_clear)

            more_btn = None

            def show_more():
                bottom.update_idletasks()
                x = more_btn.winfo_rootx()
                y = (
                    more_btn.winfo_rooty()
                    - more_menu.winfo_reqheight()
                    - ccv2.scaled(5, scale))
                try:
                    more_menu.tk_popup(x, y)
                finally:
                    more_menu.grab_release()

            copy_btn = hist_btn(i18n.get("history.copy_result"), copy_output)
            copy_btn.pack(side="right", pady=(4, 8))
            detail._copy_sections = True
            bind_copy_menu(self, detail, copy_text)
            more_btn = hist_btn(i18n.get("history.more"), show_more)
            more_btn.pack(side="right", padx=(0, btn_gap), pady=(4, 8))
            win._history_list = hlist
            win._history_search = search
            win._history_detail = detail
            search.bind("<Down>", lambda _e: hlist.move(1))
            search.bind("<Up>", lambda _e: hlist.move(-1))

            def open_detail(_event):
                if selected_entry() is not None:
                    detail.focus_set()
                    detail.yview_moveto(0)
                return "break"

            hlist.cv.bind("<Return>", open_detail)
            search.bind("<Return>", open_detail)
            detail.bind("<Left>", lambda _e: (hlist.cv.focus_set(), "break")[1])
        else:
            btn_gap = 8
            btn_edge = 16
            hist_btn(i18n.get("history.clear"), do_clear, danger=True).pack(
                side="right", padx=(0, btn_edge), pady=(4, 12))
            hist_btn(i18n.get("history.rerun"), rerun_entry).pack(
                side="right", padx=(0, btn_gap), pady=(4, 12))
            hist_btn(i18n.get("history.copy_bilingual"), copy_bilingual).pack(
                side="right", padx=(0, btn_gap), pady=(4, 12))
            hist_btn(i18n.get("history.copy_result"), copy_output).pack(
                side="right", padx=(0, btn_gap), pady=(4, 12))

        status.pack(side="left", padx=(0, 8), pady=(4, 12))
        hlist.bind_select(show_detail)
        win.bind("<ButtonPress-1>", on_window_click, add="+")
        search_wrap.bind("<Button-1>", focus_search, add="+")
        search_icon.bind("<Button-1>", focus_search, add="+")
        search.bind("<FocusIn>", on_search_focus_in)
        search.bind("<FocusOut>", on_search_focus_out, add="+")
        search_var.trace_add("write",
                             lambda *_args: (refresh_list(), sync_search_adornment()))
        filter_var.trace_add("write", refresh_list)
        sync_search_adornment()
        refresh_list()
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Control-f>", focus_search)

    # ---------- History window ----------
    def open_history(self):
        self.root.after(0, self._open_history)

    def _open_history(self):
        import translator as _tr
        if self.history_win and tk.Toplevel.winfo_exists(self.history_win):
            self.history_win._reload_history()
            self._bring_to_front(self.history_win)
            return

        FONT = "Microsoft YaHei UI"

        v2on = self._v2_popup_on()
        scale = self._ui_scale() if v2on else 1.0
        if v2on:
            t = self._v2_window_theme()
        else:
            t = self.theme
        bg = t["settings_bg"]
        border = t["popup_border"]
        accent = t["accent"]
        hint = t["popup_hint"]
        self._setup_form_style(theme=t)
        if v2on:
            # Re-tint the shared capsule scrollbar for the navy/light v2 card
            # (base setup used the legacy theme colours).
            style = ttk.Style(self.root)
            style.configure(
                "CC.Vertical.TScrollbar",
                background=t["scroll_thumb"], troughcolor=t["trough"],
                bordercolor=t["trough"])
            style.map(
                "CC.Vertical.TScrollbar",
                background=[("active", t["scroll_thumb_active"]),
                           ("pressed", t["scroll_thumb_active"])])

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.lift()
        win.focus_force()
        self.history_win = win

        win._v2 = v2on
        # Fixed-size card: its whole ring drags (never resizes).
        win._v2_resizable = False

        # A larger centred card than the result/settings popups, so the richer
        # history tools (search, filters, copy/rerun actions) still have room.
        w, h, x, y = self._history_box()
        _radius = V2_CORNER_RADIUS if v2on else POPUP_CORNER_RADIUS
        card = self._rounded_shell(win, _radius, bg, border)
        self._build_history_titlebar(
            card, win, bg=bg, border=border, accent=accent, hint=hint,
            font=FONT, v2=v2on, scale=scale)

        try:
            entries = _tr.load_history(strict=True)
        except _tr.HistoryReadError:
            entries = None
        (bottom, hlist, detail, search_wrap, search, search_icon,
         search_var, filter_var) = self._build_history_views(
            card, width=w, bg=bg, border=border, theme=t, font=FONT,
            v2=v2on, scale=scale)
        self._wire_history_interactions(
            win, hlist, detail, entries, bottom, t, FONT, search_wrap, search,
            search_icon, search_var, filter_var, v2=v2on, scale=scale)

        # ---- Reveal centred, staying above the (topmost) settings window ----
        self._reveal_rounded_window(win, w, h, x, y)
