"""Tk presentation shared by result cards, comparison panes and history."""

import tkinter as tk

import i18n


def text_index(widget, content, offset):
    """Convert a Python offset to a Tk index (Windows Tk 8.6 uses UTF-16 columns)."""
    line = content.count("\n", 0, offset) + 1
    start = content.rfind("\n", 0, offset) + 1
    return f"{line}.{widget.tk.call('string', 'length', content[start:offset])}"


def text_action(parent, label, command, theme):
    bg = parent.cget("bg")
    button = tk.Button(
        parent, text=label, command=command, cursor="hand2", font=("Microsoft YaHei UI", 9),
        bg=bg, fg=theme["popup_hint"], activebackground=theme["list_sel"],
        disabledforeground=theme["popup_hint"], activeforeground=theme["fg"],
        bd=0, relief="flat", padx=5, pady=2, highlightthickness=1,
        highlightcolor=theme["accent"], highlightbackground=bg, takefocus=1)
    button.bind("<Return>", lambda _event: (button.invoke(), "break")[1])
    button.bind("<Enter>", lambda _event: button.configure(bg=theme["list_bg"]))
    button.bind("<Leave>", lambda _event: button.configure(bg=bg))
    return button


def clear_sections(text):
    for header in getattr(text, "_section_headers", ()):
        header.destroy()
    text._section_headers = []
    text._section_buttons = []
    text._paragraphs = []


def _resize_headers(text):
    inset = sum(int(text.cget(key)) for key in ("padx", "bd", "highlightthickness"))
    width = max(1, text.winfo_width() - 2 * inset - 3)
    for frame in text._section_headers:
        if frame.winfo_reqwidth() != width:
            frame.configure(width=width)


def _copy_label(block):
    if block.role == "summary":
        return i18n.get("result.copy_summary")
    if block.role == "translation":
        return i18n.get("result.copy_translation")
    if block.role != "version":
        return i18n.get("history.copy_result")
    for mode in ("casual", "formal"):
        if block.title == i18n.get("result.rewrite_" + mode):
            return i18n.get("result.copy_" + mode)
    return i18n.get("result.copy_version")


def _insert_header(app, text, block, title, theme):
    bg = text.cget("bg")
    row = text.index("end-1c")
    frame = tk.Frame(text, bg=bg, bd=0)
    label = _copy_label(block)
    gap = 0
    if text._section_headers:
        gap = 9
        tk.Frame(frame, bg=theme["popup_border"], height=1).pack(fill="x", pady=(5, 3))

    def copy():
        ok = app._copy_text_content(block.text)
        button.configure(text=i18n.get("result.copied" if ok else "result.copy_failed"),
                         fg=theme["status_ok" if ok else "status_err"])
        button._generation += 1
        generation = button._generation

        def reset():
            if generation == button._generation:
                button.configure(text=label, fg=theme["popup_hint"])

        app._window_after(button, 1250, reset)

    button = text_action(frame, label, copy, theme)
    button._generation = 0
    button.pack(side="right")
    button.bind("<FocusIn>", lambda _event: text.see(row))
    caption = tk.Label(frame, text=title, anchor="w", bg=bg, bd=0,
                       font=("Microsoft YaHei UI", 10, "bold"),
                       fg=theme["popup_hint" if block.role == "summary" else "accent"])
    caption.pack(side="left", fill="x", expand=True)
    for child in (frame, caption, button):
        child.bind("<MouseWheel>", lambda e: (
            text.yview_scroll(-int(e.delta / 120), "units"), "break")[1])
    frame.pack_propagate(False)
    frame.configure(height=gap + max(button.winfo_reqheight(), caption.winfo_reqheight()))
    text._section_headers.append(frame)
    text._section_buttons.append(button)
    text.window_create("end", window=frame, align="center", pady=2)
    text.insert("end", "\n", ())


def render_document(app, text, document, theme):
    """Insert into an editable Text. Controls never become clipboard text."""
    if not getattr(text, "_section_resize", None):
        text._section_resize = text.bind("<Configure>", lambda _e: _resize_headers(text), add="+")
    counts = {}
    for index, block in enumerate(document.blocks):
        if index:
            text.insert("end", "\n", ())
        if document.multiple:
            title = block.title or i18n.get(
                "result.primary" if block.role == "translation" else "result.output_label")
            counts[title] = counts.get(title, 0) + 1
            if counts[title] > 1:
                title = f"{title} · {counts[title]}"
            _insert_header(app, text, block, title, theme)
        text._paragraphs.append((int(text.index("end-1c").split(".")[0]), block))
        for chunk, tag in block.parts:
            text.insert("end", chunk, (tag,) if tag else ())
    _resize_headers(text)


def paragraph_at(text, index):
    line = int(text.index(index).split(".")[0])
    for start, block in reversed(text._paragraphs):
        if line >= start:
            return block.paragraph(line - start)
    return ""


def bind_copy_menu(app, text, copy, *, lookup=None, add_term=None):
    """Snapshot the selection and logical paragraph before moving focus to the menu."""
    # Keep the chosen phrase visible while the menu or term editor has focus.
    text.configure(inactiveselectbackground=text.cget("selectbackground"))

    def show(event, keyboard=False):
        index = text.index("insert" if keyboard else f"@{event.x},{event.y}")
        box = text.bbox(index)
        x, y = event.x_root, event.y_root
        if keyboard:
            x = text.winfo_rootx() + (box[0] if box else 8)
            y = text.winfo_rooty() + (box[1] if box else 8)
        top = bottom = y
        if box:
            line_y = text.winfo_rooty() + box[1]
            if line_y <= y <= line_y + box[3]:
                top, bottom = line_y, line_y + box[3]
        selection = text.tag_ranges("sel")
        selected = text.get(*selection) if selection else ""
        paragraph = paragraph_at(text, index)
        if not selected and not paragraph:
            return "break"
        items = []
        if selected:
            items.append(("cmd", i18n.get("result.copy_selection"), lambda: copy(selected)))
        if paragraph:
            items.append(("cmd", i18n.get("result.copy_paragraph"), lambda: copy(paragraph)))
        actions = []
        if selected:
            if lookup is not None and str(lookup.cget("state")) == "normal":
                actions.append(("cmd", lookup.cget("text"), lookup.invoke))
            if add_term and selected.strip() and len(selected.strip().splitlines()) == 1:
                # Only the primary translation has the direction of this card.
                line = int(text.index(selection[0]).split(".")[0])
                block = next((b for n, b in reversed(text._paragraphs) if n <= line), None)
                if block and block.role in ("translation", "plain"):
                    actions.append(("cmd", i18n.get("terms.add"),
                                    lambda: add_term(selected.strip())))
        if actions:
            items.extend([("sep", None, None), *actions])
        # Win32 may dispatch a native menu command *after* tk_popup returns.
        # The shared dropdown owns the action until the user picks or dismisses it.
        app._show_v2_menu(text, items, line_anchor=(x, top, bottom))
        return "break"

    text.bind("<Button-3>", show)
    text.bind("<Shift-F10>", lambda e: show(e, True))
    text.bind("<Menu>", lambda e: show(e, True))
