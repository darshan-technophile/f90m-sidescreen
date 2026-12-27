#!/usr/bin/env bash
# Install SideScreen's PC-side dependencies on Zorin OS (Ubuntu base).
#   ffmpeg          capture + scale + JPEG
#   xdotool         keypad mouse/key injection (X11 + Xvfb desktop)
#   xvfb, openbox   headless second desktop (extend fallback, Wayland)
#   x11-xserver-utils  xrandr + cvt (virtual output on Xorg)
#   scrot           stills fallback
#   adb             optional: mirror the phone screen back to the PC
#   xterm, x11-apps terminal/clock that open on the virtual desktop
#   dbus-x11        private session bus so GNOME apps don't forward
#                   to the main display's copy
set -euo pipefail

echo "Session type: ${XDG_SESSION_TYPE:-unknown} (DISPLAY=${DISPLAY:-none})"
if [[ "${XDG_SESSION_TYPE:-}" == "wayland" ]]; then
  echo
  echo "You are on Wayland. SideScreen still works (mirror = screenshot"
  echo "stills, extend = headless Xvfb desktop), but for a true draggable"
  echo "second monitor log out and pick 'Zorin on Xorg' at the login gear."
  echo
fi

sudo apt update
sudo apt install -y ffmpeg xdotool xvfb openbox x11-xserver-utils scrot adb xterm x11-apps dbus-x11

echo
echo "Done. Start it with:"
echo "  python3 server/sidescreen.py --mode extend"
echo "Then open the SideScreen app on the F90M and enter the address + PIN."
