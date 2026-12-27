# F90M SideScreen

Use a Jio F90M running **GerdaOS** (KaiOS 2.5, 240×320) as a **second
monitor** for any Linux PC, **mirror** the PC screen on the phone, or
mirror the phone's own screen back to the PC over USB.

**Hardware-verified** on a real Jio F90M (GerdaOS) + Linux PC: extend
with draggable windows, mirror, and keypad mouse control all work.

**Repo:** https://github.com/darshan-technophile/f90m-sidescreen

| Connect | Extend (2nd monitor) | Mirror |
| --- | --- | --- |
| ![Connect screen](docs/screenshots/connect.svg) | ![Extend live view](docs/screenshots/live-extend.svg) | ![Mirror live view](docs/screenshots/live-mirror.svg) |

![PC dashboard](docs/screenshots/dashboard.svg)

*Phone screenshots show real frames captured from a Linux desktop
(XFCE on an InstaBox machine running the companion server); connect
screen and phone frame are UI renders at the F90M's 240×320.*

Keywords: JioPhone, Jio F90M, KaiOS, GerdaOS, second monitor, screen
mirroring, virtual display, xrandr, Xvfb, Linux, keypad phone,
BananaHackers, GerdaPKG, OmniSD.

## Modes

| Mode | What happens |
| --- | --- |
| **EXTEND** | A second desktop appears and the phone displays it. On an Xorg session with a disconnected HDMI/DP/VIRTUAL output, a virtual mode is forced on that output with `xrandr`, so windows drag onto it like any second monitor. Otherwise (Wayland, or no spare output) a headless Xvfb desktop is created: launch apps into it with `DISPLAY=:9 <app> &` or the dashboard presets. Windows can't be dragged between screens in the Xvfb case — it's a separate X server. |
| **MIRROR** | The PC's main screen, streamed to the phone. Xorg: `ffmpeg` x11grab at up to 10 fps. Wayland: screenshot stills (grim / gnome-screenshot), slower. |
| **Phone mirror** | The F90M screen on the PC dashboard, over USB + adb (probes `screencap`, then raw `/dev/graphics/fb0`). Experimental — see Troubleshooting. |

The keypad drives the PC mouse in both live modes, so the little desktop is
actually usable, not just viewable.

## Setup

**PC (any Linux):**

```bash
bash scripts/install-linux.sh
python3 server/sidescreen.py --mode extend
```

It prints the address and a 4-digit PIN, e.g.
`http://192.168.1.50:8090` / PIN `4242`. A dashboard with mode buttons,
app launchers and both screen previews is at `http://127.0.0.1:8090/`.

> **Xorg vs Wayland:** for a true draggable second monitor, use an Xorg
> session (pick it at the login screen's session menu). On Wayland
> everything still works, but EXTEND is the Xvfb desktop and MIRROR is
> screenshot stills.

**Phone:** install `dist/f90m-sidescreen-gerdapkg.zip` with GerdaPKG /
OmniSD (same as F90M Deck), open **SideScreen**, enter the address + PIN,
pick EXTEND or MIRROR, CONNECT. Address/PIN/mode are remembered.

## Keypad controls (live view)

| Key | Action |
| --- | --- |
| D-pad / 2,4,6,8 | move mouse (hold to accelerate) |
| Enter / 5 | left click |
| SoftRight | right click |
| 1 / 3 | scroll up / down |
| 7 | fit ↔ crop (crop fills the phone screen) |
| 9 | mirror ↔ extend |
| # | rotate landscape ↔ portrait |
| 0 | type text on the PC |
| * | HUD on/off |
| SoftLeft | back to connect screen |
| VolumeUp | maximise focused window |
| VolumeDown / Call | send focused window to the phone monitor |

## How it works

- Companion server: Python 3 stdlib only (`server/sidescreen.py`), port
  8090 (Deck is 8080, KaiClaw 8765 — all three can run together).
- Capture: `ffmpeg` (x11grab) → scale to 320×240 → MJPEG. The phone
  long-polls `GET /frame.jpg?after=<seq>` with XHR blobs, so the phone
  paces the stream — no runaway buffering on a 512 MB keypad phone.
- Virtual desktop: 640×480 by default (`--width/--height`), exactly 2× the
  phone's landscape view. Try `--width 800 --height 600` for more room,
  `--width 320 --height 240` for pixel-native text.
- Input: `xdotool` on X11/Xvfb; `ydotool` for Wayland mirror if installed.
- Phone app: strict ES5, no dependencies, same GerdaPKG/OmniSD packaging
  as F90M Deck (`scripts/package.sh` rebuilds `dist/`).

## Security

This streams your screen over the LAN. Every frame/action endpoint needs
the PIN (random per run unless `--pin` is set; wrong PINs are slowed down).
Trusted home Wi-Fi only — **never port-forward port 8090**. App launching
from the dashboard is restricted to presets (terminal/files/browser/
monitor/clock), not arbitrary commands.

## Troubleshooting

- **"Cannot reach the PC"** — same Wi-Fi? Companion running? Firewall
  (`ufw`/`firewalld`) allowing 8090? Try the address from the terminal output,
  not a guessed one.
- **EXTEND fell back to Xvfb on Xorg** — no disconnected output could be
  forced (some drivers refuse). The dashboard/status `virtual.note` says
  why. The Xvfb desktop still works; launch apps with `DISPLAY=:9 …`.
- **Blank screen in EXTEND, can't drag windows in** — you're on the Xvfb
  fallback desktop (the phone HUD says `xvfb: launch from dashboard`, and
  `/status` `virtual.note` says why the xrandr route didn't take — usually
  a Wayland session, or no disconnected output the driver would light).
  Windows can't drag into Xvfb; it's a separate X server. A terminal
  auto-opens there now; launch more apps from the dashboard presets or
  `DISPLAY=:9 <app> &`. For true dragging: Xorg session, or name an output
  explicitly — a headless laptop's ghost internal panel is ideal:
  `python3 server/sidescreen.py --mode extend --virtual-output LVDS-1`
  (don't combine that with a GRUB `video=LVDS-1:d` flag, which removes
  the connector entirely).
- **Launched app opened on the main monitor** — single-instance apps
  (GNOME Terminal, Nautilus, Firefox) forward to their running copy.
  Fixed in v0.1.1 with a private D-Bus session for the virtual desktop,
  per-app flags, and xterm as the default terminal preset. Make sure
  `xterm` and `dbus-x11` are installed (`scripts/install-linux.sh`).
- **Window tiles/snaps back to the main screen** — GNOME edge-tiling
  grabs it at the edge, and/or the window is bigger than the 640×480
  phone monitor so Mutter pulls it back. Fixes, any combination:
  `gsettings set org.gnome.mutter edge-tiling false` (or start the
  server with `--disable-edge-tiling`, restored on exit), unmaximize and
  shrink the window below 640×480 before dragging, drag until the cursor
  itself is on the phone before releasing, place the virtual monitor
  below with `--place below`, or make it bigger with `--size 1024x768`
  (phone scales it down; press `7` for crop view).
- **Maximise opens on the main screen** — Mutter assigns a window to
  the monitor holding most of it, so a part-dragged window maximises on
  main. Send it wholly to the phone first: focus it, **Shift+Super+→**
  (direction follows `--place`), then **Super+↑** to maximise there.
  From the phone: VolumeDown sends the focused window to the phone,
  VolumeUp maximises it; the dashboard has the same buttons. A watchdog
  also re-applies the virtual output if Mutter's display config clones
  or switches it off underneath you.
- **Mouse doesn't move** — install `xdotool` (Xorg/Xvfb). On Wayland
  mirror, input needs `ydotool` + `ydotoold`, or use an Xorg session.
- **Phone mirror doesn't light up** — enable ADB (`*#*#33284#*#*`), plug in
  USB, run `bash scripts/probe-phone.sh` and check whether `screencap`
  exists and `/dev/graphics/fb0` is readable. This path is
  hardware-unverified; the probe output says which route your build allows.
- **Laggy / soft** — drop quality to LOW on the connect screen, or
  `--fps 6`. MED at 10 fps is roughly 1–3 Mbps on the LAN.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

19 tests: JPEG stream parsing, frame long-poll, xrandr parsing, raw
framebuffer conversion (RGB565 + RGBA with stride padding), ES5/manifest
checks, and a real server round trip (test-pattern capture, portrait
rotation, Xvfb extend mode, input degradation without xdotool).

## Status

v0.1.3. **Hardware-verified on a real Jio F90M running GerdaOS** paired
with a Linux PC — extend (draggable xrandr virtual monitor), mirror and
keypad control confirmed working. The adb phone→PC mirror remains
experimental.

MIT © 2026 Darshan
