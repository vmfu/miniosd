# MiniOSD

A tiny performance overlay for Windows with an NVIDIA GPU: GPU load, VRAM, clock, power and
temperature, CPU load and RAM, plus an optional metrics line scraped from an HTTP endpoint
(for a `llama.cpp` server: decode t/s, draft acceptance, tau). Transparent background, two or
three lines in the top-right corner, values painted on a blue-to-red scale, 60-second
sparklines. It never blocks clicks and hides itself over full-screen games.

![MiniOSD](docs/screenshot.png)

## Cost (measured on a 4070 Ti SUPER, 2560x1440)

| Resource | Cost |
|---|---|
| VRAM | +0 MiB (below the 1 MiB resolution of `nvidia-smi`) |
| CPU | 0.8 ms per second live (`--bench`: 2.3 ms/s with the lane's endpoint down), 1 redraw per second, UI thread at the lowest priority |
| RAM | ~52 MiB (Python + Tk) |
| Window | 484x44 px, 484x60 px with the metrics line |
| DWM | 0 ms CPU per second measured for the redraws on the desktop |

Sensors are read in-process: NVIDIA NVML (the `nvidia-smi` backend), `GetSystemTimes`,
`GlobalMemoryStatusEx`. Alt is tracked through raw input messages, not by polling. The metrics
endpoint is scraped by a background thread that backs off (1-2-5-10 s) while it is down, so the
UI thread never waits. No helper processes, no CUDA context, no hooks, no kernel driver.

## Requirements

- Windows 10/11, an NVIDIA GPU with a recent driver (NVML).
- Python 3.10+ with `tkinter` (the standard python.org installer includes it).

## Install

```
git clone https://github.com/vmfu/miniosd.git
cd miniosd
python install.py
```

`install.py` copies `miniosd.pyw` to `%LOCALAPPDATA%\MiniOSD` and registers a per-user
scheduled task that starts it at logon with `pythonw.exe` (no console window, no administrator
rights needed, no execution time limit, three restarts a minute apart when the process dies -
`pythonw` is used because a console host swallows the exit code and the restart would never
fire). `python install.py --status` shows the task and the running instance, `--uninstall`
removes both (the config in `%APPDATA%\MiniOSD` stays).

To run it by hand without installing: `python miniosd.pyw` (a console window comes with it).

## Use

The window is click-through at all times, so it never blocks what lies under it. Hold **Alt**
and the clicks land on the overlay (tracked through raw input, no polling):

| Action | Keys |
|---|---|
| Move (position remembered) | Alt + left drag |
| Hide: 1st time 1 min, 2nd 30 min, 3rd and later 3 h (the counter resets once it has reappeared by itself) | Alt + right click |
| Show again at once | Ctrl + Alt + O |
| Quit | Alt + double click |

Full-screen games: while a full-screen (non-maximized) window is in front the overlay hides
itself and idles completely (no NVML, no HTTP, no redraw). A layered window over a borderless
game makes DWM compose every frame instead of flipping, and that was measured as micro-stutters
in a game. It returns on its own when the game is left.

## Colour scale

Each value is painted on a continuous blue (idle / empty / cold) to red (busy / full / hot)
scale:

| Value | Blue at | Red at |
|---|---|---|
| GPU load, CPU load | 0 % | 100 % |
| VRAM fill, RAM fill | 0 % | 100 % |
| GPU clock | 210 MHz (idle) | 2850 MHz (maximum boost) |
| GPU power | 0 W | 300 W |
| GPU temperature | 40 °C | 85 °C |

A GPU clock that stays green or blue under load is a clock stuck low - the slow GPU state some
systems drop into after sleep. The thresholds are constants in `build_frame`.

## Config

`%APPDATA%\MiniOSD\miniosd.ini` is created on the first run. The `[window]` section stores the
position. The `[metrics]` section describes the HTTP line and is disabled by deleting `url`:

```ini
[metrics]
url = http://127.0.0.1:1234/metrics
# fetched values: name = regex with one capture group (a number)
pred = ^llamacpp:tokens_predicted_total(?:\{[^}]*\})?\s+([0-9.eE+-]+)
...
# derived: Python expressions; f_name = latest value, d_name = its change over `window` seconds
window = 8
tps = d_pred / d_pred_s if d_pred_s > 0 else 0.0
tau = 1.0 + d_acc / d_rounds if d_rounds > 0 else -1.0
# f-string template over the fetched and derived names
text = decode {tps:5.1f} t/s  tau {tau if tau >= 0 else float('nan'):4.2f}  acc {...}%  req {busy:.0f}
```

One GET per second to the URL while it answers; when it does not, the background thread retries
after 1, 2, 5 and then 10 s (Windows takes about a second to refuse a connection to a closed
local port - that wait used to block the UI and halve the update rate).

## Not included, on purpose

- **CPU temperature**: Windows has no user-mode API for it; the digital thermal sensor lives
  in MSRs and needs a kernel driver (HWiNFO, LibreHardwareMonitor). GPU sensors come from NVML,
  which needs none.
- **Game FPS**: the hook-free DWM frame counter (`DwmGetCompositionTimingInfo`) returns
  `DWM_E_COMPOSITIONDISABLED` on current Windows; a per-game frame rate needs ETW or an
  injection hook (PresentMon, CapFrameX, RTSS).

## Development

```
python miniosd.pyw --selftest       # font, hotkey, raw input, priority, click-through toggle, hide escalation, metrics parsing
python miniosd.pyw --once           # one frame with colours to stdout, no window
python miniosd.pyw --bench 20      # run the real overlay for 20 s: tick cadence, tick work, CPU ms/s
```

Events (hidden, full-screen app detected, fatal errors) go to `%APPDATA%\MiniOSD\miniosd.log`.

## License

MIT
