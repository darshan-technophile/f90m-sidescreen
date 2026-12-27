#!/usr/bin/env python3
"""F90M SideScreen companion server (runs on the PC, Zorin OS / Linux).

Turns a Jio F90M (KaiOS 2.5 / GerdaOS, 240x320) into:

  * MIRROR  - the PC screen, streamed to the phone.
  * EXTEND  - a real second desktop the phone displays:
              - X11 session + a disconnected output (HDMI/DP/VIRTUAL):
                a virtual mode is forced on that output with xrandr, so
                windows can be dragged onto it like any second monitor.
              - otherwise: a headless Xvfb desktop (apps launched into it
                with DISPLAY=:9 ... or the dashboard presets). This works
                on Wayland too, but windows cannot be dragged between the
                main screen and it (separate X server).
  * PHONE MIRROR - the F90M's own screen back on the PC (USB + adb,
              experimental: probes screencap, then raw framebuffer).

Frames are JPEGs. The phone long-polls /frame.jpg?after=<seq>, so the
phone paces the stream (natural backpressure, no runaway buffering on a
512 MB keypad phone). Keypad input from the phone is injected with
xdotool (X11 / Xvfb) or ydotool (Wayland, if installed).

Stdlib only. System tools it can use, probed at runtime:
  ffmpeg (capture + scale + JPEG), xdotool (input), Xvfb + openbox
  (virtual desktop), xrandr (virtual output), scrot / ImageMagick /
  gnome-screenshot / grim (Wayland stills), adb (phone mirror).

Security: binds the LAN and streams your screen, so every frame/action
endpoint needs the PIN printed at startup (localhost is exempt for the
dashboard). Trusted home Wi-Fi only. Do not port-forward this.
"""

import argparse
import base64
import hmac
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

APP_NAME = "F90M SideScreen"
DEFAULT_PORT = 8090  # Deck uses 8080, KaiClaw companion 8765

# Phone viewport sizes (landscape is the useful one for a monitor).
VIEW_SIZES = {"landscape": (320, 240), "portrait": (240, 320)}
QUALITY_Q = {"low": 12, "med": 7, "high": 4}  # ffmpeg -q:v (lower = better)
LAUNCH_PRESETS = {
    # xterm first: gnome-terminal/nautilus/firefox are single-instance and
    # forward to the copy already running on the main display, ignoring
    # DISPLAY. A private D-Bus session (below) + per-app flags fix the
    # others, but xterm never has the problem.
    "terminal": ["xterm", "gnome-terminal", "xfce4-terminal", "konsole"],
    "files": ["nautilus", "thunar", "dolphin", "pcmanfm"],
    "browser": ["firefox", "chromium", "chromium-browser", "google-chrome"],
    "monitor": ["gnome-system-monitor", "htop"],
    "clock": ["xclock"],
}
KEY_ALLOW = re.compile(r"^[A-Za-z0-9_+\-]{1,32}$")


def preset_argv(app, exe):
    """Command line for a launch preset, with the flags that stop
    single-instance apps forwarding to the main display's copy."""
    name = os.path.basename(exe)
    if name == "xterm":
        return [exe, "-fa", "Monospace", "-fs", "13", "-geometry", "64x22",
                "-bg", "#0d1b26", "-fg", "#b9ffd9"]
    if name == "firefox":
        return [exe, "-no-remote", "-P", "sidescreen"]
    if name.startswith("chromium") or name == "google-chrome":
        return [exe, "--user-data-dir=/tmp/sidescreen-chrome",
                "--no-first-run"]
    if name == "nautilus":
        return [exe, "--new-window"]
    if name == "htop":
        term = which("xterm", "gnome-terminal")
        if term and os.path.basename(term) == "xterm":
            return preset_argv("terminal", term) + ["-e", exe]
        if term:
            return [term, "--", exe]
        return [exe]
    return [exe]


def log(msg):
    print("[sidescreen] %s" % msg, flush=True)


def which(*names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def run_quiet(cmd, timeout=5, env=None):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), \
            p.stderr.decode("utf-8", "replace")
    except Exception as e:  # missing binary, timeout, ...
        return 1, "", str(e)


# --------------------------------------------------------------------------
# Frame buffer: latest JPEG + sequence, long-poll friendly
# --------------------------------------------------------------------------

class FrameBuffer(object):
    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = None
        self.seq = 0
        self.ts = 0.0
        self.error = None

    def put(self, jpeg):
        with self.cond:
            self.jpeg = jpeg
            self.seq += 1
            self.ts = time.time()
            self.error = None
            self.cond.notify_all()

    def set_error(self, msg):
        with self.cond:
            self.error = msg
            self.cond.notify_all()

    def clear(self):
        """Drop the current frame (source restarting: mode/view change)
        so clients never receive a stale-orientation frame. Seq keeps
        counting up so long-polls stay consistent."""
        with self.cond:
            self.jpeg = None
            self.error = None
            self.cond.notify_all()

    def wait_after(self, after, timeout=0.9):
        """Return (jpeg, seq) newer than `after`, or (None, seq) on timeout."""
        deadline = time.time() + timeout
        with self.cond:
            while True:
                if self.jpeg is not None and (self.seq > after or after == 0):
                    return self.jpeg, self.seq
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None, self.seq
                self.cond.wait(remaining)

    def snapshot(self):
        with self.cond:
            return self.jpeg, self.seq, self.ts, self.error


class JpegStreamParser(object):
    """Split an MJPEG byte stream into frames. JPEG entropy data escapes
    0xFF as 0xFF00 and restart markers are 0xFFD0-D7, so 0xFFD9 only ever
    appears as end-of-image."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, chunk):
        frames = []
        self.buf += chunk
        while True:
            start = self.buf.find(b"\xff\xd8")
            if start < 0:
                # Keep a possible split 0xFF at the tail.
                del self.buf[:max(0, len(self.buf) - 1)]
                break
            if start > 0:
                del self.buf[:start]
            end = self.buf.find(b"\xff\xd9", 2)
            if end < 0:
                break
            frames.append(bytes(self.buf[:end + 2]))
            del self.buf[:end + 2]
        return frames


# --------------------------------------------------------------------------
# Display probing
# --------------------------------------------------------------------------

def session_type(env=None):
    env = env or os.environ
    t = (env.get("XDG_SESSION_TYPE") or "").lower()
    if t in ("x11", "wayland"):
        return t
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    if env.get("DISPLAY"):
        return "x11"
    return "unknown"


def parse_xrandr(text):
    """Parse `xrandr --query` into outputs: name, connected, geometry."""
    outputs = []
    for line in text.splitlines():
        m = re.match(r"^(\S+) (connected|disconnected)( primary)?"
                     r"(?: (\d+)x(\d+)\+(\d+)\+(\d+))?", line)
        if m:
            geo = None
            if m.group(4):
                geo = {"w": int(m.group(4)), "h": int(m.group(5)),
                       "x": int(m.group(6)), "y": int(m.group(7))}
            outputs.append({"name": m.group(1),
                            "connected": m.group(2) == "connected",
                            "primary": bool(m.group(3)),
                            "geometry": geo})
    return outputs


def xrandr_outputs(display):
    if not which("xrandr"):
        return []
    env = dict(os.environ, DISPLAY=display)
    rc, out, _ = run_quiet(["xrandr", "--query"], env=env)
    return parse_xrandr(out) if rc == 0 else []


def primary_geometry(outputs):
    for o in outputs:
        if o["connected"] and o["geometry"] and o["primary"]:
            return o
    for o in outputs:
        if o["connected"] and o["geometry"]:
            return o
    return None


def free_display(start=9):
    for n in range(start, start + 20):
        if not os.path.exists("/tmp/.X11-unix/X%d" % n) and \
                not os.path.exists("/tmp/.X%d-lock" % n):
            return ":%d" % n
    return ":%d" % start


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# --------------------------------------------------------------------------
# Capture sources: each fills a FrameBuffer until stopped
# --------------------------------------------------------------------------

def scale_filter(view_w, view_h, fit):
    if fit == "crop":
        # Fill the phone screen, cropping the sides of a wide desktop.
        return ("scale=%d:%d:force_original_aspect_ratio=increase,"
                "crop=%d:%d" % (view_w, view_h, view_w, view_h))
    return ("scale=%d:%d:force_original_aspect_ratio=decrease,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black"
            % (view_w, view_h, view_w, view_h))


class FfmpegSource(object):
    """Continuous ffmpeg capture -> MJPEG pipe -> FrameBuffer."""

    def __init__(self, buf, cmd, label):
        self.buf = buf
        self.cmd = cmd
        self.label = label
        self.proc = None
        self.thread = None
        self.stopped = False

    def start(self):
        log("capture: %s" % self.label)
        log("  $ %s" % " ".join(self.cmd))
        self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()
        threading.Thread(target=self._drain_err, daemon=True).start()

    def _drain_err(self):
        try:
            for line in self.proc.stderr:
                line = line.decode("utf-8", "replace").strip()
                if line and ("error" in line.lower() or
                             "failed" in line.lower()):
                    log("ffmpeg: %s" % line)
                    self.buf.set_error(line)
        except Exception:
            pass

    def _pump(self):
        parser = JpegStreamParser()
        try:
            while not self.stopped:
                chunk = self.proc.stdout.read(65536)
                if not chunk:
                    break
                for frame in parser.feed(chunk):
                    self.buf.put(frame)
        except Exception as e:
            if not self.stopped:
                self.buf.set_error("capture ended: %s" % e)
        if not self.stopped:
            self.buf.set_error("capture process exited "
                               "(is ffmpeg installed? is the display up?)")

    def stop(self):
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.kill()


class StillSource(object):
    """Grab stills with a screenshot tool, convert with ffmpeg. Slower,
    but the only route on GNOME Wayland without a portal dance."""

    def __init__(self, buf, grab_cmd_fn, view_w, view_h, fit, quality, fps,
                 label):
        self.buf = buf
        self.grab_cmd_fn = grab_cmd_fn
        self.view_w, self.view_h, self.fit = view_w, view_h, fit
        self.quality, self.fps, self.label = quality, min(fps, 5), label
        self.stopped = False
        self.thread = None

    def start(self):
        log("capture: %s (stills, up to %d fps)" % (self.label, self.fps))
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        tmp = tempfile.mkdtemp(prefix="sidescreen-")
        png = os.path.join(tmp, "shot.png")
        interval = 1.0 / max(1, self.fps)
        while not self.stopped:
            t0 = time.time()
            try:
                cmd = self.grab_cmd_fn(png)
                rc, _, err = run_quiet(cmd, timeout=4)
                if rc == 0 and os.path.exists(png) and os.path.getsize(png):
                    jpeg = image_to_jpeg(png, self.view_w, self.view_h,
                                         self.fit, self.quality)
                    if jpeg:
                        self.buf.put(jpeg)
                    else:
                        self.buf.set_error("frame convert failed")
                else:
                    self.buf.set_error("screenshot failed: %s"
                                       % (err.strip()[:160] or cmd[0]))
            except Exception as e:
                self.buf.set_error(str(e))
            dt = interval - (time.time() - t0)
            if dt > 0:
                time.sleep(dt)
        shutil.rmtree(tmp, ignore_errors=True)

    def stop(self):
        self.stopped = True


def image_to_jpeg(path, view_w, view_h, fit, quality):
    ffmpeg = which("ffmpeg")
    if ffmpeg:
        cmd = [ffmpeg, "-v", "error", "-i", path,
               "-vf", scale_filter(view_w, view_h, fit),
               "-q:v", str(QUALITY_Q.get(quality, 7)),
               "-frames:v", "1", "-f", "mjpeg", "pipe:1"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=5)
            if p.returncode == 0 and p.stdout[:2] == b"\xff\xd8":
                return p.stdout
        except Exception:
            pass
    convert = which("convert", "magick")
    if convert:
        geo = "%dx%d%s" % (view_w, view_h, "^" if fit == "crop" else "")
        cmd = [convert, path, "-resize", geo, "-background", "black",
               "-gravity", "center", "-extent", "%dx%d" % (view_w, view_h),
               "-quality", "70", "jpg:-"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=5)
            if p.returncode == 0 and p.stdout[:2] == b"\xff\xd8":
                return p.stdout
        except Exception:
            pass
    return None


# --------------------------------------------------------------------------
# Virtual second display (EXTEND mode)
# --------------------------------------------------------------------------

class VirtualDisplay(object):
    """kind: 'xrandr' (forced output on the real X server, drag windows
    onto it), 'xvfb' (headless X server, launch apps into it), or None."""

    def __init__(self, width, height):
        self.width, self.height = width, height
        self.kind = None
        self.display = None      # X display to capture / inject into
        self.offset = (0, 0)     # capture offset within that display
        self.output = None       # xrandr output name
        self.mode_name = None
        self.procs = []
        self.note = ""
        self.dbus_env = {}
        self.dbus_pid = None
        self.place = "right"  # right | left | below
        self.primary_name = None
        self.on_geometry_changed = None
        self._watchdog_stop = threading.Event()

    def env(self):
        """Environment for apps on this desktop: DISPLAY plus a private
        D-Bus session, so single-instance GNOME apps start a fresh copy
        here instead of forwarding to the main display."""
        env = dict(os.environ, DISPLAY=self.display or ":0")
        if self.kind == "xvfb" and not self.dbus_env and which("dbus-launch"):
            rc, out, _ = run_quiet(["dbus-launch", "--sh-syntax"], env=env)
            for key in ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SESSION_BUS_PID"):
                m = re.search(key + r"='([^']+)'", out)
                if m:
                    self.dbus_env[key] = m.group(1)
            if "DBUS_SESSION_BUS_PID" in self.dbus_env:
                self.dbus_pid = int(self.dbus_env.pop(
                    "DBUS_SESSION_BUS_PID"))
        env.update(self.dbus_env)
        return env

    # -- xrandr route ------------------------------------------------------
    def _try_xrandr(self, main_display, explicit_output=None):
        if not which("xrandr"):
            self.note = "xrandr not installed"
            return False
        outputs = xrandr_outputs(main_display)
        primary = primary_geometry(outputs)
        if not primary:
            self.note = "no primary output found via xrandr"
            return False
        if explicit_output:
            # e.g. --virtual-output LVDS-1: a connected-but-physically-gone
            # panel (headless laptop bottom half) is a perfect virtual
            # monitor. Only ever used when explicitly named.
            names = [explicit_output]
        else:
            cands = [o for o in outputs if not o["connected"]]
            cands.sort(key=lambda o: (
                0 if o["name"].upper().startswith("VIRTUAL") else 1,
                o["name"]))
            names = [o["name"] for o in cands]
        if not names:
            self.note = "no disconnected output to force"
            return False
        env = dict(os.environ, DISPLAY=main_display)
        mode = "sidescreen%dx%d" % (self.width, self.height)
        modeline = None
        if which("cvt"):
            rc, txt, _ = run_quiet(["cvt", str(self.width), str(self.height),
                                    "60"], env=env)
            m = re.search(r'Modeline\s+"[^"]+"\s+(.+)', txt)
            if rc == 0 and m:
                modeline = m.group(1).split()
        if not modeline:
            self.note = "cvt not found (install x11-xserver-utils)"
            return False
        run_quiet(["xrandr", "--newmode", mode] + modeline, env=env)
        errors = []
        for out in names:
            if self._try_xrandr_output(main_display, primary, out, mode):
                return True
            errors.append("%s: %s" % (out, self.note))
        self.note = "; ".join(errors)
        run_quiet(["xrandr", "--rmmode", mode], env=env)
        return False

    def _try_xrandr_output(self, main_display, primary, out, mode):
        env = dict(os.environ, DISPLAY=main_display)
        rc, _, err = run_quiet(["xrandr", "--addmode", out, mode], env=env)
        if rc != 0:
            self.note = "addmode failed: %s" % err.strip()[:100]
            return False
        place_flag = {"right": "--right-of", "left": "--left-of",
                      "below": "--below"}.get(self.place, "--right-of")
        rc, _, err = run_quiet(
            ["xrandr", "--output", out, "--mode", mode,
             place_flag, primary["name"]], env=env)
        if rc != 0:
            self.note = "enabling failed: %s" % err.strip()[:100]
            run_quiet(["xrandr", "--output", out, "--off"], env=env)
            run_quiet(["xrandr", "--delmode", out, mode], env=env)
            return False
        # Confirm geometry actually appeared (some drivers silently refuse
        # to light a disconnected output).
        geo = None
        for o in xrandr_outputs(main_display):
            if o["name"] == out and o["geometry"]:
                geo = o["geometry"]
        if not geo:
            self.note = "would not light up"
            self._xrandr_teardown(main_display, out, mode, rmmode=False)
            return False
        self.kind = "xrandr"
        self.display = main_display
        self.output = out
        self.mode_name = mode
        self.offset = (geo["x"], geo["y"])
        self.note = "virtual output %s at +%d+%d; drag windows %s" % (
            out, geo["x"], geo["y"], self.place)
        self.primary_name = primary["name"]
        self._watchdog_stop.clear()
        threading.Thread(target=self._watchdog, daemon=True).start()
        return True

    def _watchdog(self):
        """GNOME/Mutter may reassert monitors.xml and clone, move or
        switch off a forced output, which yanks windows back to main.
        Re-apply the virtual output whenever its geometry drifts."""
        while not self._watchdog_stop.wait(4):
            if self.kind != "xrandr":
                return
            geo = None
            for o in xrandr_outputs(self.display):
                if o["name"] == self.output and o["geometry"]:
                    geo = o["geometry"]
            if geo and (geo["x"], geo["y"]) == self.offset and \
                    (geo["w"], geo["h"]) == (self.width, self.height):
                continue
            log("virtual output %s drifted (%s); re-applying"
                % (self.output, geo))
            place_flag = {"right": "--right-of", "left": "--left-of",
                          "below": "--below"}.get(self.place, "--right-of")
            env = dict(os.environ, DISPLAY=self.display)
            run_quiet(["xrandr", "--output", self.output, "--mode",
                       self.mode_name, place_flag,
                       self.primary_name or "primary"], env=env)
            for o in xrandr_outputs(self.display):
                if o["name"] == self.output and o["geometry"]:
                    new_offset = (o["geometry"]["x"], o["geometry"]["y"])
                    if new_offset != self.offset:
                        self.offset = new_offset
                        if self.on_geometry_changed:
                            self.on_geometry_changed()
                    break

    def _xrandr_teardown(self, display, out, mode, rmmode=True):
        env = dict(os.environ, DISPLAY=display)
        run_quiet(["xrandr", "--output", out, "--off"], env=env)
        run_quiet(["xrandr", "--delmode", out, mode], env=env)
        if rmmode:
            run_quiet(["xrandr", "--rmmode", mode], env=env)

    # -- Xvfb route --------------------------------------------------------
    def _try_xvfb(self):
        if not which("Xvfb"):
            self.note = "Xvfb not installed (sudo apt install xvfb)"
            return False
        disp = free_display(9)
        proc = subprocess.Popen(
            ["Xvfb", disp, "-screen", "0",
             "%dx%dx24" % (self.width, self.height), "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        for _ in range(50):
            if os.path.exists("/tmp/.X11-unix/X%s" % disp[1:]):
                break
            if proc.poll() is not None:
                self.note = "Xvfb exited immediately"
                return False
            time.sleep(0.1)
        env = dict(os.environ, DISPLAY=disp)
        # A window manager makes the desktop usable; bare X still works.
        wm = which("openbox", "fluxbox", "icewm", "mutter")
        if wm:
            args = [wm]
            if os.path.basename(wm) == "mutter":
                args += ["--x11", "--replace"]
            self.procs.append(subprocess.Popen(
                args, env=env, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL))
        if which("xsetroot"):
            run_quiet(["xsetroot", "-solid", "#123a2e"], env=env)
        self.kind = "xvfb"
        self.display = disp
        self.offset = (0, 0)
        self.note = ("headless desktop on DISPLAY=%s; launch apps with "
                     "DISPLAY=%s <app> & or the dashboard presets"
                     % (disp, disp))
        return True

    def start(self, preference, main_display, sess, explicit_output=None,
              place="right"):
        self.place = place
        if preference in ("auto", "xrandr") and sess == "x11":
            if self._try_xrandr(main_display, explicit_output):
                return True
            log("xrandr virtual output unavailable (%s); "
                "falling back to Xvfb" % self.note)
            if preference == "xrandr" or explicit_output:
                return False
        elif sess != "x11":
            self.note = ("session is %s, xrandr route needs Xorg "
                         "(login gear: 'Zorin on Xorg')" % sess)
            log("extend: %s; using Xvfb desktop" % self.note)
        return self._try_xvfb()

    def stop(self):
        self._watchdog_stop.set()
        if self.kind == "xrandr":
            self._xrandr_teardown(self.display, self.output, self.mode_name)
        for p in reversed(self.procs):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
        self.procs = []
        if self.dbus_pid:
            try:
                os.kill(self.dbus_pid, signal.SIGTERM)
            except Exception:
                pass
            self.dbus_pid = None
            self.dbus_env = {}
        self.kind = None

    def status(self):
        return {"kind": self.kind, "display": self.display,
                "output": self.output, "offset": list(self.offset),
                "size": [self.width, self.height], "note": self.note}


# --------------------------------------------------------------------------
# Input injection (phone keypad -> PC mouse / keys)
# --------------------------------------------------------------------------

class InputInjector(object):
    def __init__(self, controller):
        self.c = controller
        self.xdotool = which("xdotool")
        self.ydotool = which("ydotool")
        self.mouse = [0, 0]  # tracked for xvfb/xrandr absolute moves

    def _target(self):
        """(display, offset_x, offset_y, scale_x, scale_y) for the mode."""
        c = self.c
        if c.mode == "extend" and c.virtual and c.virtual.kind:
            return (c.virtual.display, c.virtual.offset[0],
                    c.virtual.offset[1], 1.0, 1.0)
        # Mirror: relative moves only, no mapping needed.
        return (c.main_display, 0, 0, 1.0, 1.0)

    def available(self):
        if self.c.session == "wayland" and self.c.mode == "mirror":
            return bool(self.ydotool)
        return bool(self.xdotool)

    def handle(self, evt):
        kind = evt.get("type")
        display, ox, oy, _, _ = self._target()
        env = dict(os.environ, DISPLAY=display or ":0")
        if self.c.session == "wayland" and self.c.mode == "mirror":
            return self._ydotool(kind, evt)
        if not self.xdotool:
            return False, "xdotool not installed (sudo apt install xdotool)"
        cmd = None
        if kind == "move":
            dx = max(-200, min(200, int(evt.get("dx", 0))))
            dy = max(-200, min(200, int(evt.get("dy", 0))))
            cmd = [self.xdotool, "mousemove_relative", "--",
                   str(dx), str(dy)]
        elif kind == "click":
            btn = "3" if evt.get("button") == "right" else "1"
            cmd = [self.xdotool, "click", btn]
        elif kind == "scroll":
            btn = "4" if int(evt.get("dy", 0)) < 0 else "5"
            cmd = [self.xdotool, "click", "--repeat", "3", btn]
        elif kind == "key":
            key = str(evt.get("key", ""))
            if not KEY_ALLOW.match(key):
                return False, "bad key name"
            cmd = [self.xdotool, "key", "--", key]
        elif kind == "type":
            text = str(evt.get("text", ""))[:200]
            if not text:
                return False, "empty text"
            cmd = [self.xdotool, "type", "--delay", "12", "--", text]
        else:
            return False, "unknown input type"
        rc, _, err = run_quiet(cmd, timeout=4, env=env)
        return rc == 0, err.strip()[:160]

    def _ydotool(self, kind, evt):
        if not self.ydotool:
            return False, ("Wayland input needs ydotool + ydotoold, "
                           "or use an Xorg session")
        if kind == "move":
            cmd = [self.ydotool, "mousemove", "--",
                   str(int(evt.get("dx", 0))), str(int(evt.get("dy", 0)))]
        elif kind == "click":
            cmd = [self.ydotool, "click",
                   "0xC1" if evt.get("button") == "right" else "0xC0"]
        elif kind == "type":
            cmd = [self.ydotool, "type", "--", str(evt.get("text", ""))[:200]]
        elif kind == "key":
            return False, "key events not mapped for ydotool yet"
        elif kind == "scroll":
            return False, "scroll not mapped for ydotool yet"
        else:
            return False, "unknown input type"
        rc, _, err = run_quiet(cmd, timeout=4)
        return rc == 0, err.strip()[:160]


# --------------------------------------------------------------------------
# Phone -> PC mirror over adb (experimental, hardware-verify)
# --------------------------------------------------------------------------

def raw_fb_to_jpeg(raw, width, height, stride, bpp, out_w=480, out_h=640):
    """Convert a raw framebuffer dump to JPEG via ffmpeg."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        return None
    pix = {32: "rgba", 16: "rgb565le"}.get(bpp)
    if not pix:
        return None
    row = stride or width * (bpp // 8)
    # Strip stride padding row by row if present.
    tight = width * (bpp // 8)
    if row != tight:
        rows = [raw[i * row:i * row + tight] for i in range(height)]
        raw = b"".join(rows)
    raw = raw[:tight * height]
    if len(raw) < tight * height:
        return None
    cmd = [ffmpeg, "-v", "error", "-f", "rawvideo", "-pix_fmt", pix,
           "-s", "%dx%d" % (width, height), "-i", "pipe:0",
           "-vf", "scale=%d:%d:flags=neighbor" % (out_w, out_h),
           "-q:v", "6", "-frames:v", "1", "-f", "mjpeg", "pipe:1"]
    try:
        p = subprocess.run(cmd, input=raw, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=6)
        if p.returncode == 0 and p.stdout[:2] == b"\xff\xd8":
            return p.stdout
    except Exception:
        pass
    return None


class PhoneMirror(object):
    """Poll the F90M screen over USB adb. Tries, in order:
    screencap PNG, then /dev/graphics/fb0 raw dump (base64 over adb shell
    to avoid pty newline corruption)."""

    def __init__(self):
        self.buf = FrameBuffer()
        self.running = False
        self.thread = None
        self.method = None
        self.detail = "not started"
        self.adb = which("adb")

    def _adb_shell(self, shell_cmd, timeout=8):
        return run_quiet([self.adb, "shell", shell_cmd], timeout=timeout)

    def probe(self):
        if not self.adb:
            return "adb not installed (sudo apt install adb)"
        rc, out, _ = run_quiet([self.adb, "devices"])
        devices = [l for l in out.splitlines()[1:]
                   if l.strip() and "device" in l.split()[-1:]]
        if not devices:
            return ("no adb device; enable ADB on the phone "
                    "(*#*#33284#*#*) and plug in USB")
        rc, out, _ = self._adb_shell(
            "cat /sys/class/graphics/fb0/virtual_size "
            "/sys/class/graphics/fb0/stride "
            "/sys/class/graphics/fb0/bits_per_pixel 2>/dev/null; "
            "ls -l /dev/graphics/fb0; which screencap")
        self.detail = out.strip().replace("\n", " | ")[:300]
        return None

    def _grab_once(self):
        # 1) screencap PNG (Android-style; may exist on GerdaOS builds)
        try:
            p = subprocess.run([self.adb, "exec-out", "screencap", "-p"],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=8)
            if p.stdout[:8] == b"\x89PNG\r\n\x1a\n":
                tmp = tempfile.NamedTemporaryFile(suffix=".png",
                                                  delete=False)
                tmp.write(p.stdout)
                tmp.close()
                jpeg = image_to_jpeg(tmp.name, 480, 640, "fit", "med")
                os.unlink(tmp.name)
                if jpeg:
                    self.method = "screencap"
                    return jpeg
        except Exception:
            pass
        # 2) Raw framebuffer via base64
        rc, meta, _ = self._adb_shell(
            "cat /sys/class/graphics/fb0/virtual_size; "
            "cat /sys/class/graphics/fb0/stride; "
            "cat /sys/class/graphics/fb0/bits_per_pixel")
        nums = re.findall(r"\d+", meta)
        width, height, stride, bpp = 240, 320, 0, 32
        if len(nums) >= 4:
            width = int(nums[0])
            height = min(int(nums[1]), 320)  # virtual may be double-height
            stride, bpp = int(nums[2]), int(nums[3])
        rc, out, err = self._adb_shell(
            "cat /dev/graphics/fb0 | base64", timeout=15)
        if rc != 0 or not out.strip():
            raise RuntimeError("fb0 read failed: %s" % err.strip()[:160])
        raw = base64.b64decode("".join(out.split()))
        jpeg = raw_fb_to_jpeg(raw, width, height, stride, bpp)
        if not jpeg:
            raise RuntimeError("fb0 convert failed (w=%d h=%d stride=%d "
                               "bpp=%d raw=%d bytes)"
                               % (width, height, stride, bpp, len(raw)))
        self.method = "fb0 %dx%d stride=%d bpp=%d" % (width, height,
                                                       stride, bpp)
        return jpeg

    def start(self):
        if self.running:
            return True, self.detail
        problem = self.probe()
        if problem:
            self.detail = problem
            self.buf.set_error(problem)
            return False, problem
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return True, self.detail

    def _loop(self):
        while self.running:
            t0 = time.time()
            try:
                self.buf.put(self._grab_once())
                self.detail = self.method or "ok"
            except Exception as e:
                self.buf.set_error(str(e))
                self.detail = str(e)
                time.sleep(2)
            dt = 0.5 - (time.time() - t0)  # ~2 fps is plenty for a keypad UI
            if dt > 0:
                time.sleep(dt)

    def stop(self):
        self.running = False

    def status(self):
        _, seq, ts, err = self.buf.snapshot()
        return {"running": self.running, "method": self.method,
                "detail": self.detail, "seq": seq, "error": err}


def window_action_keys(action, place="right"):
    """GNOME keybindings for moving/maximising the focused window.
    Mutter picks a window's monitor by where most of it sits, so a
    window dragged part-way onto the phone still maximises on main;
    Shift+Super+<direction> moves it wholly to the other monitor."""
    toward = {"right": "Right", "left": "Left", "below": "Down"}.get(
        place, "Right")
    away = {"Right": "Left", "Left": "Right", "Down": "Up"}[toward]
    return {
        "send-to-phone": "shift+super+" + toward,
        "send-to-main": "shift+super+" + away,
        "maximize": "super+Up",
        "restore": "super+Down",
    }.get(action)


def edge_tiling_cmds():
    """gsettings commands to read/set GNOME edge tiling, or None."""
    if not which("gsettings"):
        return None
    return (["gsettings", "get", "org.gnome.mutter", "edge-tiling"],
            ["gsettings", "set", "org.gnome.mutter", "edge-tiling"])


# --------------------------------------------------------------------------
# Controller: owns mode / view state and (re)starts capture
# --------------------------------------------------------------------------

class Controller(object):
    def __init__(self, args):
        self.args = args
        self.session = session_type()
        self.main_display = os.environ.get("DISPLAY", ":0")
        self.mode = "mirror"
        self.orientation = "landscape"
        self.fit = "fit"
        self.quality = "med"
        self.fps = args.fps
        self.buf = FrameBuffer()
        self.source = None
        self.source_label = "none"
        self.virtual = None
        self.lock = threading.Lock()
        self.input = InputInjector(self)
        self.phone = PhoneMirror()
        self.started = time.time()
        self.frame_times = []

    # -- capture plan ------------------------------------------------------
    def _ffmpeg_cmd(self, input_args, label):
        vw, vh = VIEW_SIZES[self.orientation]
        cmd = [which("ffmpeg"), "-v", "error"] + input_args + [
            # fps filter caps the rate even for unpaced sources (lavfi)
            "-vf", "fps=%d," % self.fps + scale_filter(vw, vh, self.fit),
            "-q:v", str(QUALITY_Q.get(self.quality, 7)),
            "-f", "mjpeg", "pipe:1"]
        return FfmpegSource(self.buf, cmd, label)

    def _plan_source(self):
        """Return a started-ready source for the current mode/view."""
        vw, vh = VIEW_SIZES[self.orientation]
        forced = self.args.source
        if forced == "test":
            return self._ffmpeg_cmd(
                ["-re", "-f", "lavfi", "-i",
                 "testsrc2=size=%dx%d:rate=%d" % (self.args.width,
                                                  self.args.height,
                                                  self.fps)],
                "test pattern")
        if self.mode == "extend":
            v = self.virtual
            if not v or not v.kind:
                raise RuntimeError("virtual display unavailable: %s"
                                   % (v.note if v else "not started"))
            if not which("ffmpeg"):
                raise RuntimeError("ffmpeg not installed "
                                   "(sudo apt install ffmpeg)")
            return self._ffmpeg_cmd(
                ["-f", "x11grab", "-draw_mouse", "1",
                 "-framerate", str(self.fps),
                 "-video_size", "%dx%d" % (v.width, v.height),
                 "-i", "%s+%d,%d" % (v.display, v.offset[0], v.offset[1])],
                "extend via %s (%s)" % (v.kind, v.display))
        # MIRROR
        if self.session == "x11" or forced == "ffmpeg-x11":
            if not which("ffmpeg"):
                raise RuntimeError("ffmpeg not installed "
                                   "(sudo apt install ffmpeg)")
            outputs = xrandr_outputs(self.main_display)
            primary = primary_geometry(outputs)
            if primary:
                g = primary["geometry"]
                size, off = (g["w"], g["h"]), (g["x"], g["y"])
            else:
                size, off = (1920, 1080), (0, 0)
            return self._ffmpeg_cmd(
                ["-f", "x11grab", "-draw_mouse", "1",
                 "-framerate", str(self.fps),
                 "-video_size", "%dx%d" % size,
                 "-i", "%s+%d,%d" % (self.main_display, off[0], off[1])],
                "mirror %s %dx%d" % (self.main_display, size[0], size[1]))
        # Wayland / unknown: stills ladder
        grab = None
        label = None
        if which("grim"):
            grab = lambda p: ["grim", p]
            label = "mirror via grim (wlroots)"
        elif which("gnome-screenshot"):
            grab = lambda p: ["gnome-screenshot", "-f", p]
            label = "mirror via gnome-screenshot (Wayland)"
        elif which("scrot"):
            grab = lambda p: ["scrot", "-o", p]
            label = "mirror via scrot"
        elif which("import"):
            grab = lambda p: ["import", "-window", "root", p]
            label = "mirror via ImageMagick import"
        if grab:
            return StillSource(self.buf, grab, vw, vh, self.fit,
                               self.quality, self.fps, label)
        raise RuntimeError(
            "no capture route for session '%s'. On Zorin, log in with "
            "'Zorin on Xorg' for full mirror+extend, or install "
            "gnome-screenshot for Wayland mirror stills." % self.session)

    def _restart_source(self):
        if self.source:
            self.source.stop()
            self.source = None
        self.buf.clear()
        try:
            self.source = self._plan_source()
            self.source_label = self.source.label
            self.source.start()
        except Exception as e:
            self.source_label = "error"
            self.buf.set_error(str(e))
            log("capture error: %s" % e)

    # -- public operations -------------------------------------------------
    def start(self):
        self._edge_tiling_was = None
        if getattr(self.args, "disable_edge_tiling", False):
            cmds = edge_tiling_cmds()
            if cmds:
                rc, out, _ = run_quiet(cmds[0])
                if rc == 0:
                    self._edge_tiling_was = out.strip()
                    run_quiet(cmds[1] + ["false"])
                    log("GNOME edge-tiling off while SideScreen runs "
                        "(was %s; restored on exit)"
                        % self._edge_tiling_was)
        with self.lock:
            if self.args.mode == "extend":
                self._set_mode_locked("extend")
            else:
                self._restart_source()

    def _set_mode_locked(self, mode):
        if mode == "extend":
            if not self.virtual or not self.virtual.kind:
                self.virtual = VirtualDisplay(self.args.width,
                                              self.args.height)
                self.virtual.on_geometry_changed = \
                    self._on_virtual_geometry_changed
                ok = self.virtual.start(
                    self.args.virtual, self.main_display, self.session,
                    explicit_output=getattr(self.args, "virtual_output",
                                            None),
                    place=getattr(self.args, "place", "right"))
                if not ok:
                    self.buf.set_error("extend unavailable: %s"
                                       % self.virtual.note)
                    log("extend unavailable: %s" % self.virtual.note)
                    self.mode = "mirror"
                    self._restart_source()
                    return False
                log("virtual display: %s" % self.virtual.note)
                if self.virtual.kind == "xvfb" and not getattr(
                        self.args, "no_autolaunch", False) and not getattr(
                        self, "_autolaunched", False):
                    # A bare Xvfb desktop is a blank screen; open a
                    # terminal so the phone shows a living desktop and
                    # there is somewhere to run apps from.
                    self._autolaunched = True
                    threading.Timer(0.6, self._autolaunch).start()
            self.mode = "extend"
        else:
            self.mode = "mirror"
        self._restart_source()
        return True

    def _on_virtual_geometry_changed(self):
        with self.lock:
            if self.mode == "extend":
                log("virtual geometry changed; restarting capture")
                self._restart_source()

    def window_action(self, action):
        keys = window_action_keys(
            action, self.virtual.place if self.virtual else "right")
        if not keys:
            return False, "unknown window action"
        if not which("xdotool"):
            return False, "xdotool not installed"
        if self.virtual and self.virtual.kind == "xvfb":
            if action == "maximize":
                env = self.virtual.env()
                rc, _, err = run_quiet(
                    ["xdotool", "getactivewindow", "windowmove", "0", "0",
                     "windowsize", "100%", "100%"], env=env)
                return rc == 0, err.strip()[:120] or "maximised on phone"
            return False, "window moves need the xrandr monitor route"
        env = dict(os.environ, DISPLAY=self.main_display)
        rc, _, err = run_quiet(["xdotool", "key", "--", keys], env=env)
        return rc == 0, err.strip()[:120] or keys

    def _autolaunch(self):
        ok, msg = self.launch("terminal")
        if not ok:
            ok, msg = self.launch("clock")
        log("autolaunch on virtual desktop: %s" % msg)

    def set_mode(self, mode):
        if mode not in ("mirror", "extend"):
            return False, "mode must be mirror or extend"
        with self.lock:
            ok = self._set_mode_locked(mode)
            return ok, self.status_locked()

    def set_view(self, orientation=None, fit=None, quality=None, fps=None):
        with self.lock:
            if orientation in VIEW_SIZES:
                self.orientation = orientation
            if fit in ("fit", "crop"):
                self.fit = fit
            if quality in QUALITY_Q:
                self.quality = quality
            if fps:
                self.fps = max(2, min(20, int(fps)))
            self._restart_source()
            return self.status_locked()

    def launch(self, app):
        cands = LAUNCH_PRESETS.get(app)
        if not cands:
            return False, "unknown preset"
        exe = which(*cands)
        if not exe:
            return False, "none of %s installed" % ", ".join(cands)
        argv = preset_argv(app, exe)
        # Always target the virtual desktop when one exists, whatever
        # mode the phone is currently viewing.
        if self.virtual and self.virtual.kind:
            env = self.virtual.env()
        else:
            env = dict(os.environ)
        try:
            subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return True, "launched %s on %s" % (argv[0],
                                                env.get("DISPLAY"))
        except Exception as e:
            return False, str(e)

    def status_locked(self):
        _, seq, ts, err = self.buf.snapshot()
        return {
            "app": APP_NAME, "mode": self.mode, "session": self.session,
            "source": self.source_label, "orientation": self.orientation,
            "fit": self.fit, "quality": self.quality, "fps": self.fps,
            "seq": seq, "frame_age_s": round(time.time() - ts, 2) if ts else None,
            "error": err, "input": self.input.available(),
            "virtual": self.virtual.status() if self.virtual else None,
            "hint": self._hint(),
            "phone": self.phone.status(),
            "uptime_s": int(time.time() - self.started),
        }

    def _hint(self):
        if self.mode == "extend" and self.virtual and self.virtual.kind:
            if self.virtual.kind == "xrandr":
                return "drag windows %s, onto the phone" % self.virtual.place
            return ("Xvfb desktop: windows can't drag here; launch apps "
                    "from the dashboard or DISPLAY=%s <app> &"
                    % self.virtual.display)
        if self.mode == "mirror" and self.session == "wayland":
            return "Wayland mirror = screenshot stills; Xorg is faster"
        return ""

    def status(self):
        with self.lock:
            return self.status_locked()

    def shutdown(self):
        if getattr(self, "_edge_tiling_was", None):
            cmds = edge_tiling_cmds()
            if cmds:
                run_quiet(cmds[1] + [self._edge_tiling_was])
            self._edge_tiling_was = None
        with self.lock:
            if self.source:
                self.source.stop()
            if self.virtual:
                self.virtual.stop()
            self.phone.stop()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

DASHBOARD = """<!DOCTYPE html><html><head><meta charset="utf-8">
<title>F90M SideScreen</title><style>
body{font-family:system-ui,sans-serif;background:#08111a;color:#e8f4ee;
margin:24px;max-width:860px}h1{font-size:22px}code{background:#12232f;
padding:2px 6px;border-radius:4px}button{background:#123a2e;color:#b9ffd9;
border:1px solid #42f5b3;border-radius:6px;padding:8px 14px;margin:4px;
cursor:pointer}pre{background:#0d1b26;padding:12px;border-radius:8px;
overflow:auto;font-size:12px}.row{display:flex;gap:24px;flex-wrap:wrap}
img{border:1px solid #2a4a3a;border-radius:8px;background:#000}
</style></head><body>
<h1>F90M SideScreen</h1>
<p>On the phone, open the SideScreen app and enter this PC's address
<code id="addr"></code> plus the PIN printed in the terminal.</p>
<div>
<button onclick="act('/mode',{mode:'mirror'})">Mirror PC screen</button>
<button onclick="act('/mode',{mode:'extend'})">Extend (2nd monitor)</button>
<button onclick="act('/phone/start',{})">Mirror phone here (USB/adb)</button>
<button onclick="act('/phone/stop',{})">Stop phone mirror</button>
</div>
<div>
Focused window:
<button onclick="act('/window',{action:'send-to-phone'})">Send to phone</button>
<button onclick="act('/window',{action:'maximize'})">Maximise</button>
<button onclick="act('/window',{action:'send-to-main'})">Send back to main</button>
</div>
<div>
Launch on the virtual desktop:
<button onclick="act('/launch',{app:'terminal'})">Terminal</button>
<button onclick="act('/launch',{app:'files'})">Files</button>
<button onclick="act('/launch',{app:'browser'})">Browser</button>
<button onclick="act('/launch',{app:'monitor'})">System monitor</button>
</div>
<div class="row">
<div><h3>What the phone sees</h3><img id="pc" width="320" height="240"></div>
<div><h3>Phone screen</h3><img id="ph" width="240" height="320"></div>
</div>
<pre id="status">loading...</pre>
<script>
document.getElementById('addr').textContent=location.origin;
function act(p,b){fetch(p,{method:'POST',headers:{'Content-Type':
'application/json'},body:JSON.stringify(b)}).then(refresh);}
var seq=0,pseq=0;
function pump(id,url,get,set){var x=new XMLHttpRequest();
x.open('GET',url+'?after='+get(),true);x.responseType='blob';
x.onload=function(){if(x.status==200){set(parseInt(
x.getResponseHeader('X-Frame-Seq')||get(),10));
var u=URL.createObjectURL(x.response);var img=document.getElementById(id);
var old=img.src;img.src=u;if(old.indexOf('blob:')==0)
setTimeout(function(){URL.revokeObjectURL(old);},500);pump(id,url,get,set);}
else setTimeout(function(){pump(id,url,get,set);},800);};
x.onerror=function(){setTimeout(function(){pump(id,url,get,set);},800);};
x.send();}
pump('pc','/frame.jpg',function(){return seq;},function(v){seq=v;});
pump('ph','/phone/frame.jpg',function(){return pseq;},function(v){pseq=v;});
function refresh(){fetch('/status').then(function(r){return r.json();})
.then(function(s){document.getElementById('status').textContent=
JSON.stringify(s,null,2);});}
refresh();setInterval(refresh,3000);
</script></body></html>"""


def make_handler(controller, pin):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):
            pass

        def _is_local(self):
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _authed(self, query):
            if self._is_local():
                return True
            given = self.headers.get("X-Pin") or \
                (query.get("pin") or [""])[0]
            ok = hmac.compare_digest(str(given), str(pin))
            if not ok:
                time.sleep(0.4)  # slow down PIN guessing on the LAN
            return ok

        def _send(self, code, body, ctype="application/json", extra=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # The packaged KaiOS app is cross-origin to this server
            # (app:// vs http://LAN), same as F90M Deck. PIN still gates
            # every frame/action; trusted LAN only.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers",
                             "X-Frame-Seq")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _frame(self, buf, query):
            try:
                after = int((query.get("after") or ["0"])[0])
            except ValueError:
                after = 0
            jpeg, seq = buf.wait_after(after)
            if jpeg is None:
                _, _, _, err = buf.snapshot()
                self._send(503, {"error": err or "no frame yet",
                                 "seq": seq})
                return
            self._send(200, jpeg, "image/jpeg",
                       {"X-Frame-Seq": str(seq)})

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Pin")
            self.send_header("Access-Control-Max-Age", "86400")
            if self.headers.get(
                    "Access-Control-Request-Private-Network",
                    "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network",
                                 "true")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/":
                self._send(200, DASHBOARD, "text/html; charset=utf-8")
                return
            if not self._authed(q):
                self._send(401, {"error": "bad or missing PIN"})
                return
            if u.path == "/status":
                self._send(200, controller.status())
            elif u.path == "/frame.jpg":
                self._frame(controller.buf, q)
            elif u.path == "/phone/frame.jpg":
                self._frame(controller.phone.buf, q)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if not self._authed(q):
                self._send(401, {"error": "bad or missing PIN"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                data = {}
            if u.path == "/mode":
                ok, st = controller.set_mode(data.get("mode"))
                self._send(200 if ok else 409, st)
            elif u.path == "/view":
                st = controller.set_view(data.get("orientation"),
                                         data.get("fit"),
                                         data.get("quality"),
                                         data.get("fps"))
                self._send(200, st)
            elif u.path == "/input":
                ok, msg = controller.input.handle(data)
                self._send(200 if ok else 409, {"ok": ok, "msg": msg})
            elif u.path == "/window":
                ok, msg = controller.window_action(data.get("action"))
                self._send(200 if ok else 409, {"ok": ok, "msg": msg})
            elif u.path == "/launch":
                ok, msg = controller.launch(data.get("app"))
                self._send(200 if ok else 409, {"ok": ok, "msg": msg})
            elif u.path == "/phone/start":
                ok, msg = controller.phone.start()
                self._send(200 if ok else 409, {"ok": ok, "msg": msg})
            elif u.path == "/phone/stop":
                controller.phone.stop()
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description=APP_NAME + " companion")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--mode", choices=["mirror", "extend"],
                    default="mirror")
    ap.add_argument("--width", type=int, default=640,
                    help="virtual desktop width (extend)")
    ap.add_argument("--height", type=int, default=480,
                    help="virtual desktop height (extend)")
    ap.add_argument("--fps", type=int, default=10)
    ap.add_argument("--virtual", choices=["auto", "xrandr", "xvfb"],
                    default="auto")
    ap.add_argument("--source", choices=["auto", "ffmpeg-x11", "test"],
                    default="auto", help="'test' streams a test pattern")
    ap.add_argument("--pin", default=None,
                    help="fixed PIN (default: random 4 digits per run)")
    ap.add_argument("--virtual-output", default=None,
                    help="use this exact xrandr output as the virtual "
                         "monitor, even if connected (e.g. LVDS-1 for a "
                         "headless laptop's ghost internal panel)")
    ap.add_argument("--place", choices=["right", "left", "below"],
                    default="right",
                    help="where the virtual monitor sits; 'below' avoids "
                         "GNOME side-edge tiling grabbing dragged windows")
    ap.add_argument("--disable-edge-tiling", action="store_true",
                    help="turn GNOME edge-tiling off while running "
                         "(restored on exit) so windows drag onto the "
                         "phone instead of tiling back")
    ap.add_argument("--size", default=None,
                    help="virtual desktop size WxH, e.g. 1024x768 if "
                         "windows snap back for being bigger than 640x480")
    ap.add_argument("--no-autolaunch", action="store_true",
                    help="don't open a terminal on the Xvfb desktop")
    ap.add_argument("--exec", dest="exec_cmd", default=None,
                    help="command to launch into the virtual desktop "
                         "when extend starts")
    args = ap.parse_args(argv)
    if args.size:
        m = re.match(r"^(\d+)x(\d+)$", args.size)
        if not m:
            ap.error("--size must look like 1024x768")
        args.width, args.height = int(m.group(1)), int(m.group(2))
    pin = args.pin or "%04d" % random.randint(0, 9999)

    controller = Controller(args)
    controller.start()
    if args.mode == "extend" and args.exec_cmd and \
            controller.virtual and controller.virtual.kind:
        env = dict(os.environ, DISPLAY=controller.virtual.display)
        subprocess.Popen(args.exec_cmd, shell=True, env=env,
                         start_new_session=True)

    server = ThreadingHTTPServer(("0.0.0.0", args.port),
                                 make_handler(controller, pin))
    ip = lan_ip()
    print("")
    print("  %s" % APP_NAME)
    print("  Session: %s   Mode: %s   Source: %s"
          % (controller.session, controller.mode, controller.source_label))
    print("  On the F90M SideScreen app, enter:")
    print("      Server:  http://%s:%d" % (ip, args.port))
    print("      PIN:     %s" % pin)
    print("  Dashboard on this PC: http://127.0.0.1:%d/" % args.port)
    if controller.session == "wayland":
        print("  Note: Wayland session. Mirror uses screenshot stills and")
        print("  extend uses a headless Xvfb desktop. For a true draggable")
        print("  second monitor, log in with 'Zorin on Xorg'.")
    print("  Ctrl+C to stop (virtual display is torn down cleanly).")
    print("")

    def bye(sig, frame):
        # Runs in the main thread, interrupting serve_forever, so
        # server.shutdown() here would deadlock. Tear down the virtual
        # display / capture and exit directly.
        controller.shutdown()
        os._exit(0)
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)
    try:
        server.serve_forever()
    finally:
        controller.shutdown()


if __name__ == "__main__":
    main()
