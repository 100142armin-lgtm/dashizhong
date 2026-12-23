"""Zero-bloat Microsoft Edge WebView2 host for official YouTube IFrame Player API.

Uses the system's built-in Microsoft Edge WebView2 Runtime directly via ctypes COM
vtables (no PyQt6-WebEngine or external DLL bloat) and pairs with a local loopback
HTTP server so YouTube embeds receive a clean Referer/Origin policy without Error 153.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hmac
import http.server
import json
import os
import re
import secrets
import socketserver
import sys
import tempfile
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QWidget

# ---------------------------------------------------------------------------
# YouTube Video ID Extraction
# ---------------------------------------------------------------------------

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_video_id(url: str) -> str | None:
    """Extract an 11-character YouTube video ID from standard YouTube URLs, or None."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw.lower().startswith(("http://", "https://")):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]

    if host == "youtu.be":
        cand = parsed.path.lstrip("/").split("/")[0]
        return cand if _YT_ID_RE.match(cand) else None

    if host in ("youtube.com", "youtube-nocookie.com", "music.youtube.com"):
        qs = urllib.parse.parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            cand = qs["v"][0].strip()
            if _YT_ID_RE.match(cand):
                return cand
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            cand = parts[1].strip()
            if _YT_ID_RE.match(cand):
                return cand
    return None


# ---------------------------------------------------------------------------
# WebView2 Runtime Discovery (Zero External Dependencies)
# ---------------------------------------------------------------------------

def _parse_ver_tuple(name: str) -> tuple[int, ...]:
    nums = []
    for part in name.split("."):
        if part.isdigit():
            nums.append(int(part))
        else:
            return ()
    return tuple(nums)


def find_embedded_webview_dll() -> str | None:
    """Locate Microsoft Edge WebView2's EmbeddedBrowserWebView.dll on Windows."""
    if sys.platform != "win32":
        return None
    arch_dir = "x64" if ctypes.sizeof(ctypes.c_void_p) == 8 else "x86"
    candidates: list[tuple[tuple[int, ...], Path]] = []

    roots: list[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if not base:
            continue
        bp = Path(base)
        roots.append(bp / "Microsoft" / "EdgeWebView" / "Application")
        roots.append(bp / "Microsoft" / "Edge" / "Application")

    for root in roots:
        if not root.is_dir():
            continue
        try:
            for entry in root.iterdir():
                if not entry.is_dir():
                    continue
                ver = _parse_ver_tuple(entry.name)
                if not ver:
                    continue
                dll = entry / "EBWebView" / arch_dir / "EmbeddedBrowserWebView.dll"
                if dll.is_file():
                    candidates.append((ver, dll))
        except OSError:
            continue

    if not candidates:
        return None
    # Prefer admin-protected Program Files paths over user-writable LOCALAPPDATA,
    # then EdgeWebView over Edge, then highest version.
    local_app = (os.environ.get("LOCALAPPDATA") or "").lower()
    candidates.sort(
        key=lambda item: (
            0 if (local_app and str(item[1]).lower().startswith(local_app)) else 1,
            1 if "EdgeWebView" in str(item[1]) else 0,
            item[0],
        ),
        reverse=True,
    )
    return str(candidates[0][1])


def is_webview2_available() -> bool:
    """Return True if Edge WebView2 Runtime is installed and loadable on this Windows machine."""
    return find_embedded_webview_dll() is not None


# ---------------------------------------------------------------------------
# Minimal ctypes COM Helpers for WebView2
# ---------------------------------------------------------------------------

HRESULT = wintypes.LONG
S_OK = 0

_IID_IUNKNOWN_BYTES = bytes.fromhex("0000000000000000c000000000000046")


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


def _com_vtable_fn(obj_ptr: int, index: int, restype, *argtypes):
    p_vtbl = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    fn_addr = p_vtbl[0][index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_addref(obj_ptr: int) -> int:
    if not obj_ptr:
        return 0
    fn = _com_vtable_fn(obj_ptr, 1, ctypes.c_ulong)
    return int(fn(ctypes.c_void_p(obj_ptr)))


def _com_release(obj_ptr: int) -> int:
    if not obj_ptr:
        return 0
    fn = _com_vtable_fn(obj_ptr, 2, ctypes.c_ulong)
    return int(fn(ctypes.c_void_p(obj_ptr)))


class _ComCompletedHandler:
    """Lightweight ctypes COM object implementing a 1-method Invoke(HRESULT, arg) handler."""

    _QI_TYPE = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    _ADDREF_TYPE = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    _RELEASE_TYPE = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    def __init__(self, invoke_argtype, py_callback) -> None:
        self._refcount = 1
        self._py_callback = py_callback
        invoke_type = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, HRESULT, invoke_argtype)

        def _qi(this_ptr, riid_ptr, ppv_out):
            if not ppv_out:
                return -2147467261  # E_POINTER
            ppv_out[0] = this_ptr
            self._refcount += 1
            return S_OK

        def _addref(_this_ptr):
            self._refcount += 1
            return self._refcount

        def _release(_this_ptr):
            self._refcount = max(0, self._refcount - 1)
            return self._refcount

        def _invoke(_this_ptr, hr, payload):
            try:
                self._py_callback(int(hr), payload)
            except Exception:
                pass
            return S_OK

        self._fn_qi = self._QI_TYPE(_qi)
        self._fn_addref = self._ADDREF_TYPE(_addref)
        self._fn_release = self._RELEASE_TYPE(_release)
        self._fn_invoke = invoke_type(_invoke)

        class _Vtbl(ctypes.Structure):
            _fields_ = [
                ("QueryInterface", self._QI_TYPE),
                ("AddRef", self._ADDREF_TYPE),
                ("Release", self._RELEASE_TYPE),
                ("Invoke", invoke_type),
            ]

        class _Obj(ctypes.Structure):
            _fields_ = [("lpVtbl", ctypes.POINTER(_Vtbl))]

        self._vtbl = _Vtbl(self._fn_qi, self._fn_addref, self._fn_release, self._fn_invoke)
        self._obj = _Obj(ctypes.pointer(self._vtbl))
        self.ptr = ctypes.c_void_p(ctypes.addressof(self._obj))


# ---------------------------------------------------------------------------
# Local Loopback HTTP Server for Official YouTube IFrame Player API
# ---------------------------------------------------------------------------

_PLAYER_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="referrer" content="strict-origin-when-cross-origin" />
<title>Clock/Alarm YouTube Player</title>
<style>
  html, body {
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: #000000;
    user-select: none;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
  }
  #player-wrap, #player, iframe {
    width: 100% !important;
    height: 100% !important;
    border: 0;
    display: block;
  }
  #placeholder {
    position: fixed;
    inset: 0;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    color: #94a3b8;
    font-size: 13px;
    background: #050811;
    z-index: 10;
    gap: 8px;
  }
  #placeholder.hidden { display: none; }
</style>
</head>
<body>
<div id="placeholder">⚡ 正在连接 YouTube 官方播放器...</div>
<div id="player-wrap"><div id="player"></div></div>
<script>
(function() {
  const TOKEN = __TOKEN_JSON__;
  let player = null;
  let apiReady = false;
  let playerReady = false;
  let pendingLoad = null;
  let pendingVolume = 100;
  let pendingMute = false;

  function postEvent(payload) {
    try {
      fetch('/event?token=' + encodeURIComponent(TOKEN), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        keepalive: true
      }).catch(function() {});
    } catch (e) {}
  }

  function showMsg(txt) {
    const el = document.getElementById('placeholder');
    if (el) {
      el.textContent = txt;
      el.classList.remove('hidden');
    }
  }

  function hideMsg() {
    const el = document.getElementById('placeholder');
    if (el) el.classList.add('hidden');
  }

  function createPlayer(videoId, startSec) {
    if (!apiReady || !window.YT || !window.YT.Player) {
      pendingLoad = { videoId: videoId, startSec: startSec || 0 };
      return;
    }
    if (player && playerReady) {
      hideMsg();
      try {
        player.loadVideoById({ videoId: videoId, startSeconds: startSec || 0 });
        player.setVolume(pendingVolume);
        if (pendingMute) player.mute(); else player.unMute();
      } catch (e) {
        postEvent({ type: 'error', code: -1, message: String(e) });
      }
      return;
    }
    if (player) {
      pendingLoad = { videoId: videoId, startSec: startSec || 0 };
      return;
    }
    showMsg('⚡ 正在加载视频...');
    player = new YT.Player('player', {
      width: '100%',
      height: '100%',
      videoId: videoId,
      playerVars: {
        autoplay: 1,
        controls: 1,
        enablejsapi: 1,
        hl: 'zh-CN',
        rel: 0,
        modestbranding: 1,
        playsinline: 1,
        fs: 1,
        start: Math.floor(startSec || 0),
        origin: window.location.origin
      },
      events: {
        onReady: function(ev) {
          playerReady = true;
          hideMsg();
          try {
            const ifr = ev.target.getIframe();
            if (ifr) {
              ifr.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
            }
            ev.target.setVolume(pendingVolume);
            if (pendingMute) ev.target.mute(); else ev.target.unMute();
          } catch (e) {}
          postEvent({ type: 'ready' });
          if (pendingLoad) {
            const req = pendingLoad;
            pendingLoad = null;
            window.ytLoad(req.videoId, req.startSec);
          } else {
            try { ev.target.playVideo(); } catch (e) {}
          }
        },
        onStateChange: function(ev) {
          hideMsg();
          let dur = 0, cur = 0, title = '';
          try {
            dur = Number(player.getDuration() || 0);
            cur = Number(player.getCurrentTime() || 0);
            const vd = player.getVideoData ? player.getVideoData() : null;
            if (vd && vd.title) title = String(vd.title);
          } catch (e) {}
          postEvent({ type: 'state', state: ev.data, current: cur, duration: dur, title: title });
        },
        onError: function(ev) {
          postEvent({ type: 'error', code: Number(ev.data || 0) });
        }
      }
    });
  }

  window.onYouTubeIframeAPIReady = function() {
    apiReady = true;
    postEvent({ type: 'api_ready' });
    if (pendingLoad) {
      const req = pendingLoad;
      pendingLoad = null;
      createPlayer(req.videoId, req.startSec);
    } else {
      showMsg('⚡ YouTube 官方引擎就绪，双击列表即可秒播');
    }
  };

  window.ytLoad = function(videoId, startSec) {
    if (!videoId) return;
    if (!apiReady) {
      pendingLoad = { videoId: videoId, startSec: startSec || 0 };
      showMsg('⚡ 正在加载 YouTube 官方 API...');
      return;
    }
    createPlayer(videoId, startSec || 0);
  };

  window.ytPlay = function() {
    try { if (player && playerReady) player.playVideo(); } catch (e) {}
  };
  window.ytPause = function() {
    try { if (player && playerReady) player.pauseVideo(); } catch (e) {}
  };
  window.ytStop = function() {
    try { if (player && playerReady) player.stopVideo(); } catch (e) {}
  };
  window.ytSeek = function(sec) {
    try { if (player && playerReady) player.seekTo(Number(sec || 0), true); } catch (e) {}
  };
  window.ytSetVolume = function(vol) {
    pendingVolume = Math.max(0, Math.min(100, Number(vol || 0)));
    try {
      if (player && playerReady) {
        player.setVolume(pendingVolume);
        if (pendingVolume > 0 && !pendingMute) player.unMute();
      }
    } catch (e) {}
  };
  window.ytSetMute = function(muted) {
    pendingMute = Boolean(muted);
    try {
      if (player && playerReady) {
        if (pendingMute) player.mute(); else player.unMute();
      }
    } catch (e) {}
  };
  window.ytSetQuality = function(q) {
    try {
      if (player && playerReady && player.setPlaybackQuality) {
        player.setPlaybackQuality(String(q || 'default'));
      }
    } catch (e) {}
  };

  setInterval(function() {
    if (!player || !playerReady) return;
    try {
      const st = player.getPlayerState ? player.getPlayerState() : -1;
      if (st === 1 || st === 2 || st === 3) {
        const cur = Number(player.getCurrentTime() || 0);
        const dur = Number(player.getDuration() || 0);
        if (dur > 0) {
          postEvent({ type: 'time', current: cur, duration: dur, state: st });
        }
      }
    } catch (e) {}
  }, 500);

  postEvent({ type: 'page_loaded' });
  const tag = document.createElement('script');
  tag.src = 'https://www.youtube.com/iframe_api';
  tag.onerror = function() {
    showMsg('⚠️ 无法加载 YouTube API，请检查网络连接或代理设置');
    postEvent({ type: 'error', code: 999, message: 'iframe_api load failed' });
  };
  document.head.appendChild(tag);
})();
</script>
</body>
</html>
"""


class _LoopbackPlayerServer:
    """Ephemeral 127.0.0.1 HTTP server hosting the official YouTube IFrame API shell."""

    def __init__(self, on_event) -> None:
        self.token = secrets.token_urlsafe(16)
        self._on_event = on_event
        self._html_bytes = _PLAYER_HTML_TEMPLATE.replace(
            "__TOKEN_JSON__", json.dumps(self.token)
        ).encode("utf-8")

        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path in ("/", "/player.html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(outer._html_bytes)))
                    self.end_headers()
                    self.wfile.write(outer._html_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/event":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                got_token = (qs.get("token") or [""])[0]
                if not hmac.compare_digest(got_token, outer.token):
                    self.send_response(403)
                    self.end_headers()
                    return
                try:
                    length = min(65536, max(0, int(self.headers.get("Content-Length") or "0")))
                    body = self.rfile.read(length) if length > 0 else b"{}"
                    data = json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(data, dict):
                        outer._on_event(data)
                except Exception:
                    pass
                self.send_response(204)
                self.end_headers()

        class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = _ThreadedServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}/player.html"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True, name="YouTubeIFrameServer"
        )
        self._thread.start()

    def close(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# PyQt6 Widget Hosting Edge WebView2
# ---------------------------------------------------------------------------

class YouTubeWebViewWidget(QWidget):
    """PyQt6 widget embedding Microsoft Edge WebView2 running the YouTube IFrame Player API."""

    api_ready = pyqtSignal()
    state_changed = pyqtSignal(int, float, float, str)  # yt_state, current_s, duration_s, title
    time_updated = pyqtSignal(float, float, int)        # current_s, duration_s, yt_state
    video_ended = pyqtSignal()
    error_occurred = pyqtSignal(int, str)               # yt_error_code, message
    init_failed = pyqtSignal(str)
    _bridge_event = pyqtSignal(dict)

    _YT_ERROR_DESC = {
        2: "无效的视频参数",
        5: "HTML5 播放器播放异常",
        100: "视频已被删除或设为私享",
        101: "视频作者禁止外部播放器嵌入",
        150: "视频作者禁止外部播放器嵌入",
        153: "播放器来源校验未通过 (Error 153)",
        999: "无法连接到 YouTube API（请检查网络/代理）",
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setStyleSheet("background: #000000; border-radius: 10px;")

        self._dll = None
        self._env_ptr: int = 0
        self._ctrl_ptr: int = 0
        self._wv_ptr: int = 0
        self._bound_hwnd: int = 0
        self._gen: int = 0
        self._com_refs: list[Any] = []
        self._server: _LoopbackPlayerServer | None = None
        self._initializing = False
        self._initialized = False
        self._page_ready = False
        self._disposed = False

        self._pending_video: tuple[str, float] | None = None
        self._last_video_id: str = ""
        self._volume: int = 100
        self._muted: bool = False
        self._duration_sec: float = 0.0
        self._current_sec: float = 0.0
        self._yt_state: int = -1

        self._bridge_event.connect(self._handle_bridge_event)

    @property
    def is_ready(self) -> bool:
        return self._initialized and self._wv_ptr != 0

    @property
    def duration_ms(self) -> int:
        return int(self._duration_sec * 1000)

    @property
    def position_ms(self) -> int:
        return int(self._current_sec * 1000)

    def _current_hwnd(self) -> int:
        try:
            return int(self.winId())
        except Exception:
            return 0

    def _is_controller_hwnd_valid(self) -> bool:
        if not self._ctrl_ptr or not self._wv_ptr or not self._bound_hwnd:
            return False
        cur_hwnd = self._current_hwnd()
        if not cur_hwnd or cur_hwnd != self._bound_hwnd:
            return False
        if sys.platform == "win32":
            try:
                if not ctypes.windll.user32.IsWindow(wintypes.HWND(self._bound_hwnd)):
                    return False
            except Exception:
                pass
        return True

    def detach_controller(self) -> None:
        """Release the HWND-bound controller while keeping environment/server reusable on reopen."""
        self._gen += 1
        self._initializing = False
        self._initialized = False
        self._page_ready = False
        self._pending_video = None
        self._yt_state = -1
        self._current_sec = 0.0
        self._duration_sec = 0.0
        self._bound_hwnd = 0
        if self._ctrl_ptr:
            try:
                # ICoreWebView2Controller::Close = vtable index 24
                fn_close = _com_vtable_fn(self._ctrl_ptr, 24, HRESULT)
                fn_close(ctypes.c_void_p(self._ctrl_ptr))
            except Exception:
                pass
        for ptr_attr in ("_wv_ptr", "_ctrl_ptr"):
            ptr = getattr(self, ptr_attr, 0)
            if ptr:
                try:
                    _com_release(ptr)
                except Exception:
                    pass
                setattr(self, ptr_attr, 0)

    def reattach_if_hwnd_changed(self) -> None:
        """Detect Qt HWND recreation (close/reopen, topmost toggle) and rebind cleanly."""
        if self._disposed:
            return
        if (self._initialized or self._ctrl_ptr) and not self._is_controller_hwnd_valid():
            resume_vid = self._last_video_id
            resume_sec = self._current_sec
            was_active = self._yt_state in (1, 2, 3) and bool(resume_vid)
            self.detach_controller()
            if was_active:
                self.load_video(resume_vid, start_seconds=resume_sec)

    def ensure_initialized(self) -> bool:
        """Start asynchronous WebView2 initialization if not already started."""
        if self._disposed:
            return False
        if self._initialized and not self._is_controller_hwnd_valid():
            self.detach_controller()
        if self._initialized or self._initializing:
            return True
        if sys.platform != "win32":
            self.init_failed.emit("WebView2 仅支持 Windows")
            return False
        # Fast path: reuse existing WebView2 environment and loopback server across close/reopen
        if self._env_ptr and self._server is not None:
            self._initializing = True
            gen = self._gen
            QTimer.singleShot(0, lambda g=gen: self._create_controller(g))
            return True
        dll_path = find_embedded_webview_dll()
        if not dll_path:
            self.init_failed.emit("未检测到系统 Microsoft Edge WebView2 运行时")
            return False

        self._initializing = True
        gen = self._gen
        try:
            try:
                ctypes.windll.ole32.OleInitialize(None)
            except Exception:
                pass
            if self._server is None:
                self._server = _LoopbackPlayerServer(self._emit_bridge_event)
            self._dll = ctypes.WinDLL(dll_path)
            create_fn = self._dll.CreateWebViewEnvironmentWithOptionsInternal
            create_fn.argtypes = [
                wintypes.BOOL,
                ctypes.c_int,
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            create_fn.restype = HRESULT

            base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
            user_data = str(Path(base) / "ClockAlarm" / "WebView2Data")
            os.makedirs(user_data, exist_ok=True)

            env_handler = _ComCompletedHandler(
                ctypes.c_void_p, lambda hr, ptr, g=gen: self._on_env_completed(hr, ptr, g)
            )
            self._com_refs.append(env_handler)

            hr = int(create_fn(True, 0, user_data, None, env_handler.ptr))
            if hr < 0:
                self._initializing = False
                self.init_failed.emit(f"WebView2 环境初始化失败 (0x{hr & 0xFFFFFFFF:08X})")
                return False
            return True
        except Exception as exc:
            self._initializing = False
            self.init_failed.emit(f"WebView2 启动异常: {exc}")
            return False

    def _emit_bridge_event(self, payload: dict) -> None:
        if not self._disposed:
            try:
                self._bridge_event.emit(payload)
            except Exception:
                pass

    def _on_env_completed(self, hr: int, env_ptr, gen: int | None = None) -> None:
        if self._disposed:
            return
        ptr_val = int(env_ptr) if env_ptr else 0
        if hr < 0 or not ptr_val:
            if gen is None or gen == self._gen:
                self._initializing = False
                QTimer.singleShot(0, lambda: self.init_failed.emit(f"WebView2 创建环境失败 (0x{hr & 0xFFFFFFFF:08X})"))
            return
        _com_addref(ptr_val)
        self._env_ptr = ptr_val
        if gen is not None and gen != self._gen:
            return
        QTimer.singleShot(0, lambda g=self._gen: self._create_controller(g))

    def _create_controller(self, gen: int | None = None) -> None:
        if self._disposed or not self._env_ptr:
            return
        if gen is not None and gen != self._gen:
            return
        cur_gen = self._gen
        try:
            hwnd = self._current_hwnd()
            if not hwnd:
                self._initializing = False
                self.init_failed.emit("WebView2 宿主窗口尚未就绪")
                return
            self._bound_hwnd = hwnd
            ctrl_handler = _ComCompletedHandler(
                ctypes.c_void_p, lambda hr, ptr, g=cur_gen: self._on_controller_completed(hr, ptr, g)
            )
            self._com_refs.append(ctrl_handler)
            # ICoreWebView2Environment::CreateCoreWebView2Controller = vtable index 3
            fn = _com_vtable_fn(self._env_ptr, 3, HRESULT, wintypes.HWND, ctypes.c_void_p)
            hr = int(fn(ctypes.c_void_p(self._env_ptr), wintypes.HWND(hwnd), ctrl_handler.ptr))
            if hr < 0:
                self._initializing = False
                self._bound_hwnd = 0
                self.init_failed.emit(f"WebView2 控制器创建失败 (0x{hr & 0xFFFFFFFF:08X})")
        except Exception as exc:
            self._initializing = False
            self._bound_hwnd = 0
            self.init_failed.emit(f"WebView2 控制器异常: {exc}")

    def _on_controller_completed(self, hr: int, ctrl_ptr, gen: int | None = None) -> None:
        if self._disposed:
            return
        ptr_val = int(ctrl_ptr) if ctrl_ptr else 0
        if gen is not None and gen != self._gen:
            if ptr_val:
                try:
                    fn_close = _com_vtable_fn(ptr_val, 24, HRESULT)
                    fn_close(ctypes.c_void_p(ptr_val))
                except Exception:
                    pass
            return
        if hr < 0 or not ptr_val:
            self._initializing = False
            self._bound_hwnd = 0
            QTimer.singleShot(0, lambda: self.init_failed.emit(f"WebView2 控制器回调失败 (0x{hr & 0xFFFFFFFF:08X})"))
            return
        _com_addref(ptr_val)
        self._ctrl_ptr = ptr_val
        QTimer.singleShot(0, lambda g=self._gen: self._finish_setup(g))

    def _finish_setup(self, gen: int | None = None) -> None:
        if self._disposed or not self._ctrl_ptr:
            return
        if gen is not None and gen != self._gen:
            return
        try:
            # ICoreWebView2Controller::get_CoreWebView2 = vtable index 25
            wv_out = ctypes.c_void_p(0)
            fn_get_wv = _com_vtable_fn(self._ctrl_ptr, 25, HRESULT, ctypes.POINTER(ctypes.c_void_p))
            hr = int(fn_get_wv(ctypes.c_void_p(self._ctrl_ptr), ctypes.byref(wv_out)))
            if hr < 0 or not wv_out.value:
                self._initializing = False
                self.init_failed.emit(f"获取 CoreWebView2 失败 (0x{hr & 0xFFFFFFFF:08X})")
                return
            self._wv_ptr = int(wv_out.value)
            self._initialized = True
            self._initializing = False

            self._sync_bounds()
            self._set_controller_visible(self.isVisible())

            if self._server:
                # ICoreWebView2::Navigate = vtable index 5
                fn_nav = _com_vtable_fn(self._wv_ptr, 5, HRESULT, wintypes.LPCWSTR)
                fn_nav(ctypes.c_void_p(self._wv_ptr), self._server.url)
        except Exception as exc:
            self._initializing = False
            self.init_failed.emit(f"WebView2 配置异常: {exc}")

    def _set_controller_visible(self, visible: bool) -> None:
        if not self._ctrl_ptr or self._disposed:
            return
        try:
            # ICoreWebView2Controller::put_IsVisible = vtable index 4
            fn = _com_vtable_fn(self._ctrl_ptr, 4, HRESULT, wintypes.BOOL)
            fn(ctypes.c_void_p(self._ctrl_ptr), wintypes.BOOL(1 if visible else 0))
        except Exception:
            pass

    def _sync_bounds(self) -> None:
        if not self._ctrl_ptr or self._disposed:
            return
        try:
            hwnd = int(self.winId())
            rect = _RECT()
            if ctypes.windll.user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                # ICoreWebView2Controller::put_Bounds = vtable index 6
                fn = _com_vtable_fn(self._ctrl_ptr, 6, HRESULT, _RECT)
                fn(ctypes.c_void_p(self._ctrl_ptr), rect)
        except Exception:
            pass

    def notify_parent_moved(self) -> None:
        if not self._ctrl_ptr or self._disposed:
            return
        try:
            # ICoreWebView2Controller::NotifyParentWindowPositionChanged = vtable index 23
            fn = _com_vtable_fn(self._ctrl_ptr, 23, HRESULT)
            fn(ctypes.c_void_p(self._ctrl_ptr))
        except Exception:
            pass

    def execute_script(self, js: str) -> None:
        if not self._wv_ptr or self._disposed or not self._is_controller_hwnd_valid():
            return
        try:
            # ICoreWebView2::ExecuteScript = vtable index 29
            fn = _com_vtable_fn(self._wv_ptr, 29, HRESULT, wintypes.LPCWSTR, ctypes.c_void_p)
            fn(ctypes.c_void_p(self._wv_ptr), js, None)
        except Exception:
            pass

    def _handle_bridge_event(self, data: dict) -> None:
        if self._disposed:
            return
        etype = str(data.get("type") or "")
        if etype == "api_ready":
            self._page_ready = True
            self.api_ready.emit()
            if self._pending_video:
                vid, start_s = self._pending_video
                self._pending_video = None
                self.load_video(vid, start_seconds=start_s)
        elif etype == "ready":
            self._page_ready = True
            self.set_volume(self._volume)
            if self._muted:
                self.set_muted(True)
        elif etype == "state":
            st = int(data.get("state", -1))
            cur = float(data.get("current") or 0.0)
            dur = float(data.get("duration") or 0.0)
            title = str(data.get("title") or "")
            self._yt_state = st
            self._current_sec = cur
            if dur > 0:
                self._duration_sec = dur
            self.state_changed.emit(st, cur, dur, title)
            if st == 0:  # YT.PlayerState.ENDED
                self.video_ended.emit()
        elif etype == "time":
            cur = float(data.get("current") or 0.0)
            dur = float(data.get("duration") or 0.0)
            st = int(data.get("state", self._yt_state))
            self._current_sec = cur
            if dur > 0:
                self._duration_sec = dur
            self._yt_state = st
            self.time_updated.emit(cur, dur, st)
        elif etype == "error":
            code = int(data.get("code") or 0)
            msg = str(data.get("message") or self._YT_ERROR_DESC.get(code) or f"YouTube 播放器错误 ({code})")
            self.error_occurred.emit(code, msg)

    # ── Public Playback API ──

    def load_video(self, video_id: str, start_seconds: float = 0.0) -> None:
        if not video_id or not _YT_ID_RE.match(video_id):
            self.error_occurred.emit(2, "无效的 YouTube 视频 ID")
            return
        if self._disposed:
            self._disposed = False
        if (self._initialized or self._ctrl_ptr) and not self._is_controller_hwnd_valid():
            self.detach_controller()
        self._last_video_id = video_id
        self._current_sec = float(start_seconds or 0.0)
        self._duration_sec = 0.0
        self._yt_state = 3  # BUFFERING
        if not self._initialized:
            self._pending_video = (video_id, float(start_seconds or 0.0))
            self.ensure_initialized()
            return
        if not self._page_ready:
            self._pending_video = (video_id, float(start_seconds or 0.0))
            return
        self._set_controller_visible(True)
        self._sync_bounds()
        self.execute_script(f"window.ytLoad({json.dumps(video_id)}, {float(start_seconds or 0.0):.2f});")

    def play(self) -> None:
        self.execute_script("window.ytPlay && window.ytPlay();")

    def pause(self) -> None:
        self.execute_script("window.ytPause && window.ytPause();")

    def stop(self) -> None:
        self._pending_video = None
        self._yt_state = -1
        self._current_sec = 0.0
        self.execute_script("window.ytStop && window.ytStop();")

    def seek_seconds(self, seconds: float) -> None:
        sec = max(0.0, float(seconds))
        self._current_sec = sec
        self.execute_script(f"window.ytSeek && window.ytSeek({sec:.2f});")

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        self.execute_script(f"window.ytSetVolume && window.ytSetVolume({self._volume});")

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        self.execute_script(f"window.ytSetMute && window.ytSetMute({'true' if self._muted else 'false'});")

    def set_quality_height(self, height: int) -> None:
        mapping = {
            0: "default",
            360: "medium",
            480: "large",
            720: "hd720",
            1080: "hd1080",
            1440: "hd1440",
            2160: "highres",
        }
        q = mapping.get(int(height), "default")
        self.execute_script(f"window.ytSetQuality && window.ytSetQuality({json.dumps(q)});")

    # ── Qt Lifecycle Events ──

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if (self._initialized or self._ctrl_ptr) and not self._is_controller_hwnd_valid():
            QTimer.singleShot(0, self.reattach_if_hwnd_changed)
            return
        self._set_controller_visible(True)
        QTimer.singleShot(0, self._sync_bounds)

    def hideEvent(self, event) -> None:
        self._set_controller_visible(False)
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_bounds()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.notify_parent_moved()

    def cleanup(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._pending_video = None
        if self._ctrl_ptr:
            try:
                # ICoreWebView2Controller::Close = vtable index 24
                fn_close = _com_vtable_fn(self._ctrl_ptr, 24, HRESULT)
                fn_close(ctypes.c_void_p(self._ctrl_ptr))
            except Exception:
                pass
        for ptr_attr in ("_wv_ptr", "_ctrl_ptr", "_env_ptr"):
            ptr = getattr(self, ptr_attr, 0)
            if ptr:
                try:
                    _com_release(ptr)
                except Exception:
                    pass
                setattr(self, ptr_attr, 0)
        if self._server is not None:
            self._server.close()
            self._server = None
        self._com_refs.clear()

    def closeEvent(self, event) -> None:
        self.detach_controller()
        super().closeEvent(event)
