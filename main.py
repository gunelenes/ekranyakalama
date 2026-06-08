"""
Ekran Yakalama - Belirli bir ekran bolgesinde simge arar,
bulunca fareyi gotur, cift tikla, eski konuma dondur.

Kisayollar:
  F9  -> Baslat / Durdur
  F10 -> Cikis
"""

import ctypes
import os
import sys
import threading
import time
import tkinter as tk

import cv2
import mss
import numpy as np
from pynput import keyboard, mouse


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(SCRIPT_DIR, "test.PNG")

MATCH_THRESHOLD = 0.70
COOLDOWN_SECONDS = 1.5
SCAN_INTERVAL = 0.12

# Cok-olcekli eslestirme icin denenecek olcekler.
# 1.0 sablonun orijinal boyutu, <1 kucuk, >1 buyuk.
MATCH_SCALES = [0.50, 0.60, 0.70, 0.80, 0.90, 1.00, 1.10, 1.25, 1.40, 1.60]
MIN_TEMPLATE_SIZE = 8

# Win32 sabitleri
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


# SendInput icin structure'lar (modern, guvenilir mouse API)
_PUL = ctypes.POINTER(ctypes.c_ulong)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", _PUL),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUT_UNION)]


def _virtual_screen_rect():
    gm = ctypes.windll.user32.GetSystemMetrics
    return (gm(SM_XVIRTUALSCREEN), gm(SM_YVIRTUALSCREEN),
            gm(SM_CXVIRTUALSCREEN), gm(SM_CYVIRTUALSCREEN))


def _to_absolute(x, y):
    """Ekran piksel koordinatini SendInput'un istedigi 0-65535 araligina cevir."""
    vx, vy, vw, vh = _virtual_screen_rect()
    if vw <= 0 or vh <= 0:
        return 0, 0
    ax = int(round((x - vx) * 65535.0 / vw))
    ay = int(round((y - vy) * 65535.0 / vh))
    return ax, ay


def _send_mouse_at(x, y, flags):
    """Verilen ekran konumunda mouse event gonder (mutlak koordinatli)."""
    ax, ay = _to_absolute(x, y)
    extra = ctypes.c_ulong(0)
    inp = _INPUT(type=INPUT_MOUSE)
    inp.mi = _MOUSEINPUT(
        ax, ay, 0,
        flags | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        0, ctypes.pointer(extra),
    )
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

TRANSPARENT_COLOR = "magenta"
EDIT_COLOR = "#2ecc71"      # yesil - duzenleme modu
RUN_COLOR = "#e74c3c"       # kirmizi - calisma modu
BORDER_WIDTH = 3
RESIZE_HANDLE = 16


def set_clickthrough(tk_window, enabled: bool):
    """Tkinter penceresini Windows tarafinda click-through yap/yapma."""
    hwnd = ctypes.windll.user32.GetParent(tk_window.winfo_id())
    style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if enabled:
        style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
    else:
        style = (style | WS_EX_LAYERED | WS_EX_TOOLWINDOW) & ~WS_EX_TRANSPARENT
    ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)


def win_double_click(x: int, y: int):
    """SendInput ile mutlak koordinatli sol-buton cift tiklamasi gonder."""
    x, y = int(x), int(y)
    # Once fareyi tasi
    ctypes.windll.user32.SetCursorPos(x, y)
    _send_mouse_at(x, y, MOUSEEVENTF_MOVE)
    time.sleep(0.04)

    # 1. tiklama
    _send_mouse_at(x, y, MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.04)
    _send_mouse_at(x, y, MOUSEEVENTF_LEFTUP)

    # iki tiklama arasi - Windows'un DoubleClickTime'ina rahat sigmasi icin
    time.sleep(0.09)

    # 2. tiklama
    _send_mouse_at(x, y, MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.04)
    _send_mouse_at(x, y, MOUSEEVENTF_LEFTUP)
    time.sleep(0.03)


class App:
    def __init__(self):
        if not os.path.exists(TEMPLATE_PATH):
            self._fatal(f"Sablon dosyasi bulunamadi:\n{TEMPLATE_PATH}")

        template = cv2.imread(TEMPLATE_PATH, cv2.IMREAD_COLOR)
        if template is None:
            self._fatal(f"Sablon dosyasi okunamadi:\n{TEMPLATE_PATH}")
        self.template = template
        self.template_h, self.template_w = template.shape[:2]

        # Cok-olcekli eslestirme icin sablonu farkli boyutlarda hazirla.
        # Liste: (image, width, height) - secim anlatma kolayligi icin.
        self.scaled_templates = []
        for scale in MATCH_SCALES:
            tw = max(1, int(round(self.template_w * scale)))
            th = max(1, int(round(self.template_h * scale)))
            if tw < MIN_TEMPLATE_SIZE or th < MIN_TEMPLATE_SIZE:
                continue
            if scale == 1.0:
                tmpl = template
            else:
                interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
                tmpl = cv2.resize(template, (tw, th), interpolation=interp)
            self.scaled_templates.append((tmpl, tw, th))

        self.running = False
        self.last_click_time = 0.0
        self.region = {"x": 300, "y": 300, "w": 420, "h": 320}
        self.scan_thread = None
        self.mouse_ctrl = mouse.Controller()

        self._build_control_window()
        self._build_overlay_window()
        self._poll_region()

        # Global kisayollar
        self.hotkeys = keyboard.GlobalHotKeys({
            "<f9>": self._on_hotkey_toggle,
            "<f10>": self._on_hotkey_quit,
        })
        self.hotkeys.start()

        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)

    # ---------- Pencereler ----------

    def _build_control_window(self):
        self.root = tk.Tk()
        self.root.title("Ekran Yakalama")
        self.root.geometry("320x300+60+60")
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#1e1e1e")
        self.root.resizable(False, False)

        pad = {"padx": 12, "pady": 4}

        tk.Label(
            self.root, text="Ekran Yakalama", bg="#1e1e1e", fg="white",
            font=("Segoe UI", 14, "bold"),
        ).pack(pady=(12, 4))

        self.status_var = tk.StringVar(value="DURDU")
        self.status_lbl = tk.Label(
            self.root, textvariable=self.status_var, bg="#1e1e1e",
            fg="#ff7675", font=("Segoe UI", 11, "bold"),
        )
        self.status_lbl.pack(pady=(0, 8))

        self.toggle_btn = tk.Button(
            self.root, text="Baslat  (F9)", command=self.toggle_running,
            bg=EDIT_COLOR, fg="white", font=("Segoe UI", 11, "bold"),
            relief="flat", activebackground="#27ae60", cursor="hand2",
        )
        self.toggle_btn.pack(fill="x", **pad)

        tk.Button(
            self.root, text="Cerceveyi Ortala", command=self.center_overlay,
            bg="#34495e", fg="white", font=("Segoe UI", 10),
            relief="flat", activebackground="#2c3e50", cursor="hand2",
        ).pack(fill="x", **pad)

        tk.Button(
            self.root, text="Cikis  (F10)", command=self.quit_app,
            bg="#7f8c8d", fg="white", font=("Segoe UI", 10),
            relief="flat", activebackground="#636e72", cursor="hand2",
        ).pack(fill="x", **pad)

        self.match_var = tk.StringVar(value="Eslesme: -")
        tk.Label(
            self.root, textvariable=self.match_var, bg="#1e1e1e",
            fg="#aaaaaa", font=("Segoe UI", 9),
        ).pack(pady=(8, 2))

        tk.Label(
            self.root,
            text="Yesil cerceveyi surukle / sag-alt koseden boyutlandir.\nSonra Baslat'a bas.",
            bg="#1e1e1e", fg="#888888", font=("Segoe UI", 8), justify="center",
        ).pack(pady=(4, 8))

    def _build_overlay_window(self):
        self.overlay = tk.Toplevel(self.root)
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.attributes("-transparentcolor", TRANSPARENT_COLOR)
        self.overlay.configure(bg=TRANSPARENT_COLOR)
        self.overlay.geometry(
            f"{self.region['w']}x{self.region['h']}+{self.region['x']}+{self.region['y']}"
        )

        self.canvas = tk.Canvas(
            self.overlay, bg=TRANSPARENT_COLOR, highlightthickness=0, bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<Configure>", lambda e: self._draw_border())
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)

        self._drag = {"mode": None}
        self._draw_border()

    # ---------- Cerceve cizimi ----------

    def _draw_border(self):
        self.canvas.delete("border")
        w = self.overlay.winfo_width()
        h = self.overlay.winfo_height()
        color = RUN_COLOR if self.running else EDIT_COLOR

        # ana cerceve (sadece kenarlik, ic kismi seffaf kalir)
        self.canvas.create_rectangle(
            BORDER_WIDTH // 2, BORDER_WIDTH // 2,
            w - BORDER_WIDTH // 2, h - BORDER_WIDTH // 2,
            outline=color, width=BORDER_WIDTH, tags="border",
        )
        # sag alt boyutlandirma tutamaci - sadece duzenleme modunda
        if not self.running:
            self.canvas.create_rectangle(
                w - RESIZE_HANDLE, h - RESIZE_HANDLE, w - 2, h - 2,
                fill=color, outline=color, tags="border",
            )
            # uc cizgi (gorsel ipucu)
            for i in range(3):
                off = 4 + i * 4
                self.canvas.create_line(
                    w - off, h - 2, w - 2, h - off,
                    fill="white", width=1, tags="border",
                )

    # ---------- Surukle / Boyutlandir ----------

    def _on_hover(self, event):
        if self.running:
            return
        w = self.overlay.winfo_width()
        h = self.overlay.winfo_height()
        if event.x >= w - RESIZE_HANDLE and event.y >= h - RESIZE_HANDLE:
            self.overlay.config(cursor="size_nw_se")
        else:
            self.overlay.config(cursor="fleur")

    def _on_press(self, event):
        if self.running:
            return
        w = self.overlay.winfo_width()
        h = self.overlay.winfo_height()
        if event.x >= w - RESIZE_HANDLE and event.y >= h - RESIZE_HANDLE:
            self._drag["mode"] = "resize"
        else:
            self._drag["mode"] = "move"
        self._drag["x"] = event.x_root
        self._drag["y"] = event.y_root
        self._drag["sw"] = w
        self._drag["sh"] = h
        self._drag["sx"] = self.overlay.winfo_rootx()
        self._drag["sy"] = self.overlay.winfo_rooty()

    def _on_drag(self, event):
        if self.running or self._drag["mode"] is None:
            return
        dx = event.x_root - self._drag["x"]
        dy = event.y_root - self._drag["y"]
        if self._drag["mode"] == "move":
            nx = self._drag["sx"] + dx
            ny = self._drag["sy"] + dy
            self.overlay.geometry(f"+{nx}+{ny}")
        else:
            min_w = self.template_w + 30
            min_h = self.template_h + 30
            nw = max(min_w, self._drag["sw"] + dx)
            nh = max(min_h, self._drag["sh"] + dy)
            self.overlay.geometry(f"{nw}x{nh}")

    def _poll_region(self):
        """Tarama thread'inin kullanmasi icin overlay konum/boyutunu kopyala."""
        try:
            self.region["x"] = self.overlay.winfo_rootx()
            self.region["y"] = self.overlay.winfo_rooty()
            self.region["w"] = self.overlay.winfo_width()
            self.region["h"] = self.overlay.winfo_height()
        except Exception:
            pass
        self.root.after(100, self._poll_region)

    def center_overlay(self):
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w, h = 420, 320
        x = (sw - w) // 2
        y = (sh - h) // 2
        self.overlay.geometry(f"{w}x{h}+{x}+{y}")

    # ---------- Baslat / Durdur ----------

    def _on_hotkey_toggle(self):
        # pynput thread'inden cagrilir -> Tk ana thread'inde calistir
        self.root.after(0, self.toggle_running)

    def _on_hotkey_quit(self):
        self.root.after(0, self.quit_app)

    def toggle_running(self):
        if self.running:
            self.stop()
        else:
            self.start()

    def start(self):
        if self.running:
            return
        self.running = True
        self.status_var.set("CALISIYOR")
        self.status_lbl.config(fg="#2ecc71")
        self.toggle_btn.config(text="Durdur  (F9)", bg=RUN_COLOR,
                                activebackground="#c0392b")
        self.overlay.config(cursor="")
        set_clickthrough(self.overlay, True)
        self._draw_border()
        self.scan_thread = threading.Thread(target=self._scan_loop, daemon=True)
        self.scan_thread.start()

    def stop(self):
        if not self.running:
            return
        self.running = False
        self.status_var.set("DURDU")
        self.status_lbl.config(fg="#ff7675")
        self.toggle_btn.config(text="Baslat  (F9)", bg=EDIT_COLOR,
                                activebackground="#27ae60")
        set_clickthrough(self.overlay, False)
        self._draw_border()

    # ---------- Tarama dongusu ----------

    def _scan_loop(self):
        with mss.mss() as sct:
            while self.running:
                t0 = time.time()
                x = self.region["x"] + BORDER_WIDTH
                y = self.region["y"] + BORDER_WIDTH
                w = self.region["w"] - 2 * BORDER_WIDTH
                h = self.region["h"] - 2 * BORDER_WIDTH

                if w < MIN_TEMPLATE_SIZE or h < MIN_TEMPLATE_SIZE:
                    time.sleep(SCAN_INTERVAL)
                    continue

                try:
                    shot = np.array(sct.grab({
                        "left": x, "top": y, "width": w, "height": h,
                    }))
                except Exception:
                    time.sleep(SCAN_INTERVAL)
                    continue

                shot_bgr = cv2.cvtColor(shot, cv2.COLOR_BGRA2BGR)

                # Cok-olcekli eslestirme: her olcekte sablonu dene, en iyiyi sec.
                best_val = -1.0
                best_loc = None
                best_w = 0
                best_h = 0
                for tmpl, tw, th in self.scaled_templates:
                    if tw > w or th > h:
                        continue
                    try:
                        result = cv2.matchTemplate(
                            shot_bgr, tmpl, cv2.TM_CCOEFF_NORMED,
                        )
                        _, mv, _, ml = cv2.minMaxLoc(result)
                    except cv2.error:
                        continue
                    if mv > best_val:
                        best_val = mv
                        best_loc = ml
                        best_w = tw
                        best_h = th

                if best_loc is None:
                    time.sleep(SCAN_INTERVAL)
                    continue

                # UI'a son eslesme degerini bildir (en iyi olcekteki skor)
                try:
                    self.root.after(
                        0, self.match_var.set, f"Eslesme: {best_val*100:5.1f}%"
                    )
                except Exception:
                    pass

                now = time.time()
                if (best_val >= MATCH_THRESHOLD
                        and now - self.last_click_time >= COOLDOWN_SECONDS):
                    self.last_click_time = now
                    cx = x + best_loc[0] + best_w // 2
                    cy = y + best_loc[1] + best_h // 2
                    self._do_click(cx, cy)

                elapsed = time.time() - t0
                sleep_for = max(0.0, SCAN_INTERVAL - elapsed)
                time.sleep(sleep_for)

    def _do_click(self, cx, cy):
        try:
            old_x, old_y = self.mouse_ctrl.position
        except Exception:
            old_x, old_y = (cx, cy)
        win_double_click(cx, cy)
        time.sleep(0.05)
        ctypes.windll.user32.SetCursorPos(int(old_x), int(old_y))

    # ---------- Kapan / Hata ----------

    def quit_app(self):
        self.running = False
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _fatal(self, msg):
        try:
            from tkinter import messagebox
            r = tk.Tk(); r.withdraw()
            messagebox.showerror("Ekran Yakalama", msg)
            r.destroy()
        except Exception:
            print(msg, file=sys.stderr)
        sys.exit(1)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
