"""miniosd.pyw - a three-line performance overlay in a borderless always-on-top window with
a fully transparent background: GPU / VRAM / clock / power / temperature, CPU / RAM, and an
optional metrics line read from an HTTP endpoint (for a llama.cpp server: decode t/s, tau,
acceptance). Everything is drawn on a Canvas in the Bahnschrift font, each value in its own
right-aligned cell, with 60-second sparklines for GPU load, VRAM fill, CPU load and RAM fill.

Sensors are read in-process: NVIDIA NVML (the nvidia-smi backend), GetSystemTimes and
GlobalMemoryStatusEx; the metrics line is scraped by a low-priority background thread (one
HTTP GET per second, backing off when the endpoint is down). No helper processes, no CUDA
context, no hooks, no kernel driver; one redraw per second - the only GPU cost is DWM
compositing one small window when its content changes. The UI thread runs at the lowest
priority, so a game or a busy lane always wins the core.

Colour scale per value, blue (idle / empty / cold) -> red (busy / full / hot), continuous:
  GPU load 0 -> 100 %      VRAM fill 0 -> 100 %      GPU clock 210 -> 2850 MHz (a clock stuck
  near 1500 MHz under load is the slow GPU state)      GPU power 0 -> 300 W      GPU temp 40 -> 85 C
  CPU load 0 -> 100 %      RAM fill 0 -> 100 %
Not shown: CPU temperature (needs a kernel driver) and game FPS (needs ETW or a hook).

Control: a tray icon. Left click shows / hides the overlay, right click opens the menu
(Show, Hide 1 min / 30 min / 3 h, Move, Reset position, Quit). The overlay window itself is
click-through at all times - it never blocks what lies under it - except during "Move",
when it takes the mouse for ten seconds so it can be dragged (position remembered).
Ctrl+Alt+O shows it again at once.
Full-screen games: while a full-screen (non-maximized) window is in front the overlay hides
itself and idles, because a layered window over a borderless game makes DWM compose every
frame; it returns on its own when the game is left.

Config: %APPDATA%\\MiniOSD\\miniosd.ini (window position, [metrics] url / fields / template).
Launch without a console: pythonw.exe <this file>; install.py registers it as a logon task.
  --once            one frame to stdout with colours (layout check, no window)
  --selftest        font, icon, tray window, hotkey, priority, click-through toggle, metrics
  --bench SECONDS   run the real overlay for SECONDS and print tick cadence and CPU cost
"""
__version__ = "1.2.1"

import colorsys
import configparser
import ctypes
import ctypes.wintypes as wt
import os
import re
import struct
import sys
import threading
import time
import urllib.request
from collections import deque

import tkinter as tk
import tkinter.font as tkfont

INTERVAL_MS = 1000
MARGIN = 8
MOVE_MS = 10000                      # the Move command takes the mouse for ten seconds
FONT = ("Bahnschrift", 10, "normal")
KEY = "#000000"                      # transparent colour key = no background at all
TEXT_ALPHA = 0.80                    # glyphs are 80 % opaque
NEUTRAL = "#B0B0B0"
INI = os.path.join(os.environ.get("APPDATA", "."), "MiniOSD", "miniosd.ini")
ICON = os.path.join(os.path.dirname(INI), "miniosd.ico")
LOG = os.path.join(os.path.dirname(INI), "miniosd.log")
SPARK_PTS = 60
LWA_COLORKEY, LWA_ALPHA = 0x1, 0x2
WS_EX_TRANSPARENT, GWL_EXSTYLE = 0x20, -20
WM_CLOSE, WM_HOTKEY, WM_NULL = 0x0010, 0x0312, 0x0000
WM_TRAY = 0x8001                     # WM_APP + 1: tray icon callback
WM_LBUTTONUP, WM_RBUTTONUP = 0x202, 0x205
MOD_CONTROL, MOD_ALT, MOD_NOREPEAT = 0x2, 0x1, 0x4000
VK_O = 0x4F
HOTKEY_ID = 1
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x0, 0x1, 0x2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
MF_SEPARATOR = 0x800
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x2, 0x80, 0x100
IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x10, 0x40
THREAD_PRIORITY_LOWEST = -2
# tray menu commands
CMD_SHOW, CMD_HIDE_1M, CMD_HIDE_30M, CMD_HIDE_3H, CMD_MOVE, CMD_RESET, CMD_QUIT = 1, 2, 3, 4, 5, 6, 7
MENU = ((CMD_SHOW, "Show"), (CMD_HIDE_1M, "Hide 1 min"), (CMD_HIDE_30M, "Hide 30 min"),
        (CMD_HIDE_3H, "Hide 3 h"), (0, None), (CMD_MOVE, "Move (drag within 10 s)"),
        (CMD_RESET, "Reset position"), (0, None), (CMD_QUIT, "Quit"))
TOOLTIP = "MiniOSD - left click: show / hide, right click: menu"

DEFAULT_INI = """[metrics]
# Scraped by a background thread: one GET per second while the endpoint answers,
# backing off to 2, 5 and 10 s between attempts while it does not. Delete url to disable.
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
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
shell32.SHQueryUserNotificationState.restype = ctypes.c_long
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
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
k32.GetCurrentThread.restype = wt.HANDLE
k32.SetThreadPriority.argtypes = [wt.HANDLE, ctypes.c_int]
k32.GetThreadPriority.argtypes = [wt.HANDLE]
k32.GetThreadPriority.restype = ctypes.c_int


def low_priority(low=True):
    """This thread yields to everything."""
    k32.SetThreadPriority(k32.GetCurrentThread(), THREAD_PRIORITY_LOWEST if low else 0)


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
    """Values scraped from an HTTP endpoint by a background thread: fetched by regex,
    derived by Python expressions over a sliding window of deltas, rendered by an
    f-string template. The UI thread only reads `text`."""

    BACKOFF = (1.0, 2.0, 5.0, 10.0)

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
        self.paused = False
        self.failures = 0
        self.thread = None

    def start(self):
        if self.url and self.template is not None and self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="miniosd-metrics", daemon=True)
            self.thread.start()

    def _loop(self):
        low_priority()
        while True:
            if self.paused:
                time.sleep(1.0)
                continue
            ok = self.poll()
            self.failures = 0 if ok else min(self.failures + 1, len(self.BACKOFF) - 1)
            time.sleep(1.0 if ok else self.BACKOFF[self.failures])

    def poll(self):
        """One scrape; True when the endpoint answered. Never called from the UI thread."""
        if not self.url or self.template is None:
            return False
        try:
            with urllib.request.urlopen(self.url, timeout=1.0) as r:
                body = r.read().decode("utf-8", "replace")
        except Exception:
            self.text = None
            self.history.clear()
            return False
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
        return True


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


def metrics_from(cp):
    """The [metrics] section, or an empty one when it is absent (no metrics line)."""
    return Metrics(cp["metrics"] if cp.has_section("metrics") else configparser.ConfigParser()["none"])


def load_pos(cp):
    try:
        x, y = cp.get("window", "x"), cp.get("window", "y")
        return int(x), int(y)
    except Exception:
        return None


def save_pos(x, y, forget=False):
    cp = load_ini()
    if forget:
        cp.remove_section("window")
    else:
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
    series = {"util": g["util"], "vram": pct, "cpu": cpu_pct, "ram": load}
    return values, series, metrics.text


# ----------------------------------------------------------------- tray icon: image, window, menu

def write_icon(path=ICON, sizes=(16, 32)):
    """Three bars in the overlay's colours (azure, green, red) on a transparent ground,
    written as a .ico (BGRA DIBs, bottom-up rows, zero AND mask)."""
    def dib(size):
        bw = max(2, size // 5)                      # bar width
        gap = (size - 3 * bw) // 4
        heights = (size * 2) // 5, (size * 3) // 4, size - 3
        colours = ((255, 127, 0), (0, 255, 63), (0, 0, 255))   # BGRA order of azure, green, red
        bottom = size - 3
        rows = []
        for y in range(size - 1, -1, -1):           # bottom-up
            row = bytearray()
            for x in range(size):
                b = g = r = a = 0
                for i, (h, col) in enumerate(zip(heights, colours)):
                    x0 = gap + i * (bw + gap)
                    if x0 <= x < x0 + bw and bottom - h <= y <= bottom:
                        b, g, r, a = col[0], col[1], col[2], 255
                row += bytes((b, g, r, a))
            rows.append(bytes(row))
        mask_row = ((size + 31) // 32) * 4
        header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
        return header + b"".join(rows) + b"\0" * (mask_row * size)

    images = [dib(s) for s in sizes]
    offset = 6 + 16 * len(sizes)
    out = struct.pack("<HHH", 0, 1, len(sizes))
    for i, (s, data) in enumerate(zip(sizes, images)):
        out += struct.pack("<BBBBHHII", s, s, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(out + b"".join(images))
    return path


def load_icon():
    """The tray icon: our generated .ico, else the system's generic application icon."""
    try:
        if not os.path.exists(ICON):
            write_icon()
        user32.LoadImageW.restype = wt.HICON
        user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        h = user32.LoadImageW(None, ICON, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        if h:
            return h
    except Exception as e:
        log(f"icon load failed: {e!r}")
    user32.LoadIconW.restype = wt.HICON
    user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    return user32.LoadIconW(None, ctypes.c_void_p(32512))       # IDI_APPLICATION


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", wt.WCHAR * 128),
                ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                ("uTimeoutOrVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)


class TrayWindow(threading.Thread):
    """A hidden top-level window on its own thread: hosts the tray icon (Shell_NotifyIcon)
    and the Ctrl+Alt+O hotkey, shows the tray menu, and hands every command to the UI
    thread through `root.after` - no Python ever runs inside the Tk thread's message
    dispatch (that kills the interpreter: Tk dispatches with the GIL released and the
    thread state detached, a ctypes callback there tears the state down)."""

    def __init__(self, on_command):
        super().__init__(name="miniosd-tray", daemon=True)
        self.on_command = on_command            # called in this thread with a CMD_* code
        self.hwnd = None
        self.icon = None
        self.hotkey_ok = False
        self.tray_ok = False
        self.ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)     # keep the trampoline alive
        self._nid = NOTIFYICONDATAW()

    def run(self):
        try:
            self._create()
        except Exception as e:
            log(f"tray window creation failed: {e!r}")
        finally:
            self.ready.set()
        if not self.hwnd:
            return
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), self.hwnd, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _create(self):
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
        user32.CreatePopupMenu.restype = wt.HMENU
        user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
        user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
        user32.TrackPopupMenu.restype = wt.BOOL
        user32.DestroyMenu.argtypes = [wt.HMENU]
        shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wt.BOOL
        wc = WNDCLASS(lpfnWndProc=self._proc, lpszClassName="MiniOSDTray", hInstance=k32.GetModuleHandleW(None))
        user32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = user32.CreateWindowExW(0, "MiniOSDTray", "MiniOSDTray", 0, 0, 0, 0, 0,
                                           None, None, wc.hInstance, None)
        self.hotkey_ok = bool(user32.RegisterHotKey(self.hwnd, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_O))
        self.icon = load_icon()
        self._nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self.hwnd, uID=1,
                                    uFlags=NIF_MESSAGE | NIF_ICON | NIF_TIP, uCallbackMessage=WM_TRAY,
                                    hIcon=self.icon, szTip=TOOLTIP)
        self.tray_ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid)))

    def _menu(self):
        """Popup menu at the cursor; returns the chosen command id (TPM_RETURNCMD)."""
        hmenu = user32.CreatePopupMenu()
        for cmd_id, label in MENU:
            if cmd_id == 0:
                user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            else:
                user32.AppendMenuW(hmenu, 0, cmd_id, label)
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)          # lets the menu close on an outside click
        choice = user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                                       pt.x, pt.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(hmenu)
        return choice

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_CLOSE:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            user32.DestroyWindow(hwnd)
            user32.PostQuitMessage(0)
            return 0
        if msg == WM_HOTKEY and wparam == HOTKEY_ID:
            try:
                self.on_command(CMD_SHOW)
            except Exception:
                pass
            return 0
        if msg == WM_TRAY:
            try:
                if lparam == WM_RBUTTONUP:
                    choice = self._menu()
                    if choice:
                        self.on_command(choice)
                elif lparam == WM_LBUTTONUP:
                    self.on_command(CMD_TOGGLE)
            except Exception as e:
                log(f"tray action failed: {e!r}")
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def stop(self):
        if self.hwnd and self.is_alive():
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self.join(timeout=2)


CMD_TOGGLE = 8          # tray left click: visible -> hide 1 min, hidden -> show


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
                           ("VRAM ", None), ("vram", "vram"), ("spark", "vram"),
                           ("clock", "clock"), ("power", "power"), ("temp", "temp")])
        self.w1 = x
        x = self._row(y2, [("CPU ", None), ("cpu", "cpu"), ("spark", "cpu"),
                           ("RAM ", None), ("ram", "ram"), ("spark", "ram")])
        self.w2 = x
        self.items["metrics"] = self.canvas.create_text(self.pad, y3 + self.line_h / 2, anchor="w",
                                                        text="", fill=NEUTRAL, font=FONT)
        self.wm = self.pad + self.font.measure("decode 000.0 t/s  tau 0.00  acc 100%  req 0") + self.pad
        self.show_job = None
        self.move_job = None
        self.auto_hidden = False
        self.moving = False
        self.click_through = None
        self.hwnd = None
        self.tray = None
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
        the click-through state; call again after every withdraw/deiconify."""
        self.hwnd = user32.GetParent(self.root.winfo_id())
        self.style()
        self.set_click_through(not self.moving)
        if self.tray is None:
            try:
                self.tray = TrayWindow(self._from_tray)
                self.tray.start()
                self.tray.ready.wait(timeout=5)
                if not self.tray.tray_ok:
                    log("tray icon could not be created")
                if not self.tray.hotkey_ok:
                    log("hotkey Ctrl+Alt+O is taken by another program")
            except Exception as e:
                log(f"tray window failed: {e!r}")

    def _from_tray(self, cmd):
        """Runs on the tray thread: hand the command to the UI thread."""
        self.root.after(0, self.command, cmd)

    def command(self, cmd):
        """Runs on the UI thread."""
        if cmd == CMD_SHOW:
            self.show_now()
        elif cmd in (CMD_HIDE_1M, CMD_HIDE_30M, CMD_HIDE_3H):
            self.hide_for({CMD_HIDE_1M: 60, CMD_HIDE_30M: 1800, CMD_HIDE_3H: 10800}[cmd])
        elif cmd == CMD_TOGGLE:
            self.show_now() if not self.root.winfo_viewable() or self.show_job else self.hide_for(60)
        elif cmd == CMD_MOVE:
            self.move_mode(True)
        elif cmd == CMD_RESET:
            save_pos(0, 0, forget=True)
            place(self.root, self, load_ini(), self.metrics.text is not None)
        elif cmd == CMD_QUIT:
            self.quit()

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

    def move_mode(self, on):
        """Move: the overlay takes the mouse for ten seconds so it can be dragged."""
        self.moving = on
        self.set_click_through(not on)
        if self.move_job:
            self.root.after_cancel(self.move_job)
            self.move_job = None
        log("move mode on (10 s)" if on else "move mode off")
        if on:
            self.move_job = self.root.after(MOVE_MS, self.move_mode, False)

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
            self.metrics.paused = True
            if self.show_job is None:          # not manually hidden -> take it off the screen
                self.root.withdraw()
            log("full-screen app in front: overlay hidden and idle")
        elif not full and self.auto_hidden:
            self.auto_hidden = False
            self.metrics.paused = False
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

    def hide_for(self, secs):
        if self.show_job:
            self.root.after_cancel(self.show_job)
        self.root.withdraw()
        log(f"hidden for {secs} s")
        self.show_job = self.root.after(secs * 1000, self.show_after_timeout)

    def show_after_timeout(self):
        self.show_job = None
        if not self.auto_hidden:
            self.root.deiconify()
            self.attach_window()

    def show_now(self):
        if self.show_job:
            self.root.after_cancel(self.show_job)
            self.show_job = None
        if not self.root.winfo_viewable() and not self.auto_hidden:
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

    def stop(self):
        if self.tray:
            self.tray.stop()

    def quit(self):
        self.stop()
        self.root.destroy()


# ----------------------------------------------------------------- main

def create_root():
    root = tk.Tk()
    root.overrideredirect(True)
    root.withdraw()
    root.attributes("-topmost", True)
    root.attributes("-toolwindow", True)
    root.attributes("-transparentcolor", KEY)
    return root


def place(root, ov, cp, with_metrics):
    pos = load_pos(cp)
    sw = root.winfo_screenwidth()
    x, y = pos if pos else (sw - ov.width - MARGIN, MARGIN)
    x = max(0, min(x, sw - ov.width))      # a remembered position must stay on the screen
    h = ov.pad * 2 + ov.line_h * (3 if with_metrics else 2)
    root.geometry(f"{ov.width}x{h}+{x}+{y}")


def run_window(root, gpu, cpu, metrics, cp, hook=None):
    """The live overlay. `hook(tick_duration, interval)` observes every tick (bench)."""
    low_priority()
    ov = Overlay(root, metrics)
    ov.bind_mouse()
    time.sleep(0.5)                       # the first CPU sample needs an interval
    values, series, m = build_frame(gpu, cpu, metrics, first=True)
    ov.update(values, series, m)
    root.update_idletasks()
    place(root, ov, cp, m is not None)
    root.deiconify()
    ov.attach_window()
    metrics.start()
    last = [time.perf_counter()]

    def tick():
        t0 = time.perf_counter()
        try:
            if not ov.auto_hide_check():
                ov.update(*build_frame(gpu, cpu, metrics))
        except Exception as e:
            log(f"tick error: {e}")
            ov.canvas.itemconfig(ov.items["metrics"], text=f"sensor error: {e}")
        if hook:
            hook(time.perf_counter() - t0, t0 - last[0])
        last[0] = t0
        root.after(INTERVAL_MS, tick)

    root.after(INTERVAL_MS, tick)
    root.mainloop()
    ov.stop()


def main():
    cp = load_ini()
    metrics = metrics_from(cp)
    gpu, cpu = Gpu(), Cpu()
    root = create_root()
    try:
        run_window(root, gpu, cpu, metrics, cp)
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        raise


def run():
    for attempt in range(4):
        try:
            main()
            return
        except Exception as e:
            log(f"fatal (attempt {attempt + 1}/4): {e!r}")
            time.sleep(5)
    sys.exit(1)


# ----------------------------------------------------------------- tests

def once():
    """One frame to stdout: values with colours and the metrics line (layout check)."""
    metrics = metrics_from(load_ini())
    gpu, cpu = Gpu(retries=1, pause=0), Cpu()
    time.sleep(0.5)
    values, series, m = build_frame(gpu, cpu, metrics, first=True)
    for name, (text, colour) in values.items():
        print(f"{name:6} {text!r:28} {colour}")
    print("metrics:", repr(m))


def bench(seconds):
    """Run the real overlay for `seconds`, then report tick cadence and CPU cost."""
    cp = load_ini()
    metrics = metrics_from(cp)
    gpu, cpu = Gpu(retries=1, pause=0), Cpu()
    root = create_root()
    ticks, gaps = [], []
    c0, w0 = time.process_time(), time.perf_counter()

    def hook(duration, interval):
        ticks.append(duration * 1000)
        gaps.append(interval * 1000)

    root.after(int(seconds * 1000), root.quit)
    run_window(root, gpu, cpu, metrics, cp, hook=hook)
    cpu_s, wall = time.process_time() - c0, time.perf_counter() - w0
    ticks, gaps = ticks[1:], gaps[2:]          # drop the warm-up tick and the first interval
    med = lambda v: sorted(v)[len(v) // 2] if v else float("nan")
    print(f"ticks {len(ticks)} | interval median {med(gaps):.0f} ms, max {max(gaps) if gaps else 0:.0f} ms | "
          f"tick work median {med(ticks):.2f} ms, max {max(ticks) if ticks else 0:.2f} ms | "
          f"process CPU {cpu_s / wall * 1000:.2f} ms/s over {wall:.0f} s")


def selftest():
    root = tk.Tk()
    root.withdraw()
    fams = tkfont.families()
    print("Bahnschrift available:", "Bahnschrift" in fams)
    f = tkfont.Font(root=root, font=FONT)
    print("linespace:", f.metrics("linespace"), "width of '16376/16376 MiB 100%':", f.measure("16376/16376 MiB 100%"))
    path = write_icon(os.path.join(os.environ.get("TEMP", "."), "miniosd-test.ico"))
    size = os.path.getsize(path)
    hicon = load_icon()
    print("icon written:", size, "bytes (6 + 16*2 + images), loaded:", bool(hicon))
    cmds = []
    tw = TrayWindow(cmds.append)
    tw.start()
    tw.ready.wait(timeout=5)
    print("tray window:", bool(tw.hwnd), "| tray icon added:", tw.tray_ok, "| hotkey Ctrl+Alt+O registered:", tw.hotkey_ok)
    user32.PostMessageW(tw.hwnd, WM_HOTKEY, HOTKEY_ID, 0)
    user32.PostMessageW(tw.hwnd, WM_TRAY, 1, WM_LBUTTONUP)
    time.sleep(0.5)
    print("hotkey -> show, left click -> toggle:", cmds, f"(expected [{CMD_SHOW}, {CMD_TOGGLE}])")
    tw.stop()
    print("menu commands:", [c for c, _ in MENU if c], f"(expected {CMD_SHOW}..{CMD_QUIT})")
    low_priority()
    low = k32.GetThreadPriority(k32.GetCurrentThread())
    print("thread priority lowest:", low, f"(expected {THREAD_PRIORITY_LOWEST})")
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
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    full = Overlay.full_screen_in_front(hwnd)
    print("full-screen detection zoomed/small/full:", zoomed, small, full,
          f"(rect {r.left},{r.top},{r.right},{r.bottom} vs screen {x},{y},{w}x{h})")
    root.destroy()


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--once" in argv:
        once()
    elif "--bench" in argv:
        bench(float(argv[argv.index("--bench") + 1]) if len(argv) > argv.index("--bench") + 1 else 20.0)
    elif "--selftest" in argv:
        selftest()
    else:
        run()
