"""CS2-style dev console panel — Tk overlay pinned to ninja.exe client area (display only)."""
from __future__ import annotations

import ctypes
import tkinter as tk
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

HWND_TOPMOST = -1
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
SYNCHRONIZE = 0x00100000

MIN_CLIENT_W = 320
MIN_CLIENT_H = 240

BG = "#0f0f12"
BG_INPUT = "#0a0808"
BORDER = "#3a3a48"
TEXT = "#c8c8c8"
TEXT_DIM = "#6a6a6e"
CMD = "#e8e8e8"
FONT = ("Consolas", 11)


def _process_alive(pid: int) -> bool:
    if not pid:
        return False
    h = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not h:
        return False
    kernel32.CloseHandle(h)
    return True


def _is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


def _client_screen_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not _is_window(hwnd):
        return None
    rc = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rc)):
        return None
    tl = wintypes.POINT(0, 0)
    br = wintypes.POINT(rc.right, rc.bottom)
    if not user32.ClientToScreen(hwnd, ctypes.byref(tl)):
        return None
    if not user32.ClientToScreen(hwnd, ctypes.byref(br)):
        return None
    w = br.x - tl.x
    h = br.y - tl.y
    if w < MIN_CLIENT_W or h < MIN_CLIENT_H:
        return None
    return tl.x, tl.y, w, h


def _hwnd_from_snap(snap: dict | None) -> int | None:
    if not snap:
        return None
    raw = snap.get("hwnd") or ""
    if not raw:
        return None
    try:
        hwnd = int(raw, 0)
    except (TypeError, ValueError):
        return None
    return hwnd if _is_window(hwnd) else None


def find_game_hwnd(pid: int) -> int | None:
    """Match dev_console.js: first visible top-level ninja.exe window with a title."""
    if not pid or not _process_alive(pid):
        return None
    found = None
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lp):
        nonlocal found
        if found:
            return False
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetParent(hwnd):
            return True
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if int(p.value) != int(pid):
            return True
        buf = ctypes.create_unicode_buffer(200)
        if user32.GetWindowTextW(hwnd, buf, 200) <= 0:
            return True
        if not buf.value:
            return True
        rect = _client_screen_rect(hwnd)
        if not rect:
            return True
        found = hwnd
        return False

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found


class DevConsoleOverlay:
    def __init__(self, game_pid: int) -> None:
        self._game_pid = game_pid
        self._game_hwnd: int | None = None
        self._shown = False
        self._tick = 0

        self._root = tk.Tk()
        self._root.withdraw()

        self._panel = tk.Toplevel(self._root)
        self._panel.withdraw()
        self._panel.overrideredirect(True)
        self._panel.attributes("-topmost", True)
        self._panel.configure(bg=BG)
        self._panel.protocol("WM_DELETE_WINDOW", lambda: None)

        tk.Frame(self._panel, bg=BORDER, height=1).pack(fill=tk.X)

        self._scroll = tk.Text(
            self._panel, bg=BG, fg=TEXT_DIM, font=FONT,
            wrap=tk.WORD, relief=tk.FLAT, borderwidth=0,
            highlightthickness=0, padx=12, pady=8,
        )
        self._scroll.pack(fill=tk.BOTH, expand=True)
        self._scroll.configure(state=tk.DISABLED)

        input_frame = tk.Frame(self._panel, bg=BG_INPUT, height=32)
        input_frame.pack(fill=tk.X, side=tk.BOTTOM)
        input_frame.pack_propagate(False)
        tk.Label(input_frame, text="] ", bg=BG_INPUT, fg=TEXT_DIM, font=FONT).pack(
            side=tk.LEFT, padx=(10, 0))
        self._entry = tk.Label(
            input_frame, text="", bg=BG_INPUT, fg=CMD, font=FONT, anchor="w")
        self._entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        self._panel.update_idletasks()
        self._panel_hwnd = int(self._panel.winfo_id())

    def _resolve_hwnd(self, snap: dict | None) -> int | None:
        hwnd = _hwnd_from_snap(snap)
        if hwnd:
            rect = _client_screen_rect(hwnd)
            if rect:
                self._game_hwnd = hwnd
                return hwnd
        if self._game_hwnd and _is_window(self._game_hwnd):
            rect = _client_screen_rect(self._game_hwnd)
            if rect:
                return self._game_hwnd
        self._game_hwnd = find_game_hwnd(self._game_pid)
        return self._game_hwnd

    def _ensure_hittable(self) -> None:
        ex = user32.GetWindowLongW(self._panel_hwnd, GWL_EXSTYLE)
        if ex & WS_EX_TRANSPARENT:
            user32.SetWindowLongW(self._panel_hwnd, GWL_EXSTYLE, ex & ~WS_EX_TRANSPARENT)

    def _set_mouse_capture(self, on: bool) -> None:
        if on:
            self._ensure_hittable()
            user32.SetCapture(self._panel_hwnd)
        else:
            user32.ReleaseCapture()

    def _hide(self) -> None:
        self._set_mouse_capture(False)
        if self._shown:
            user32.SetWindowPos(
                self._panel_hwnd, 0, 0, 0, 0, 0, SWP_HIDEWINDOW | SWP_NOACTIVATE)
            self._panel.withdraw()
            self._shown = False

    def _place(self, left: int, top: int, width: int, height: int, panel_h: int) -> None:
        panel_top = top + height - panel_h
        user32.SetWindowPos(
            self._panel_hwnd,
            HWND_TOPMOST,
            left,
            panel_top,
            width,
            panel_h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        if not self._shown:
            self._panel.deiconify()

    def update(self, snap: dict | None, api=None) -> bool:
        """Return False when game process is gone. Display only — no ClipCursor here."""
        if not _process_alive(self._game_pid):
            self._hide()
            return False

        if not snap or not snap.get("open"):
            self._hide()
            return True

        hwnd = self._resolve_hwnd(snap)
        rect = _client_screen_rect(hwnd) if hwnd else None
        if not rect:
            self._hide()
            return True

        left, top, width, height = rect
        panel_h = max(140, int(height * 0.42))

        self._place(left, top, width, height, panel_h)
        self._set_mouse_capture(True)

        self._scroll.configure(state=tk.NORMAL)
        self._scroll.delete("1.0", tk.END)
        for line in snap.get("lines") or []:
            tag = "cmd" if str(line).startswith("]") else "dim"
            self._scroll.insert(tk.END, str(line) + "\n", tag)
        self._scroll.tag_configure("dim", foreground=TEXT_DIM)
        self._scroll.tag_configure("cmd", foreground=CMD)
        self._scroll.configure(state=tk.DISABLED)
        self._scroll.see(tk.END)

        self._tick += 1
        inp = snap.get("input") or ""
        caret = int(snap.get("caret") or 0)
        caret_ch = "|" if (self._tick % 20) < 10 else " "
        self._entry.configure(text=inp[:caret] + caret_ch + inp[caret:])

        self._shown = True
        return True

    def pump(self) -> None:
        try:
            self._root.update_idletasks()
            self._root.update()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        self._hide()
        try:
            self._root.destroy()
        except tk.TclError:
            pass