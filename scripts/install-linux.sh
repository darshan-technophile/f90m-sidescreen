#!/usr/bin/env bash
# Install SideScreen's PC-side dependencies on any Linux distro.
#   ffmpeg          capture + scale + JPEG
#   xdotool         keypad mouse/key injection (X11 + Xvfb desktop)
#   Xvfb, openbox   headless second desktop (extend fallback, Wayland)
#   xrandr + cvt    virtual output on Xorg
#   scrot           stills fallback
#   adb             optional: mirror the phone screen back to the PC
#   xterm           terminal that opens on the virtual desktop
#   dbus            private session bus so single-instance apps don't
#                   forward to the main display's copy
set -euo pipefail

echo "Session type: ${XDG_SESSION_TYPE:-unknown} (DISPLAY=${DISPLAY:-none})"
if [[ "${XDG_SESSION_TYPE:-}" == "wayland" ]]; then
  echo
  echo "You are on Wayland. SideScreen still works (mirror = screenshot"
  echo "stills, extend = headless Xvfb desktop), but for a true draggable"
  echo "second monitor log in with an Xorg session (login screen menu)."
  echo
fi

if command -v apt >/dev/null 2>&1; then
  sudo apt update
  sudo apt install -y ffmpeg xdotool xvfb openbox x11-xserver-utils \
    scrot adb xterm x11-apps dbus-x11
elif command -v dnf >/dev/null 2>&1; then
  sudo dnf install -y ffmpeg xdotool xorg-x11-server-Xvfb openbox \
    xrandr scrot android-tools xterm dbus-x11
elif command -v pacman >/dev/null 2>&1; then
  sudo pacman -S --needed ffmpeg xdotool xorg-server-xvfb openbox \
    xorg-xrandr scrot android-tools xterm dbus
else
  echo "No apt/dnf/pacman found. Install these with your package manager:"
  echo "  ffmpeg xdotool Xvfb openbox xrandr scrot adb xterm dbus"
  exit 1
fi

echo
echo "Done. Start it with:"
echo "  python3 server/sidescreen.py --mode extend"
echo "Then open the SideScreen app on the F90M and enter the address + PIN."
