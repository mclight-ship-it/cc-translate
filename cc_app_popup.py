"""cc_app_popup — popup / result-window rendering for TranslatorApp.

Mixed into TranslatorApp as PopupMixin. Pure mechanical extraction from
translator.pyw of the 43 popup methods (loading card, result popup build/size,
rounded borderless windows, drag/resize, streaming text fill, rich-tag styling,
copy, dismiss/destroy). Method bodies are unchanged.

Also hosts the module-level rounded-corner plumbing (win32 window-proc
subclassing + the Canvas rounded-rectangle drawer) that only the popup code
uses. Imports only leaf modules (cc_core / win32util / cc_rich / i18n / stdlib),
never translator, so there is no import cycle.
"""

import os
import ctypes
import re
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

import i18n
import win32util
from win32util import get_monitor_rect
from cc_rich import (
    decode_more_senses, decode_more_senses_text, decode_source_details,
    iter_rich_segments, source_caption,
)
from cc_app_sections import clear_sections, render_document
from cc_core import (
    APP_DIR, APP_NAME, CFG, ICON_PATH, ICON_PATH_DARK, ICON_PATH_LIGHT,
    POPUP_CORNER_RADIUS, V2_CORNER_RADIUS, ROUND_KEY_COLOR,
    LOADING_SPINNER, LOADING_CORNER_RADIUS, LOADING_CORNER_RADIUS_V2,
    MIN_POPUP_HEIGHT_COMPACT,
    STREAM_OPEN_MIN_LINES,
    MIN_RESIZE_WIDTH,
    MIN_RESIZE_HEIGHT, RESIZE_HIT,
    POPUP_BAR_PAD_X, POPUP_BAR_PAD_TOP, POPUP_BAR_PAD_BOTTOM,
    POPUP_BODY_PAD_X, POPUP_BODY_PAD_BOTTOM, POPUP_TEXT_PAD_X, POPUP_TEXT_PAD_Y,
    CENTERED_POPUP_W, CENTERED_POPUP_H, HISTORY_WINDOW_W, HISTORY_WINDOW_H,
    is_single_word, resolve_theme_name, ui_v2_enabled,
    log_error, log_perf,
)

# The v2 skin (cc_ui_v2) is optional: it needs Pillow, which the app treats as
# an optional dependency. Import it guarded so a missing Pillow can never break
# popup rendering; every v2 code path additionally checks _v2_popup_on(), which
# requires BOTH the UI_V2 flag AND a working renderer before doing anything.
try:
    import cc_ui_v2 as ccv2
except Exception:
    ccv2 = None

# Extra inset (design points) the v2 shell reserves between the rounded window
# edge and the content card, on top of the corner radius. Set to 0: the v2
# "frame" is now a thin brand-gradient hairline baked at the perimeter (see
# cc_ui_v2.bake_border_ring), NOT a wide glow margin — an opaque tk window can't
# render a real translucent glow outside itself, so a wide margin only ever read
# as a lighter "solid border". Kept as a named knob in case a small inset is
# ever wanted again. DPI-scaled at use.
V2_HALO_PTS = 0

# v2 top-right action pills (操作 / 复制) bake to at least this design width so
# they're a matched pair rather than two different sizes. DPI-scaled at use.
V2_ACTION_BTN_MIN_W_PTS = 74


def _source_card_position(anchor_rect, card_size, monitor_rect):
    """Place a source card beside its anchor inside that anchor's monitor."""
    anchor_x, anchor_y, anchor_w, anchor_h = anchor_rect
    width, height = card_size
    left, top, right, bottom = monitor_rect
    x = max(left + 8, min(anchor_x, right - width - 8))
    y = anchor_y + anchor_h + 6
    if y + height > bottom - 8:
        y = anchor_y - height - 6
    y = max(top + 8, min(y, bottom - height - 8))
    return x, y


# ---------------------------------------------------------------------------
# Reliable rounded corners for borderless (overrideredirect) windows.
#
# Previous approach applied a rounded region from Tk's <Configure>/<Map>
# handlers using winfo_width()/height(). During a live drag-resize those
# values lag the requested geometry, so a stale (too-large) region could get
# cached — its rounded corners then fall *outside* the shrunk window and it
# renders square. The fix: subclass the window procedure and re-apply the
# region on WM_WINDOWPOSCHANGED / WM_SIZE, which Windows sends *after* the
# window has actually been resized. GetWindowRect then reports the true final
# size every time, regardless of who triggered the resize (Tk geometry, a
# drag, or a DPI change). This removes all Tk timing/caching races.
# ---------------------------------------------------------------------------
_ROUND_GWLP_WNDPROC = -4
_ROUND_WM_SIZE = 0x0005
_ROUND_WM_WINDOWPOSCHANGED = 0x0047
_ROUND_WM_DPICHANGED = 0x02E0
_ROUND_LRESULT = ctypes.c_ssize_t
_ROUND_WNDPROC = ctypes.WINFUNCTYPE(
    _ROUND_LRESULT, wintypes.HWND, ctypes.c_uint,
    ctypes.c_size_t, ctypes.c_ssize_t)

# hwnd -> {"cb": <WNDPROC>, "old": <old proc ptr>, "radius": int}
# Keeps the ctypes callback alive for the window's whole lifetime (GC of the
# callback while Windows still holds the pointer would crash).
_ROUND_REGISTRY = {}


def _round_apply_region(hwnd, radius):
    """Backwards-compatible shim → win32util.round_apply_region()."""
    win32util.round_apply_region(hwnd, radius)


def _round_prefer_dwm(hwnd):
    """Backwards-compatible shim → win32util.prefer_dwm_rounded()."""
    win32util.prefer_dwm_rounded(hwnd)


def attach_rounded_corners(win, radius):
    """Subclass a Tk Toplevel's window proc so its rounded region is refreshed
    on every real resize. Returns nothing; safe to call once per window."""
    try:
        hwnd = int(win.winfo_id())
    except Exception:
        return
    if hwnd in _ROUND_REGISTRY:
        _ROUND_REGISTRY[hwnd]["radius"] = int(radius)
        _round_apply_region(hwnd, radius)
        return

    user32 = ctypes.windll.user32
    set_ptr = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    call_proc = user32.CallWindowProcW
    set_ptr.restype = ctypes.c_void_p
    set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    call_proc.restype = _ROUND_LRESULT
    call_proc.argtypes = [ctypes.c_void_p, wintypes.HWND, ctypes.c_uint,
                          ctypes.c_size_t, ctypes.c_ssize_t]

    entry = {"cb": None, "old": None, "radius": int(radius)}

    def _wndproc(h, msg, wparam, lparam):
        old = entry["old"]
        res = call_proc(old, h, msg, wparam, lparam) if old else 0
        if msg in (_ROUND_WM_WINDOWPOSCHANGED, _ROUND_WM_SIZE,
                   _ROUND_WM_DPICHANGED):
            _round_apply_region(h, entry["radius"])
        return res

    cb = _ROUND_WNDPROC(_wndproc)
    entry["cb"] = cb
    old_proc = set_ptr(hwnd, _ROUND_GWLP_WNDPROC,
                       ctypes.cast(cb, ctypes.c_void_p))
    entry["old"] = old_proc
    _ROUND_REGISTRY[hwnd] = entry

    _round_prefer_dwm(hwnd)
    _round_apply_region(hwnd, radius)

    def _cleanup(event=None):
        # Only react to the Toplevel's own destruction, not child widgets.
        if event is not None and event.widget is not win:
            return
        # The HWND is gone after destroy; just drop our references so the
        # ctypes callback can be collected. Defer so any in-flight messages
        # during teardown still have a live callback.
        def _drop():
            _ROUND_REGISTRY.pop(hwnd, None)
        try:
            win.after(0, _drop)
        except Exception:
            _ROUND_REGISTRY.pop(hwnd, None)

    win.bind("<Destroy>", _cleanup, add="+")


# ---------------------------------------------------------------------------
# Rounded borderless windows via a transparent colour key.
#
# SetWindowRgn (above) clips the window to a rounded shape, but on some
# compositors (notably remote-desktop / VM sessions) the clipped-out corners
# render as opaque black instead of compositing through to the desktop. For
# the larger chrome windows (settings, history) we instead paint a rounded
# card on a Canvas and set a transparent colour key, so the corner pixels are
# genuinely see-through. The key is a near-black sentinel so that even if a
# session somehow ignored colour-key transparency, the corners would look the
# same as the old behaviour (no regression).
# ---------------------------------------------------------------------------


def _draw_round_rect(cv, x1, y1, x2, y2, r, **kwargs):
    """Draw a filled rounded rectangle on a Canvas as two rectangles plus four
    corner pie-slices. This gives a crisp, exact-radius arc (a smooth-spline
    polygon collapses the radius and bulges the straight edges). All pieces
    share the caller's ``tags`` so they can be cleared/lowered as one."""
    r = max(0, min(int(r), (x2 - x1) // 2, (y2 - y1) // 2))
    fill = kwargs.get("fill", "")
    tags = kwargs.get("tags")
    base = {"fill": fill, "outline": fill, "width": 0}
    if tags:
        base["tags"] = tags
    cv.create_rectangle(x1 + r, y1, x2 - r, y2, **base)
    cv.create_rectangle(x1, y1 + r, x2, y2 - r, **base)
    d = 2 * r
    arc = {"fill": fill, "outline": fill, "style": "pieslice"}
    if tags:
        arc["tags"] = tags
    cv.create_arc(x1, y1, x1 + d, y1 + d, start=90, extent=90, **arc)
    cv.create_arc(x2 - d, y1, x2, y1 + d, start=0, extent=90, **arc)
    cv.create_arc(x1, y2 - d, x1 + d, y2, start=180, extent=90, **arc)
    cv.create_arc(x2 - d, y2 - d, x2, y2, start=270, extent=90, **arc)


class PopupMixin:
    def _make_loading_popup(self):
        """A compact, modern 'translating' card: an accent-coloured spinner
        next to a muted label. Borderless, rounded, no toolbar/scrollbar.

        v2 skin: the same little card repainted with the frosted navy plate +
        brand-gradient hairline shell shared by the other v2 windows, an accent
        (violet) spinner and a calm sub-coloured label — gated on
        ``_v2_popup_on()`` so the flag-off path stays byte-for-byte legacy."""
        v2on = self._v2_popup_on()
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)

        if v2on:
            t = self._v2_window_theme()
            popup_bg = t["bg"]
            popup_border = t["popup_border"]
            popup_hint = t["popup_hint"]
            accent = t["accent"]
            radius = LOADING_CORNER_RADIUS_V2
        else:
            popup_bg = self.theme.get("popup_bg", self.theme["bg"])
            popup_border = self.theme.get("popup_border", self.theme["border"])
            popup_hint = self.theme.get("popup_hint", self.theme["hint_fg"])
            accent = self.theme.get("accent", "#7aa2f7")
            radius = LOADING_CORNER_RADIUS

        # Rounded corners via a transparent colour key (genuinely transparent on
        # this environment, unlike SetWindowRgn cut-outs which render black). The
        # v2 flag routes _rounded_shell to the frosted gradient-hairline shell.
        win._v2 = v2on
        win._v2_resizable = False
        card = self._rounded_shell(win, radius, popup_bg, popup_border)

        row = tk.Frame(card, bg=popup_bg, bd=0, highlightthickness=0)
        row.pack(padx=(22 if v2on else 20), pady=(15 if v2on else 14))

        spinner = tk.Label(
            row,
            text=LOADING_SPINNER[0],
            bg=popup_bg,
            fg=accent,
            font=("Segoe UI Symbol", 13),
        )
        spinner.pack(side="left", padx=(0, 9))
        win._spinner = spinner

        hint = tk.Label(
            row,
            text=(i18n.get("result.explaining") if self._last_class == "code"
                  else i18n.get("result.processing_screenshot")
                  if self._last_origin == "ocr"
                  else i18n.get("result.processing")),
            bg=popup_bg,
            fg=popup_hint,
            font=("Microsoft YaHei UI", 10),
        )
        hint.pack(side="left")
        win._hint_label = hint
        if v2on:
            win._cancel_btn = self._v2_ghost_button(
                row, lambda: self._user_close_popup(win), icon="close", danger=True,
                tooltip=i18n.get("result.cancel"))
            win._cancel_btn.pack(side="left", padx=(10, 0))
            win.bind("<Escape>", lambda e: self._user_close_popup(win))
            win.protocol("WM_DELETE_WINDOW", lambda: self._user_close_popup(win))

        win.update_idletasks()
        # The v2 shell insets the content card by _card_inset (not the full
        # radius), so pad the measured size by whichever the active shell used.
        inset = int(getattr(win, "_card_inset", radius))
        w = card.winfo_reqwidth() + 2 * inset
        h = card.winfo_reqheight() + 2 * inset
        if self._is_centered_layout():
            # Centre the small hint where the fixed result card will appear, so
            # there is no positional jump when the result replaces it.
            bw, bh, bx, by = self._centered_box()
            x = bx + (bw - w) // 2
            y = by + (bh - h) // 2
        else:
            # Follow-cursor layout: use the anchor captured when this cycle was
            # triggered (in _show_loading) so the hint and the result window land
            # in the same place even if the mouse has since moved. Fall back to
            # the live cursor if, for any reason, nothing was captured.
            anchor = getattr(self, "_cycle_anchor", None)
            if anchor is not None:
                x, y = int(anchor[0]), int(anchor[1])
            else:
                x = self.root.winfo_pointerx() + 12
                y = self.root.winfo_pointery() + 18
            x, y = self._clamp_to_monitor(x, y, w, h)
        self._reveal_rounded_window(win, w, h, x, y)
        # Clicking anywhere outside dismisses only the loading hint — but arm
        # that only after a short grace period. Revealing this popup activates
        # it (see _bring_to_front); meanwhile closing the quick-input window
        # hands the OS foreground to another window asynchronously, and that
        # handoff races our activation. The stray FocusOut it delivers would
        # otherwise dismiss the "translating…" hint the instant it appears, so
        # the user never sees it. Only a genuine, later focus loss should close
        # it.
        win._dismiss_armed = False

        def check_focus():
            if win is not self.popup or not win.winfo_exists():
                return
            focused = win.focus_displayof()
            if focused is None or focused.winfo_toplevel() is not win:
                self._on_loading_focus_out(win)

        # Tab from the window to its own cancel button also sends FocusOut.
        # Check the settled focus, never a transient handoff to a child.
        win.bind("<FocusOut>", lambda _e: self.root.after(0, check_focus)
                 if win._dismiss_armed else None)

        def _arm_loading_dismiss():
            try:
                if tk.Toplevel.winfo_exists(win):
                    win._dismiss_armed = True
            except Exception:
                pass

        try:
            self._window_after(win, 600, _arm_loading_dismiss)
        except tk.TclError as exc:
            log_error("arm_loading_dismiss", exc)
            win._dismiss_armed = True
        return win

    def _on_loading_focus_out(self, win):
        """Dismiss the loading hint when it loses focus — but ignore the focus
        churn that immediately follows revealing it (see _make_loading_popup),
        which would otherwise close the hint before the user ever sees it."""
        if getattr(win, "_dismiss_armed", False):
            self._dismiss_loading_popup()

    def _build_popup_header(self, win, frame, *, title, is_error, popup_bg,
                            popup_border, hint, accent, theme):
        # Header = title bar + hairline separator, measured as one unit so the
        # geometry math (which reads win._bar height) accounts for both.
        header = tk.Frame(frame, bg=popup_bg, bd=0, highlightthickness=0)
        header.pack(fill="x")
        win._bar = header

        bar = tk.Frame(header, bg=popup_bg, bd=0, highlightthickness=0)
        bar.pack(fill="x", padx=POPUP_BAR_PAD_X,
                 pady=(POPUP_BAR_PAD_TOP, POPUP_BAR_PAD_BOTTOM))

        title_color = theme["status_err"] if is_error else accent
        v2on = bool(getattr(win, "_v2", False)) and ccv2 is not None
        scale = self._ui_scale()

        drag_targets = [bar]
        # v2 shows the REAL app logo (dark tile on the navy card); legacy also
        # uses the real .ico. Fall back to the drawn gradient badge only if the
        # icon file/PIL is unavailable.
        if v2on:
            logo_img = self._v2_logo_image(22) or self._v2_badge_image(24)
        else:
            logo_img = self._logo_image(15)
        if logo_img:
            logo_lbl = tk.Label(bar, image=logo_img, bg=popup_bg, bd=0,
                                highlightthickness=0)
            logo_lbl.image = logo_img
            # v2: indent the logo to the body-text column (POPUP_BODY_PAD_X +
            # POPUP_TEXT_PAD_X, measured from the card; the bar already sits at
            # POPUP_BAR_PAD_X) so its left edge lines up with the translation
            # text below. Centre-anchor so it shares the title's vertical centre.
            if v2on:
                left_pad = (POPUP_BODY_PAD_X + POPUP_TEXT_PAD_X
                            - POPUP_BAR_PAD_X)
                logo_lbl.pack(side="left", padx=(max(0, left_pad), 8),
                              anchor="center")
            else:
                logo_lbl.pack(side="left", padx=(0, 6))
            drag_targets.append(logo_lbl)

        if v2on and not is_error:
            title_lbl = self._v2_title_label(
                bar, title, bg=popup_bg, accent=accent, scale=scale,
                cache_tag="title", size=13)
        elif v2on:
            title_lbl = tk.Label(bar, text=title, bg=popup_bg, bd=0,
                                 fg=title_color, font=("Microsoft YaHei UI", 10))
        else:
            title_lbl = tk.Label(bar, text=title if logo_img else "●  " + title,
                                 bg=popup_bg, fg=title_color,
                                 font=("Microsoft YaHei UI", 9, "bold"))
        title_lbl.pack(side="left", anchor="center", padx=(0, round(6 * scale)))
        win._header_title = title_lbl
        drag_targets.append(title_lbl)

        action_min_w = ccv2.scaled(V2_ACTION_BTN_MIN_W_PTS, scale) if ccv2 else 0

        def _mk_btn(txt, cmd, danger=False):
            if v2on and not danger:
                if txt == i18n.get("result.actions"):
                    return self._v2_soft_button(
                        bar, txt, cmd, icon="more", ghost=True,
                        tooltip=txt, feedback=(i18n.get("result.processing"),))
                return self._v2_soft_button(bar, txt, cmd, min_w=action_min_w,
                                            primary=is_error)
            active_bg = (theme["btn_close_active"] if danger
                         else theme["btn_active"])
            active_fg = "#ffffff" if danger else theme["fg"]
            return self._pill_button(
                bar, txt, cmd,
                bg=popup_bg, fg=hint,
                hover_bg=popup_bg, hover_fg=hint,
                active_bg=active_bg, active_fg=active_fg,
                font=("Microsoft YaHei UI", 9), padx=9, pady=1,
            )

        if v2on:
            close_btn = self._v2_ghost_button(
                bar, lambda: self._user_close_popup(win), icon="close", danger=True,
                tooltip=i18n.get("settings.label.close"))
            close_btn.pack(side="right", padx=(0, 2))

            pin_btn = self._v2_ghost_button(
                bar, lambda: self._toggle_popup_pin(win, pin_btn), icon="pin",
                tooltip=i18n.get("result.pin"))
            pin_btn.pack(side="right", padx=(0, 2))
            win._pin_btn = pin_btn

            copy_btn = self._v2_soft_button(
                bar, i18n.get("result.copy"), self._copy_result, icon="copy",
                min_w=action_min_w, feedback=(i18n.get("result.copied"),
                                              i18n.get("result.copy_failed"),
                                              i18n.get("result.copy_all")))
            copy_btn.pack(side="right", padx=(6, 6))
            win._copy_btn = copy_btn
            win._copy_set = getattr(copy_btn, "_chip_set", None)
        else:
            close_btn = _mk_btn("✕", lambda: self._user_close_popup(win), danger=True)
            close_btn.pack(side="right")

            # Pushpin toggle: keep this result above other windows only when the
            # user asks. Off by default (see _make_popup: win._pinned = False).
            pin_btn = tk.Button(
                bar, text="\uE718",
                command=lambda: self._toggle_popup_pin(win, pin_btn),
                bg=popup_bg, fg=hint, activebackground=popup_bg,
                activeforeground=accent, relief="flat", bd=0,
                highlightthickness=0,
                font=("Segoe MDL2 Assets", 10), cursor="hand2", padx=9, pady=1)
            pin_btn.pack(side="right", padx=(0, 4), pady=(4, 0))
            pin_btn.bind("<Enter>", lambda e: pin_btn.config(fg=accent))
            pin_btn.bind(
                "<Leave>",
                lambda e: pin_btn.config(
                    fg=(accent if getattr(win, "_pinned", False) else hint)))
            win._pin_btn = pin_btn
            self._make_tooltip(pin_btn, i18n.get("result.pin"))

            copy_btn = _mk_btn(i18n.get("result.copy"), self._copy_result)
            copy_btn.pack(side="right", padx=(0, 4))
            win._copy_btn = copy_btn
        win._btn_bar = bar
        win._mk_bar_btn = _mk_btn
        if is_error:
            no_source = getattr(self, "_last_origin", None) == "ocr" and not self._last_input
            retry_btn = _mk_btn(i18n.get(
                "result.recapture" if no_source else "result.retranslate"), self._retry)
            retry_btn.pack(side="right", padx=(0, 4))
            win._retry_btn = retry_btn
            if v2on:
                win._diagnose = self._v2_ghost_button(
                    bar, self.open_diagnostics, icon="info", tooltip=i18n.get("diagnostics.title"))
                win._diagnose.pack(side="right", padx=(0, 4))

        # Legacy keeps a hairline under the header; v2 drops it (the concept has
        # no divider between the title and the translation body).
        if not v2on:
            tk.Frame(header, bg=popup_border, height=1,
                     bd=0, highlightthickness=0).pack(
                         fill="x", padx=POPUP_BAR_PAD_X)

        # Dragging the header (but not the buttons) moves the window.
        self._make_draggable(tuple(drag_targets), lambda: self.popup,
                             guard=lambda: self._resize_mode)

    def _toggle_popup_pin(self, win, pin_btn):
        """Toggle whether a result popup stays above other windows. Off by
        default; the header pushpin is the only way to turn it on. Failing to
        set the attribute must never crash the popup."""
        try:
            win._pinned = not getattr(win, "_pinned", False)
            win.attributes("-topmost", win._pinned)
        except Exception as e:
            log_error("toggle_pin", e)
            return
        t = self.theme
        accent = t.get("accent", "#7aa2f7")
        hint = t.get("popup_hint", t["hint_fg"])
        # The active chip carries the rotated red pin.
        if getattr(pin_btn, "_chip_active", None) is not None:
            pin_btn._active = bool(win._pinned)
            pin_btn.config(image=(pin_btn._chip_active if win._pinned
                                  else pin_btn._chip_normal))
        else:
            pin_btn.config(fg=(accent if win._pinned else hint))

    def _build_popup_body(self, win, frame, *, popup_bg, is_error, highlight):
        body = tk.Frame(frame, bg=popup_bg, bd=0, highlightthickness=0)
        body.pack(fill="both", expand=True,
                  padx=POPUP_BODY_PAD_X, pady=(0, POPUP_BODY_PAD_BOTTOM))

        scroll = ttk.Scrollbar(body, orient="vertical",
                               style="CC.Vertical.TScrollbar")
        text = tk.Text(
            body,
            bg=popup_bg,
            fg=self.theme["fg"],
            font=("Microsoft YaHei UI", self.cfg[CFG.FONT_SIZE]),
            wrap="word",
            relief="flat",
            bd=0,
            padx=POPUP_TEXT_PAD_X,
            pady=POPUP_TEXT_PAD_Y,
            insertwidth=0,
            selectbackground=self.theme["sel_bg"],
            highlightthickness=0,
            spacing1=2 if win._v2 else 3,
            spacing2=round(3 * self._ui_scale()) if win._v2 else 5,
            spacing3=2 if win._v2 else 3,
            width=1,
            height=1,
            yscrollcommand=scroll.set,
        )
        def _on_scrollbar(*args):
            # Dragging/clicking the scrollbar is a manual scroll too, so it must
            # also opt out of stream auto-pin-to-top.
            try:
                self._ss.user_scrolled = True
            except Exception:
                pass
            return text.yview(*args)
        scroll.config(command=_on_scrollbar)
        text.pack(side="left", fill="both", expand=True)
        win._text = text
        win._scroll = scroll
        win._scroll_body = body
        win._text_font = tkfont.Font(font=text.cget("font"))

        # Result popups render markdown-lite rich text; error popups stay plain
        # so a raw error string is never mis-parsed as markup.
        text._rich = not is_error
        if text._rich:
            self._configure_rich_tags(text)
            if highlight:
                # Final (non-streaming) frame: syntax-highlight code blocks.
                text._rich_highlight = True

    def _layout_popup_offscreen(self, win, message, anchor):
        """Measure and fill the popup while it stays parked off-screen, and
        return the final on-screen (w, h, x, y). The window is deliberately NOT
        moved on-screen here: the caller performs a single geometry move once
        the rounded card has been painted, so the reveal never flashes an
        unpainted colour-key (near-black) frame or a mid-measurement resize."""
        w, h = self._size_popup(win, message)
        if self._is_centered_layout():
            # Unified layout: the popup is sized by the SAME content-driven
            # measurement as follow-cursor mode (_size_popup); "centred" only
            # changes WHERE it lands — horizontally and vertically centred on
            # the active monitor. A final result's size is known, so it can be
            # centred exactly; streaming opens centred then grows down (see
            # _size_popup_stream_grow).
            rect = get_monitor_rect()
            if rect:
                left, top, right, bottom = rect
            else:
                left, top = 0, 0
                right = self.root.winfo_screenwidth()
                bottom = self.root.winfo_screenheight()
            x = left + ((right - left) - w) // 2
            y = top + ((bottom - top) - h) // 2
            x, y = self._clamp_to_monitor(x, y, w, h, ref=(x, y))
            return w, h, x, y
        if anchor is not None:
            x, y = int(anchor[0]), int(anchor[1])
            try:
                px = int(self.root.winfo_pointerx())
                py = int(self.root.winfo_pointery())
                if x == 0 and y == 0 and (px > 24 or py > 24):
                    x, y = px + 12, py + 18
            except Exception:
                pass
        else:
            x = self.root.winfo_pointerx() + 12
            y = self.root.winfo_pointery() + 18
        x, y = self._clamp_to_monitor(x, y, w, h, ref=anchor)
        return w, h, x, y

    def _bind_popup_window_events(self, win):
        win.bind("<Motion>", self._popup_motion)
        win.bind("<ButtonPress-1>", self._popup_press)
        win.bind("<B1-Motion>", self._popup_drag)
        win.bind("<ButtonRelease-1>", self._popup_release)
        def escape(_event):
            comparison = getattr(win, "_comparison", None)
            if comparison is not None and comparison._lookup.word:
                comparison._lookup.close()
            elif comparison is not None:
                self._close_comparison(win)
            else:
                self._user_close_popup(win)
            return "break"
        win.bind("<Escape>", escape)
        win.protocol("WM_DELETE_WINDOW", lambda: self._user_close_popup(win))

    def _make_popup(self, message, anchor=None, is_error=False, title=None,
                    highlight=False, reveal=True, result_actions=False, document=None):
        t = self.theme
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        # Result windows no longer force always-on-top. The user opts in per
        # window via the pin button in the header (see _build_popup_header);
        # default is off so results stop covering everything else.
        win._pinned = False
        # Give the result popup a real taskbar button so it can always be found
        # again when it isn't on top. Ex-style / owner changes must be applied
        # while the window is hidden, before deiconify, to take effect.
        try:
            win.update_idletasks()
            # Keep the Tk owner link for transparent rounded cards: detaching it
            # breaks Tk's reported root coordinates/focus behavior on some hosts.
            win32util.set_taskbar_presence(
                int(win.winfo_id()), True, detach_owner=False)
        except Exception as e:
            log_error("popup_taskbar", e)

        popup_bg = t.get("popup_bg", t["bg"])
        popup_border = t.get("popup_border", t["border"])
        hint = t.get("popup_hint", t["hint_fg"])
        accent = t.get("accent", "#7aa2f7")

        # v2 skin: when the UI_V2 selection is on and the renderer is
        # available, mark the window v2 (so _rounded_shell paints the gradient
        # shell) and swap the content colours to the deep-navy palette. Legacy
        # is untouched when the flag is off — win._v2 stays False.
        win._v2 = self._v2_popup_on()
        # The result popup is edge-resizable (the thin v2 ring falls through to
        # the resize handler; see _rounded_shell_v2 and _resize_hit).
        win._v2_resizable = True
        win._source_text = getattr(self, "_last_input", None)
        win._translation_options = getattr(self, "_translation_options", None)
        win._summarized = getattr(self, "_result_summarized", False)
        win._original_length = getattr(self, "_original_length", None)
        win._reading_width = 0
        if win._v2:
            t = self._v2_window_theme()
            v2c = self._v2_tk_colors()
            popup_bg = v2c["panel"]
            popup_border = v2c["border"]
            hint = v2c["hint"]
            accent = v2c["accent"]
            src = win._source_text
            if src and not is_error and not is_single_word(src):
                short = (len(src) <= 100 and src.count("\n") <= 2
                         and getattr(self, "_last_class", "text") == "text")
                win._reading_width = (round(372 * self._ui_scale()) if short
                                      else self._centered_width_px())

        # Rounded corners via a transparent colour key (genuinely transparent on
        # this environment, unlike SetWindowRgn cut-outs which render black). v2
        # uses a larger radius for a softer, more modern card; the sizing math
        # below reads win._corner_radius so the inset stays in sync.
        radius = V2_CORNER_RADIUS if win._v2 else POPUP_CORNER_RADIUS
        win._corner_radius = radius
        # Legacy insets the card by the full radius; the v2 shell overrides this
        # with a much smaller decoupled inset (see _rounded_shell_v2). The
        # sizing math below reads win._card_inset so the window is exactly as
        # large as the card needs, with no wide dead band.
        win._card_inset = radius
        card = self._rounded_shell(win, radius,
                                   popup_bg, popup_border)
        self._build_popup_header(
            win, card, title=(title or i18n.get("result.title")),
            is_error=is_error, popup_bg=popup_bg,
            popup_border=popup_border, hint=hint, accent=accent, theme=t)
        self._build_popup_body(
            win, card, popup_bg=popup_bg, is_error=is_error,
            highlight=highlight)
        if result_actions:
            self._add_result_controls(win, not is_error)
            if not is_error:
                self._prepare_result_content(win, message, document)

        # Measure, fill and paint the popup while it is still WITHDRAWN, then
        # reveal it with exactly the same two-step sequence that
        # _reveal_rounded_window uses (the loading / history / settings windows
        # use that helper and never flash).
        #
        # The flash bug: the old code did deiconify() first, THEN measured the
        # text size.  DWM composited the window at its default/small size the
        # moment it was deiconified; moving on-screen later briefly showed that
        # stale composite → visible "small window first, then large" jump.
        #
        # Fix: keep the window WITHDRAWN for the entire measurement phase.
        # _size_popup maps and measures the text off-screen. Once we know
        # (w, h) we follow
        # _reveal_rounded_window exactly:
        #   1. geometry(w×h off-screen) + deiconify  → DWM first sees window
        #      at the CORRECT size (no stale small thumbnail)
        #   2. update_idletasks + _round_redraw       → paint rounded card
        #   3. geometry(w×h on-screen)                → position-only move;
        #      DWM composite is already correct, no size change on reveal
        win.geometry("+{}+{}".format(-4000, -4000))
        win.update_idletasks()   # lay out widgets while still withdrawn
        w, h, x, y = self._layout_popup_offscreen(win, message, anchor)
        self._record_v2_size(win, w, h)

        self._bind_popup_window_events(win)
        self._apply_taskbar_identity(win)
        # Cache the intended on-screen position so _window_xy can report it
        # even while the window is still parked off-screen (needed by the
        # deferred reveal path below, where the caller performs the reveal).
        self._remember_window_xy(win, x, y)

        # Step 1: deiconify at the correct final size, still off-screen.
        # DWM now has a composite at (w, h) — no default-size artefact.
        # Flush layout/painting only. A full update() can dispatch a final
        # result or close before the caller has assigned this window to popup.
        win.geometry(f"{w}x{h}+-4000+-4000")
        win.deiconify()
        win.update_idletasks()
        win._round_redraw()

        if not reveal:
            # Deferred reveal: window is mapped off-screen at its correct
            # size; the caller (e.g. streaming first frame) performs the
            # sole on-screen geometry move so no intermediate size is shown.
            return win

        # Step 2: position-only move on-screen — size does not change, so
        # DWM's existing composite is the correct final frame.
        win.geometry(f"{w}x{h}+{x}+{y}")
        self._remember_window_xy(win, x, y)
        win.update_idletasks()
        win._round_redraw()
        self._bring_to_front(win)
        return win

    @staticmethod
    def _toolbar_width(win, monitor_width):
        bar = win._btn_bar
        extra = sum(max(0, button._feedback_width - button._chip_normal.width())
                    for button in bar.winfo_children() if hasattr(button, "_feedback_width"))
        inset = 2 * win._card_inset
        if bar.winfo_reqwidth() + 2 * POPUP_BAR_PAD_X + extra + inset > monitor_width - 8:
            # Keep the actions on their own row when a long title would crowd them.
            win._header_title.pack_configure(side="top", anchor="w", pady=(0, 4))
            win.update_idletasks()
        # Feedback changes only the button row, not an error underneath it.
        win._toolbar_min_width = max(win._bar.winfo_reqwidth(),
                                     bar.winfo_reqwidth() + 2 * POPUP_BAR_PAD_X + extra) + inset
        return win._toolbar_min_width

    @staticmethod
    def _text_extent(text):
        # Display-line count alone assumes a uniform font. Headings and embedded
        # buttons can be taller and leave an otherwise unscrollable last line.
        lines, pixels = text.count("1.0", "end", "displaylines", "ypixels")
        return max(1, lines), pixels + 2 * POPUP_TEXT_PAD_Y

    @staticmethod
    def _popup_chrome_height(win):
        badges = (getattr(win, "_review_badge", None), getattr(win, "_term_badge", None))
        extra = sum(b.winfo_reqheight() for b in badges if b and b.winfo_manager())
        return win._bar.winfo_reqheight() + extra

    def _size_popup(self, win, message):
        """Set the message and return the popup's exact (width, height) in px,
        measured from tkinter's own layout of the real text — not estimated.

        The Text width (in char columns) is the longest logical line capped at
        a max; tkinter then reports the precise pixel reqwidth/reqheight, and
        we read the true wrapped line count for the height."""
        text = win._text
        # Content sits inside the rounded colour-key card, inset by the card
        # inset on every side (the v2 shell decouples this from the visual
        # corner radius so the dead band is thin — see _rounded_shell_v2). The
        # window must be that much larger than the measured text. (Cancels with
        # the body pad exactly as the old shell-pad inset did, so effective
        # wrapping width is unchanged.)
        shell_pad = int(getattr(win, "_card_inset",
                                getattr(win, "_corner_radius",
                                        POPUP_CORNER_RADIUS)))

        rect = get_monitor_rect()
        mon_w = (rect[2] - rect[0]) if rect else self.root.winfo_screenwidth()
        # Column cap: long results may widen up to the centred card's width so
        # they don't wrap into a tall, narrow column; short results still hug
        # their own longest line (see `cols` below). Never wider than the
        # monitor allows.
        avg_char_px = max(win._text_font.measure("0"), 7)
        screen_cap = max(24, int((mon_w * 0.9) / avg_char_px))
        max_cols = min(self._wide_cols(win, shell_pad), screen_cap)

        # Longest logical line in display columns (CJK counts as 2).
        def line_cols(s):
            return sum(2 if ord(c) > 0x2E7F else 1 for c in s)
        longest_cols = max((line_cols(ln) for ln in message.split("\n")),
                           default=1)
        # +2 cols of slack: Text's char-based width vs real CJK glyph width is
        # inexact, and a tight fit makes a line wrap spuriously (a 1-line
        # string measured as 3), leaving the window too tall.
        cols = min(max(longest_cols + 2, 8), max_cols)

        self._fill_text(text, message)
        text.config(width=cols, height=1)
        text.update_idletasks()
        # Pre-stretch the popup to the Text's requested width BEFORE counting
        # wrapped display lines, and make sure the window is actually MAPPED
        # while we count.
        #
        # A withdrawn (unmapped) Toplevel reports a 1px-wide Text, so wrap="word"
        # folds every single character onto its own line and the display-line
        # count explodes — a 2-line translation gets measured as dozens of lines,
        # then min(.., max_lines) leaves the window hugely too tall with a big
        # empty gap below the text (and sometimes a spurious scrollbar). Fresh
        # non-streaming popups are measured while still withdrawn, which is
        # exactly when this bit. Mapping the window off-screen first makes the
        # geometry take effect so the Text has its real width and the count is
        # correct. (Streaming never hit this: it reuses an already-mapped window;
        # the append path below is likewise already on-screen — hence the guard.)
        # Measure the fully populated toolbar before counting wrapped lines.
        req_w = max(text.winfo_reqwidth() + 2 * shell_pad, self._toolbar_width(win, mon_w))
        if win._reading_width:
            req_w = max(win._toolbar_min_width, min(win._reading_width, mon_w - 8))
        if not win.winfo_ismapped():
            win.geometry(f"{req_w}x1000+-4000+-4000")
            win.deiconify()
        elif not win._v2:
            win.geometry(f"{req_w}x1000")
        if win._v2:
            win._fit_card_width(req_w)
            # Request the full measurement area so the embedded Tk card actually
            # relays its new width to Text before the first display-line count.
            text.config(height=22)
        text.update_idletasks()
        true_lines, pixel_h = self._text_extent(text)
        max_lines = 22
        bar_h = self._popup_chrome_height(win)
        monitor_h = rect[3] - rect[1] if rect else win.winfo_screenheight()
        available = max(1, monitor_h - bar_h - 2 * shell_pad - POPUP_BODY_PAD_BOTTOM - 8)
        if win._v2 and rect:
            max_lines = max(2, min(max_lines, (available - 2 * POPUP_TEXT_PAD_Y)
                                   // (win._text_font.metrics("linespace") + 4)))
        display_lines = min(true_lines, max_lines)
        text.config(height=display_lines)

        # Show the scrollbar only when the content is taller than the popup.
        overflow = true_lines > max_lines or pixel_h > available
        if overflow:
            win._scroll.pack(side="right", fill="y", before=text)
            win._text.bind("<MouseWheel>", self._on_mousewheel)
            win._scroll_body.bind("<MouseWheel>", self._on_mousewheel)
        else:
            win._scroll.pack_forget()
        text.update_idletasks()

        w = req_w
        if overflow and not win._reading_width:
            w += win._scroll.winfo_reqwidth()
        # The body frame is packed with pady=(0, POPUP_BODY_PAD_BOTTOM); that
        # bottom gap lives inside the card but is NOT part of the Text's own
        # reqheight, so it must be added explicitly. Omitting it squeezed the
        # Text below its requested height and clipped the last line's descenders
        # (e.g. the "p" in "unmapped" showed only its top half).
        body_h = min(available, text.winfo_reqheight()) if overflow else pixel_h
        h = body_h + bar_h + (shell_pad * 2) + POPUP_BODY_PAD_BOTTOM
        # Final content already fits the text exactly; use the compact floor so a
        # short result hugs its text instead of being padded to the streaming
        # minimum.
        h = max(int(h), MIN_POPUP_HEIGHT_COMPACT)
        return int(w), int(h)

    def _size_popup_stream_grow(self, win, message):
        """Streaming: width fixed, height grows down from a fixed anchor.

        TWO heights, deliberately decoupled:

        * The OPENING height is modest — STREAM_OPEN_MIN_LINES of text (DPI-
          scaled from the live font). The window opens near its real size and
          only ever grows past it with content; it never shrinks. So a short
          streamed output (a summary compresses a long selection into a few
          lines, and streaming is gated on INPUT length, not output length)
          opens small and stays small — no "先大再小" balloon-then-collapse —
          while a long translation grows smoothly downward.
        * The RESERVED room — how far the anchor is pushed up when the cursor
          sits near the screen bottom — uses the taller centred-card height so
          a long stream has somewhere to grow into. This only shifts a short
          popup's *position* slightly higher; it never inflates its height.

        The monitor and anchor are locked on the first frame so a mouse that
        drifts mid-stream never drags the window around."""
        text = win._text
        # Match _size_popup: the colour-key card inset (decoupled from the
        # visual corner radius by the v2 shell so the dead band stays thin).
        shell_pad = int(getattr(win, "_card_inset",
                                getattr(win, "_corner_radius",
                                        POPUP_CORNER_RADIUS)))

        # Lock the monitor on the first frame; reuse it for the whole stream so a
        # cursor that wanders onto another display can't shift the anchor.
        if self._ss.monitor_rect is not None:
            left, top, right, bottom = self._ss.monitor_rect
        else:
            rect = get_monitor_rect()
            if rect:
                left, top, right, bottom = rect
            else:
                left, top = 0, 0
                right = self.root.winfo_screenwidth()
                bottom = self.root.winfo_screenheight()
            self._ss.monitor_rect = (left, top, right, bottom)
        mon_w = right - left
        mon_h = bottom - top

        avg_char_px = max(win._text_font.measure("0"), 7)
        screen_cap = max(24, int((mon_w * 0.9) / avg_char_px))
        # Streamed output is long by definition, so from the first frame use the
        # centred card's width (clamped to screen). This stops long translations
        # from piling up in a tall, narrow column that scrolls forever. Width is
        # locked for the whole stream via _ss.cols so it never wanders.
        preferred_cols = min(max(36, self._wide_cols(win, shell_pad)), screen_cap)
        cols = self._ss.cols or preferred_cols
        self._ss.cols = cols

        # Preserve the reader's scroll position across the delete+reinsert in
        # _fill_text. That rebuild snaps the view to the top; the forced
        # layout flushes below (used to measure the line count) would then PAINT
        # the top for a frame before _set_popup_text restored the position,
        # flashing the whole popup on every ~50ms stream frame once the user had
        # scrolled ("闪来闪去"). Capturing the top line BEFORE the refill and
        # re-applying it BEFORE each measurement paint keeps scrolling during a
        # live stream flicker-free. (The streamed text is append-only, so this
        # line index stays valid after the rebuild.)
        prev_top = None
        if getattr(self._ss, "user_scrolled", False):
            try:
                prev_top = text.index("@0,0")
            except Exception:
                prev_top = None

        self._fill_text(text, message)
        if prev_top is not None:
            try:
                text.yview(prev_top)
            except Exception:
                pass
        text.config(width=cols, height=1)
        text.update_idletasks()
        # The opening Y can change when a scrollbar becomes necessary. Reserve
        # its width in both layouts and measure at the actual stream width.
        width = self._ss.fixed_w or min(win._reading_width, mon_w - 8) or (
            text.winfo_reqwidth() + 2 * shell_pad + win._scroll.winfo_reqwidth())
        width = max(width, self._toolbar_width(win, mon_w))
        if not self._ss.fixed_w and win.winfo_x() <= -3000:
            win.geometry(f"{width}x{win.winfo_height()}+-4000+-4000")
            if win._v2:
                win._fit_card_width(width)
            text.update_idletasks()
        self._ss.fixed_w = width
        true_lines, pixel_h = self._text_extent(text)

        bar_h = self._popup_chrome_height(win)

        # Fix the anchor ONCE. Reserve room below it using the TALLER centred
        # card height so a long stream has space to grow into when the cursor is
        # near the screen bottom. This is RESERVATION ONLY (positioning) — it is
        # decoupled from the modest opening height below, so a short summary that
        # never fills this room isn't inflated to it; the anchor just sits a
        # little higher on a low cursor, which is harmless.
        reserve_h = min(self._centered_height_px(), max(120, mon_h - 20))
        min_top = top + 12
        if self._ss.origin_y is None or self._ss.origin_x is None:
            if self._is_centered_layout():
                # Centred layout (方案1): OPEN centred on the monitor, then grow
                # downward — same content-driven sizing/rendering as follow-cursor
                # mode, only positioned centrally. The opening frame is vertically
                # centred so it lands exactly where the centred loading hint was
                # (no jump when the result replaces it); the fixed top then lets
                # later frames extend downward without a per-frame recentre. No
                # cursor is read, so a low mouse can't shrink it. origin_x is
                # recomputed from the locked width each frame in _set_popup_text.
                line_px_est = max(win._text_font.metrics("linespace") + 6, 14)
                open_h_est = (bar_h + (shell_pad * 2) + POPUP_BODY_PAD_BOTTOM
                              + STREAM_OPEN_MIN_LINES * line_px_est)
                max_origin_y = max(min_top, bottom - open_h_est - 8)
                self._ss.origin_y = max(
                    min_top, min(top + (mon_h - open_h_est) // 2, max_origin_y))
                self._ss.origin_x = left
            else:
                cx, cy = self._window_xy(win)
                if (cx, cy) == (0, 0):
                    cx, cy = left + 12, min_top
                # Push up so at least reserve_h fits below the anchor (or as
                # much as a short screen allows).
                max_origin_y = max(min_top, bottom - reserve_h - 8)
                self._ss.origin_y = min(max(cy, min_top), max_origin_y)
                self._ss.origin_x = cx
        # Height may only grow downward from the fixed anchor to the screen edge.
        max_popup_h = max(1, int(bottom - self._ss.origin_y - 8))

        available_text_h = max(
            24, max_popup_h - bar_h - (shell_pad * 2) - POPUP_BODY_PAD_BOTTOM)
        line_px = max(win._text_font.metrics("linespace") + 6, 14)
        max_lines_by_height = max(4, int(available_text_h / line_px))

        display_lines = min(true_lines, max_lines_by_height)
        text.config(height=display_lines)

        overflow = true_lines > max_lines_by_height or pixel_h > available_text_h
        if overflow:
            win._scroll.pack(side="right", fill="y", before=text)
            win._text.bind("<MouseWheel>", self._on_mousewheel)
            win._scroll_body.bind("<MouseWheel>", self._on_mousewheel)
        else:
            win._scroll.pack_forget()
        if prev_top is not None:
            try:
                text.yview(prev_top)
            except Exception:
                pass
        text.update_idletasks()

        # Include the body frame's bottom pad (pady=(0, POPUP_BODY_PAD_BOTTOM)):
        # like _size_popup, this gap sits inside the card but outside the Text's
        # reqheight, so leaving it out clipped the final streamed line.
        body_h = text.winfo_reqheight() if overflow else pixel_h
        content_h = body_h + bar_h + (shell_pad * 2) + POPUP_BODY_PAD_BOTTOM

        # Opening floor is a few LINES of text (DPI-scaled via the live font),
        # NOT the tall centred-card height reserved above for positioning. The
        # window opens near its real size and only grows: a short summary opens
        # small and stays small (no balloon-then-collapse), a long translation
        # grows downward into the reserved room. Growth is monotonic (max_h) so
        # it never shrinks — no "先大再小" flicker, and a mid-stream drag stays
        # put. The final frame runs the same path (grow-only lands exactly on
        # the final content height because content only ever appends).
        open_floor = (bar_h + (shell_pad * 2) + POPUP_BODY_PAD_BOTTOM
                      + (1 if win._reading_width else STREAM_OPEN_MIN_LINES) * line_px)
        h = max(content_h, min(open_floor, max_popup_h))
        if self._ss.max_h:
            h = max(h, self._ss.max_h)
        h = min(h, max_popup_h)
        self._ss.max_h = int(h)

        return int(self._ss.fixed_w), int(h)

    def _remember_window_xy(self, win, x, y):
        """Cache the last geometry position we explicitly applied to `win`.
        Needed because some Win32 style combos can make Tk briefly report (0,0)
        even though the real window is elsewhere."""
        try:
            win._screen_xy = (int(x), int(y))
        except Exception:
            pass

    def _window_xy(self, win):
        """Best-effort screen position for a Toplevel.
        Prefer Tk's x/y, but fall back to cached geometry when Tk reports stale
        origin coordinates for owner-style edge cases."""
        cached = getattr(win, "_screen_xy", None)
        try:
            x = int(win.winfo_x())
            y = int(win.winfo_y())
        except Exception:
            if isinstance(cached, tuple) and len(cached) == 2:
                return int(cached[0]), int(cached[1])
            return 0, 0
        if isinstance(cached, tuple) and len(cached) == 2:
            cx, cy = int(cached[0]), int(cached[1])
            if (x, y) == (0, 0) and (cx, cy) != (0, 0):
                return cx, cy
            # While a popup is parked far off-screen (deferred reveal), Tk
            # reports the park coordinates. Prefer the intended on-screen
            # position we cached so stream anchoring/monitor detection is right.
            if x <= -3000 and cx > -3000:
                return cx, cy
        return x, y

    def _on_mousewheel(self, event):
        if self.popup and getattr(self.popup, "_text", None):
            # A manual scroll opts the user out of stream auto-pin-to-top so a
            # later frame (or the final frame) won't yank the view back up.
            try:
                self._ss.user_scrolled = True
            except Exception:
                pass
            self.popup._text.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    @staticmethod
    def _window_after(win, delay_ms, callback):
        """Cancel presentation timers before Tk unregisters a closed window's commands."""
        pending = getattr(win, "_window_jobs", None)
        if pending is None:
            pending = win._window_jobs = set()

            def cancel(event):
                if event.widget is win:
                    while pending:
                        win.after_cancel(pending.pop())

            win.bind("<Destroy>", cancel, add="+")

        def run():
            pending.discard(token)
            callback()

        token = win.after(delay_ms, run)
        pending.add(token)

    def _bring_to_front(self, win):
        """Raise a borderless window above other apps AND make it the true
        foreground/active window, so it behaves like a normal window.

        Two failure modes this addresses:
        * A plain lift() only reorders within our own app's z-group, so a window
          sitting behind another application would appear 'stuck' and re-pressing
          the hotkey would feel like the feature failed to launch.
        * Merely *raising* a window (e.g. a topmost pulse) without *activating*
          it leaves Windows in a 'top-but-not-active' state: the window floats on
          top, yet clicking another app won't send it behind until this window is
          clicked once. That is the 'still force-topmost' feeling users hit.

        So we do a real foreground activation on the window's ACTUAL top-level
        HWND (Tk's winfo_id() is only the inner frame — activation on it no-ops).
        Only if the OS refuses activation (rare foreground-lock races) do we fall
        back to a brief, self-releasing topmost pulse purely for visibility."""
        try:
            win.deiconify()
        except Exception:
            pass
        try:
            win.lift()
        except Exception:
            pass
        activated = False
        try:
            top_hwnd = win32util.get_toplevel_hwnd(int(win.winfo_id()))
            activated = win32util.activate_foreground(top_hwnd)
        except Exception:
            activated = False
        try:
            win.focus_set()
        except Exception:
            try:
                win.focus_force()
            except Exception:
                pass
        if activated or getattr(win, "_pinned", False):
            # Real activation succeeded (window is active and can be sent behind
            # by clicking elsewhere), or the window is pinned and legitimately
            # stays topmost — either way, no fallback pulse needed.
            return
        try:
            win.attributes("-topmost", True)
        except Exception:
            return

        def _release_topmost():
            try:
                if tk.Toplevel.winfo_exists(win) and not getattr(
                        win, "_pinned", False):
                    win.attributes("-topmost", False)
            except Exception:
                pass

        try:
            self._window_after(win, 90, _release_topmost)
        except tk.TclError as exc:
            log_error("release_topmost", exc)
            _release_topmost()

    def _taskbar_photo(self, pixels):
        photos = getattr(self, "_taskbar_photos", None)
        if photos is None:
            photos = self._taskbar_photos = {}
        if pixels not in photos:
            try:
                from PIL import Image, ImageTk
                # Pillow opens the largest ICO frame. Tk's iconbitmap instead
                # stretches the first (16px) frame, even for a 48px taskbar icon.
                with Image.open(ICON_PATH_DARK) as source:
                    tile = source.convert("RGBA").resize(
                        (pixels, pixels), Image.Resampling.LANCZOS)
                photos[pixels] = ImageTk.PhotoImage(tile, master=self.root)
            except (ImportError, OSError, ValueError, tk.TclError) as exc:
                log_error("taskbar_icon_source", exc)
                photos[pixels] = tk.PhotoImage(
                    master=self.root, file=os.path.join(APP_DIR, "assets", "icon-dark.png"))
        return photos[pixels]

    def _sync_taskbar_icon(self, win):
        try:
            pixels = win32util.window_icon_size(win.winfo_id())
            if pixels <= 0:
                raise OSError("Windows did not return an icon size")
            if getattr(win, "_taskbar_icon_pixels", None) != pixels:
                # Supply one size: Tk will otherwise prefer any 32px variant
                # over the desired 64px image on a 200% display.
                win.iconphoto(win is self.root, self._taskbar_photo(pixels))
                win._taskbar_icon_pixels = pixels
        except (OSError, tk.TclError) as exc:
            log_error("taskbar_icon", exc)

    def _apply_taskbar_identity(self, win, title=None):
        """Use the launcher's blue CC smile on the root and all task windows."""
        try:
            if title is not None:
                win._taskbar_title = title
            win.title(getattr(win, "_taskbar_title", None) or APP_NAME)
            self._sync_taskbar_icon(win)
            if win is not self.root and not getattr(win, "_taskbar_icon_binding", None):
                def on_configure(event):
                    if event.widget is win:
                        self._sync_taskbar_icon(win)

                win._taskbar_icon_binding = win.bind("<Configure>", on_configure, add="+")
        except tk.TclError as exc:
            log_error("taskbar_identity", exc)

    def _setup_rounded_window(self, win, radius):
        """Attach reliable rounded corners via window-proc subclassing. Windows
        re-applies the region on every real resize (WM_WINDOWPOSCHANGED), so the
        corners can no longer flicker off or get stuck square after a shrink."""
        win._corner_radius = max(0, int(radius))
        attach_rounded_corners(win, win._corner_radius)

    def _rounded_shell(self, win, radius, card_bg, border):
        """Turn a borderless Toplevel into a rounded card using a transparent
        colour key, so its corners are genuinely transparent (verified to work
        in this environment where SetWindowRgn cut-outs render opaque). Returns
        the content Frame to fill; the window reveals via deiconify (colour-key
        transparency is incompatible with -alpha, so don't mix them)."""
        if getattr(win, "_v2", False):
            return self._rounded_shell_v2(win, radius, card_bg, border)
        win.configure(bg=ROUND_KEY_COLOR)
        try:
            win.wm_attributes("-transparentcolor", ROUND_KEY_COLOR)
        except Exception:
            pass
        cv = tk.Canvas(win, bg=ROUND_KEY_COLOR, highlightthickness=0, bd=0,
                       takefocus=0)
        cv.pack(fill="both", expand=True)
        card = tk.Frame(cv, bg=card_bg, bd=0, highlightthickness=0)
        item = cv.create_window(radius, radius, anchor="nw", window=card)

        def _redraw(event=None):
            w = cv.winfo_width()
            h = cv.winfo_height()
            if w <= 2 or h <= 2:
                return
            cv.delete("cc_shell")
            _draw_round_rect(cv, 0, 0, w, h, radius,
                             fill=border, outline=border, tags="cc_shell")
            _draw_round_rect(cv, 1, 1, w - 1, h - 1, radius,
                             fill=card_bg, outline=card_bg, tags="cc_shell")
            cv.tag_lower("cc_shell")
            cv.coords(item, radius, radius)
            cv.itemconfigure(item, width=w - 2 * radius, height=h - 2 * radius)

        cv.bind("<Configure>", _redraw)
        win._round_canvas = cv
        win._round_redraw = _redraw
        return card

    def _rounded_shell_v2(self, win, radius, card_bg, border):
        """Build the shared opaque v2 shell."""
        pal = self._v2_palette()
        scale = self._ui_scale()
        if radius == V2_CORNER_RADIUS:
            radius = ccv2.scaled(12, scale)
        margin = ccv2.scaled(V2_HALO_PTS, scale)
        gb = ccv2.GradientBackground(pal, scale=scale)
        win._v2_gb = gb

        # The content card only has to clear the four rounded corner ARCS, not
        # sit inset by the full radius. The baked `face` already fills the whole
        # rounded shape with navy (identical to the card colour) and draws the
        # perimeter hairline, so a small inset keeps the card's square corners
        # tucked inside the arc while the face paints the tiny gap navy. A square
        # corner at (ci, ci) stays inside a circle of radius `radius` centred at
        # (radius, radius) when ci >= radius*(1 - 1/sqrt2) ~= 0.293*radius; we add
        # a couple px of anti-alias safety. This DECOUPLES the visual corner
        # radius (24) from the dead band around the card (was a full 24px ring —
        # the "extra edge" the window felt wrapped in), shrinking it to ~9px.
        card_inset = margin + max(4, int(radius * 0.30) + 2)
        win._card_inset = card_inset

        win.configure(bg=ROUND_KEY_COLOR)
        try:
            win.wm_attributes("-transparentcolor", ROUND_KEY_COLOR)
        except Exception:
            pass
        cv = tk.Canvas(win, bg=ROUND_KEY_COLOR, highlightthickness=0, bd=0,
                       takefocus=0)
        cv.pack(fill="both", expand=True)
        card = tk.Frame(cv, bg=card_bg, bd=0, highlightthickness=0)
        item = cv.create_window(card_inset, card_inset, anchor="nw",
                                window=card)
        # The native Configure event may arrive after the offscreen measurement.
        win._fit_card_width = lambda width: cv.itemconfigure(
            item, width=max(1, width - 2 * card_inset))
        # The thin navy band around the card belongs to this canvas, not the
        # card, so the header/body drag bindings never covered it. Make the ring
        # a drag surface — but on a resizable window (the result popup) a press
        # that lands in the edge resize zone must fall through to the window-
        # level resize handler instead of starting a move, so grabbing an edge
        # still resizes. The quick-input window is not resizable, so its whole
        # ring simply drags.
        off = {"x": 0, "y": 0, "active": False}

        def _ring_press(e):
            if (getattr(win, "_v2_resizable", False)
                    and self._resize_hit(win, e.x, e.y)):
                off["active"] = False
                return
            off["x"], off["y"], off["active"] = e.x, e.y, True

        def _ring_move(e):
            if not off.get("active"):
                return
            if getattr(win, "_v2_resizable", False) and self._resize_mode:
                return
            wx, wy = self._window_xy(win)
            nx = int(wx + e.x - off["x"])
            ny = int(wy + e.y - off["y"])
            win.geometry(f"+{nx}+{ny}")
            self._remember_window_xy(win, nx, ny)

        def _ring_release(_e):
            off["active"] = False

        if getattr(win, "_v2_ring_draggable", True):
            cv.bind("<Button-1>", _ring_press)
            cv.bind("<B1-Motion>", _ring_move)
            cv.bind("<ButtonRelease-1>", _ring_release)

        def _redraw(event=None):
            # A <Configure> event carries the ACTUAL new canvas size (the WM has
            # already resized it), so trust it. A manual call (event is None)
            # fires right after a programmatic win.geometry() — at which point
            # cv.winfo_width() is still the OLD size, because the WM resize is
            # asynchronous (even win.geometry()/winfo_geometry() read back the
            # old value until the event loop runs). Painting the gradient face or
            # sizing the content card at that stale size was the real cause of
            # the "black halo" on a grown edge and the clipped last streamed line
            # (issues seen mid-stream): the face was smaller than the window, so
            # the freshly grown strip showed the transparent colour key, and the
            # card was configured too short. On a manual call use the intended
            # size the resizer recorded in win._v2_size instead.
            if event is not None and int(getattr(event, "width", 0)) > 2:
                w, h = int(event.width), int(event.height)
            else:
                tgt = getattr(win, "_v2_size", None)
                if tgt is not None:
                    w, h = int(tgt[0]), int(tgt[1])
                else:
                    w, h = cv.winfo_width(), cv.winfo_height()
            if w <= 2 or h <= 2:
                return
            cv.delete("cc_shell")
            # The gradient hairline shell fills the whole rounded window: a flat
            # navy plate (identical to the content card colour) with a thin
            # brand-gradient stroke at the perimeter. The content card (tk.Frame)
            # sits inset by `radius` so its square corners hide inside the
            # rounded shape; the radius-wide reveal around it is the SAME navy, so
            # only the perimeter hairline shows.
            panel_bg = self._v2_tk_colors()["panel"]
            # Elevated popup surfaces (notably the settings dropdown) paint
            # their fill into the rounded face itself. Otherwise the inset
            # rectangular content Frame exposes square colour blocks.
            face_fill = (
                ccv2.hex_to_rgb(card_bg)
                if card_bg.lower() != panel_bg.lower() else None)
            face = gb.rounded_face(w, h, radius, fill=face_fill)
            photo = ccv2.to_photo(face, master=cv)
            if photo is not None:
                win._v2_face = photo
                cv.create_image(
                    0, 0, anchor="nw", image=photo, tags="cc_shell")
            else:
                _draw_round_rect(
                    cv, 0, 0, w, h, radius,
                    fill=card_bg, outline=border, tags="cc_shell")
            cv.tag_lower("cc_shell")
            cv.coords(item, card_inset, card_inset)
            cv.itemconfigure(item, width=w - 2 * card_inset,
                             height=h - 2 * card_inset)

        cv.bind("<Configure>", _redraw)
        win._round_canvas = cv
        win._round_redraw = _redraw
        return card

    def _ui_scale(self):
        """Physical-pixels-per-logical-point scale for the active display."""
        try:
            return self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            return 1.0

    def _record_v2_size(self, win, w, h):
        """Record the size a v2 popup is being resized to, so the shell repaint
        (_rounded_shell_v2's _redraw) can paint at the intended size on a manual
        call — the canvas's own winfo lags a programmatic win.geometry() by an
        event-loop turn, which otherwise left a transparent gap on the grown
        edge and clipped the last streamed line. No-op for legacy windows."""
        if getattr(win, "_v2", False):
            try:
                win._v2_size = (int(w), int(h))
            except Exception:
                pass

    def _v2_popup_on(self):
        """True only when the v2 result skin should render: the UI_V2 flag is on
        AND the cc_ui_v2 renderer (Pillow) is available. Every v2 branch gates on
        this, so an explicit flag-off still gives byte-for-byte legacy."""
        if ccv2 is None:
            return False
        try:
            if not ui_v2_enabled(self.cfg):
                return False
        except Exception:
            return False
        try:
            return ccv2.ui_v2_available()
        except Exception:
            return False

    def _v2_palette(self):
        """The cc_ui_v2 palette matching the app's active theme."""
        name = "light" if resolve_theme_name(self.cfg) == "light" else "dark"
        return ccv2.get_palette(name)

    def _v2_margin(self):
        """Extra inset (physical px) the v2 shell reserves between the rounded
        window edge and the content card, on top of the corner radius. Now 0 —
        the v2 frame is a thin baked hairline, not a wide margin. Kept so the
        shared sizing math has a single hook if a small inset is ever wanted."""
        if not self._v2_popup_on():
            return 0
        return ccv2.scaled(V2_HALO_PTS, self._ui_scale())

    def _v2_tk_colors(self):
        """v2 result-popup colours as tk hex strings (card/border/hint/accent),
        derived from the cc_ui_v2 palette. Body text keeps the theme fg.

        ``panel`` is the shell's flat navy (``panel_match_color`` -> flat_base),
        so the content card is exactly the same navy as the plate around it and
        the radius-wide reveal is invisible — the only edge that shows is the
        thin brand hairline baked at the perimeter."""
        pal = self._v2_palette()
        scale = self._ui_scale()
        panel = ccv2.rgb_to_hex(ccv2.panel_match_color(pal, scale))
        sub = ccv2.rgb_to_hex(pal["sub"])
        border = ccv2.rgb_to_hex(pal["rule"])
        accent = ccv2.rgb_to_hex(pal["accent"])
        return {"panel": panel, "border": border, "hint": sub, "accent": accent}

    def _v2_window_theme(self):
        """A copy of ``self.theme`` with the specific colour keys the history /
        settings builders read overridden with values derived from the cc_ui_v2
        palette, so those (unchanged) builders render the v2 skin just by being
        handed a different colour map. Structural v2 differences (brand badge,
        gradient title, ghost close, soft-pill actions) are branched separately.

        Elevation is theme-aware: on the deep-navy dark card inset surfaces go a
        touch LIGHTER; on the near-white light card they go a touch DARKER, so
        inset panes (the history list column, form fields) always read as a
        distinct surface against the plate."""
        pal = self._v2_palette()
        v2c = self._v2_tk_colors()
        is_dark = pal["is_dark"]
        panel = ccv2.hex_to_rgb(v2c["panel"])
        accent = ccv2.hex_to_rgb(v2c["accent"])
        ink = (255, 255, 255) if is_dark else (20, 30, 70)

        def mix(a, b, f):
            return tuple(int(round(a[i] * (1 - f) + b[i] * f)) for i in range(3))

        elev = mix(panel, ink, 0.09 if is_dark else 0.07)
        row_sel = mix(panel, accent, 0.30 if is_dark else 0.16)
        txt_sel = mix(panel, accent, 0.38 if is_dark else 0.20)
        btn_hov = mix(panel, ink, 0.12 if is_dark else 0.08)
        thumb = mix(panel, accent, 0.35 if is_dark else 0.28)
        thumb_hi = mix(panel, accent, 0.55 if is_dark else 0.45)
        H = ccv2.rgb_to_hex

        t = dict(self.theme)
        t.update({
            "settings_bg": v2c["panel"],
            "bg": v2c["panel"],
            "popup_border": v2c["border"],
            "accent": v2c["accent"],
            "popup_hint": v2c["hint"],
            "fg": H(pal["fg"]),
            "settings_fg": H(pal["fg"]),
            "list_bg": H(elev),
            "list_sel": H(row_sel),
            "sel_bg": H(txt_sel),
            "rich_heading_fg": v2c["accent"],
            "status_ok": H(pal["ok"]),
            "status_err": H(pal["err"]),
            "btn_active": H(btn_hov),
            "btn_close_active": H(pal["err"]),
            "scroll_thumb": H(thumb),
            "scroll_thumb_active": H(thumb_hi),
            "trough": v2c["panel"],
        })
        return t

    def _v2_title_label(self, parent, title, *, bg, accent, scale, cache_tag, size=15):
        """Keep the native text name and fallback when displaying gradient ink."""
        image = self._v2_photo(
            (cache_tag, title, size, round(scale, 2)),
            lambda: ccv2.gradient_text(title, ccv2.load_font("bold", size, scale)))
        label = tk.Label(parent, text=title, bg=bg, fg=accent, bd=0,
                         highlightthickness=0,
                         font=("Microsoft YaHei UI", -ccv2.scaled(size, scale), "bold"))
        if image is not None:
            label.configure(image=image)
            label.image = image
        return label

    def _v2_brand_header(self, bar, win, *, title, subtitle, bg, hint, accent,
                         font, scale, cache_tag, on_drag_start=None, on_close=None):
        """Shared draggable header, optional subtitle and close button."""
        drag_targets = [bar]
        logo_img = self._v2_logo_image(23) or self._v2_badge_image(23)
        if logo_img:
            logo_lbl = tk.Label(bar, image=logo_img, bg=bg, bd=0,
                                highlightthickness=0)
            logo_lbl.image = logo_img
            logo_lbl.pack(side="left", padx=(0, 12), anchor="center")
            drag_targets.append(logo_lbl)
        heading = tk.Frame(bar, bg=bg, bd=0, highlightthickness=0)
        heading.pack(side="left", anchor="center")
        drag_targets.append(heading)
        title_lbl = self._v2_title_label(
            heading, title, bg=bg, accent=accent, scale=scale, cache_tag=cache_tag)
        title_lbl.pack(side="top", anchor="w")
        drag_targets.append(title_lbl)
        if subtitle:
            sub_lbl = tk.Label(heading, text=subtitle, bg=bg, fg=hint,
                               font=(font, 9))
            sub_lbl.pack(side="top", anchor="w", pady=(2, 0))
            drag_targets.append(sub_lbl)
        close_btn = self._v2_ghost_button(
            bar, on_close or win.destroy, icon="close", danger=True,
            tooltip=i18n.get("settings.label.close"))
        close_btn.pack(side="right", anchor="n")
        self._make_draggable(
            tuple(drag_targets), win, on_start=on_drag_start)
        return close_btn

    def _v2_photo(self, key, factory):
        """Cache-and-keep a PhotoImage for the v2 popup header (Tk drops
        unreferenced images). ``factory`` builds the PIL image on a cache miss.

        The cache lives on the app (whole lifetime), so it is namespaced by the
        ACTIVE THEME: theme-dependent bakes (soft/ghost buttons, the brand badge,
        the quick-input field) differ between light and dark, and without this a
        theme switch would return the previously-baked image of the WRONG theme
        (dark chips/field bleeding onto a light window, and vice versa)."""
        theme = "light" if resolve_theme_name(self.cfg) == "light" else "dark"
        key = (theme, key)
        cache = getattr(self, "_v2_photo_cache", None)
        if cache is None:
            cache = self._v2_photo_cache = {}
        photo = cache.get(key)
        if photo is None:
            try:
                photo = ccv2.to_photo(factory(), master=self.root)
            except Exception:
                photo = None
            cache[key] = photo
        return photo

    def _v2_badge_image(self, size_pt):
        """The v2 brand badge (gradient rounded 'CC' + soft glow) as a cached
        PhotoImage. The left AND top glow pads are CROPPED so the badge's visual
        top-left is flush with the tile — the glow then bleeds only DOWN and to
        the RIGHT (a soft glow *beneath* the icon, per the concept). Flush edges
        also let the header align the badge deterministically with the body-text
        column. Returns None if the renderer is unavailable (caller falls back)."""
        scale = self._ui_scale()

        def _bake():
            tile, pad = ccv2.brand_badge(size_pt, self._v2_palette(), scale)
            if tile is None:
                return None
            return tile.crop((pad, pad, tile.width - pad, tile.height))
        return self._v2_photo(("badge", size_pt, round(scale, 2)), _bake)

    def _v2_logo_image(self, size_pt):
        """The REAL app logo (cc*.ico) as a cached square PhotoImage for the v2
        header — NOT a drawn gradient mark. Dark mode uses the dark-blue tile
        (cc-dark.ico) so it sits harmoniously on the deep-navy card; light mode
        uses the light tile. A plain square (no glow margin) so it centres
        cleanly against the title text. Returns None if PIL/the icon is missing
        (caller falls back to the gradient badge)."""
        scale = self._ui_scale()
        s = max(12, ccv2.scaled(size_pt, scale)) if ccv2 else max(12, size_pt)
        path = ICON_PATH_DARK if self._v2_palette()["is_dark"] else ICON_PATH_LIGHT
        if not os.path.exists(path):
            path = ICON_PATH
        key = ("v2logo", path, s)
        cache = getattr(self, "_v2_photo_cache", None)
        if cache is None:
            cache = self._v2_photo_cache = {}
        if key in cache:
            return cache[key]
        try:
            from PIL import Image
            with Image.open(path) as im:
                img = im.convert("RGBA").resize((s, s), Image.LANCZOS)
            photo = ccv2.to_photo(img, master=self.root)
        except Exception:
            photo = None
        cache[key] = photo
        return photo

    def _v2_hero_logo(self, size_pt):
        """The large About HERO logo: the real app tile (dark mode -> the
        deep-blue cc-dark tile; light mode -> the white cc-light tile, per the
        design) sitting on a soft coloured glow that blooms beneath it so the
        mark looks lit. Cached PhotoImage; falls back to None (caller uses the
        plain title-bar logo) if PIL/the icon is unavailable."""
        scale = self._ui_scale()
        s = max(24, ccv2.scaled(size_pt, scale)) if ccv2 else max(24, size_pt)
        pal = self._v2_palette()
        is_dark = pal["is_dark"]
        path = ICON_PATH_DARK if is_dark else ICON_PATH_LIGHT
        if not os.path.exists(path):
            path = ICON_PATH

        def _bake():
            from PIL import Image
            with Image.open(path) as im:
                logo = im.convert("RGBA").resize((s, s), Image.LANCZOS)
            if is_dark:
                # Dark card: a bright brand-blue glow bleeding out from the mark
                # (two-layer halo -> clearly visible yet edge-free).
                return ccv2.hero_logo(logo, (120, 150, 255), scale=scale,
                                      glow_strength=0.8, dy_frac=0.08,
                                      blur_frac=0.34, halo=True)
            # Light card: can't emit brighter than near-white, so use a TIGHT
            # soft drop-shadow (dark navy, low alpha, small blur pushed just
            # below the tile) — a clean elevation instead of a grey glow-box.
            return ccv2.hero_logo(logo, (18, 26, 60), scale=scale,
                                  glow_strength=0.32, dy_frac=0.12,
                                  blur_frac=0.13, halo=False)
        return self._v2_photo(("herologo", path, s, round(scale, 2)), _bake)

    def _v2_soft_button(self, parent, text, cmd, *, icon=None, caret=False,
                        tooltip=None, min_w=0, grad=False, danger=False,
                        ghost=False, font_size=12, feedback=(), primary=False):
        """A soft translucent pill button (concept's 复制 / 操作 style) as a
        tk.Button whose image swaps normal<->hover. Exposes _chip_set(label) to
        re-bake the label (copy-feedback / processing text). Falls back to a
        plain text pill if the renderer can't build the image. A trailing caret
        glyph in the label (e.g. i18n's "操作 ▾") is stripped and drawn as a real
        triangle, so it never renders as a tofu box in the baked image. ``min_w``
        (device px) floors the baked width so sibling pills match (操作/复制).
        ``primary`` uses the brand gradient on a rounded rectangle. ``grad``
        keeps the full pill shape used on About; ``danger`` marks a destructive action."""
        pal = self._v2_palette()
        scale = self._ui_scale()
        popup_bg = self._v2_tk_colors()["panel"]

        def _clean(label):
            # Strip a trailing dropdown glyph ("▾"/"▼"/"⌄"/"v") + turn on caret.
            if not label:
                return label, caret
            m = re.search(r"\s*[\u25be\u25bc\u2304\u02c5]\s*$", label)
            if m:
                return label[:m.start()], True
            return label, caret

        def _bake(label, hover):
            lbl, has_caret = _clean(label)
            glyph = icon
            if icon == "more":
                if label == i18n.get("result.actions"):
                    lbl, has_caret = "", False
                else:
                    glyph = None
            font = ccv2.load_font("reg", font_size, scale) if lbl else None
            return self._v2_photo(
                ("soft", lbl, icon, has_caret, hover, min_w, grad, danger, primary,
                 ghost, font_size,
                 round(scale, 2)),
                lambda: ccv2.soft_pill(text=lbl, icon=glyph, font=font,
                                       palette=pal, scale=scale, hover=hover,
                                       caret=has_caret, min_w=min_w, grad=grad,
                                       danger=danger, ghost=ghost, primary=primary))

        normal = _bake(text, False)
        hover = _bake(text, True)
        if normal is None:
            colors = self._v2_window_theme()
            fallback_bg = colors["status_err"] if danger else popup_bg
            fallback_fg = "#ffffff" if danger else self._v2_tk_colors()["hint"]
            return self._pill_button(
                parent, text or "", cmd, bg=fallback_bg, fg=fallback_fg,
                hover_bg=fallback_bg, hover_fg=fallback_fg)
        def _invoke():
            if getattr(b, "_chip_enabled", True):
                return cmd()
            return None

        b = tk.Button(parent, image=normal, text=text or "", command=_invoke,
                      bg=popup_bg,
                      activebackground=popup_bg, relief="flat", bd=0,
                      highlightthickness=1, highlightbackground=popup_bg,
                      highlightcolor=ccv2.rgb_to_hex(pal["accent"]), takefocus=1,
                      cursor="hand2")
        b.image = normal
        b._chip_normal = normal
        b._chip_hover = hover
        if feedback:
            widths = [normal.width()]
            for label in feedback:
                image = _bake(label, False)
                if image is not None:
                    widths.append(image.width())
            b._feedback_width = max(widths)
        b.bind(
            "<Enter>",
            lambda e: b.config(image=b._chip_hover)
            if getattr(b, "_chip_enabled", True) else None)
        b.bind("<Leave>", lambda e: b.config(image=b._chip_normal))
        b.bind("<FocusIn>", lambda e: b.config(image=b._chip_hover))
        b.bind("<FocusOut>", lambda e: b.config(image=b._chip_normal))
        b.bind("<Return>", lambda e: (b.invoke(), "break")[1])
        b._chip_enabled = True
        b._chip_ghost = ghost
        b._chip_font_size = font_size

        def _set(label):
            n = _bake(label, False)
            h = _bake(label, True)
            if n is not None:
                b._chip_normal, b._chip_hover = n, h
                b.config(image=n, text=label or "")
        b._chip_set = _set

        def _set_enabled(enabled):
            b._chip_enabled = bool(enabled)
            b.config(state="normal", takefocus=bool(enabled))
            if not enabled:
                b.config(image=b._chip_normal)
        b._chip_set_enabled = _set_enabled
        if tooltip:
            self._make_tooltip(b, tooltip)
        return b

    def _v2_ghost_button(self, parent, cmd, *, icon, danger=False,
                         tooltip=None):
        """A light-weight icon-only window control (pin / close): transparent at
        rest, soft round fill on hover (subtle red for close). Keeps the header
        airy instead of a row of hard chips. _chip_base holds the rest image so
        a toggled state (pinned) can pin the hover look as the new rest."""
        pal = self._v2_palette()
        scale = self._ui_scale()
        popup_bg = self._v2_tk_colors()["panel"]

        def _bake(hover, active=False):
            return self._v2_photo(
                ("ghost", icon, danger, hover, active, round(scale, 2)),
                lambda: ccv2.ghost_icon(icon, pal, scale, hover=hover,
                                        active=active, danger=danger))

        normal = _bake(False)
        hover = _bake(True)
        active = _bake(False, active=True)
        active_hover = _bake(True, active=True)
        if normal is None:
            return self._pill_button(parent, tooltip or "", cmd, bg=popup_bg,
                                     fg=self._v2_tk_colors()["hint"])
        b = tk.Button(parent, image=normal, text=tooltip or "", command=cmd,
                      bg=popup_bg,
                      activebackground=popup_bg, relief="flat", bd=0,
                      highlightthickness=1, highlightbackground=popup_bg,
                      highlightcolor=ccv2.rgb_to_hex(pal["accent"]), takefocus=1,
                      cursor="hand2")
        b.bind("<Return>", lambda e: (b.invoke(), "break")[1])
        b.image = normal
        b._chip_normal = normal
        b._chip_base = normal
        b._chip_hover = hover
        b._chip_active = active
        b._chip_active_hover = active_hover
        b._active = False
        b.bind("<Enter>", lambda e: b.config(
            image=(b._chip_active_hover if b._active else b._chip_hover)))
        b.bind("<Leave>", lambda e: b.config(
            image=(b._chip_active if b._active else b._chip_normal)))
        b.bind("<FocusIn>", lambda e: b.config(
            image=(b._chip_active_hover if b._active else b._chip_hover)))
        b.bind("<FocusOut>", lambda e: b.config(
            image=(b._chip_active if b._active else b._chip_normal)))
        if tooltip:
            self._make_tooltip(b, tooltip)
        return b

    def _apply_window_rounding(self, win):
        """Force an immediate corner refresh at the window's current real size.
        Colour-key windows (the common case now) just repaint their rounded
        canvas; the few remaining region-clipped windows re-apply SetWindowRgn."""
        redraw = getattr(win, "_round_redraw", None)
        if redraw is not None:
            try:
                redraw()
            except Exception:
                pass
            return
        radius = int(getattr(win, "_corner_radius", POPUP_CORNER_RADIUS))
        try:
            _round_apply_region(int(win.winfo_id()), radius)
        except Exception:
            pass

    def _clamp_to_monitor(self, x, y, w, h, ref=None):
        """Keep a w×h window fully inside a monitor. The monitor is chosen by
        `ref` (a screen point); defaults to the current cursor position."""
        rect = get_monitor_rect(ref)
        if rect:
            left, top, right, bottom = rect
        else:
            left, top = 0, 0
            right = self.root.winfo_screenwidth()
            bottom = self.root.winfo_screenheight()
        x = max(left + 4, min(x, right - w - 4))
        y = max(top + 4, min(y, bottom - h - 4))
        return x, y

    def _is_centered_layout(self):
        return self.cfg.get(CFG.POPUP_LAYOUT, "dynamic") == "centered"

    def _scaled_centered_box(self, logical_w, logical_h, min_w=280, min_h=150):
        """Scale a logical window size by DPI and centre it on the active monitor."""
        scale = 1.0
        try:
            scale = self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            pass
        w = int(logical_w * scale)
        h = int(logical_h * scale)
        rect = get_monitor_rect()
        if rect:
            left, top, right, bottom = rect
        else:
            left, top = 0, 0
            right = self.root.winfo_screenwidth()
            bottom = self.root.winfo_screenheight()
        mon_w, mon_h = right - left, bottom - top
        w = max(min_w, min(w, mon_w - 40))
        h = max(min_h, min(h, mon_h - 40))
        x = left + (mon_w - w) // 2
        y = top + (mon_h - h) // 2
        return w, h, x, y

    def _centered_box(self):
        """Fixed popup geometry (w, h, x, y) in physical px, centred on the
        active monitor. Size is a DPI-scaled logical box (~2x the dynamic
        popup at a 4:3 ratio), clamped to fit the monitor."""
        return self._scaled_centered_box(CENTERED_POPUP_W, CENTERED_POPUP_H)

    def _centered_width_px(self):
        """Physical width of the centred result card (DPI-scaled, clamped to the
        monitor). Used as the upper width bound for wide follow-cursor popups so
        a long result reads at the same comfortable width as the fixed centred
        layout instead of wrapping into a tall, narrow column."""
        scale = 1.0
        try:
            scale = self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            pass
        rect = get_monitor_rect()
        mon_w = (rect[2] - rect[0]) if rect else self.root.winfo_screenwidth()
        return max(280, min(int(CENTERED_POPUP_W * scale), mon_w - 40))

    def _centered_height_px(self):
        """Physical height of the centred result card (DPI-scaled, clamped to the
        monitor). Used as the streaming popup's opening/floor height: streaming
        only runs for long text, so the result is always tall — opening at this
        height (instead of hugging the first tiny chunk) removes the
        tiny-then-grow jitter and gives streamed output a stable reading area."""
        scale = 1.0
        try:
            scale = self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            pass
        rect = get_monitor_rect()
        mon_h = (rect[3] - rect[1]) if rect else self.root.winfo_screenheight()
        return max(150, min(int(CENTERED_POPUP_H * scale), mon_h - 40))

    def _wide_cols(self, win, shell_pad):
        """Column count whose rendered width matches the centred result card, so
        a wide follow-cursor popup reads at the same comfortable width. Short
        content stays narrow because the caller still clamps to the content's
        own longest line; this only raises the ceiling."""
        avg_char_px = max(win._text_font.measure("0"), 7)
        text_px = (self._centered_width_px()
                   - 2 * shell_pad - 2 * POPUP_TEXT_PAD_X)
        return max(1, int(text_px / avg_char_px))

    def _history_box(self):
        """A roomier centred box for the feature-rich history window."""
        return self._scaled_centered_box(HISTORY_WINDOW_W, HISTORY_WINDOW_H)

    def _resize_hit(self, win, x, y):
        # v2 result windows are edge-resizable; the quick-input window sets
        # win._v2_resizable = False so it stays a fixed-size card. Legacy windows
        # have no flag and resize as before.
        if getattr(win, "_v2", False) and not getattr(win, "_v2_resizable", True):
            return ""
        w, h = win.winfo_width(), win.winfo_height()
        # Overrideredirect windows can report slightly off local coordinates,
        # especially near the bottom edge; widen and normalize hit bands.
        hit = RESIZE_HIT
        edge_x = "w" if x <= hit else ("e" if x >= w - hit else "")
        edge_y = "n" if y <= hit else ("s" if y >= h - hit else "")
        if not edge_y and y >= h - (hit * 2):
            edge_y = "s"
        return edge_y + edge_x

    def _resize_cursor(self, mode):
        return {
            "n": "sb_v_double_arrow",
            "s": "sb_v_double_arrow",
            "e": "sb_h_double_arrow",
            "w": "sb_h_double_arrow",
            "nw": "size_nw_se",
            "se": "size_nw_se",
            "ne": "size_ne_sw",
            "sw": "size_ne_sw",
        }.get(mode, "arrow")

    def _popup_motion(self, event):
        win = self.popup
        if not win:
            return
        if self._resize_mode:
            return
        wx, wy = self._window_xy(win)
        lx = event.x_root - wx
        ly = event.y_root - wy
        mode = self._resize_hit(win, lx, ly)
        try:
            win.configure(cursor=self._resize_cursor(mode))
        except Exception:
            pass

    def _popup_press(self, event):
        win = self.popup
        if not win:
            return
        wx, wy = self._window_xy(win)
        lx = event.x_root - wx
        ly = event.y_root - wy
        mode = self._resize_hit(win, lx, ly)
        if not mode:
            self._resize_mode = None
            self._resize_start = None
            return
        ox, oy = self._window_xy(win)
        self._resize_mode = mode
        self._resize_start = (
            event.x_root, event.y_root,
            ox, oy,
            win.winfo_width(), win.winfo_height(),
        )

    def _popup_drag(self, event):
        win = self.popup
        if not (win and self._resize_mode and self._resize_start):
            return
        sx, sy, ox, oy, ow, oh = self._resize_start
        dx, dy = event.x_root - sx, event.y_root - sy
        x, y, w, h = ox, oy, ow, oh

        mode = self._resize_mode
        if "e" in mode:
            w = ow + dx
        if "s" in mode:
            h = oh + dy
        if "w" in mode:
            x = ox + dx
            w = ow - dx
        if "n" in mode:
            y = oy + dy
            h = oh - dy

        min_width = max(MIN_RESIZE_WIDTH, getattr(win, "_toolbar_min_width", 0))
        w = max(min_width, int(w))
        h = max(MIN_RESIZE_HEIGHT, int(h))

        rect = get_monitor_rect((ox, oy))
        if rect:
            left, top, right, bottom = rect
        else:
            left, top = 0, 0
            right = self.root.winfo_screenwidth()
            bottom = self.root.winfo_screenheight()

        if x < left + 4:
            if "w" in mode:
                w -= (left + 4 - x)
            x = left + 4
        if y < top + 4:
            if "n" in mode:
                h -= (top + 4 - y)
            y = top + 4

        if x + w > right - 4:
            if "e" in mode:
                w = right - 4 - x
            else:
                x = max(left + 4, right - 4 - w)
        if y + h > bottom - 4:
            if "s" in mode:
                h = bottom - 4 - y
            else:
                y = max(top + 4, bottom - 4 - h)

        w = max(min_width, int(w))
        h = max(MIN_RESIZE_HEIGHT, int(h))
        win.geometry(f"{w}x{h}+{int(x)}+{int(y)}")
        self._remember_window_xy(win, int(x), int(y))
        # Rounded region is refreshed automatically by the window-proc subclass
        # on WM_WINDOWPOSCHANGED, so no manual (potentially stale) call here.

    def _popup_release(self, _event):
        self._resize_mode = None
        self._resize_start = None

    def _make_draggable(
            self, widgets, win_getter, guard=None, on_start=None):
        """Bind `widgets` so dragging them moves a borderless window.

        `win_getter` is the target window or a callable returning it (deferred so
        the popup can be resolved at drag time). `guard`, if given, is a callable
        that aborts the drag while truthy (e.g. during a resize). `on_start` runs
        once on a valid press before movement begins.
        """
        off = {"x": 0, "y": 0}

        def _win():
            return win_getter() if callable(win_getter) else win_getter

        def start(e):
            if guard and guard():
                return
            if on_start:
                on_start()
            off["x"], off["y"] = e.x, e.y

        def move(e):
            if guard and guard():
                return
            w = _win()
            if w:
                wx, wy = self._window_xy(w)
                nx = int(wx + e.x - off["x"])
                ny = int(wy + e.y - off["y"])
                w.geometry(f"+{nx}+{ny}")
                self._remember_window_xy(w, nx, ny)

        for _w in widgets:
            _w.bind("<Button-1>", start)
            _w.bind("<B1-Motion>", move)

    def _pill_button(self, parent, text_, cmd, *, bg, fg, hover_bg=None,
                     hover_fg=None, active_bg=None, active_fg=None,
                     font=("Microsoft YaHei UI", 10), padx=18, pady=6):
        """Create a flat pill-like button with consistent hover/active behavior."""
        hb = bg if hover_bg is None else hover_bg
        hf = fg if hover_fg is None else hover_fg
        ab = hb if active_bg is None else active_bg
        af = hf if active_fg is None else active_fg
        b = tk.Button(
            parent, text=text_, command=cmd, bg=bg, fg=fg,
            activebackground=ab, activeforeground=af,
            relief="flat", bd=0, highlightthickness=0,
            font=font, cursor="hand2", padx=padx, pady=pady,
        )
        b.bind("<Enter>", lambda e: b.config(bg=hb, fg=hf))
        b.bind("<Leave>", lambda e: b.config(bg=bg, fg=fg))
        return b

    def _tooltip_colors(self):
        """Colours for the floating tooltip card. Under the v2 skin it is an
        *elevated* rounded chip — a navy a touch lighter than the popup card (so
        it reads as floating above it) with a soft brand-tinted hairline; light
        mode is a clean white chip with a subtle cool-grey ring. Legacy keeps a
        neutral dark chip. Returns ``(fill, border, fg, radius)``."""
        if self._v2_popup_on():
            if self._v2_palette()["is_dark"]:
                return "#262c4e", "#3d4576", "#eef1ff", 9
            return "#ffffff", "#d7dcec", "#2a2f4a", 9
        return "#2b2b2b", "#3a3a3a", "#f0f0f0", 6

    def _make_tooltip(self, widget, text, delay_ms=400):
        """Attach a rounded, theme-aware tooltip to a widget. Shows on enter
        after a delay, and hides on leave, click, or widget destruction. The
        tooltip is topmost so it never hides behind a borderless -topmost dialog
        (e.g. the settings window). Rounded corners come from a transparent
        colour-key canvas (same technique as the rounded window shells) so the
        old hard grey rectangle is gone."""
        tooltip_var = {"job": None, "tooltip": None}

        def cancel_job():
            job = tooltip_var["job"]
            tooltip_var["job"] = None
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass

        def destroy_tooltip():
            tt = tooltip_var["tooltip"]
            tooltip_var["tooltip"] = None
            if tt is not None:
                try:
                    tt.destroy()
                except tk.TclError:
                    pass

        def show_tooltip(_event):
            tt = tooltip_var["tooltip"]
            if tt is not None:
                try:
                    if tt.winfo_exists():
                        return
                except tk.TclError:
                    pass
                tooltip_var["tooltip"] = None

            def do_show():
                tooltip_var["job"] = None
                tt = None
                try:
                    if not widget.winfo_exists():
                        return
                    fill, border, fg, radius = self._tooltip_colors()
                    tt = tk.Toplevel(self.root)
                    tt.wm_overrideredirect(True)
                    tt.attributes("-topmost", True)
                    tt.configure(bg=ROUND_KEY_COLOR)
                    try:
                        tt.wm_attributes("-transparentcolor", ROUND_KEY_COLOR)
                    except Exception:
                        pass
                    cv = tk.Canvas(tt, bg=ROUND_KEY_COLOR, highlightthickness=0,
                                   bd=0, takefocus=0)
                    cv.pack(fill="both", expand=True)
                    lbl = tk.Label(cv, text=text, bg=fill, fg=fg,
                                   font=("Microsoft YaHei UI", 9),
                                   wraplength=260, justify="left",
                                   padx=0, pady=0, relief="flat", bd=0,
                                   highlightthickness=0)
                    lbl.update_idletasks()
                    pad_x, pad_y = 12, 7
                    tw = lbl.winfo_reqwidth() + pad_x * 2
                    th = lbl.winfo_reqheight() + pad_y * 2
                    tt.wm_geometry(f"{tw}x{th}")
                    cv.configure(width=tw, height=th)
                    _draw_round_rect(cv, 0, 0, tw, th, radius,
                                     fill=border, tags="tip")
                    _draw_round_rect(cv, 1, 1, tw - 1, th - 1, radius,
                                     fill=fill, tags="tip")
                    cv.create_window(tw // 2, th // 2, window=lbl)
                    tt.update_idletasks()
                    anchor_x = (
                        widget.winfo_rootx() + widget.winfo_width() // 2)
                    anchor_y = (
                        widget.winfo_rooty() + widget.winfo_height() // 2)
                    x = anchor_x - tw // 2
                    y = widget.winfo_rooty() + widget.winfo_height() + 8
                    rect = get_monitor_rect((anchor_x, anchor_y))
                    if rect and y + th > rect[3] - 8:
                        y = widget.winfo_rooty() - th - 8
                    x, y = self._clamp_to_monitor(
                        x, y, tw, th, ref=(anchor_x, anchor_y))
                    tt.wm_geometry(f"{tw}x{th}{x:+d}{y:+d}")
                    tt.lift()
                    tooltip_var["tooltip"] = tt
                except tk.TclError:
                    if tt is not None:
                        try:
                            tt.destroy()
                        except tk.TclError:
                            pass

            cancel_job()
            tooltip_var["job"] = self.root.after(delay_ms, do_show)

        def hide_tooltip(_event):
            cancel_job()
            destroy_tooltip()

        widget.bind("<Enter>", show_tooltip, add="+")
        widget.bind("<Leave>", hide_tooltip, add="+")
        widget.bind("<FocusIn>", show_tooltip, add="+")
        widget.bind("<FocusOut>", hide_tooltip, add="+")
        widget.bind("<ButtonPress-1>", hide_tooltip, add="+")
        widget.bind("<Destroy>", hide_tooltip, add="+")

    def _mono_family(self):
        """Resolve a monospace family once (VSCode-ish preference order)."""
        cached = getattr(self, "_mono_family_cache", None)
        if cached is not None:
            return cached
        try:
            available = set(tkfont.families(self.root))
        except Exception:
            available = set()
        fam = "Courier New"
        for cand in ("Cascadia Code", "Cascadia Mono", "Consolas",
                     "JetBrains Mono", "Courier New"):
            if cand in available:
                fam = cand
                break
        self._mono_family_cache = fam
        return fam

    @staticmethod
    def _auto_text_scrollbar(text):
        """Reserve scrollbar space only for overflowing, packed text views."""
        bar = ttk.Scrollbar(text.master, orient="vertical", style="CC.Vertical.TScrollbar",
                            command=text.yview, takefocus=0)

        def scroll(first, last):
            bar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                bar.pack_forget()
            elif not bar.winfo_manager() and text.winfo_height() > 1:
                bar.pack(side="right", fill="y", before=text)

        text.configure(yscrollcommand=scroll)

    def _configure_rich_tags(self, text_widget):
        """Set up the tk.Text tags used by the markdown-lite renderer, coloured
        from the active theme. Heading fonts are only mildly larger so the
        dynamic-layout height math (which reads real reqheight) stays sane."""
        t = self._v2_window_theme() if self._v2_popup_on() else self.theme
        base = int(self.cfg[CFG.FONT_SIZE])
        ui = "Microsoft YaHei UI"
        mono = self._mono_family()
        text_widget.tag_configure(
            "rich_code", font=(mono, base), foreground=t["rich_code_fg"],
            background=t["rich_code_bg"])
        text_widget.tag_configure(
            "rich_codeblock", font=(mono, base), foreground=t["rich_code_fg"],
            background=t["rich_code_bg"], lmargin1=10, lmargin2=10)
        text_widget.tag_configure(
            "rich_bold", font=(ui, base, "bold"), foreground=t["rich_bold_fg"])
        text_widget.tag_configure("rich_italic", font=(ui, base, "italic"))
        text_widget.tag_configure(
            "rich_pronunciation", font=(ui, base),
            foreground=t["popup_hint"], spacing1=2, spacing3=2)
        text_widget.tag_configure(
            "rich_sources_label", font=(ui, 9), foreground=t["popup_hint"], spacing1=6)
        text_widget.tag_configure(
            "rich_section", font=(ui, max(10, base - 1), "bold"),
            foreground=t["accent"], spacing1=5, spacing3=5)
        text_widget.tag_configure(
            "rich_url", foreground=t["rich_url_fg"], underline=True)
        text_widget.tag_configure(
            "rich_bullet", foreground=t["rich_bullet_fg"], font=(ui, base))
        text_widget.tag_configure(
            "rich_h1", font=(ui, base + 2, "bold"),
            foreground=t["rich_heading_fg"], spacing1=4, spacing3=2)
        text_widget.tag_configure(
            "rich_h2", font=(ui, base + 1, "bold"),
            foreground=t["rich_heading_fg"], spacing1=3, spacing3=2)
        text_widget.tag_configure(
            "rich_h3", font=(ui, base, "bold"),
            foreground=t["rich_heading_fg"], spacing1=2, spacing3=1)
        # Pygments token tags: mono font on the code-block background so a
        # highlighted block keeps the same card look, just multi-coloured.
        for name in ("keyword", "string", "comment", "number",
                     "func", "operator", "ident"):
            text_widget.tag_configure(
                "rich_tok_" + name, font=(mono, base),
                foreground=t.get("rich_tok_" + name, t["rich_code_fg"]),
                background=t["rich_code_bg"], lmargin1=10, lmargin2=10)

    def _fill_text(self, text_widget, message):
        text_widget.config(state="normal")
        document = getattr(text_widget, "_document", None)
        if document is not None and document.raw == message:
            clear_sections(text_widget)
            text_widget.delete("1.0", "end")
            text_widget._raw_message = message
            render_document(self, text_widget, document, self._v2_window_theme())
            text_widget.config(state="disabled")
            return
        segments = None
        source_details = None
        if getattr(text_widget, "_rich", False):
            hl = getattr(text_widget, "_rich_highlight", False)
            segments = list(iter_rich_segments(message, highlight=hl))
            source_details = next((
                details
                for chunk, tag in segments
                if tag == "rich_sources_button"
                for details in (decode_source_details(chunk),)
                if details
            ), None)
        reusable_source_button = None
        for badge in getattr(text_widget, "_rich_badges", ()):
            if (reusable_source_button is None
                    and source_details is not None
                    and getattr(badge, "_rich_control_kind", None) == "sources"
                    and getattr(badge, "_source_details", None)
                    == source_details):
                reusable_source_button = badge
                continue
            card = getattr(badge, "_sources_card", None)
            try:
                if card is not None and card.winfo_exists():
                    card.destroy()
            except tk.TclError:
                pass
            try:
                badge.destroy()
            except tk.TclError:
                pass
        text_widget._rich_badges = []
        text_widget._source_copy_text = ""
        text_widget._dictionary_expanded_text = ""
        text_widget._raw_message = message
        if reusable_source_button is not None:
            # Text.delete destroys embedded windows, so detach this control
            # while preserving an in-progress mouse press and any open card.
            detached = False
            try:
                for kind, value, index in text_widget.dump(
                        "1.0", "end", window=True):
                    if kind == "window" and value == str(
                            reusable_source_button):
                        text_widget.window_configure(index, window="")
                        detached = True
                        break
            except tk.TclError:
                pass
            if not detached:
                try:
                    reusable_source_button.destroy()
                except tk.TclError:
                    pass
                reusable_source_button = None
        text_widget.delete("1.0", "end")
        if getattr(text_widget, "_rich", False):
            for chunk, tag in segments:
                if tag == "rich_instant_badge":
                    text_bg = text_widget.cget("background")
                    scale = self._ui_scale()
                    badge_photo = None
                    if ccv2 is not None:
                        badge_photo = self._v2_photo(
                            ("instant_badge", round(scale, 2)),
                            lambda: ccv2.instant_badge(
                                self._v2_palette(), scale))
                    holder = tk.Frame(
                        text_widget, bg=text_bg, bd=0, highlightthickness=0)
                    spacer_width = max(6, int(round(7 * scale)))
                    tk.Frame(
                        holder, width=spacer_width, height=1, bg=text_bg, bd=0,
                        highlightthickness=0).pack(side="left")
                    if badge_photo is not None:
                        badge = tk.Label(
                            holder, image=badge_photo, bg=text_bg,
                            bd=0, highlightthickness=0, padx=0, pady=0)
                        badge.image = badge_photo
                    else:
                        badge = tk.Label(
                            holder, text="\u26a1", bg=text_bg,
                            fg=self.theme["accent"],
                            font=("Segoe UI Symbol", max(
                                8, int(self.cfg[CFG.FONT_SIZE]) - 1), "bold"),
                            bd=1, relief="solid", padx=2, pady=0)
                    badge.pack(side="left")
                    tk.Frame(
                        holder, width=spacer_width,
                        height=1, bg=text_bg, bd=0,
                        highlightthickness=0).pack(side="left")
                    holder._badge_icon = badge
                    text_widget.window_create(
                        "end", window=holder, align="center")
                    self._make_tooltip(
                        badge, i18n.get("result.instant_dictionary"))
                    text_widget._rich_badges.append(holder)
                elif tag == "rich_sources_button":
                    details = decode_source_details(chunk)
                    if not details:
                        continue
                    text_widget._source_copy_text = source_caption(details)
                    text_bg = text_widget.cget("background")
                    if reusable_source_button is not None:
                        button = reusable_source_button
                        reusable_source_button = None
                    else:
                        button = tk.Button(text_widget)
                    button.configure(
                        text=i18n.get("result.sources_and_licenses"),
                        bg=text_bg, fg=self._v2_tk_colors()["accent"] if self._v2_popup_on()
                        else self.theme["popup_hint"],
                        activebackground=text_bg,
                        activeforeground=self.theme["accent"],
                        relief="flat", bd=0, highlightthickness=0,
                        font=("Microsoft YaHei UI", 9), cursor="hand2",
                        padx=0, pady=0,
                        command=lambda anchor=button, payload=details:
                            self._show_dictionary_sources_menu(anchor, payload))
                    button._rich_control_kind = "sources"
                    button._source_details = details
                    text_widget.window_create(
                        "end", window=button, align="center")
                    text_widget._rich_badges.append(button)
                elif tag == "rich_more_senses":
                    hidden_count = decode_more_senses(chunk)
                    expanded_text = decode_more_senses_text(chunk)
                    if not hidden_count:
                        continue
                    text_widget._dictionary_expanded_text = expanded_text
                    text_bg = text_widget.cget("background")
                    button = tk.Button(
                        text_widget,
                        text=i18n.get("result.show_more_senses").format(
                            count=hidden_count),
                        command=lambda text=expanded_text:
                            self._expand_local_dictionary_senses(text),
                        bg=text_bg, fg=self.theme["popup_hint"],
                        activebackground=text_bg,
                        activeforeground=self.theme["accent"],
                        relief="flat", bd=0, highlightthickness=0,
                        font=("Microsoft YaHei UI", 9), cursor="hand2",
                        padx=0, pady=0)
                    text_widget.window_create(
                        "end", window=button, align="center")
                    text_widget._rich_badges.append(button)
                elif tag == "rich_h3" and chunk == i18n.get("result.ai_supplement") and source_details:
                    rule = tk.Frame(text_widget, height=1, width=max(12, round(22 * self._ui_scale())),
                                    bg=self.theme["popup_hint"], bd=0)
                    text_widget.window_create("end", window=rule, align="center", padx=5)
                    text_widget._rich_badges.append(rule)
                    text_widget.insert("end", chunk, "rich_section")
                elif tag:
                    text_widget.insert("end", chunk, tag)
                else:
                    text_widget.insert("end", chunk)
        else:
            text_widget.insert("1.0", message)
        if reusable_source_button is not None:
            try:
                reusable_source_button.destroy()
            except tk.TclError:
                pass
        text_widget.config(state="disabled")

    def _copy_result(self):
        if self.popup and getattr(self.popup, "_text", None):
            text_widget = self.popup._text
            document = getattr(self.popup, "_document", None)
            if document is not None:
                self._copy_card_text(self.popup, document.text)
                return
            expanded = getattr(
                text_widget, "_dictionary_expanded_text", "")
            if expanded:
                supplement = getattr(
                    self.popup, "_dictionary_ai_supplement", "")
                if not supplement:
                    raw = getattr(text_widget, "_raw_message", "")
                    divider = i18n.get("result.section_divider").format(
                        label=i18n.get("result.ai_supplement"))
                    if divider in raw:
                        supplement = raw.split(divider, 1)[1].strip()
                raw_copy = expanded
                if supplement:
                    raw_copy += i18n.get("result.section_divider").format(
                        label=i18n.get("result.ai_supplement")) + supplement
                content = "".join(
                    chunk for chunk, tag in iter_rich_segments(raw_copy)
                    if tag not in {
                        "rich_instant_badge", "rich_sources_button",
                        "rich_more_senses",
                    }
                ).strip()
            else:
                content = text_widget.get("1.0", "end-1c")
            source_text = getattr(
                text_widget, "_source_copy_text", "")
            if source_text:
                content = content.rstrip() + "\n\n" + source_text
            self._copy_card_text(self.popup, content)

    def _show_dictionary_sources_menu(self, anchor, details):
        existing = getattr(anchor, "_sources_card", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.destroy()
                    return
            except tk.TclError:
                pass

        fill, border, fg, radius = self._tooltip_colors()
        anchor.update_idletasks()
        anchor_x = anchor.winfo_rootx()
        anchor_y = anchor.winfo_rooty()
        monitor = get_monitor_rect((anchor_x, anchor_y))
        if monitor is None:
            monitor = (
                0, 0, anchor.winfo_screenwidth(), anchor.winfo_screenheight())
        card = tk.Toplevel(anchor)
        card.withdraw()
        card.overrideredirect(True)
        card.attributes("-topmost", True)
        card.configure(bg=ROUND_KEY_COLOR)
        try:
            card.wm_attributes("-transparentcolor", ROUND_KEY_COLOR)
        except tk.TclError:
            pass
        canvas = tk.Canvas(
            card, bg=ROUND_KEY_COLOR, bd=0, highlightthickness=0,
            takefocus=0)
        canvas.pack(fill="both", expand=True)
        body = tk.Frame(canvas, bg=fill, bd=0, highlightthickness=0)
        wrap_labels = []
        heading = tk.Label(
            body, text=i18n.get("result.sources_title"),
            bg=fill, fg=fg, anchor="w",
            justify="left",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        heading.pack(fill="x", pady=(0, 8))
        wrap_labels.append(heading)
        for index, source in enumerate(details):
            if index:
                tk.Frame(
                    body, bg=border, height=1, bd=0,
                    highlightthickness=0).pack(fill="x", pady=8)
            label = source["label"]
            if source["version"]:
                label += " " + source["version"]
            source_label = tk.Label(
                body, text=label, bg=fill, fg=fg, anchor="w",
                justify="left", font=("Microsoft YaHei UI", 9, "bold"),
            )
            source_label.pack(fill="x")
            wrap_labels.append(source_label)
            if source["license"]:
                license_label = tk.Label(
                    body, text=source["license"], bg=fill,
                    fg=self.theme["popup_hint"], anchor="w", justify="left",
                    font=("Microsoft YaHei UI", 9),
                )
                license_label.pack(fill="x", pady=(2, 0))
                wrap_labels.append(license_label)

        def open_notices():
            card.destroy()
            self._open_third_party_notices()

        notices = self._pill_button(
            body, i18n.get("about.third_party_notices"), open_notices,
            bg=fill, fg=self.theme["accent"],
            hover_bg=self.theme["btn_active"], hover_fg=fg,
            font=("Microsoft YaHei UI", 9), padx=0, pady=4)
        notices.pack(fill="x", pady=(10, 0))
        body.update_idletasks()
        monitor_width = monitor[2] - monitor[0]
        max_width = max(280, monitor_width - 16)
        width = min(max_width, max(440, min(520, body.winfo_reqwidth() + 32)))
        content_width = max(1, width - 32)
        for label in wrap_labels:
            label.configure(wraplength=content_width)
        body.update_idletasks()
        height = body.winfo_reqheight() + 24
        canvas.configure(width=width, height=height)
        _draw_round_rect(
            canvas, 0, 0, width, height, radius,
            fill=border, outline=border, tags="source_card")
        _draw_round_rect(
            canvas, 1, 1, width - 1, height - 1, radius,
            fill=fill, outline=fill, tags="source_card")
        canvas.create_window(
            16, 12, anchor="nw", window=body, width=content_width)
        canvas.tag_lower("source_card")

        x, y = _source_card_position(
            (anchor_x, anchor_y, anchor.winfo_width(), anchor.winfo_height()),
            (width, height),
            monitor,
        )
        card.geometry(f"{width}x{height}{x:+d}{y:+d}")
        card.bind("<Escape>", lambda _event: card.destroy())

        def close_after_focus_loss(_event):
            def close_if_outside():
                try:
                    focused = card.focus_get()
                    if focused is None or not str(focused).startswith(str(card)):
                        card.destroy()
                except tk.TclError:
                    pass
            card.after(40, close_if_outside)

        card.bind("<FocusOut>", close_after_focus_loss)
        anchor._sources_card = card
        card._source_labels = [
            child for child in body.winfo_children()
            if isinstance(child, tk.Label)
        ]
        card._source_content_width = content_width
        card._notices_button = notices
        card.deiconify()
        card.lift()
        card.focus_force()

    def _set_popup_text(self, message, resize=True, stream_grow=False,
                        stream_final=False, append=False):
        win = self.popup
        if not (win and getattr(win, "_text", None)):
            return
        if stream_grow:
            # The rebuild inside _size_popup_stream_grow (delete + reinsert)
            # snaps the view to the top. Preserve the user's reading position
            # if they scrolled down to follow along.
            prev_top = None
            if getattr(self._ss, "user_scrolled", False):
                try:
                    prev_top = win._text.index("@0,0")
                except Exception:
                    prev_top = None
            w, h = self._size_popup_stream_grow(win, message)
            self._record_v2_size(win, w, h)

            # Anchor (origin_x/origin_y) and monitor were fixed inside
            # _size_popup_stream_grow on the first frame; here we only read them
            # and clamp x to the current width. No min-height math lives here.
            left, top, right, bottom = self._ss.monitor_rect
            if self._is_centered_layout():
                # Centred: horizontally centre using the locked stream width
                # so the card stays centred as it grows down (width is fixed
                # after the first frame, so this x is stable frame-to-frame).
                nx = left + ((right - left) - w) // 2
                nx = max(left + 4, min(nx, right - w - 4))
            else:
                nx = max(left + 4, min(self._ss.origin_x, right - w - 4))
            ny = self._ss.origin_y

            if not self._ss.placed:
                # First on-screen frame: the window is still parked off-screen at
                # the fitted size (_make_popup's measurement left it at
                # req_w×h_fit). Lock the stream-grow size off-screen before moving
                # on-screen so only the position changes in the final geometry
                # call — same single-transition pattern as _reveal_rounded_window.
                try:
                    if int(win.winfo_x()) <= -3000:
                        win.geometry(f"{w}x{h}+-4000+-4000")
                        win.update_idletasks()
                except Exception:
                    pass
                win.geometry(f"{w}x{h}+{nx}+{ny}")
                self._remember_window_xy(win, nx, ny)
                self._ss.placed = True
            else:
                # Every later streamed frame ONLY grows the window: change the
                # size but not the position, so the top-left corner stays fixed
                # (Tk keeps it) and the card simply extends downward. Re-applying
                # the anchor here is what used to yank a window the user had
                # dragged mid-stream back to origin every frame ("跳回去"); a
                # size-only geometry lets the user drag/reposition freely while
                # the translation is still streaming in.
                win.geometry(f"{w}x{h}")
                cx, cy = self._window_xy(win)
                self._remember_window_xy(win, cx, cy)
            self._apply_window_rounding(win)
            if prev_top is not None:
                try:
                    win._text.yview(prev_top)
                except Exception:
                    pass
            return
        if not resize:
            self._fill_text(win._text, message)
            try:
                win._text.see("end-1c")
            except Exception:
                pass
            return
        # An append (e.g. a follow-up rewrite or code explanation) grows the
        # existing result. _size_popup rebuilds the Text, which snaps the view
        # to the top; capture the reader's top line beforehand and restore it so
        # they stay where they were instead of being yanked back up. The base
        # text is a prefix of the new message, so the captured line index stays
        # valid after the rebuild.
        prev_top = None
        if append:
            try:
                prev_top = win._text.index("@0,0")
            except Exception:
                prev_top = None
        w, h = self._size_popup(win, message)
        self._record_v2_size(win, w, h)
        cx, cy = self._window_xy(win)
        x, y = self._clamp_to_monitor(cx, cy, w, h, ref=(cx, cy))
        win.geometry(f"{w}x{h}+{x}+{y}")
        self._remember_window_xy(win, x, y)
        self._apply_window_rounding(win)
        if prev_top is not None:
            try:
                win._text.yview(prev_top)
            except Exception:
                pass

    def _dismiss_loading_popup(self):
        """Close only the temporary loading hint; keep translation pipeline alive."""
        win = self.popup
        if not (win and getattr(win, "_hint_label", None)):
            return
        self._stop_animation()
        try:
            win.destroy()
        except Exception:
            pass
        if self.popup is win:
            self.popup = None
        log_perf("loading_dismissed", {"has_stream_data": bool(self._ss.accum)})

    def _user_close_popup(self, win=None):
        """User explicitly closed the result/error window (✕ or Esc).

        Closing must also invalidate the in-flight request. Otherwise a
        translation that is still streaming keeps its worker alive, and the next
        stream frame — or _stream_finalize when the response completes —
        re-creates the very window the user just dismissed. Bumping the job id
        makes every outstanding stream callback go stale (see _job_is_current),
        so nothing repaints after the user closes the popup."""
        if win is not None and win is not self.popup:
            # A stale window's close must never cancel or destroy a newer result.
            try:
                if win.winfo_exists():
                    win.destroy()
            except tk.TclError as exc:
                log_error("close_popup", exc)
            return
        self._begin_job()
        self._cancel_stream_flush()
        self._destroy_popup()

    def _destroy_popup(self):
        self._stop_animation()
        self._cancel_stream_flush()
        # Cancel any loading popup that hasn't appeared yet.
        pending = getattr(self, '_pending_loading_job', None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except Exception:
                pass
            self._pending_loading_job = None
        self._ss.cols = 0
        self._ss.fixed_w = 0
        self._ss.max_h = 0
        self._ss.origin_x = None
        self._ss.origin_y = None
        self._ss.placed = False
        self._ss.monitor_rect = None
        self._ss.centered_ready = False
        self._ss.rendered = ""
        self._resize_mode = None
        self._resize_start = None
        if self.popup:
            try:
                self.popup.destroy()
            except tk.TclError as exc:
                log_error("destroy_popup", exc)
                return
            self.popup = None

    def _reveal_rounded_window(self, win, w, h, x, y):
        self._apply_taskbar_identity(win)
        # The canvas can still report Tk's initial 200x200 size during both
        # idle-only passes. Size its embedded card for the first visible frame.
        if getattr(win, "_v2", False):
            win._round_canvas.configure(width=w, height=h)
            self._record_v2_size(win, w, h)
        # Map and paint the rounded card OFF-SCREEN first, then move on-screen
        # in a single painted step. Deiconifying at the final position before
        # the canvas is drawn leaks one unpainted colour-key (near-black) frame
        # — the "black flash" seen just before the loading / result card shows.
        off = -4000
        win.geometry(f"{w}x{h}+{off}+{off}")
        win.deiconify()
        win.update_idletasks()
        win._round_redraw()
        win.geometry(f"{w}x{h}+{x}+{y}")
        self._remember_window_xy(win, x, y)
        win.update_idletasks()
        win._round_redraw()
        # Use the same activation as re-focus: a plain lift() only reorders
        # within our own app and leaves a borderless window un-activated, so it
        # visually floats on top until clicked. _bring_to_front gives it a real
        # OS activation (brief topmost pulse, then released) so clicking another
        # app correctly sends this window behind.
        self._bring_to_front(win)
