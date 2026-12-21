"""Regression tests for dual-engine YouTube WebView2 player, recorder A/V sync & low-CPU,
bookmarks live browser following + tooltip styling, and hotkey reliability.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import bookmarks_browser_bridge as bbb
import hotkeys
import screen_recorder as sr
import youtube_webview_player as ywp


class YouTubeWebViewHelpersTests(unittest.TestCase):
    def test_extract_youtube_video_id_all_formats(self):
        cases = {
            "https://www.youtube.com/watch?v=M7lc1UVf-VE": "M7lc1UVf-VE",
            "https://youtu.be/dQw4w9WgXcQ?t=42": "dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/abcdefghijk": "abcdefghijk",
            "https://www.youtube.com/live/1234567890_": "1234567890_",
            "https://music.youtube.com/watch?v=M7lc1UVf-VE&list=RD": "M7lc1UVf-VE",
            "https://www.youtube-nocookie.com/embed/M7lc1UVf-VE": "M7lc1UVf-VE",
            "https://www.bilibili.com/video/BV1xx411c7mD": None,
            "C:\\videos\\sample.mp4": None,
            "": None,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(ywp.extract_youtube_video_id(url), expected)


class BookmarksLiveBrowserTests(unittest.TestCase):
    def test_expanded_browsers_and_generic_title_suffix(self):
        self.assertIsNotNone(bbb._match_browser_info("opera.exe", "Page"))
        self.assertIsNotNone(bbb._match_browser_info("arc.exe", "Page"))
        self.assertIsNotNone(bbb._match_browser_info("360chrome.exe", "Page"))
        generic = bbb._match_browser_info("custom_portable.exe", "Docs - Google Chrome")
        self.assertIsNotNone(generic)
        self.assertEqual(generic["short"], "Chrome")
        self.assertIsNone(bbb._match_browser_info("code.exe", "Visual Studio Code"))

    def test_auto_mode_prefers_live_zorder_over_stale_cache(self):
        stale = {
            "hwnd": 100,
            "exe_path": __file__,
            "profile_dir": "Default",
            "display_badge": "Brave (Brave)",
        }
        live_chrome = {
            "hwnd": 200,
            "exe_path": __file__,
            "profile_dir": "Profile 1",
            "display_badge": "Chrome (Work)",
        }
        with (
            patch.object(bbb, "detect_active_browser_windows", return_value=[live_chrome]),
            patch.object(bbb.subprocess, "Popen") as popen,
        ):
            ok, msg = bbb.open_url_in_browser(
                "https://example.com",
                target_mode="auto",
                cached_last_active=stale,
            )
            self.assertTrue(ok)
            self.assertIn("Chrome (Work)", msg)
            popen.assert_called_once()
            args = popen.call_args.args[0]
            self.assertIn("--profile-directory=Profile 1", args)


class RecorderSyncAndCpuTests(unittest.TestCase):
    def test_cursor_highlight_roi_only_modifies_local_area(self):
        frame = np.zeros((300, 400, 3), dtype=np.uint8)
        with patch.object(sr.win32gui, "GetCursorPos", return_value=(100, 100)):
            sr.draw_cursor_highlight(frame, {"left": 0, "top": 0, "width": 400, "height": 300}, radius=20)
        # Center area should be painted, far corner must remain untouched
        self.assertGreater(int(frame[100, 100].sum()), 0)
        self.assertEqual(int(frame[290, 390].sum()), 0)

    def test_audio_resample_and_zero_drop_fifo_mixing(self):
        # Resample 44100 -> 48000 preserves duration proportionally
        src = np.ones((4410, 2), dtype=np.float32) * 0.5
        dst = sr.AudioRecorder._resample_stereo(src, 44100, 48000, np)
        self.assertEqual(dst.shape, (4800, 2))

        # Mix mismatched chunk sizes (300 vs 700) without dropping remainder
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = str(Path(tmp) / "mix.wav")
            rec = sr.AudioRecorder(0, 1, wav_path, sample_rate=48000)
            rec.mic_rate = 48000
            rec.sys_rate = 48000
            import wave
            rec.wav_file = wave.open(wav_path, "wb")
            rec.wav_file.setnchannels(2)
            rec.wav_file.setsampwidth(2)
            rec.wav_file.setframerate(48000)
            # Push 2100 samples to mic (7x300) and 2100 samples to sys (3x700)
            for _ in range(7):
                rec.q_mic.put(np.full((300, 1), 0.25, dtype=np.float32))
            for _ in range(3):
                rec.q_sys.put(np.full((700, 2), 0.25, dtype=np.float32))
            rec.is_recording = False
            rec._write_loop()
            rec.wav_file.close()
            with wave.open(wav_path, "rb") as wf:
                self.assertEqual(wf.getnframes(), 2100)

    def test_wasapi_loopback_decoder_supports_stereo_and_multichannel(self):
        import ctypes
        import wasapi_loopback as wl

        # WAVEFORMATEX / WAVEFORMATEXTENSIBLE MUST be 1-byte packed (18 & 40 bytes)
        self.assertEqual(ctypes.sizeof(wl.WAVEFORMATEX), 18)
        self.assertEqual(ctypes.sizeof(wl.WAVEFORMATEXTENSIBLE), 40)
        self.assertTrue(wl.is_wasapi_loopback_id("wasapi:default"))
        self.assertFalse(wl.is_wasapi_loopback_id(3))
        # 8-channel float32 downmix to stereo
        arr8 = np.full((16, 8), 0.25, dtype=np.float32)
        st = wl.WasapiLoopbackStream._decode_to_stereo_f32(arr8.tobytes(), 16, 8, 32, True)
        self.assertEqual(st.shape, (16, 2))
        self.assertAlmostEqual(float(st[0, 0]), 0.25, places=5)
        # 16-bit PCM mono to stereo
        arr16 = np.full((10, 1), 16384, dtype=np.int16)
        st2 = wl.WasapiLoopbackStream._decode_to_stereo_f32(arr16.tobytes(), 10, 1, 16, False)
        self.assertEqual(st2.shape, (10, 2))
        self.assertAlmostEqual(float(st2[0, 1]), 0.5, places=3)


class HotkeyAndTooltipTests(unittest.TestCase):
    def test_hotkey_filter_debounces_duplicate_wm_hotkey(self):
        called = []
        flt = hotkeys._Filter({0xD002: lambda: called.append(1)})
        # Simulate two rapid triggers within 180ms using direct timer mock
        from ctypes import wintypes, addressof
        msg = wintypes.MSG()
        msg.message = hotkeys.WM_HOTKEY
        msg.wParam = 0xD002
        with patch.object(hotkeys.QTimer, "singleShot", side_effect=lambda _ms, cb: cb()):
            handled1, _ = flt.nativeEventFilter(b"windows_generic_MSG", addressof(msg))
            handled2, _ = flt.nativeEventFilter(b"windows_dispatcher_MSG", addressof(msg))
        self.assertTrue(handled1)
        self.assertTrue(handled2)
        self.assertEqual(len(called), 1)

    def test_apply_app_palette_sets_readable_tooltip_colors(self):
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtGui import QPalette
        import theme

        app = QApplication.instance() or QApplication([])
        theme.apply_app_palette(app, "dark")
        pal = app.palette()
        bg = pal.color(QPalette.ColorRole.ToolTipBase)
        fg = pal.color(QPalette.ColorRole.ToolTipText)
        self.assertNotEqual(bg.name(), fg.name())
        self.assertIn("QToolTip", app.styleSheet())

    def test_clock_panel_gold_trio_opacity_topmost_and_edge_hide(self):
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import Qt
        import world_clock_ui as wc

        app = QApplication.instance() or QApplication([])
        state = {"world_clock": ["Asia/Shanghai"], "alarms": []}
        clock = wc.FloatingWorldClock(state)
        try:
            clock.set_bg_opacity(35, save=True, show_hud=True)
            self.assertEqual(state["clock_panel"]["bg_opacity"], 35)
            self.assertEqual(state["world_clock"], ["Asia/Shanghai"])
            self.assertIn("rgba(20, 28, 43,", clock.bg_widget.styleSheet())

            clock.set_bg_opacity(0, save=True)
            self.assertEqual(state["clock_panel"]["bg_opacity"], 0)
            self.assertIn("border: none;", clock.bg_widget.styleSheet())
            self.assertIn("0.008)", clock.bg_widget.styleSheet())
            self.assertNotIn(", 1)", clock.bg_widget.styleSheet())

            # Alt + Wheel in Qt6 Windows delivers horizontal angleDelta().x()
            from PyQt6.QtCore import QPoint
            from unittest.mock import MagicMock
            ev = MagicMock()
            ev.modifiers.return_value = Qt.KeyboardModifier.AltModifier
            ev.angleDelta.return_value = QPoint(120, 0)
            ev.pixelDelta.return_value = QPoint(0, 0)
            clock.wheelEvent(ev)
            self.assertEqual(clock._bg_opacity, 5)

            clock.set_always_on_top(False, save=True)
            self.assertFalse(bool(clock.windowFlags() & Qt.WindowType.WindowStaysOnTopHint))
            self.assertFalse(state["clock_panel"]["always_on_top"])

            clock.set_edge_auto_hide(True, save=True)
            self.assertTrue(state["clock_panel"]["edge_auto_hide"])
            clock.set_edge_auto_hide(False, save=True)
            self.assertFalse(state["clock_panel"]["edge_auto_hide"])
        finally:
            clock.close()
            clock.deleteLater()

    def test_updater_url_allowlist_and_sha256_verification(self):
        import hashlib
        import io
        from unittest.mock import MagicMock, patch
        import update_checker as uc

        self.assertTrue(uc.is_trusted_release_download_url(
            "https://github.com/100142armin-lgtm/dashizhong/releases/download/v1.0.22/Clock-Alarm-1.0.22-windows-setup.exe"
        ))
        self.assertTrue(uc.is_trusted_release_download_url(
            "https://objects.githubusercontent.com/github-production-release-asset-123/setup.exe"
        ))
        self.assertFalse(uc.is_trusted_release_download_url("http://github.com/evil/setup.exe"))
        self.assertFalse(uc.is_trusted_release_download_url("https://evil.example.com/setup.exe"))

        digest = hashlib.sha256(b"A" * 200_000).hexdigest()
        self.assertEqual(uc.parse_sha256_text(f"{digest}  Clock-Alarm-1.0.22-windows-setup.exe"), digest)
        self.assertIsNone(uc.parse_sha256_text("not-a-hash"))

        # Test UpdateDownloadWorker rejects mismatched SHA-256 and deletes downloaded file
        payload = b"A" * 200_000
        wrong_sha = ("0" * 64) + "  setup.exe\n"

        class _FakeResp(io.BytesIO):
            def __init__(self, data, url):
                super().__init__(data)
                self._url = url
                self.headers = {"Content-Length": str(len(data))}
            def geturl(self):
                return self._url
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        sha_url = "https://github.com/100142armin-lgtm/dashizhong/releases/download/v1.0.22/setup.exe.sha256"
        exe_url = "https://github.com/100142armin-lgtm/dashizhong/releases/download/v1.0.22/setup.exe"

        mock_opener = MagicMock()
        mock_opener.open.side_effect = [
            _FakeResp(wrong_sha.encode("utf-8"), sha_url),
            _FakeResp(payload, exe_url),
        ]
        failed_msgs = []
        finished_paths = []
        worker = uc.UpdateDownloadWorker(exe_url, sha_url, version="1.0.22")
        worker.download_failed.connect(failed_msgs.append)
        worker.download_finished.connect(finished_paths.append)
        with patch.object(uc, "_get_opener", return_value=mock_opener):
            worker.run()
        self.assertEqual(finished_paths, [])
        self.assertTrue(any("SHA-256" in m for m in failed_msgs))

        # Test matching SHA-256 succeeds
        mock_opener2 = MagicMock()
        mock_opener2.open.side_effect = [
            _FakeResp(f"{digest}  setup.exe\n".encode("utf-8"), sha_url),
            _FakeResp(payload, exe_url),
        ]
        failed2 = []
        finished2 = []
        worker2 = uc.UpdateDownloadWorker(exe_url, sha_url, version="1.0.22")
        worker2.download_failed.connect(failed2.append)
        worker2.download_finished.connect(finished2.append)
        with patch.object(uc, "_get_opener", return_value=mock_opener2):
            worker2.run()
        self.assertEqual(failed2, [])
        self.assertEqual(len(finished2), 1)
        self.assertTrue(Path(finished2[0]).is_file())
        Path(finished2[0]).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
