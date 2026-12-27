#!/usr/bin/env python3
"""SideScreen tests. Run: python3 -m unittest discover -s tests -v
Integration tests use ffmpeg's test pattern + Xvfb when available and
skip cleanly when they are not."""
import json
import os
import struct
import sys
import threading
import time
import unittest
import urllib.request
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))
import sidescreen as ss  # noqa: E402


def jpeg_size(data):
    """(w, h) from a JPEG SOF0/SOF2 marker."""
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC2):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        i += 2 + length
    return None


class TestUnits(unittest.TestCase):
    def test_jpeg_parser_chunked(self):
        f1 = b"\xff\xd8AAA\xff\x00\xff\xd9"
        f2 = b"\xff\xd8BBB\xff\xd9"
        p = ss.JpegStreamParser()
        out = []
        blob = b"junk" + f1 + f2
        for i in range(0, len(blob), 3):
            out += p.feed(blob[i:i + 3])
        self.assertEqual(out, [f1, f2])

    def test_frame_buffer_long_poll(self):
        buf = ss.FrameBuffer()
        jpeg, seq = buf.wait_after(0, timeout=0.05)
        self.assertIsNone(jpeg)
        buf.put(b"\xff\xd8x\xff\xd9")
        jpeg, seq = buf.wait_after(0, timeout=0.05)
        self.assertEqual(seq, 1)
        jpeg, seq = buf.wait_after(1, timeout=0.05)
        self.assertIsNone(jpeg)  # nothing newer

    def test_parse_xrandr(self):
        text = (
            "Screen 0: minimum 320 x 200, current 1920 x 1080\n"
            "eDP-1 connected primary 1920x1080+0+0 (normal) 344mm x 194mm\n"
            "HDMI-1 disconnected (normal)\n"
            "VIRTUAL1 disconnected (normal)\n")
        outs = ss.parse_xrandr(text)
        self.assertEqual(len(outs), 3)
        primary = ss.primary_geometry(outs)
        self.assertEqual(primary["name"], "eDP-1")
        self.assertEqual(primary["geometry"]["w"], 1920)
        disc = [o["name"] for o in outs if not o["connected"]]
        self.assertEqual(disc, ["HDMI-1", "VIRTUAL1"])

    def test_scale_filter(self):
        self.assertIn("pad=320:240", ss.scale_filter(320, 240, "fit"))
        self.assertIn("crop=320:240", ss.scale_filter(320, 240, "crop"))

    def test_session_type(self):
        self.assertEqual(ss.session_type({"XDG_SESSION_TYPE": "wayland"}),
                         "wayland")
        self.assertEqual(ss.session_type({"DISPLAY": ":0"}), "x11")
        self.assertEqual(ss.session_type({}), "unknown")

    @unittest.skipUnless(ss.which("ffmpeg"), "ffmpeg needed")
    def test_raw_fb_rgb565(self):
        raw = b"\xf8\x00" * (240 * 320)  # red in rgb565le-ish
        jpeg = ss.raw_fb_to_jpeg(raw, 240, 320, 480, 16)
        self.assertIsNotNone(jpeg)
        self.assertEqual(jpeg_size(jpeg), (480, 640))

    @unittest.skipUnless(ss.which("ffmpeg"), "ffmpeg needed")
    def test_raw_fb_rgba_stride_padding(self):
        stride = 240 * 4 + 64
        row = b"\x00\xff\x00\xff" * 240 + b"\x00" * 64
        jpeg = ss.raw_fb_to_jpeg(row * 320, 240, 320, stride, 32)
        self.assertIsNotNone(jpeg)
        self.assertEqual(jpeg_size(jpeg), (480, 640))

    def test_app_js_is_es5(self):
        with open(os.path.join(ROOT, "sidescreen/js/app.js")) as f:
            js = f.read()
        for banned in ("=>", "const ", "let ", "fetch(", "`"):
            self.assertNotIn(banned, js, "ES6 token %r in app.js" % banned)

    def test_manifest_valid(self):
        with open(os.path.join(ROOT, "sidescreen/manifest.webapp")) as f:
            m = json.load(f)
        self.assertEqual(m["name"], "SideScreen")
        for icon in m["icons"].values():
            self.assertTrue(os.path.exists(
                os.path.join(ROOT, "sidescreen", icon.lstrip("/"))))


class TestLaunchPresets(unittest.TestCase):
    def test_single_instance_flags(self):
        self.assertIn("-no-remote", ss.preset_argv("browser", "/usr/bin/firefox"))
        self.assertTrue(any(a.startswith("--user-data-dir=")
                            for a in ss.preset_argv("browser", "/usr/bin/chromium")))
        self.assertIn("--new-window", ss.preset_argv("files", "/usr/bin/nautilus"))
        self.assertIn("-geometry", ss.preset_argv("terminal", "/usr/bin/xterm"))

    def test_launch_targets_virtual_even_in_mirror_mode(self):
        # Regression: presets opened on the main monitor because launch
        # only targeted the virtual desktop in extend mode, and GNOME
        # apps forward to their running copy.
        c = ss.Controller(Args())
        c.mode = "mirror"
        v = ss.VirtualDisplay(640, 480)
        v.kind = "xvfb"
        v.display = ":9"
        c.virtual = v
        captured = {}

        class FakePopen(object):
            def __init__(self, argv, env=None, **kw):
                captured["argv"] = argv
                captured["env"] = env

        real_popen, real_which = ss.subprocess.Popen, ss.which
        ss.subprocess.Popen = FakePopen
        ss.which = lambda *names: "/usr/bin/" + names[0]
        try:
            ok, msg = c.launch("terminal")
        finally:
            ss.subprocess.Popen, ss.which = real_popen, real_which
        self.assertTrue(ok, msg)
        self.assertEqual(captured["env"]["DISPLAY"], ":9")
        self.assertEqual(captured["argv"][0], "/usr/bin/xterm")


class TestTiling(unittest.TestCase):
    def test_place_defaults_right_and_sticks(self):
        v = ss.VirtualDisplay(640, 480)
        self.assertEqual(v.place, "right")
        v.place = "below"
        self.assertEqual(v.place, "below")

    def test_edge_tiling_cmds_shape(self):
        cmds = ss.edge_tiling_cmds()
        if cmds is not None:
            self.assertEqual(cmds[0][:2], ["gsettings", "get"])
            self.assertEqual(cmds[1][:2], ["gsettings", "set"])


class TestWindowActions(unittest.TestCase):
    def test_keys_follow_placement(self):
        self.assertEqual(ss.window_action_keys("send-to-phone", "right"),
                         "shift+super+Right")
        self.assertEqual(ss.window_action_keys("send-to-phone", "below"),
                         "shift+super+Down")
        self.assertEqual(ss.window_action_keys("send-to-main", "below"),
                         "shift+super+Up")
        self.assertEqual(ss.window_action_keys("maximize"), "super+Up")
        self.assertIsNone(ss.window_action_keys("explode"))


class Args(object):
    port = 0
    mode = "mirror"
    width = 640
    height = 480
    fps = 10
    virtual = "xvfb"
    source = "test"
    pin = "4242"
    exec_cmd = None
    virtual_output = None
    no_autolaunch = True
    place = "right"
    disable_edge_tiling = False
    size = None


@unittest.skipUnless(ss.which("ffmpeg"), "ffmpeg needed")
class TestServerIntegration(unittest.TestCase):
    """Real HTTP server + test-pattern capture (+ Xvfb extend)."""

    @classmethod
    def setUpClass(cls):
        cls.controller = ss.Controller(Args())
        cls.controller.start()
        cls.server = ss.ThreadingHTTPServer(
            ("127.0.0.1", 0), ss.make_handler(cls.controller, "4242"))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.controller.shutdown()

    def get(self, path, pin=None):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path))
        if pin:
            req.add_header("X-Pin", pin)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def post(self, path, body):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait_frame(self, after=0):
        for _ in range(40):
            code, headers, body = self.get("/frame.jpg?after=%d" % after)
            if code == 200:
                return int(headers["X-Frame-Seq"]), body
            time.sleep(0.25)
        self.fail("no frame arrived")

    def test_status_and_frames(self):
        code, _, body = self.get("/status")
        self.assertEqual(code, 200)
        st = json.loads(body)
        self.assertEqual(st["mode"], "mirror")
        seq, jpeg = self.wait_frame()
        self.assertEqual(jpeg[:2], b"\xff\xd8")
        self.assertEqual(jpeg_size(jpeg), (320, 240))
        seq2, _ = self.wait_frame(after=seq)
        self.assertGreater(seq2, seq)

    def test_view_portrait(self):
        code, st = self.post("/view", {"orientation": "portrait"})
        self.assertEqual(code, 200)
        _, jpeg = self.wait_frame()
        self.assertEqual(jpeg_size(jpeg), (240, 320))
        self.post("/view", {"orientation": "landscape"})

    def test_input_degrades_without_xdotool(self):
        code, body = self.post("/input", {"type": "move", "dx": 5, "dy": 0})
        if ss.which("xdotool"):
            self.assertIn(code, (200, 409))
        else:
            self.assertEqual(code, 409)
            self.assertIn("xdotool", body["msg"])

    def test_input_rejects_bad_key(self):
        code, body = self.post("/input",
                               {"type": "key", "key": "a; rm -rf /"})
        self.assertEqual(code, 409)

    @unittest.skipUnless(ss.which("Xvfb"), "Xvfb needed")
    def test_extend_xvfb_round_trip(self):
        # Switch capture from test pattern to the real virtual desktop.
        self.controller.args.source = "auto"
        self.controller.session = "x11"
        try:
            code, st = self.post("/mode", {"mode": "extend"})
            self.assertEqual(code, 200, st)
            self.assertEqual(st["virtual"]["kind"], "xvfb")
            self.assertTrue(st["virtual"]["display"].startswith(":"))
            seq, jpeg = self.wait_frame()
            self.assertEqual(jpeg_size(jpeg), (320, 240))
            code, st = self.post("/mode", {"mode": "mirror"})
            self.assertEqual(code, 200)
        finally:
            self.controller.args.source = "test"
            self.post("/mode", {"mode": "mirror"})


if __name__ == "__main__":
    unittest.main()
