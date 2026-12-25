"""miniosd.pyw - a three-line performance overlay in a borderless always-on-top window with
a fully transparent background: GPU / VRAM / clock / power / temperature, CPU / RAM, and an
optional metrics line read from an HTTP endpoint (for a llama.cpp server: decode t/s, tau,
acceptance). Everything is drawn on a Canvas in the Bahnschrift font, each value in its own
right-aligned cell, with 60-second sparklines for GPU load, VRAM fill and CPU load.

Sensors are read in-process: NVIDIA NVML (the nvidia-smi backend), GetSystemTimes and
GlobalMemoryStatusEx; the metrics line is one HTTP GET per second to the configured URL.
No helper processes, no CUDA context, one redraw per second - the only GPU cost is DWM
compositing one small window when its content changes.

Colour scale per value, blue (idle / empty / cold) -> red (busy / full / hot), continuous:
  GPU load 0 -> 100 %      VRAM fill 0 -> 100 %      GPU clock 210 -> 2850 MHz (a clock stuck
  near 1500 MHz under load is the slow GPU state)      GPU power 0 -> 300 W      GPU temp 40 -> 85 C
  CPU load 0 -> 100 %      RAM fill 0 -> 100 %
Not shown: CPU temperature (needs a kernel driver) and game FPS (needs ETW or a hook).

Mouse: the window is click-through at all times, so it never blocks what lies under it;
hold Alt and the clicks land on the overlay - Alt+drag moves it (position remembered),
Alt+right-click hides it (1st time 1 min, 2nd 30 min, 3rd and later 3 h; the counter resets
once it has reappeared on its own), Alt+double-click quits. Ctrl+Alt+O brings it back at once.
Full-screen games: while a full-screen (non-maximized) window is in front the overlay hides
itself and idles, because a layered window over a borderless game makes DWM compose every
frame; it returns on its own when the game is left.

Config: %APPDATA%\\MiniOSD\\miniosd.ini (window position, [metrics] url / fields / template).
Launch hidden through Task Scheduler: conhost.exe --headless python3.exe <this file>.
  --once      one frame to stdout with colours (layout check, no window)
  --selftest  font, hotkey, click-through toggle, hide escalation, metrics parsing
"""
__version__ = "1.0.0"

import colorsys
import configparser
import ctypes
import ctypes.wintypes as wt
import os
import re
import sys
import time
import urllib.request
from collections import deque

import tkinter as tk
import tkinter.font as tkfont

INTERVAL_MS = 1000
ALT_POLL_MS = 50
MARGIN = 8
FONT = ("Bahnschrift", 10, "normal")
KEY = "#000000"                      # transparent colour key = no background at all
TEXT_ALPHA = 0.80                    # glyphs are 80 % opaque
NEUTRAL = "#B0B0B0"
INI = os.path.join(os.environ.get("APPDATA", "."), "MiniOSD", "miniosd.ini")
LOG = os.path.join(os.path.dirname(INI), "miniosd.log")
HIDE_STEPS = (60, 1800, 10800)       # Alt+right-click: 1 min, 30 min, 3 h
SPARK_PTS = 60
LWA_COLORKEY, LWA_ALPHA = 0x1, 0x2
WS_EX_TRANSPARENT, GWL_EXSTYLE = 0x20, -20
HWND_MESSAGE = -3
WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
VK_MENU, VK_O = 0x12, 0x4F
HOTKEY_ID = 1

DEFAULT_INI = """[metrics]
# One HTTP GET per second; the line disappears when the endpoint does not answer.
url = http://127.0.0.1:1234/metrics
# fetched values: name = regex with one capture group (a number), matched against the body
busy = ^llamacpp:requests_processing(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
pred = ^llamacpp:tokens_predicted_total(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
pred_s = ^llamacpp:tokens_predicted_seconds_total(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
acc = ^llamacpp:spec_decode_num_accepted_tokens_total(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
rounds = ^llamacpp:spec_decode_num_drafts_total(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
draft = ^llamacpp:spec_decode_num_draft_tokens_total(?:\\{[^}]*\\})?\\s+([0-9.eE+-]+)
# derived values, Python expressions: f_name = latest fetched value, d_name = its change over
# the last `window` seconds, t = that window in seconds
window = 8
tps = d_pred / d_pred_s if d_pred_s > 0 else 0.0
tau = 1.0 + d_acc / d_rounds if d_rounds > 0 else -1.0
acceptance = 100.0 * d_acc / d_draft if d_draft > 0 else -1.0
# f-string template over the derived and fetched names
text = decode {tps:5.1f} t/s  tau {tau if tau >= 0 else float('nan'):4.2f}  acc {acceptance if acceptance >= 0 else float('nan'):3.0f}%  req {busy:.0f}
"""

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)   # crisp text, physical pixels
except Exception:
    pass

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
shell32 = ctypes.WinDLL("shell32")
shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
shell32.SHQueryUserNotificationState.restype = ctypes.c_long
QUNS_RUNNING_D3D_FULL_SCREEN = 3
try:
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
    user32.GetWindowLongPtrW.restype = ctypes.c_void_p
    user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    set_style, get_style = user32.SetWindowLongPtrW, user32.GetWindowLongPtrW
except AttributeError:                                # 32-bit Python
    user32.SetWindowLongW.restype = ctypes.c_uint32
    user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint32]
    user32.GetWindowLongW.restype = ctypes.c_uint32
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    set_style, get_style = user32.SetWindowLongW, user32.GetWindowLongW


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


# ----------------------------------------------------------------- colour scale

def heat(f):
    """0 = azure, 0.5 = green, 0.75 = yellow, 1 = red (full saturation and value)."""
    f = 0.0 if f < 0 else 1.0 if f > 1 else f
    r, g, b = colorsys.hsv_to_rgb((210.0 * (1.0 - f)) / 360.0, 1.0, 1.0)
    return f"#{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"


def scale(value, low, high):
    return (value - low) / (high - low) if high > low else 0.0


# ----------------------------------------------------------------- sensors

class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class NVML_MEMORY(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class NVML_UTIL(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class Gpu:
    """NVIDIA NVML: the nvidia-smi backend. The driver may come up late after a reboot,
    so the initialisation is retried for up to two minutes."""

    def __init__(self, retries=24, pause=5.0):
        self.nvml = ctypes.WinDLL("nvml.dll")
        for attempt in range(retries):
            if self.nvml.nvmlInit_v2() == 0:
                break
            time.sleep(pause)
        else:
            raise RuntimeError("nvmlInit failed, no NVIDIA driver?")
        self.h = ctypes.c_void_p()
        rc = self.nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self.h))
        if rc != 0:
            raise RuntimeError(f"nvmlDeviceGetHandleByIndex rc={rc}")

    def read(self):
        util, mem, power, clock, temp = NVML_UTIL(), NVML_MEMORY(), wt.UINT(), wt.UINT(), wt.UINT()
        self.nvml.nvmlDeviceGetUtilizationRates(self.h, ctypes.byref(util))
        self.nvml.nvmlDeviceGetMemoryInfo(self.h, ctypes.byref(mem))
        ok = self.nvml.nvmlDeviceGetPowerUsage(self.h, ctypes.byref(power)) == 0
        self.nvml.nvmlDeviceGetClockInfo(self.h, 1, ctypes.byref(clock))    # graphics clock
        self.nvml.nvmlDeviceGetTemperature(self.h, 0, ctypes.byref(temp))   # GPU temperature
        return {"util": util.gpu, "used": mem.used >> 20, "free": mem.free >> 20, "total": mem.total >> 20,
                "power": power.value / 1000.0 if ok else float("nan"),
                "clock": clock.value, "temp": temp.value}


class Cpu:
    def __init__(self):
        self.prev = self._times()

    @staticmethod
    def _times():
        idle, kernel, user = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        f = lambda t: (t.dwHighDateTime << 32) | t.dwLowDateTime
        return f(idle), f(kernel) + f(user)

    def usage(self):
        idle, total = self._times()
        di, dt = idle - self.prev[0], total - self.prev[1]
        self.prev = (idle, total)
        return 100.0 * (1 - di / dt) if dt else 0.0


def ram():
    ms = MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(ms)
    k32.GlobalMemoryStatusEx(ctypes.byref(ms))
    return ms.dwMemoryLoad, (ms.ullTotalPhys - ms.ullAvailPhys) >> 20, ms.ullTotalPhys >> 20


# ----------------------------------------------------------------- metrics line

SAFE_FUNCS = {"float": float, "int": int, "round": round, "min": min, "max": max}   # names allowed in ini expressions

class Metrics:
    """Values scraped from an HTTP endpoint: fetched by regex, derived by Python
    expressions over a sliding window of deltas, rendered by an f-string template."""

    def __init__(self, cfg):
        self.url = cfg.get("url", "").strip()
        self.window = cfg.getfloat("window", 8.0)
        self.fetch = {}
        self.derive = {}
        self.template = None
        for key, val in cfg.items():
            if key == "text":
                self.template = val
            elif key in ("url", "window"):
                continue
            elif re.search(r"\bd_\w+|\bf_\w+", val) and not val.startswith("^"):
                self.derive[key] = val
            elif val.startswith("^"):
                self.fetch[key] = re.compile(val, re.MULTILINE)
        self.history = deque()          # (time, {name: value})
        self.text = None

    def poll(self):
        if not self.url or self.template is None:
            return
        try:
            with urllib.request.urlopen(self.url, timeout=1.0) as r:
                body = r.read().decode("utf-8", "replace")
        except Exception:
            self.text = None
            self.history.clear()
            return
        now = time.time()
        vals = {}
        for name, rx in self.fetch.items():
            m = rx.search(body)
            vals[name] = float(m.group(1)) if m else 0.0
        self.history.append((now, vals))
        while len(self.history) > 2 and now - self.history[0][0] > self.window:
            self.history.popleft()
        t0, v0 = self.history[0]
        scope = {"__builtins__": {}, **SAFE_FUNCS}
        for name, v in vals.items():
            scope[f"f_{name}"] = v
            scope[f"d_{name}"] = v - v0.get(name, v)
        scope["t"] = max(now - t0, 1e-6)
        try:
            out = dict(vals)
            for name, expr in self.derive.items():
                out[name] = float(eval(expr, scope))
            self.text = eval("f" + repr(self.template), {"__builtins__": {}, **SAFE_FUNCS}, out)
        except Exception as e:
            self.text = f"metrics template error: {e}"


# ----------------------------------------------------------------- configuration

def load_ini():
    cp = configparser.ConfigParser(interpolation=None)
    if os.path.exists(INI):
        raw = open(INI, encoding="utf-8").read()
        if not raw.lstrip().startswith("["):          # legacy "x y" position file -> full ini
            parts = raw.split()
            window = f"[window]\nx = {parts[0]}\ny = {parts[1]}\n" if len(parts) >= 2 else ""
            with open(INI, "w", encoding="utf-8") as f:
                f.write(DEFAULT_INI + window)
    else:
        os.makedirs(os.path.dirname(INI), exist_ok=True)
        with open(INI, "w", encoding="utf-8") as f:
            f.write(DEFAULT_INI)
    cp.read(INI, encoding="utf-8")
    return cp


def load_pos(cp):
    try:
        x, y = cp.get("window", "x"), cp.get("window", "y")
        return int(x), int(y)
    except Exception:
        return None


def save_pos(x, y):
    cp = load_ini()
    cp["window"] = {"x": str(x), "y": str(y)}
    with open(INI, "w", encoding="utf-8") as f:
        cp.write(f)


# ----------------------------------------------------------------- the frame

def build_frame(gpu, cpu, metrics, first=False):
    g = gpu.read()
    cpu_pct = 0.0 if first else cpu.usage()
    load, used, total = ram()
    pct = 100.0 * g["used"] / g["total"]
    values = {
        "util": (f"{g['util']:3d}%", heat(scale(g["util"], 0, 100))),
        "vram": (f"{g['used']:5d}/{g['total']} MiB {pct:3.0f}%", heat(pct / 100.0)),
        "clock": (f"{g['clock']:4d} MHz", heat(scale(g["clock"], 210, 2850))),
        "power": (f"{g['power']:5.1f} W", heat(scale(g["power"], 0, 300))),
        "temp": (f"{g['temp']:3d}\N{DEGREE SIGN}C", heat(scale(g["temp"], 40, 85))),
        "cpu": (f"{cpu_pct:3.0f}%", heat(scale(cpu_pct, 0, 100))),
        "ram": (f"{used:5d}/{total} MiB {load:3d}%", heat(load / 100.0)),
    }
    series = {"util": g["util"], "vram": pct, "cpu": cpu_pct}
    return values, series, metrics.text


# ----------------------------------------------------------------- hotkey receiver

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)


class Hotkey:
    """Ctrl+Alt+O -> callback, through a message-only window with its own wndproc."""

    def __init__(self, callback):
        self.callback = callback
        self.hwnd = None
        self._proc = WNDPROC(self._wndproc)
        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                        ("hCursor", ctypes.c_void_p), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]
        k32.GetModuleHandleW.restype = wt.HMODULE
        k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
        user32.RegisterClassW.restype = wt.ATOM
        user32.CreateWindowExW.restype = wt.HWND
        user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND,
                                           wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        wc = WNDCLASS(lpfnWndProc=self._proc, lpszClassName="MiniOSDHotkey",
                      hInstance=k32.GetModuleHandleW(None))
        user32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = user32.CreateWindowExW(0, "MiniOSDHotkey", "MiniOSDHotkey", 0, 0, 0, 0, 0,
                                           ctypes.c_void_p(HWND_MESSAGE), None, wc.hInstance, None)
        self.ok = bool(user32.RegisterHotKey(self.hwnd, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_O))

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_HOTKEY and wparam == HOTKEY_ID:
            try:
                self.callback()
            except Exception:
                pass
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def close(self):
        if self.hwnd:
            user32.UnregisterHotKey(self.hwnd, HOTKEY_ID)
            user32.DestroyWindow(self.hwnd)


# ----------------------------------------------------------------- overlay window

class Spark:
    def __init__(self, canvas, x, y_mid, width, height, lo, hi):
        self.x, self.y, self.w, self.h, self.lo, self.hi = x, y_mid, width, height, lo, hi
        self.data = deque(maxlen=SPARK_PTS)
        self.item = canvas.create_line(x, y_mid, x + width, y_mid, fill=NEUTRAL, width=1)

    def push(self, v):
        self.data.append(v)

    def draw(self, canvas, colour):
        n = len(self.data)
        if n < 2:
            canvas.coords(self.item, self.x, self.y, self.x + self.w, self.y)
            return
        step = self.w / (SPARK_PTS - 1)
        x0 = self.x + self.w - step * (n - 1)
        pts = []
        for i, v in enumerate(self.data):
            f = 0.0 if v <= self.lo else 1.0 if v >= self.hi else (v - self.lo) / (self.hi - self.lo)
            pts += [x0 + i * step, self.y + self.h / 2 - f * self.h]
        canvas.coords(self.item, *pts)
        canvas.itemconfig(self.item, fill=colour)


class Overlay:
    SAMPLES = {"util": "100%", "vram": "16376/16376 MiB 100%", "clock": "2850 MHz",
               "power": "300.0 W", "temp": "100\N{DEGREE SIGN}C", "cpu": "100%",
               "ram": "32205/32205 MiB 100%"}

    def __init__(self, root, metrics):
        self.root, self.metrics = root, metrics
        self.font = tkfont.Font(root=root, font=FONT)
        self.line_h = self.font.metrics("linespace")
        self.canvas = tk.Canvas(root, bg=KEY, highlightthickness=0, bd=0, cursor="fleur")
        self.canvas.pack(fill="both", expand=True)
        self.items = {}            # name -> text item
        self.sparks = {}           # name -> Spark
        self.pad = 6
        y1, y2, y3 = self.pad, self.pad + self.line_h, self.pad + 2 * self.line_h
        x = self._row(y1, [("GPU ", None), ("util", "util"), ("spark", "util"),
                           ("vram", "vram"), ("spark", "vram"),
                           ("clock", "clock"), ("power", "power"), ("temp", "temp")])
        self.w1 = x
        x = self._row(y2, [("CPU ", None), ("cpu", "cpu"), ("spark", "cpu"),
                           ("RAM ", None), ("ram", "ram")])
        self.w2 = x
        self.items["metrics"] = self.canvas.create_text(self.pad, y3 + self.line_h / 2, anchor="w",
                                                        text="", fill=NEUTRAL, font=FONT)
        self.wm = self.pad + self.font.measure("decode 000.0 t/s  tau 0.00  acc 100%  req 0") + self.pad
        self.hide_count = 0
        self.show_job = None
        self.auto_hidden = False
        self.click_through = None
        self.hwnd = None
        self.hotkey = None
        self.width = max(self.w1, self.w2, self.wm) + self.pad

    def _row(self, y_top, cells):
        """Lay out one row; a (text, None) cell is a grey label, (name, sample) a right-aligned
        value cell sized for its widest text, ("spark", name) a sparkline. Returns the x after the row."""
        y_mid = y_top + self.line_h / 2
        x = self.pad
        for kind, arg in cells:
            if kind == "spark":
                gap = self._gap(x, y_mid)
                sp = Spark(self.canvas, x + gap, y_mid, 60, self.line_h * 0.75, 0, 100)
                self.sparks[arg] = sp
                x = sp.x + sp.w + gap
            elif arg is None:
                self.canvas.create_text(x, y_mid, anchor="w", text=kind, fill=NEUTRAL, font=FONT)
                x += self.font.measure(kind)
            else:
                w = self.font.measure(self.SAMPLES[arg])
                self.items[arg] = self.canvas.create_text(x + w, y_mid, anchor="e", text=self.SAMPLES[arg],
                                                          fill=NEUTRAL, font=FONT)
                x += w + self.font.measure("  ")
        return x

    def _gap(self, x, y_mid):
        w = self.font.measure(" ")
        self.canvas.create_text(x, y_mid, anchor="w", text=" ", fill=NEUTRAL, font=FONT)
        return w

    def attach_window(self):
        """After the root is on screen: take the real HWND, apply key colour + alpha and
        register the hotkey; call again after every withdraw/deiconify."""
        self.hwnd = user32.GetParent(self.root.winfo_id())
        self.style()
        self.set_click_through(self.click_through if self.click_through is not None else True)
        if self.hotkey is None:
            try:
                self.hotkey = Hotkey(lambda: self.root.after(0, self.show_now))
                if not self.hotkey.ok:
                    log("hotkey Ctrl+Alt+O is taken by another program")
            except Exception as e:
                log(f"hotkey registration failed: {e}")

    def style(self):
        user32.SetLayeredWindowAttributes(self.hwnd, 0x000000, int(255 * TEXT_ALPHA), LWA_COLORKEY | LWA_ALPHA)

    def set_click_through(self, on):
        if not self.hwnd:
            return
        st = get_style(self.hwnd, GWL_EXSTYLE)
        want = st | WS_EX_TRANSPARENT if on else st & ~WS_EX_TRANSPARENT
        if want != st:
            set_style(self.hwnd, GWL_EXSTYLE, want)
        self.click_through = on

    def poll_alt(self):
        if self.auto_hidden or self.show_job is not None:   # off the screen: touch nothing
            self.root.after(ALT_POLL_MS, self.poll_alt)
            return
        alt = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
        if alt == self.click_through:            # Alt down -> not click-through; Alt up -> click-through
            self.set_click_through(not alt)
        self.root.after(ALT_POLL_MS, self.poll_alt)

    def update(self, values, series, metrics_text):
        for name, (text, colour) in values.items():
            self.canvas.itemconfig(self.items[name], text=text, fill=colour)
        for name, sp in self.sparks.items():
            sp.push(series[name])
            sp.draw(self.canvas, values["vram" if name == "vram" else name][1])
        self.canvas.itemconfig(self.items["metrics"], text=metrics_text or "")
        self.resize(metrics_text is not None)

    # ---- full-screen games: a topmost layered window over a borderless game forces DWM to
    # compose every frame (no independent flip) and each 1 Hz redraw costs it another
    # composition - measured as micro-stutters in a borderless game. So the overlay hides
    # itself and idles (no NVML, no HTTP, no redraw) while a full-screen window is in front.

    @staticmethod
    def full_screen_in_front(hwnd=None):
        """True when the foreground (or the given) window is a full-screen application."""
        fg = hwnd or user32.GetForegroundWindow()
        if not fg or fg in (user32.GetDesktopWindow(), user32.GetShellWindow()):
            return False
        state = ctypes.c_int()
        if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0 and state.value == QUNS_RUNNING_D3D_FULL_SCREEN:
            return True
        if user32.IsZoomed(fg):              # a maximized window (terminal, browser) is not a game,
            return False                    # even with the taskbar hidden it covers the whole screen
        r = wt.RECT()
        if dwmapi.DwmGetWindowAttribute(fg, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:  # visible frame bounds
            if not user32.GetWindowRect(fg, ctypes.byref(r)):
                return False
        x, y, w, h = (user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))   # virtual screen
        return r.left <= x and r.top <= y and r.right >= x + w and r.bottom >= y + h

    def auto_hide_check(self):
        full = self.full_screen_in_front()
        if full and not self.auto_hidden:
            self.auto_hidden = True
            if self.show_job is None:          # not manually hidden -> take it off the screen
                self.root.withdraw()
            log("full-screen app in front: overlay hidden and idle")
        elif not full and self.auto_hidden:
            self.auto_hidden = False
            log("full-screen app gone: overlay back")
            if self.show_job is None:
                self.root.deiconify()
                self.attach_window()
        return self.auto_hidden

    def resize(self, with_metrics):
        h = self.pad * 2 + self.line_h * (3 if with_metrics else 2)
        if self.canvas.winfo_height() != h or self.canvas.winfo_width() != self.width:
            x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry(f"{self.width}x{h}+{x}+{y}")

    def hide_next(self):
        secs = HIDE_STEPS[min(self.hide_count, len(HIDE_STEPS) - 1)]
        self.hide_count += 1
        if self.show_job:
            self.root.after_cancel(self.show_job)
        self.root.withdraw()
        log(f"hidden for {secs} s (step {self.hide_count})")
        self.show_job = self.root.after(secs * 1000, self.show_after_timeout)

    def show_after_timeout(self):
        self.hide_count = 0
        self.show_now()

    def show_now(self):
        if self.show_job:
            self.root.after_cancel(self.show_job)
            self.show_job = None
        if not self.root.winfo_viewable():
            self.root.deiconify()
            self.attach_window()

    def bind_mouse(self):
        c = self.canvas
        drag = {"x": 0, "y": 0}

        def press(ev):
            drag["x"], drag["y"] = ev.x_root - self.root.winfo_x(), ev.y_root - self.root.winfo_y()

        def move(ev):
            self.root.geometry(f"+{ev.x_root - drag['x']}+{ev.y_root - drag['y']}")

        def release(ev):
            save_pos(self.root.winfo_x(), self.root.winfo_y())

        c.bind("<ButtonPress-1>", press)
        c.bind("<B1-Motion>", move)
        c.bind("<ButtonRelease-1>", release)
        c.bind("<ButtonPress-3>", lambda ev: self.hide_next())
        c.bind("<Double-ButtonPress-1>", lambda ev: self.quit())

    def quit(self):
        if self.hotkey:
            self.hotkey.close()
        self.root.destroy()


# ----------------------------------------------------------------- main

def metrics_from(cp):
    """The [metrics] section, or an empty one when it is absent (no metrics line)."""
    return Metrics(cp["metrics"] if cp.has_section("metrics") else configparser.ConfigParser()["none"])


def once():
    """One frame to stdout: values with colours and the metrics line (layout check)."""
    metrics = metrics_from(load_ini())
    gpu, cpu = Gpu(retries=1, pause=0), Cpu()
    time.sleep(0.5)
    values, series, m = build_frame(gpu, cpu, metrics, first=True)
    for name, (text, colour) in values.items():
        print(f"{name:6} {text!r:28} {colour}")
    print("metrics:", repr(m))
    metrics.poll()
    time.sleep(1.0)
    values, series, m = build_frame(gpu, cpu, metrics)
    print("metrics after 1 s:", repr(m))


def selftest():
    root = tk.Tk()
    root.withdraw()
    fams = tkfont.families()
    print("Bahnschrift available:", "Bahnschrift" in fams)
    f = tkfont.Font(root=root, font=FONT)
    print("linespace:", f.metrics("linespace"), "width of '16376/16376 MiB 100%':", f.measure("16376/16376 MiB 100%"))
    hk = Hotkey(lambda: None)
    print("hotkey Ctrl+Alt+O registered:", hk.ok)
    hk.close()
    steps = [HIDE_STEPS[min(i, len(HIDE_STEPS) - 1)] for i in range(4)]
    print("hide steps:", steps, "(1 min, 30 min, 3 h, 3 h)")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(DEFAULT_INI)
    m = Metrics(cfg["metrics"])
    body = ("# TYPE llamacpp:tokens_predicted_total counter\n"
            "llamacpp:tokens_predicted_total 12000\nllamacpp:tokens_predicted_seconds_total 100.0\n"
            "llamacpp:requests_processing 1\nllamacpp:spec_decode_num_accepted_tokens_total 900\n"
            "llamacpp:spec_decode_num_drafts_total 500\nllamacpp:spec_decode_num_draft_tokens_total 1500\n")
    m.history.append((time.time() - 8, {"busy": 1, "pred": 10000, "pred_s": 84.0, "acc": 700, "rounds": 400, "draft": 1200}))
    now = time.time()
    vals = {name: float(rx.search(body).group(1)) for name, rx in m.fetch.items()}
    m.history.append((now, vals))
    t0, v0 = m.history[0]
    scope = {"__builtins__": {}, **SAFE_FUNCS}
    for name, v in vals.items():
        scope[f"f_{name}"] = v
        scope[f"d_{name}"] = v - v0[name]
    scope["t"] = 8.0
    out = dict(vals)
    for name, expr in m.derive.items():
        out[name] = float(eval(expr, scope))
    print("metrics text:", eval("f" + repr(m.template), {"__builtins__": {}, **SAFE_FUNCS}, out))
    print("expected: tps 125.0, tau 3.00, acc 67 %, req 1")
    # click-through toggle on a real window
    root.deiconify()
    root.update()
    hwnd = user32.GetParent(root.winfo_id())
    st0 = get_style(hwnd, GWL_EXSTYLE)
    set_style(hwnd, GWL_EXSTYLE, st0 | WS_EX_TRANSPARENT)
    st1 = get_style(hwnd, GWL_EXSTYLE)
    set_style(hwnd, GWL_EXSTYLE, st1 & ~WS_EX_TRANSPARENT)
    st2 = get_style(hwnd, GWL_EXSTYLE)
    print("WS_EX_TRANSPARENT set/cleared:", bool(st1 & WS_EX_TRANSPARENT), not (st2 & WS_EX_TRANSPARENT))
    # full-screen detection on this very window: maximized -> False, small -> False,
    # borderless covering the screen -> True
    root.state("zoomed")
    root.update()
    hwnd = user32.GetParent(root.winfo_id())
    zoomed = Overlay.full_screen_in_front(hwnd)
    root.state("normal")
    root.overrideredirect(True)
    root.geometry("300x200+40+40")
    root.update()
    hwnd = user32.GetParent(root.winfo_id())      # overrideredirect re-creates the wrapper
    small = Overlay.full_screen_in_front(hwnd)
    x, y, w, h = (user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    root.geometry(f"{w}x{h}+{x}+{y}")
    root.update()
    r = wt.RECT(); user32.GetWindowRect(hwnd, ctypes.byref(r))
    full = Overlay.full_screen_in_front(hwnd)
    print("full-screen detection zoomed/small/full:", zoomed, small, full, f"(rect {r.left},{r.top},{r.right},{r.bottom} vs screen {x},{y},{w}x{h})")
    root.destroy()


def main():
    cp = load_ini()
    metrics = metrics_from(cp)
    gpu, cpu = Gpu(), Cpu()
    root = tk.Tk()
    try:
        run_window(root, gpu, cpu, metrics, cp)
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        raise


def run_window(root, gpu, cpu, metrics, cp):
    root.overrideredirect(True)
    root.withdraw()
    root.attributes("-topmost", True)
    root.attributes("-toolwindow", True)
    root.attributes("-transparentcolor", KEY)
    ov = Overlay(root, metrics)
    ov.bind_mouse()
    time.sleep(0.5)                       # the first CPU sample needs an interval
    values, series, m = build_frame(gpu, cpu, metrics, first=True)
    ov.update(values, series, m)
    root.update_idletasks()
    pos = load_pos(cp)
    sw = root.winfo_screenwidth()
    x, y = pos if pos else (sw - ov.width - MARGIN, MARGIN)
    x = max(0, min(x, sw - ov.width))      # a remembered position must stay on the screen
    h = ov.pad * 2 + ov.line_h * (3 if m else 2)
    root.geometry(f"{ov.width}x{h}+{x}+{y}")
    root.deiconify()
    ov.attach_window()

    def tick():
        try:
            if not ov.auto_hide_check():
                ov.update(*build_frame(gpu, cpu, metrics))
                metrics.poll()
        except Exception as e:
            log(f"tick error: {e}")
            ov.canvas.itemconfig(ov.items["metrics"], text=f"sensor error: {e}")
        root.after(INTERVAL_MS, tick)

    ov.poll_alt()
    root.after(INTERVAL_MS, tick)
    root.mainloop()


def run():
    for attempt in range(4):
        try:
            main()
            return
        except Exception as e:
            log(f"fatal (attempt {attempt + 1}/4): {e!r}")
            time.sleep(5)
    sys.exit(1)


if __name__ == "__main__":
    if "--once" in sys.argv:
        once()
    elif "--selftest" in sys.argv:
        selftest()
    else:
        run()
