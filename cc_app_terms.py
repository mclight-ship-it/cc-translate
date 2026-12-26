"""Glossary entry points on completed Windows result cards."""

import tkinter as tk
from tkinter import ttk

import i18n
from cc_core import V2_CORNER_RADIUS


def term_action(app, win, *, source):
    options = getattr(win, "_translation_options", None)
    if not options or not options.pair or getattr(app, "_glossary", None) is None:
        return None

    def add(value):
        from cc_app_glossary import edit_term

        if app.popup is not win:
            return

        def rerun(term):
            if app.popup is not win or term.direction != options.pair:
                return
            if getattr(win, "_comparison", None):
                app._close_comparison(win)
            app._retranslate_to(term.direction[-2:], label=i18n.get("terms.rerun"))

        selection = {"source" if source else "target": value}
        edit_term(app, direction=options.pair, owner=win, on_retranslate=rerun, **selection)

    return add


def _groups(win, document):
    for index, block in enumerate(document.blocks):
        options = (getattr(win, "_translation_options", None)
                   if block is document.primary else block.options)
        if options and (options.terms or options.warning):
            name = block.title or i18n.get("result.primary")
            yield (f"{index + 1}. {name}" if document.multiple else name), options


def prepare_terms(app, win, document):
    groups = tuple(_groups(win, document))
    if not groups:
        return
    win._term_groups = groups
    if not getattr(win, "_term_badge", None):
        theme = app._v2_window_theme()
        win._term_badge = badge = tk.Button(
            win._bar.master, command=lambda: _show_references(app, win),
            relief="flat", bd=0, bg=theme["list_bg"], fg=theme["accent"],
            activebackground=theme["list_sel"], activeforeground=theme["fg"],
            font=("Microsoft YaHei UI", 9), cursor="hand2", padx=9, pady=4,
            highlightbackground=theme["list_bg"], highlightcolor=theme["accent"],
            highlightthickness=1, takefocus=1)
        badge.bind("<Return>", lambda _e: (badge.invoke(), "break")[1])
        badge.pack(side="bottom", anchor="w", padx=20, before=win._scroll_body)
    count = sum(len(options.terms) for _, options in groups)
    label = (i18n.get("terms.badge").format(count=count) if count else i18n.get("terms.unavailable"))
    if count and any(options.warning for _, options in groups):
        label = "! " + label
    win._term_badge.configure(text=label)


def _show_references(app, owner):
    if app.popup is not owner or getattr(owner, "_action_busy", False):
        return
    panel = getattr(owner, "_terms_panel", None)
    if panel and panel.winfo_exists():
        app._bring_to_front(panel)
        return
    groups = owner._term_groups
    panel = owner._terms_panel = tk.Toplevel(owner)
    panel.withdraw()
    panel._v2 = True
    panel._v2_resizable = False
    panel.overrideredirect(True)
    panel.transient(owner)
    theme = app._v2_window_theme()
    scale = app._ui_scale()
    pad = round(14 * scale)
    rows = max(len(options.terms) + bool(options.warning) for _, options in groups)
    height = min(340, 160 + max(2, rows) * 26 + (38 if owner._document.multiple else 0))
    w, h, x, y = app._scaled_centered_box(440, height)
    bg = theme["settings_bg"]
    card = app._rounded_shell(panel, V2_CORNER_RADIUS, bg, theme["popup_border"])

    def close():
        panel.destroy()
        if owner is app.popup:
            owner._term_badge.focus_set()

    def rerun():
        _, options = groups[choose.current()]
        close()
        if owner is app.popup and options.terms:
            app._retranslate_to(options.pair[-2:], ignore_terms=True,
                                label=i18n.get("terms.ignored"))

    header = tk.Frame(card, bg=bg)
    header.pack(fill="x", padx=pad, pady=pad // 2)
    app._v2_brand_header(
        header, panel, title=i18n.get("terms.references"), subtitle=None,
        bg=bg, hint=theme["popup_hint"], accent=theme["accent"], font="Microsoft YaHei UI",
        scale=scale, cache_tag="terms", on_close=close)
    panel.bind("<Escape>", lambda _e: close())
    panel.protocol("WM_DELETE_WINDOW", close)
    footer = tk.Frame(card, bg=bg)
    footer.pack(side="bottom", fill="x", padx=pad, pady=pad)
    panel._ignore = app._v2_soft_button(
        footer, i18n.get("terms.ignore"), rerun, primary=True)
    panel._ignore.pack(side="right")
    choose = panel._versions = ttk.Combobox(
        card, state="readonly", width=1, values=[name for name, _ in groups])
    choose.current(len(groups) - 1)
    if len(groups) > 1:
        choose.pack(fill="x", padx=pad, pady=(0, pad // 2))
    elif owner._document.multiple:
        tk.Label(card, text=groups[0][0], bg=bg, fg=theme["popup_hint"],
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(
                     fill="x", padx=pad, pady=(0, pad // 2))
    body = panel._body = tk.Text(
        card, wrap="word", width=1, height=1, relief="flat", bd=0, padx=pad, pady=pad,
        bg=theme["list_bg"], fg=theme["fg"], selectbackground=theme["list_sel"],
        font=("Microsoft YaHei UI", 10), spacing3=5, takefocus=True)
    body.pack(fill="both", expand=True, padx=pad)
    app._auto_text_scrollbar(body)
    body.tag_configure("term", foreground=theme["accent"])

    def render(_event=None):
        _, options = groups[choose.current()]
        body.configure(state="normal")
        body.delete("1.0", "end")
        if options.warning:
            body.insert("end", i18n.get("terms." + options.warning) + "\n")
        for term in options.terms:
            body.insert("end", term.source, "term")
            body.insert("end", "  →  " + (i18n.get("terms.keep") if term.keep else term.target) + "\n")
        body.configure(state="disabled")
        if not options.terms:
            panel._ignore.pack_forget()
        elif not panel._ignore.winfo_manager():
            panel._ignore.pack(side="right")

    choose.bind("<<ComboboxSelected>>", render)
    render()
    app._reveal_rounded_window(panel, w, h, x, y)
    body.focus_set()
