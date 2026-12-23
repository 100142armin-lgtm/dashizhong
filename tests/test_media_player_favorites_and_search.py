import os
import unittest
from unittest.mock import MagicMock

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from media_player_ui import (
    MediaPlayerWindow,
    YtDlpWorker,
    _format_yt_duration,
    _is_allowed_thumbnail_url,
    _is_youtube_playlist_url,
    _normalize_yt_search_entry,
    matches_search,
    to_simplified,
    to_traditional,
)


class TestMediaPlayerFavoritesAndSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_simplified_traditional_conversion_and_search(self):
        # 1. Direct conversion
        s = "盡本分"
        simp = to_simplified(s)
        self.assertEqual(simp, "尽本分")

        t = "教会"
        trad = to_traditional(t)
        self.assertEqual(trad, "教會")

        # 2. Search matching
        # Traditional query matching simplified text
        self.assertTrue(matches_search("盡本分", "每日尽本分合神心意"))
        # Simplified query matching traditional text
        self.assertTrue(matches_search("尽本分", "每日盡本分合神心意"))
        # Case-insensitive English matching
        self.assertTrue(matches_search("bEsT", "The Best Song Ever"))
        # Partial match
        self.assertTrue(matches_search("教會", "基督教会视频合辑"))
        # Non-matching
        self.assertFalse(matches_search("敬拜", "每日尽本分合神心意"))

    def test_favorites_toggle_and_persistence(self):
        saved_state = {
            "media": {
                "playlist": [
                    {"title": "Song 1", "url": "https://example.com/1"},
                    {"title": "Song 2", "url": "https://example.com/2"},
                ],
                "favorites": [],
            }
        }
        saved_calls = []

        def fake_save():
            saved_calls.append(True)

        win = MediaPlayerWindow(state=saved_state, save_state=fake_save)

        # Initially no favorites
        self.assertEqual(len(win.favorites), 0)
        self.assertFalse(win.is_favorite("https://example.com/1"))

        # Toggle favorite on Song 1
        win.toggle_favorite("Song 1", "https://example.com/1")
        self.assertTrue(win.is_favorite("https://example.com/1"))
        self.assertEqual(len(win.favorites), 1)
        self.assertEqual(win.favorites[0], ("Song 1", "https://example.com/1"))
        self.assertIn("https://example.com/1", win.favorite_urls)
        self.assertEqual(len(saved_state["media"]["favorites"]), 1)
        self.assertTrue(len(saved_calls) > 0)

        # Toggle favorite off
        win.toggle_favorite("Song 1", "https://example.com/1")
        self.assertFalse(win.is_favorite("https://example.com/1"))
        self.assertEqual(len(win.favorites), 0)
        self.assertEqual(len(saved_state["media"]["favorites"]), 0)

        win.close()

    def test_favorites_auto_seeding_on_upgrade(self):
        # When favorites is None (first upgrade from older version)
        # Non-update songs should be auto-seeded into favorites to prevent loss
        state = {
            "media": {
                "playlist": [
                    {"title": "My Favorite Song", "url": "https://example.com/fav"},
                    {"title": "[更新 · Channel] New Video", "url": "https://example.com/new"},
                ],
            }
        }
        win = MediaPlayerWindow(state=state)
        self.assertEqual(len(win.favorites), 1)
        self.assertEqual(win.favorites[0], ("My Favorite Song", "https://example.com/fav"))
        self.assertTrue(win.is_favorite("https://example.com/fav"))
        self.assertFalse(win.is_favorite("https://example.com/new"))
        win.close()

    def test_dual_list_playback_modes(self):
        state = {
            "media": {
                "playlist": [
                    {"title": "P1", "url": "https://example.com/p1"},
                    {"title": "P2", "url": "https://example.com/p2"},
                ],
                "favorites": [
                    {"title": "F1", "url": "https://example.com/f1"},
                    {"title": "F2", "url": "https://example.com/f2"},
                    {"title": "F3", "url": "https://example.com/f3"},
                ],
            }
        }
        win = MediaPlayerWindow(state=state)

        # Playlist tab active
        win._set_active_tab("playlist")
        current_list = win._get_active_playback_list()
        self.assertEqual(len(current_list), 2)
        self.assertEqual(current_list[0][0], "P1")

        # Favorites tab active
        win._set_active_tab("favorites")
        fav_list = win._get_active_playback_list()
        self.assertEqual(len(fav_list), 3)
        self.assertEqual(fav_list[0][0], "F1")

        # Playback navigation in favorites tab
        win.current_index = 0
        win.play_mode = "loop"
        # Mock play_index to verify next index computation
        win.play_index = MagicMock()
        win.play_next()
        win.play_index.assert_called_with(1)

        win.current_index = 2
        win.play_next()
        win.play_index.assert_called_with(0)  # looped back to 0 in favorites list of len 3

        win.close()

    def test_smart_feed_trimming_preserves_favorites(self):
        state = {
            "media": {
                "playlist_limit": 3,
                "playlist": [
                    {"title": "User Song 1", "url": "https://example.com/user1"},
                    {"title": "[更新 · Ch] Feed 1", "url": "https://example.com/feed1"},
                ],
                "favorites": [
                    {"title": "User Song 1", "url": "https://example.com/user1"},
                ],
            }
        }
        win = MediaPlayerWindow(state=state)

        # Add 3 new feed videos, pushing total count beyond limit of 3
        new_feeds = [
            {"channel_title": "Ch", "title": "Feed 2", "url": "https://example.com/feed2"},
            {"channel_title": "Ch", "title": "Feed 3", "url": "https://example.com/feed3"},
            {"channel_title": "Ch", "title": "Feed 4", "url": "https://example.com/feed4"},
        ]
        win.add_feed_videos(new_feeds)

        # Check that total items do not exceed 3, and User Song 1 (favorited) was NOT pruned
        self.assertLessEqual(len(win.playlist), 3)
        urls = [u for _, u in win.playlist]
        self.assertIn("https://example.com/user1", urls)
        self.assertIn("https://example.com/feed4", urls)
        self.assertNotIn("https://example.com/feed1", urls)  # Oldest non-favorited feed video dropped

        win.close()

    def test_audio_output_rebind(self):
        state = {"media": {}}
        win = MediaPlayerWindow(state=state)
        # Calling _rebind_audio_output directly should not raise exceptions
        win._rebind_audio_output()
        self.assertIsNotNone(win.audio_output)
        win.close()

    def test_youtube_search_entry_normalization(self):
        self.assertEqual(_format_yt_duration(0), "")
        self.assertEqual(_format_yt_duration(None), "")
        self.assertEqual(_format_yt_duration(272), "04:32")
        self.assertEqual(_format_yt_duration(3725), "1:02:05")

        good = _normalize_yt_search_entry({
            "id": "dQw4w9WgXcQ",
            "title": "Demo Video",
            "channel": "Demo Channel",
            "duration": 213,
        })
        self.assertEqual(good, {
            "title": "Demo Video",
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "channel": "Demo Channel",
            "duration": "03:33",
            "thumb_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg",
        })
        self.assertTrue(_is_allowed_thumbnail_url("https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg"))
        self.assertFalse(_is_allowed_thumbnail_url("http://127.0.0.1/evil.jpg"))
        self.assertFalse(_is_allowed_thumbnail_url("https://evil.example.com/a.jpg"))

        live = _normalize_yt_search_entry({
            "id": "abcdefghijk",
            "title": "Live Stream",
            "uploader": "News",
            "live_status": "is_live",
        })
        self.assertEqual(live["duration"], "直播")
        self.assertEqual(live["channel"], "News")

        self.assertIsNone(_normalize_yt_search_entry({"id": "abcdefghijk", "title": "[Deleted video]"}))
        self.assertIsNone(_normalize_yt_search_entry({"id": "bad", "title": "No URL", "url": "javascript:alert(1)"}))

    def test_youtube_search_tab_workflow(self):
        saved_calls = []
        state = {
            "media": {
                "playlist": [{"title": "Existing", "url": "https://example.com/e1"}],
                "favorites": [],
            }
        }
        win = MediaPlayerWindow(state=state, save_state=lambda: saved_calls.append(True))

        # Switch to search tab
        win._set_active_tab("search")
        self.assertEqual(win.active_tab, "search")
        self.assertTrue(win.tab_search_btn.isChecked())
        self.assertFalse(win.yt_search_btn.isHidden())

        # Trigger search with mocked worker
        win.yt_search_worker.search = MagicMock(return_value=7)
        win.search_input.setText("钢琴曲")
        win._run_youtube_search()
        win.yt_search_worker.search.assert_called_once_with("钢琴曲", max_results=20)
        self.assertTrue(win._yt_searching)

        # Stale request result is ignored
        win._on_yt_search_results(6, "old", [{"title": "Old", "url": "https://www.youtube.com/watch?v=11111111111"}])
        self.assertEqual(win.search_results, [])

        # Current request result populates list
        sample_results = [
            {
                "title": "Relaxing Piano",
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "channel": "Piano Hub",
                "duration": "10:05",
            },
            {
                "title": "Morning Study",
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "channel": "Study Music",
                "duration": "05:20",
            },
        ]
        win._on_yt_search_results(7, "钢琴曲", sample_results)
        self.assertFalse(win._yt_searching)
        self.assertEqual(len(win.search_results), 2)
        self.assertEqual(win.queue_list.count(), 2)
        self.assertEqual(win.queue_list.item(0).data(Qt.ItemDataRole.UserRole + 3), "Piano Hub")
        self.assertEqual(win.queue_list.item(0).data(Qt.ItemDataRole.UserRole + 8), "10:05")
        self.assertTrue(win.queue_list.item(0).data(Qt.ItemDataRole.UserRole + 4))

        # One-click add to playlist (and deduplication)
        self.assertTrue(win._add_search_item_to_playlist(0))
        self.assertFalse(win._add_search_item_to_playlist(0))
        self.assertEqual(len(win.playlist), 2)
        self.assertEqual(win.playlist[1], ("Relaxing Piano", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertTrue(win.queue_list.item(0).data(Qt.ItemDataRole.UserRole + 5))

        # Star favorite directly from search tab
        win._on_star_clicked(1)
        self.assertTrue(win.is_favorite("https://www.youtube.com/watch?v=abcdefghijk"))

        # Double-click plays from search pool
        win.play_index = MagicMock()
        win._on_queue_double_click(win.queue_list.item(1))
        self.assertEqual(win.playback_source, "search")
        win.play_index.assert_called_once_with(1)

        # Clear on search tab clears search results only, preserving playlist & favorites
        win.clear_queue()
        self.assertEqual(win.search_results, [])
        self.assertEqual(len(win.playlist), 2)
        self.assertEqual(len(win.favorites), 1)

        # Respect allow_online = False
        state["media"]["allow_online"] = False
        win.yt_search_worker.search.reset_mock()
        win._run_youtube_search("blocked query")
        win.yt_search_worker.search.assert_not_called()

        win.close()

    def test_youtube_playlist_url_detection_and_oembed_fast_path(self):
        self.assertFalse(_is_youtube_playlist_url("https://youtu.be/qKjEoyMBWLM?si=0SZKzo2K3-39FFMG"))
        self.assertFalse(_is_youtube_playlist_url("https://www.youtube.com/watch?v=qKjEoyMBWLM"))
        self.assertTrue(_is_youtube_playlist_url("https://www.youtube.com/playlist?list=PL123456"))
        self.assertTrue(_is_youtube_playlist_url("https://www.youtube.com/watch?v=qKjEoyMBWLM&list=PL123456"))

        import time
        from unittest.mock import patch

        worker = YtDlpWorker()
        events = []
        worker.item_extracted.connect(lambda t, u: events.append(("item", t, u)))
        worker.finished.connect(lambda: events.append(("finished",)))
        worker.error.connect(lambda e: events.append(("error", e)))

        with patch("media_player_ui._fetch_youtube_oembed_title", return_value="官方标题测试"):
            worker.extract(["https://youtu.be/qKjEoyMBWLM?si=0SZKzo2K3-39FFMG"], 20)
            deadline = time.time() + 5.0
            while not any(e[0] in ("finished", "error") for e in events) and time.time() < deadline:
                self.app.processEvents()
                time.sleep(0.02)

        self.assertIn(("item", "官方标题测试", "https://www.youtube.com/watch?v=qKjEoyMBWLM"), events)
        self.assertIn(("finished",), events)

    def test_close_and_reopen_recovers_thumbnail_loader_and_webview_hwnd(self):
        from unittest.mock import patch

        state = {"media": {"playlist": [], "favorites": []}}
        win = MediaPlayerWindow(state=state)
        win.show()
        self.app.processEvents()

        with patch("youtube_webview_player._com_release"):
            # Simulate active playback + stale HWND before closing
            win.is_playing_state = True
            win._active_engine = "webview"
            win.playlist = [("Demo", "https://www.youtube.com/watch?v=JYmjrWvwS9o")]
            win.current_index = 0
            win.time_label.setText("08:32 / 08:54")
            win.yt_webview._initialized = True
            win.yt_webview._page_ready = True
            win.yt_webview._ctrl_ptr = 0
            win.yt_webview._wv_ptr = 12345
            win.yt_webview._bound_hwnd = 999999999
            self.assertFalse(win.yt_webview._is_controller_hwnd_valid())

            # Close should detach controller cleanly, reset playback UI, and pause thumbnail loader
            win.close()
            self.app.processEvents()
            self.assertTrue(win.thumb_loader._closed)
            self.assertFalse(win.is_playing_state)
            self.assertEqual(win.time_label.text(), "00:00 / 00:00")
            self.assertFalse(win.yt_webview._initialized)
            self.assertFalse(win.yt_webview._page_ready)
            self.assertEqual(win.yt_webview._bound_hwnd, 0)

            # Reopen must revive ThumbnailLoader so search thumbnails load again
            win.show()
            self.app.processEvents()
            self.assertFalse(win.thumb_loader._closed)

            # Pressing Play after reopen while WebView2 is detached must reload current_index
            win.play_index = MagicMock()
            win.play()
            win.play_index.assert_called_once_with(0)

            # Calling load_video with stale HWND must detach and re-queue video cleanly
            win.yt_webview._initialized = True
            win.yt_webview._page_ready = True
            win.yt_webview._wv_ptr = 12345
            win.yt_webview._bound_hwnd = 999999999
            win.yt_webview.ensure_initialized = MagicMock(return_value=True)
            win.yt_webview.load_video("JYmjrWvwS9o", 0.0)
            self.assertEqual(win.yt_webview._pending_video, ("JYmjrWvwS9o", 0.0))
            win.yt_webview.ensure_initialized.assert_called_once()

            win.close()

    def test_recorder_audio_panel_timer_survives_close_and_reopen(self):
        from PyQt6.QtWidgets import QComboBox, QPushButton, QWidget
        from audio_monitor_ui import AudioMonitorPanel

        board = QWidget()
        board._closing = False
        board._busy_stop = False
        board.recorder = None
        board.cmb_mic = QComboBox(board)
        board.cmb_sys = QComboBox(board)
        board.btn_rec = QPushButton(board)

        panel = AudioMonitorPanel(board, sd=None)
        board.show()
        self.app.processEvents()
        self.assertTrue(panel.timer.isActive())

        # Even if shutdown() stops the timer, reopening the parent board must revive it
        panel.shutdown()
        self.assertFalse(panel.timer.isActive())
        board.hide()
        board.show()
        self.app.processEvents()
        self.assertTrue(panel.timer.isActive())

        panel.shutdown()
        board.close()


if __name__ == "__main__":
    unittest.main()
