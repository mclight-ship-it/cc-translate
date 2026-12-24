"""Non-blocking, local value checks on the completed primary translation."""

import re
import tkinter as tk

import i18n
from cc_app_sections import text_action, text_index
from cc_core import log_error
from cc_translation_checks import check_translation


def _prose(text):
    """Mask source markup, retaining the character offsets used by the two panes."""
    lines = []
    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            line = " " * len(line)
        elif fenced:
            line = " " * len(line)
        else:
            line = re.sub(r"`[^`]*`", lambda m: " " * len(m[0]), line)
        lines.append(line)
    return "\n".join(lines)


def _colors(app):
    return ("#ffe0a6", "#513b25") if app._v2_palette()["is_dark"] else ("#744109", "#fff0cd")


def prepare_review(app, win, document):
    """Run only for the original response, never for a delta or an appended version."""
    source, block = win._source_text, document.primary
    win._review_note = ""
    win._issues = ()
    win._ignored = set()
    if (not source or not getattr(win, "_actions_btn", None)
            or getattr(app, "_result_direction", "auto") not in ("auto", "to_en", "to_zh")
            or getattr(app, "_last_class", "text") != "text"):
        return
    if block.role == "unstructured":
        win._review_note = "review.uncertain"
        return
    if not re.search(r"[0-9%{}％]", source) and not re.search(r"[0-9%{}％]", block.text):
        return
    try:
        report = check_translation(_prose(source), block.check_text())
    except (ArithmeticError, ValueError, re.error, RuntimeError) as exc:
        log_error("review_values", RuntimeError(type(exc).__name__))
        win._review_note = "review.unavailable"
        return
    win._issues = report.issues
    if not report.issues:
        if report.skipped:
            win._review_note = "review.skipped"
        elif report.checked:
            win._review_note = "review.no_difference"
        return
    fg, bg = _colors(app)
    win._review_badge = tk.Button(
        win._bar.master, command=lambda: app._open_comparison(win),
        relief="flat", bd=0, bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
        font=("Microsoft YaHei UI", 9), cursor="hand2", padx=9, pady=4,
        highlightbackground=bg, highlightcolor=fg, highlightthickness=1, takefocus=1)
    win._review_badge.bind("<Return>", lambda _e: (win._review_badge.invoke(), "break")[1])
    _update_badge(win)


def _update_badge(win):
    count = len(win._issues) - len(win._ignored)
    badge = win._review_badge
    if not count:
        badge.pack_forget()
        return
    badge.configure(text=i18n.get("review.badge").format(count=count))
    if not badge.winfo_manager():
        badge.pack(side="bottom", anchor="w", padx=20, before=win._scroll_body)


class ReviewPanel:
    def __init__(self, app, win, panel, slot, theme, width):
        self.win, self.panel = win, panel
        self.position = 0
        self.frame = tk.Frame(slot, bg=theme["bg"])
        self.frame.pack(fill="x")
        fg, bg = _colors(app)
        self.label = tk.Label(
            self.frame, font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
            wraplength=max(120, width - 40), bd=0, padx=8, pady=5, bg=theme["list_bg"],
            fg=theme["popup_hint"])
        self.label.pack(fill="x")
        self.controls = ()
        if not win._issues:
            self.label.configure(text=self._caption(i18n.get(win._review_note)))
            return
        self.label.configure(fg=fg, bg=bg)
        self.readers = ((panel._source, win._source_text),
                        (panel._target, win._document.primary.text))
        for reader, _text in self.readers:
            reader.tag_configure("discrepancy", background=bg, foreground=fg, underline=True)
            reader.tag_raise("sel")
        self.next = text_action(self.frame, i18n.get("review.next"), self.advance, theme)
        self.ignore = text_action(self.frame, i18n.get("review.ignore"), self.dismiss, theme)
        self.restore = text_action(self.frame, i18n.get("review.restore"), self.reset, theme)
        self.controls = (self.next, self.ignore, self.restore)
        self.show()

    def _caption(self, text):
        if self.win._original_length:
            return i18n.get("review.partial") + " · " + text
        return text

    def show(self):
        active = [i for i in range(len(self.win._issues)) if i not in self.win._ignored]
        for reader, _ in self.readers:
            reader.tag_remove("discrepancy", "1.0", "end")
        for button in self.controls:
            button.pack_forget()
        if len(active) > 1:
            self.next.pack(side="right")
        if active:
            self.ignore.pack(side="right")
        if self.win._ignored:
            self.restore.pack(side="left")
        if not active:
            self.label.configure(text=self._caption(i18n.get("review.ignored")))
            return
        self.position %= len(active)
        self.current = active[self.position]
        issue = self.win._issues[self.current]
        values = []
        for (reader, content), span in zip(self.readers, (issue.source_span, issue.target_span)):
            if span is None:
                values.append(i18n.get("review.missing_source" if reader is self.panel._source
                                       else "review.missing_target"))
                continue
            start, end = (text_index(reader, content, offset) for offset in span)
            reader.tag_add("discrepancy", start, end)
            reader.see(start)
            value = content[slice(*span)]
            values.append(value if len(value) <= 30 else value[:27] + "…")
        kind = i18n.get("review." + issue.kind)
        message = f"{self.position + 1}/{len(active)}  ·  {kind}     {values[0]}  →  {values[1]}"
        self.label.configure(text=self._caption(message))

    def advance(self):
        self.position += 1
        self.show()
        self.next.focus_set()

    def dismiss(self):
        self.win._ignored.add(self.current)
        self.show()
        _update_badge(self.win)
        (self.ignore if self.ignore.winfo_manager() else self.restore).focus_set()

    def reset(self):
        self.win._ignored.clear()
        self.position = 0
        self.show()
        _update_badge(self.win)
        self.ignore.focus_set()
