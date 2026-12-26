"""Region selection, screenshot translation and opt-in local text extraction."""

import os
import json
import time
import uuid
import queue
import threading
import subprocess
import ctypes
import tkinter as tk
from typing import Tuple

import i18n
import cc_ocr
import win32util
from cc_app_extract import ExtractReview
from cc_warm import CLAUDE_CMD
from cc_core import (
    CFG, DATA_DIR, TRIGGER_POLL_MS, StreamSession,
    OCR_VISION_PROMPT, vision_image_mention,
    log_error, log_perf,
)

try:
    from PIL import Image, ImageEnhance, ImageTk
except Exception:
    Image = ImageEnhance = ImageTk = None


def _region_monitor_bounds(virtual_rect, monitor_rect):
    vx, vy, vw, vh = virtual_rect
    fallback = (0, 0, vw, vh)
    if not monitor_rect:
        return fallback
    left, top, right, bottom = monitor_rect
    left = max(vx, left)
    top = max(vy, top)
    right = min(vx + vw, right)
    bottom = min(vy + vh, bottom)
    if right <= left or bottom <= top:
        return fallback
    return left - vx, top - vy, right - vx, bottom - vy


def _region_hint_position(virtual_rect, monitor_rect, *, size=(0, 0),
                          selection=None, margin=0):
    """Prefer the active monitor's top, then bottom, then hide the hint."""
    left, top, right, bottom = _region_monitor_bounds(virtual_rect, monitor_rect)
    cx = (left + right) // 2
    w, h = size
    inset = max(30, (h + 1) // 2 + 2)
    if w > right - left or h > bottom - top:
        return None
    for cy in (top + inset, bottom - inset):
        if cy - h // 2 < top or cy + (h + 1) // 2 > bottom:
            continue
        if selection is not None:
            x0, y0, x1, y1 = selection
            if (x0 < cx + w / 2 + margin and x1 > cx - w / 2 - margin
                    and y0 < cy + h / 2 + margin and y1 > cy - h / 2 - margin):
                continue
        return cx, cy
    return None


class OcrMixin:
    def _virtual_screen_rect(self):
        """(x, y, w, h) of the whole virtual desktop in Windows virtual-screen
        coordinates (origin can be negative on multi-monitor setups)."""
        try:
            gsm = ctypes.windll.user32.GetSystemMetrics
            x = gsm(76)   # SM_XVIRTUALSCREEN
            y = gsm(77)   # SM_YVIRTUALSCREEN
            w = gsm(78)   # SM_CXVIRTUALSCREEN
            h = gsm(79)   # SM_CYVIRTUALSCREEN
            if w > 0 and h > 0:
                return x, y, w, h
        except Exception as e:
            log_error("virtual_screen_rect", e)
        # Fallback: primary screen only.
        return (0, 0, self.root.winfo_screenwidth(),
                self.root.winfo_screenheight())

    def _pump_ocr(self):
        """Main-thread drain of Win+Shift+C requests queued by the listener."""
        fired = False
        try:
            while True:
                self._ocr_queue.get_nowait()
                fired = True
        except queue.Empty:
            pass
        if fired and not self.paused and not self._ocr_selecting:
            self._open_region_selector()
        self.root.after(TRIGGER_POLL_MS, self._pump_ocr)

    def _ocr_from_menu(self):
        """Tray 'screenshot translate' entry — start region selection now
        (ignores pause, since it's an explicit user action)."""
        if not self._ocr_selecting:
            self._open_region_selector()

    def _extract_from_menu(self):
        """Tk-thread tray entry, independent of pause and the direct OCR engine."""
        if not self._ocr_selecting:
            self._open_region_selector(extract=True)

    def _open_region_selector(self, screen_image=None, *, extract=False):
        """Full-screen overlay for click-drag region selection. Outside the
        selection is dimmed; the selected area stays at normal brightness so the
        user can verify exactly what will be captured. ESC or a right-click
        cancels; a drag smaller than 10x10 px cancels silently."""
        if self._ocr_selecting:
            return
        if extract:
            # Don't replace another dialog's grab (notably a range review).
            modal = self.root.grab_current()
            if modal is not None:
                self._bring_to_front(modal.winfo_toplevel())
                return
        previous = getattr(self, "_ocr_review_win", None)
        if extract and previous is not None:
            if not previous.confirm_discard(reselect=True) or self._ocr_selecting:
                return
            # Keep the draft until a new region is actually accepted. Escape
            # or a too-small selection will bring it back, edits intact.
            previous.withdraw()
            self.root.update_idletasks()
        self._ocr_pending_capture = None
        vx, vy, vw, vh = self._virtual_screen_rect()
        v2on = self._v2_popup_on()
        supplied_image = screen_image is not None
        source_image = None
        if v2on and Image is not None and ImageTk is not None:
            source_image = screen_image
            if source_image is None:
                source_image = cc_ocr.grab_region(vx, vy, vw, vh)
            if source_image is not None:
                source_image = source_image.convert("RGB")
                if source_image.size != (vw, vh):
                    source_image = source_image.resize(
                        (vw, vh), Image.Resampling.LANCZOS)

        overlay = tk.Toplevel(self.root)
        overlay.withdraw()
        overlay.overrideredirect(True)
        overlay.attributes("-topmost", True)
        overlay.geometry(f"{vw}x{vh}+{vx}+{vy}")
        if source_image is not None and not supplied_image:
            overlay.update_idletasks()
            if not win32util.exclude_window_from_capture(overlay.winfo_id()):
                source_image = None
        overlay._v2 = bool(v2on and source_image is not None)
        dim_bg = "#101216"
        key_bg = "#00ff00"
        transparent_hole = False
        if source_image is not None:
            overlay.configure(bg=dim_bg, cursor="crosshair")
        else:
            try:
                # Legacy/fallback path: make the canvas key colour transparent,
                # then place stippled masks around the drag box.
                overlay.configure(bg=key_bg, cursor="crosshair")
                overlay.attributes("-transparentcolor", key_bg)
                transparent_hole = True
            except Exception:
                try:
                    overlay.attributes("-alpha", 0.28)
                except Exception:
                    pass
                overlay.configure(bg=dim_bg, cursor="crosshair")
        self._ocr_selecting = True
        self._ocr_overlay = overlay

        canvas_bg = dim_bg if source_image is not None else (
            key_bg if transparent_hole else dim_bg)
        canvas = tk.Canvas(overlay, bg=canvas_bg, highlightthickness=0,
                           cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        overlay._ocr_canvas = canvas
        overlay._ocr_capture_mode = (
            "image" if source_image is not None else
            "transparent" if transparent_hole else "alpha")

        shades = []
        if source_image is not None:
            dimmed = ImageEnhance.Brightness(source_image).enhance(0.58)
            cool_tint = Image.new("RGB", source_image.size, (8, 12, 34))
            dimmed = Image.blend(dimmed, cool_tint, 0.16)
            dim_photo = ImageTk.PhotoImage(dimmed, master=overlay)
            canvas.create_image(0, 0, anchor="nw", image=dim_photo)
            overlay._ocr_dim_photo = dim_photo
            overlay._ocr_source_image = source_image
        else:
            shade_kwargs = {"fill": dim_bg, "outline": ""}
            if transparent_hole:
                shade_kwargs["stipple"] = "gray50"
            shades = [
                canvas.create_rectangle(
                    0, 0, vw, vh, **shade_kwargs),  # top/full
                canvas.create_rectangle(
                    0, 0, 0, 0, **shade_kwargs),    # left
                canvas.create_rectangle(
                    0, 0, 0, 0, **shade_kwargs),    # right
                canvas.create_rectangle(
                    0, 0, 0, 0, **shade_kwargs),    # bottom
            ]

        scale = max(1.0, min(2.5, self._ui_scale()))
        virtual = (vx, vy, vw, vh)
        monitor = win32util.get_monitor_rect()
        left, _, right, _ = _region_monitor_bounds(virtual, monitor)
        hint_text = i18n.get("ocr.drag_select_hint" if source_image is not None
                             else "ocr.drag_only_hint")
        compact = right - left < 520 * scale
        instruction = hint_text
        if compact:
            instruction = i18n.get("extract.select_short" if source_image is not None
                                   else "extract.drag_short")
        hint = canvas.create_text(
            0, 0, fill="#e6e9f0", tags="hint", justify="center",
            font=("Microsoft YaHei UI", -round((12 if compact else 14) * scale)),
            width=max(1, right - left - round(36 * scale)), text=hint_text)
        px, py = round(10 * scale), round(4 * scale)
        hint_size = (0, 0)
        shade = canvas.create_rectangle(
            0, 0, 0, 0, fill="#16171f",
            outline="#9682ff", tags="hint")
        canvas.tag_lower(shade, hint)
        overlay._ocr_hint_position = (0, 0)

        def move_hint(selection=None):
            position = _region_hint_position(
                virtual, monitor, size=hint_size, selection=selection,
                margin=round(8 * scale))
            if position is not None and position == overlay._ocr_hint_position:
                return
            overlay._ocr_hint_position = position
            if position is None:
                canvas.itemconfigure("hint", state="hidden")
                return
            x, y = canvas.coords(hint)
            canvas.move("hint", position[0] - x, position[1] - y)
            canvas.itemconfigure("hint", state="normal")

        accessible_hint = tk.Label(
            overlay, text=hint_text, takefocus=0)
        accessible_hint.place(x=-10000, y=-10000)
        overlay._ocr_accessible_hint = accessible_hint
        mode_hint = tk.Label(overlay, takefocus=0)
        mode_hint.place(x=-10000, y=-10000)
        overlay._ocr_mode_hint = mode_hint

        state = {
            "sx": 0, "sy": 0, "rect": None,
            "selection_photo": None, "selection_image": None,
            "click_anchor": None, "dragged": False,
            "extract": extract, "started": False,
        }
        overlay._ocr_selection_state = state

        def show_mode():
            nonlocal hint_size
            local = state["extract"]
            overlay.title(i18n.get("extract.title" if local else "tray.screenshot"))
            if state["started"]:
                mode = i18n.get("extract.title" if local else "tray.screenshot_menu")
            else:
                mode = i18n.get("extract.local_hint" if local else "extract.direct_hint")
            mode_hint.configure(text=mode)
            canvas.itemconfigure(hint, text=f"{mode} · {instruction}", state="normal")
            x0, y0, x1, y1 = canvas.bbox(hint)
            canvas.coords(shade, x0 - px, y0 - py, x1 + px, y1 + py)
            hint_size = (x1 - x0 + 2 * px, y1 - y0 + 2 * py)
            move_hint()

        def toggle_mode(_event):
            if not state["started"]:
                state["extract"] = not state["extract"]
                show_mode()
            return "break"

        def lock_mode():
            if not state["started"]:
                state["started"] = True
                show_mode()

        show_mode()
        selection_items = []
        handles = []
        anchor_marker = []
        if source_image is not None:
            state["selection_image"] = canvas.create_image(
                0, 0, anchor="nw", state="hidden")
            selection_items = [
                canvas.create_rectangle(
                    0, 0, 0, 0, outline="#5546d9",
                    width=max(6, int(round(6 * scale))), state="hidden"),
                canvas.create_rectangle(
                    0, 0, 0, 0, outline="#9878ff",
                    width=max(4, int(round(4 * scale))), state="hidden"),
                canvas.create_rectangle(
                    0, 0, 0, 0, outline="#d8e9ff",
                    width=max(2, int(round(1.5 * scale))), state="hidden"),
            ]
            for _ in range(4):
                handles.append((
                    canvas.create_oval(
                        0, 0, 0, 0, fill="#6652e8", outline="",
                        state="hidden"),
                    canvas.create_oval(
                        0, 0, 0, 0, fill="#eef6ff", outline="",
                        state="hidden"),
                ))
            anchor_marker = [
                canvas.create_oval(
                    0, 0, 0, 0, fill="#6652e8", outline="", state="hidden"),
                canvas.create_oval(
                    0, 0, 0, 0, fill="#eef6ff", outline="", state="hidden"),
            ]
        overlay._ocr_selection_items = selection_items
        overlay._ocr_handles = handles
        overlay._ocr_anchor_marker = anchor_marker

        def set_dim_hole(x0, y0, x1, y1):
            if not shades:
                return
            x0 = max(0, min(vw, x0))
            x1 = max(0, min(vw, x1))
            y0 = max(0, min(vh, y0))
            y1 = max(0, min(vh, y1))
            canvas.coords(shades[0], 0, 0, vw, y0)      # top
            canvas.coords(shades[1], 0, y0, x0, y1)     # left
            canvas.coords(shades[2], x1, y0, vw, y1)    # right
            canvas.coords(shades[3], 0, y1, vw, vh)     # bottom

        def normalized_box(x0, y0, x1, y1):
            x0, x1 = sorted((
                max(0, min(vw, int(x0))),
                max(0, min(vw, int(x1)))))
            y0, y1 = sorted((
                max(0, min(vh, int(y0))),
                max(0, min(vh, int(y1)))))
            return x0, y0, x1, y1

        def set_selection(x0, y0, x1, y1):
            lock_mode()
            x0, y0, x1, y1 = normalized_box(x0, y0, x1, y1)
            move_hint((x0, y0, x1, y1))
            set_dim_hole(x0, y0, x1, y1)
            if source_image is None:
                if state["rect"] is not None:
                    canvas.coords(state["rect"], x0, y0, x1, y1)
                return x0, y0, x1, y1
            if x1 <= x0 or y1 <= y0:
                canvas.itemconfigure(state["selection_image"], state="hidden")
                for item in selection_items:
                    canvas.itemconfigure(item, state="hidden")
                for outer, inner in handles:
                    canvas.itemconfigure(outer, state="hidden")
                    canvas.itemconfigure(inner, state="hidden")
                return x0, y0, x1, y1

            crop = source_image.crop((x0, y0, x1, y1))
            photo = ImageTk.PhotoImage(crop, master=overlay)
            state["selection_photo"] = photo
            canvas.coords(state["selection_image"], x0, y0)
            canvas.itemconfigure(
                state["selection_image"], image=photo, state="normal")
            for item in selection_items:
                canvas.coords(item, x0, y0, x1, y1)
                canvas.itemconfigure(item, state="normal")
                canvas.tag_raise(item)

            outer_r = max(5, int(round(5 * scale)))
            inner_r = max(2, int(round(2 * scale)))
            for (cx, cy), (outer, inner) in zip(
                    ((x0, y0), (x1, y0), (x0, y1), (x1, y1)), handles):
                canvas.coords(
                    outer, cx - outer_r, cy - outer_r,
                    cx + outer_r, cy + outer_r)
                canvas.coords(
                    inner, cx - inner_r, cy - inner_r,
                    cx + inner_r, cy + inner_r)
                canvas.itemconfigure(outer, state="normal")
                canvas.itemconfigure(inner, state="normal")
                canvas.tag_raise(outer)
                canvas.tag_raise(inner)
            return x0, y0, x1, y1

        def accept_selection(x0, y0, x1, y1):
            if self._ocr_overlay is not overlay:
                return
            x0, y0, x1, y1 = normalized_box(x0, y0, x1, y1)
            width, height = x1 - x0, y1 - y0
            if width < 10 or height < 10:
                self._close_region_selector()
                return
            selected_image = (source_image.crop((x0, y0, x1, y1))
                              if source_image is not None else None)
            local = state["extract"]
            self._close_region_selector(accepted=True)
            gx, gy = vx + x0, vy + y0
            # The transparent selector needs time to repaint away. Never grab
            # an older rectangle after another selection or cancellation.
            token = self._ocr_pending_capture = object()
            job = getattr(self, "_job_id", None)

            def capture():
                if self._ocr_pending_capture is not token:
                    return
                try:
                    if local:
                        if getattr(self, "_ocr_review_win", None) is not previous:
                            return
                        self._capture_and_extract(
                            gx, gy, width, height, image=selected_image,
                            confirmed=previous if extract else None)
                    elif job == getattr(self, "_job_id", None):
                        self._capture_and_translate(
                            gx, gy, width, height, image=selected_image)
                finally:
                    if self._ocr_pending_capture is token:
                        self._ocr_pending_capture = None
                        self._resume_ocr_review(behind_result=not local)

            self.root.after(0 if selected_image is not None else 120, capture)

        def set_anchor_marker(point):
            if not anchor_marker:
                return
            if point is None:
                for item in anchor_marker:
                    canvas.itemconfigure(item, state="hidden")
                return
            cx, cy = point
            outer_r = max(5, int(round(5 * scale)))
            inner_r = max(2, int(round(2 * scale)))
            canvas.coords(
                anchor_marker[0], cx - outer_r, cy - outer_r,
                cx + outer_r, cy + outer_r)
            canvas.coords(
                anchor_marker[1], cx - inner_r, cy - inner_r,
                cx + inner_r, cy + inner_r)
            for item in anchor_marker:
                canvas.itemconfigure(item, state="normal")
                canvas.tag_raise(item)

        def click_point(x, y):
            lock_mode()
            x, y, _, _ = normalized_box(x, y, x, y)
            if state["click_anchor"] is None:
                state["click_anchor"] = (x, y)
                move_hint((x, y, x, y))
                set_anchor_marker(state["click_anchor"])
                return False
            x0, y0 = state["click_anchor"]
            state["click_anchor"] = None
            set_anchor_marker(None)
            accept_selection(x0, y0, x, y)
            return True

        overlay._ocr_set_selection = set_selection
        overlay._ocr_accept_selection = accept_selection
        overlay._ocr_click_point = click_point

        def on_down(e):
            if source_image is not None and state["click_anchor"] is not None:
                state["sx"], state["sy"] = state["click_anchor"]
            else:
                state["sx"], state["sy"] = e.x, e.y
            state["dragged"] = False
            if state["rect"] is not None:
                canvas.delete(state["rect"])
            if source_image is None:
                state["rect"] = canvas.create_rectangle(
                    e.x, e.y, e.x, e.y, outline="#7aa2f7", width=2)
                set_selection(e.x, e.y, e.x, e.y)
            elif state["click_anchor"] is None:
                set_selection(e.x, e.y, e.x, e.y)

        def on_drag(e):
            if state["rect"] is not None or source_image is not None:
                if (abs(e.x - state["sx"]) >= 3
                        or abs(e.y - state["sy"]) >= 3):
                    state["dragged"] = True
                    state["click_anchor"] = None
                    set_anchor_marker(None)
                set_selection(state["sx"], state["sy"], e.x, e.y)

        def on_up(e):
            if source_image is not None and not state["dragged"]:
                click_point(e.x, e.y)
                return
            accept_selection(state["sx"], state["sy"], e.x, e.y)

        def on_move(e):
            if source_image is not None and state["click_anchor"] is not None:
                x0, y0 = state["click_anchor"]
                set_selection(x0, y0, e.x, e.y)
                set_anchor_marker(state["click_anchor"])

        def cancel(_e=None):
            if self._ocr_overlay is overlay:
                self._close_region_selector()
            return "break"

        def release_preview(event):
            nonlocal source_image
            if event.widget is overlay:
                source_image = None
                overlay._ocr_source_image = overlay._ocr_dim_photo = None
                state["selection_photo"] = None

        canvas.bind("<Button-1>", on_down)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_up)
        canvas.bind("<Motion>", on_move)
        canvas.bind("<Button-3>", cancel)
        overlay.bind("<Tab>", toggle_mode)
        overlay.bind("<Escape>", cancel)
        overlay.bind("<Destroy>", release_preview, add="+")
        overlay.protocol("WM_DELETE_WINDOW", cancel)
        overlay.deiconify()
        overlay.lift()
        try:
            overlay.grab_set()
        except Exception:
            pass
        overlay.focus_force()

    def _close_region_selector(self, *, accepted=False):
        self._ocr_pending_capture = None
        self._ocr_selecting = False
        ov = getattr(self, "_ocr_overlay", None)
        self._ocr_overlay = None
        if ov:
            try:
                ov.grab_release()
            except Exception:
                pass
            try:
                ov.destroy()
            except Exception:
                pass
        if not accepted:
            self._resume_ocr_review()

    def _resume_ocr_review(self, *, behind_result=False):
        review = getattr(self, "_ocr_review_win", None)
        if review is not None and review.state() == "withdrawn":
            if behind_result and getattr(self, "popup", None) is not None:
                review.deiconify()
                review.lower(self.popup)
            else:
                self._bring_to_front(review)

    def _capture_and_extract(self, x, y, w, h, image=None, *, confirmed=None):
        """A local draft is not a translation job and never owns self.popup."""
        previous = getattr(self, "_ocr_review_win", None)
        token = getattr(self, "_ocr_pending_capture", None)
        if image is None:
            self.root.update_idletasks()
            image = cc_ocr.grab_region(x, y, w, h)
        if previous is not None:
            # Tab may have switched a direct overlay to extraction. Freeze the
            # selected pixels *before* opening a potentially long-lived dialog.
            if previous is not confirmed and not previous.confirm_discard(reselect=True):
                return
            if token is not getattr(self, "_ocr_pending_capture", None):
                return
            previous.destroy()
        ExtractReview(self, image)

    def _reset_ocr_source(self):
        self._last_input = None
        self._result_summarized = False
        self._result_direction = "auto"
        self._last_origin = "ocr"
        self._last_proofread = False
        self._translation_options = None
        self._last_class = "ocr"
        self._last_dictionary_local = False
        self._last_local_dictionary_result = None
        self._original_length = None

    def _capture_and_translate(self, x, y, w, h, image=None):
        """Persist the approved region, then translate it via the configured OCR
        engine (vision by default, or offline Windows OCR)."""
        # Unique temp file per capture so overlapping OCR requests can't clobber
        # each other's screenshot (each path is cleaned up by its own worker).
        img_path = os.path.join(DATA_DIR, "tmp_ocr_%s.png" % uuid.uuid4().hex)
        self.root.update_idletasks()
        saved = False
        if image is not None:
            try:
                image.save(img_path, "PNG")
                saved = True
            except Exception as e:
                log_error("ocr_save_preview_region", e)
        else:
            # Legacy/fallback selectors have no preview frame to preserve, so
            # recapture after the overlay has repainted away.
            saved = cc_ocr.save_region(x, y, w, h, img_path)
        if not saved:
            self._cleanup_ocr_temp(img_path)
            self._reset_ocr_source()
            self._destroy_popup()
            self.popup = self._make_popup(
                i18n.get("error.screenshot_failed"), is_error=True, title=i18n.get("error.title"),
                highlight=False)
            return

        engine = self.cfg.get(CFG.OCR_ENGINE, "claude")
        if engine == "local":
            self._ocr_translate_local(img_path)
        else:
            self._ocr_translate_vision(img_path)

    def _ocr_translate_local(self, img_path):
        """Offline path: recognise text locally, then run it through the normal
        translation pipeline (which reuses dictionary/sentence/code handling).

        Recognition runs on a worker thread (cc_ocr.ocr_local drives a
        synchronous asyncio.run) so a slow or wedged Windows OCR call can never
        freeze the tray app / hotkeys."""
        self._destroy_popup()
        self._reset_ocr_source()
        self._cancel_stream_flush()
        self._ss = StreamSession()
        job_id = self._begin_job()
        self.popup = self._make_loading_popup()
        self._animate_loading(0)
        threading.Thread(target=self._do_ocr_local,
                         args=(img_path, job_id), daemon=True).start()

    def _do_ocr_local(self, img_path, job_id):
        """Worker thread: run local OCR, then hand the result back to the UI."""
        text = ""
        try:
            text = cc_ocr.ocr_local(img_path)
        except Exception as e:
            log_error("ocr_local_call", e)
        finally:
            self._cleanup_ocr_temp(img_path)
        text = (text or "").strip()
        self.root.after(0, lambda: self._finish_ocr_local(text, job_id))

    def _finish_ocr_local(self, text, job_id):
        """UI thread: show the recognised text or an error, guarded by job id so
        a superseded OCR request can't overwrite a newer popup."""
        if not self._job_is_current(job_id):
            return
        self._stop_animation()
        if not text:
            self._reset_ocr_source()
            self._destroy_popup()
            self.popup = self._make_popup(
                i18n.get("error.no_text_detected"), is_error=True,
                title=i18n.get("tray.screenshot"), highlight=False)
            return
        self._show_loading(text, origin="ocr")

    def _ocr_translate_vision(self, img_path):
        """Default path: send the screenshot to Claude, which reads and
        translates it in one multimodal call. Only the translation is shown."""
        self._destroy_popup()
        self._reset_ocr_source()
        self._cancel_stream_flush()
        self._ss = StreamSession()
        job_id = self._begin_job()
        selection = self._provider_selection()
        cancel_event = getattr(self, "_provider_cancel_event", None)
        snapshot = self._request_snapshot(
            "Translate the attached image while preserving its structure.",
            OCR_VISION_PROMPT, selection, source_text=None,
            origin="ocr", content_class="ocr",
            kind="ocr", sig=self._cache_signature(), task="image",
            image_paths=(img_path,), timeout_seconds=90.0, direction="auto")
        self.popup = self._make_loading_popup()
        self._animate_loading(0)
        threading.Thread(
            target=self._do_translate_vision,
            args=(img_path, job_id, selection, cancel_event, snapshot),
            daemon=True).start()

    def _do_translate_vision(self, img_path, job_id, selection=None,
                             cancel_event=None, snapshot=None):
        try:
            ok, result = self._call_model_image(
                img_path, selection, cancel_event,
                **({"snapshot": snapshot} if snapshot is not None else {}))
        except Exception as exc:
            log_error("provider_vision", exc)
            ok = False
            result = i18n.get("error.unexpected").format(error=exc)
        finally:
            self._cleanup_ocr_temp(img_path)
        if snapshot is not None:
            self.root.after(
                0, lambda: self._show_result(
                    ok, result, job_id, history_meta=snapshot.history_metadata))
        else:
            self.root.after(0, lambda: self._show_result(ok, result, job_id))

    def _cleanup_ocr_temp(self, img_path):
        try:
            if os.path.exists(img_path):
                os.remove(img_path)
        except Exception as e:
            log_error("ocr_temp_cleanup", e)

    def _call_claude_vision(
            self, img_path: str, *, model=None, request=None) -> Tuple[bool, str]:
        """One-shot Claude call that reads the image via the CLI's `@path`
        reference and returns only the translation. Mirrors _call_claude's
        subprocess/JSON handling.

        Two details are essential for the image to actually be read:
          * The `@path` mention is quoted — DATA_DIR contains a space
            ("CC Translate"), and an unquoted mention would break at the space,
            so Claude never sees the file and replies "please share the image".
          * `--tools ""` disables tools, so the CLI attaches the image as a
            multimodal content block instead of routing it through the Read
            tool (which, in safe-mode headless runs, asks for permission and
            returns a "I need permission to read the file" message)."""
        if request is not None:
            img_path = request.image_paths[0]
            model = request.model
        else:
            model = model or self.cfg[CFG.MODEL]
        payload = vision_image_mention(img_path)
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                [CLAUDE_CMD, "-p", "--safe-mode", "--model",
                 model,
                 "--system-prompt",
                 request.system_prompt if request is not None else OCR_VISION_PROMPT,
                 "--output-format", "json",
                 "--tools", "",
                 "--no-session-persistence"],
                input=payload,
                capture_output=True, text=True, encoding="utf-8",
                timeout=request.timeout_seconds if request is not None else 90,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.stdout:
                out = proc.stdout.strip()
                try:
                    result = json.loads(out).get("result", "").strip()
                    if result:
                        log_perf("ocr_vision_done", {
                            "wall_ms": int((time.perf_counter() - t0) * 1000),
                        })
                        return True, result
                except json.JSONDecodeError:
                    if out:
                        return True, out
            return False, self._humanize_error(proc.stderr or "")
        except subprocess.TimeoutExpired:
            return False, i18n.get("error.ocr_timeout")
        except Exception as e:
            log_error("call_claude_vision", e)
            return False, i18n.get("error.unexpected").format(error=e)
