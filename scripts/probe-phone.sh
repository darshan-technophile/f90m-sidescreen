#!/usr/bin/env bash
# Collect what phone->PC mirroring needs to know about this F90M.
# Enable ADB first (*#*#33284#*#*), plug in USB, then run this and
# send the output back if the phone mirror does not light up.
set -u
echo "== adb devices =="; adb devices
echo "== framebuffer =="
adb shell 'ls -l /dev/graphics/fb0; cat /sys/class/graphics/fb0/virtual_size; cat /sys/class/graphics/fb0/stride; cat /sys/class/graphics/fb0/bits_per_pixel'
echo "== screencap present? =="
adb shell 'which screencap; ls /system/bin | grep -i -E "screencap|screenshot"'
echo "== fb0 readable? (byte count of a base64 dump) =="
adb shell 'cat /dev/graphics/fb0 | base64 | wc -c'
