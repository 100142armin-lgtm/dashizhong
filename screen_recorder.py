"""High-performance screen recorder for Windows.

Design goals:
- Real-time encode via ffmpeg pipe (no long freeze when stopping)
- Multi-monitor + window targets
- Mic + system loopback mix
- Cursor highlight drawn on frames
- Optional preview frames for UI
"""

from __future__ import annotations

import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
import sounddevice as sd
from audio_monitor import AudioLevels
import win32api
import win32con
import win32gui
import win32ui

try:
    import mss
except ImportError:
    mss = None  # type: ignore


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------

def get_monitors() -> list[dict]:
    """Return list of monitors: {id, title, left, top, width, height}."""
    out: list[dict] = []
    if mss is not None:
        with mss.mss() as sct:
            for i, mon in enumerate(sct.monitors):
                # monitors[0] is virtual desktop spanning all
                if i == 0:
                    out.append(
                        {
                            "id": "all",
                            "hwnd": 0,
                            "kind": "screen",
                            "title": f"全部显示器 ({mon['width']}×{mon['height']})",
                            "left": mon["left"],
                            "top": mon["top"],
                            "width": mon["width"],
                            "height": mon["height"],
                        }
                    )
                else:
                    out.append(
                        {
                            "id": f"mon{i}",
                            "hwnd": 0,
                            "kind": "screen",
                            "title": f"显示器 {i} ({mon['width']}×{mon['height']})",
                            "left": mon["left"],
                            "top": mon["top"],
                            "width": mon["width"],
                            "height": mon["height"],
                        }
                    )
        return out
    # Fallback single screen
    w = win32api.GetSystemMetrics(win32con.SM_CXSCREEN)
    h = win32api.GetSystemMetrics(win32con.SM_CYSCREEN)
    return [
        {
            "id": "all",
            "hwnd": 0,
            "kind": "screen",
            "title": f"整个屏幕 ({w}×{h})",
            "left": 0,
            "top": 0,
            "width": w,
            "height": h,
        }
    ]


def get_window_list(*, browsers_only: bool = False) -> list[dict]:
    """Visible and minimized top-level windows with title/hwnd/class."""
    import ctypes

    browser_classes = {
        "Chrome_WidgetWin_1",
        "MozillaWindowClass",
        "ApplicationFrameWindow",
    }
    browser_title_keys = ("chrome", "edge", "firefox", "brave", "opera", "vivaldi", "360", "浏览器", "browser")
    chat_keys = ("whatsapp", "wechat", "微信", "qq", "telegram", "discord", "teams", "skype", "dingtalk", "钉钉")
    doc_keys = ("word", "excel", "powerpoint", "notepad", "记事本", "wps", "pdf", "txt", "code", "visual studio")

    windows: list[dict] = []

    def enum_win(hwnd, result):
        if not win32gui.IsWindow(hwnd):
            return
        is_visible = win32gui.IsWindowVisible(hwnd)
        is_minimized = win32gui.IsIconic(hwnd)
        if not is_visible and not is_minimized:
            return

        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return

        try:
            # Check window styles (must be top-level)
            style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
            if style & win32con.WS_CHILD:
                return

            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            if (ex_style & win32con.WS_EX_TOOLWINDOW) and not (ex_style & win32con.WS_EX_APPWINDOW):
                return

            # Check DWM Cloaked attribute (only filter non-minimized cloaked system popups)
            if not is_minimized:
                try:
                    cloaked = ctypes.c_int(0)
                    res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                        hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                    )
                    if res == 0 and cloaked.value != 0:
                        return
                except Exception:
                    pass

            cls = win32gui.GetClassName(hwnd) or ""
            if cls in ("Progman", "Shell_TrayWnd", "WorkerW", "Button", "SysListView32", "MSCTFIME UI", "IME", "Chrome_WidgetWin_0"):
                return

            title_l = title.lower()
            is_browser = cls in browser_classes or any(k in title_l for k in browser_title_keys)
            if browsers_only and not is_browser:
                return

            if is_browser:
                prefix = "🌐 "
                kind = "browser"
            elif any(k in title_l for k in chat_keys):
                prefix = "💬 "
                kind = "chat"
            elif any(k in title_l for k in doc_keys):
                prefix = "📄 "
                kind = "document"
            else:
                prefix = "🗔 "
                kind = "window"

            if is_minimized:
                prefix = "📉 " + prefix

            rect = win32gui.GetWindowRect(hwnd)
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]

            result.append(
                {
                    "id": f"hwnd:{hwnd}",
                    "hwnd": int(hwnd),
                    "kind": kind,
                    "title": prefix + title,
                    "class": cls,
                    "left": rect[0],
                    "top": rect[1],
                    "width": max(2, w),
                    "height": max(2, h),
                }
            )
        except Exception:
            return

    try:
        win32gui.EnumWindows(enum_win, windows)
    except Exception:
        pass
    windows.sort(key=lambda x: x["title"].lower())
    return windows


def get_capture_targets() -> list[dict]:
    """Screens + windows for UI combo."""
    return get_monitors() + get_window_list(browsers_only=False)


def get_audio_devices() -> tuple[list[dict], list[dict]]:
    """Return (mics, system_loopback_candidates), preferring WASAPI Loopback for system audio."""
    mics: list[dict] = []
    systems: list[dict] = []
    mics_fallback: list[dict] = []
    systems_fallback: list[dict] = []
    try:
        import wasapi_loopback

        systems.extend(wasapi_loopback.list_loopback_devices())
    except Exception:
        pass
    try:
        devices = sd.query_devices()
        for idx, d in enumerate(devices):
            if int(d.get("max_input_channels") or 0) <= 0:
                continue
            name = str(d.get("name") or f"Device {idx}").replace("\r", " ").replace("\n", " ").strip()
            try:
                host = str(sd.query_hostapis(d["hostapi"])["name"] or "")
            except Exception:
                host = ""
            host_l = host.lower()
            default_sr = int(round(float(d.get("default_samplerate") or 44100)))
            item = {
                "index": idx,
                "name": f"{name} ({host})" if host else name,
                "host": host,
                "samplerate": default_sr,
            }
            name_l = name.lower()
            is_system = any(
                k in name_l
                for k in (
                    "立体声",
                    "混音",
                    "mix",
                    "loopback",
                    "cable",
                    "virtual",
                    "what u hear",
                    "stereo mix",
                    "stream",
                )
            )
            is_wdm = "wdm-ks" in host_l
            if is_system:
                (systems_fallback if is_wdm else systems).append(item)
            else:
                (mics_fallback if is_wdm else mics).append(item)
        if not mics:
            mics = mics_fallback
        if not systems:
            systems = systems_fallback
    except Exception as exc:
        try:
            import sys as _sys
            if _sys.stderr: _sys.stderr.write(f'{str(f"audio device query failed: {exc}")}\n')
        except Exception: pass
    return mics, systems


def _ffmpeg_bin() -> str:
    """Return only an absolute, existing FFmpeg executable managed by the app."""
    try:
        import imageio_ffmpeg

        candidate = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve(strict=True)
    except Exception as exc:
        raise RuntimeError("找不到受信任的 FFmpeg，可继续使用无音频兼容模式") from exc
    if not candidate.is_absolute() or not candidate.is_file():
        raise RuntimeError("FFmpeg 路径无效")
    return str(candidate)


def _silent_subprocess_kwargs() -> dict:
    """Hide console window for ffmpeg (console-subsystem) on Windows."""
    if sys.platform != "win32":
        return {}
    # CREATE_NO_WINDOW = 0x08000000 — no black cmd flash while recording/muxing
    kw: dict = {"creationflags": 0x08000000}
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kw["startupinfo"] = si
    except Exception:
        pass
    return kw


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

def capture_window_locked(hwnd: int) -> np.ndarray | None:
    """Capture a specific target window directly, locked to its HWND even if occluded or background."""
    if not hwnd or not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
        return None
    hwnd_dc = mfc_dc = save_dc = bmp = previous = None
    try:
        rect = win32gui.GetWindowRect(hwnd)
        w = max(2, rect[2] - rect[0])
        h = max(2, rect[3] - rect[1])

        import ctypes

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        previous = save_dc.SelectObject(bmp)
        save_dc.PatBlt((0, 0), (w, h), win32con.BLACKNESS)

        # PW_RENDERFULLCONTENT = 2 (Windows 8.1 / 10 / 11 DWM hardware-accelerated window capture)
        res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
        if res == 0:
            res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)

        bits = bmp.GetBitmapBits(True)
        img = np.frombuffer(bits, dtype=np.uint8).reshape((h, w, 4))
        bgr = img[:, :, :3].copy()

        if res != 0:
            return bgr
    except Exception:
        pass
    finally:
        if save_dc and previous:
            try:
                save_dc.SelectObject(previous)
            except Exception:
                pass
        for resource in (save_dc, mfc_dc):
            if resource:
                try:
                    resource.DeleteDC()
                except Exception:
                    pass
        if bmp:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        if hwnd_dc:
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass
    return None


def _shot_to_bgr(shot) -> np.ndarray:
    """Fast BGRA->BGR conversion supporting both real mss ScreenShot and numpy arrays in tests."""
    if hasattr(shot, "bgra") and hasattr(shot, "height") and hasattr(shot, "width"):
        bgra = np.frombuffer(shot.bgra, dtype=np.uint8).reshape((shot.height, shot.width, 4))
        return cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
    frame = np.asarray(shot, dtype=np.uint8)
    if frame.ndim == 3 and frame.shape[2] == 4:
        return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    return frame[:, :, :3].copy()


def capture_bgr(region: dict | None = None, target: dict | None = None, sct=None) -> np.ndarray | None:
    """Capture region or locked window target as BGR uint8 array."""
    if target:
        hwnd = int(target.get("hwnd") or 0)
        if hwnd > 0 or target.get("kind") in ("browser", "window", "chat", "document"):
            # Never replace a selected window with a desktop-region capture.
            # Missing/minimized/unsupported windows fail closed instead.
            return capture_window_locked(hwnd)

    if mss is not None:
        try:
            def _grab_with(ctx):
                if region is None:
                    mon = ctx.monitors[1] if len(ctx.monitors) > 1 else ctx.monitors[0]
                    shot = ctx.grab(mon)
                else:
                    shot = ctx.grab(
                        {
                            "left": int(region["left"]),
                            "top": int(region["top"]),
                            "width": max(2, int(region["width"])),
                            "height": max(2, int(region["height"])),
                        }
                    )
                return _shot_to_bgr(shot)

            if sct is not None:
                return _grab_with(sct)
            with mss.mss() as fresh_sct:
                return _grab_with(fresh_sct)
        except Exception:
            pass

    # GDI Desktop fallback
    try:
        if region:
            left, top = int(region["left"]), int(region["top"])
            w, h = max(2, int(region["width"])), max(2, int(region["height"]))
        else:
            left = top = 0
            w = win32api.GetSystemMetrics(win32con.SM_CXSCREEN)
            h = win32api.GetSystemMetrics(win32con.SM_CYSCREEN)
        hwnd = win32gui.GetDesktopWindow()
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, w, h)
        save_dc.SelectObject(bmp)
        save_dc.BitBlt((0, 0), (w, h), mfc_dc, (left, top), win32con.SRCCOPY)
        bits = bmp.GetBitmapBits(True)
        img = np.frombuffer(bits, dtype=np.uint8).reshape((h, w, 4))
        bgr = img[:, :, :3].copy()
        win32gui.DeleteObject(bmp.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hwnd_dc)
        return bgr
    except Exception:
        return None


def resolve_region(target: dict | None) -> dict | None:
    """Compute live capture region from a target dict (screen or hwnd)."""
    if not target:
        return None
    hwnd = int(target.get("hwnd") or 0)
    if hwnd > 0 and win32gui.IsWindow(hwnd):
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(9),  # DWMWA_EXTENDED_FRAME_BOUNDS
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            if hr == 0:
                left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
            else:
                rect = win32gui.GetWindowRect(hwnd)
                left, top, right, bottom = rect
            return {
                "left": left,
                "top": top,
                "width": max(2, right - left),
                "height": max(2, bottom - top),
            }
        except Exception:
            try:
                rect = win32gui.GetWindowRect(hwnd)
                return {
                    "left": rect[0],
                    "top": rect[1],
                    "width": max(2, rect[2] - rect[0]),
                    "height": max(2, rect[3] - rect[1]),
                }
            except Exception:
                pass
    # Screen region stored on target
    if all(k in target for k in ("left", "top", "width", "height")):
        return {
            "left": int(target["left"]),
            "top": int(target["top"]),
            "width": max(2, int(target["width"])),
            "height": max(2, int(target["height"])),
        }
    return None


def draw_cursor_highlight(
    frame_bgr: np.ndarray,
    region: dict | None,
    *,
    color_bgr: tuple[int, int, int] = (0, 255, 255),
    radius: int = 22,
    show_pointer: bool = True,
) -> None:
    """Draw cursor highlight in-place (BGR) using a tight local ROI (~1000x less CPU than full-frame copy)."""
    try:
        cx, cy = win32gui.GetCursorPos()
    except Exception:
        return
    if region:
        rx = int(cx - int(region["left"]))
        ry = int(cy - int(region["top"]))
    else:
        rx, ry = int(cx), int(cy)
    h, w = frame_bgr.shape[:2]
    if rx < -radius or ry < -radius or rx > w + radius or ry > h + radius:
        return
    pad = radius + 4
    x0 = max(0, rx - pad)
    y0 = max(0, ry - pad)
    x1 = min(w, rx + pad + 1)
    y1 = min(h, ry + pad + 1)
    if x1 > x0 and y1 > y0:
        roi = frame_bgr[y0:y1, x0:x1]
        overlay = roi.copy()
        cv2.circle(overlay, (rx - x0, ry - y0), radius, color_bgr, -1, lineType=cv2.LINE_AA)
        cv2.addWeighted(overlay, 0.35, roi, 0.65, 0, roi)
        cv2.circle(roi, (rx - x0, ry - y0), radius, color_bgr, 2, lineType=cv2.LINE_AA)
    if show_pointer:
        pts = np.array(
            [[rx, ry], [rx + 14, ry + 14], [rx + 4, ry + 16]],
            dtype=np.int32,
        )
        cv2.fillPoly(frame_bgr, [pts], (255, 255, 255))
        cv2.polylines(frame_bgr, [pts], True, (0, 0, 0), 1, lineType=cv2.LINE_AA)


def blend_overlay_rgba(frame_bgr: np.ndarray, overlay_rgba: np.ndarray | None) -> np.ndarray:
    """Alpha-blend RGBA overlay onto BGR frame."""
    if overlay_rgba is None:
        return frame_bgr
    try:
        if overlay_rgba.shape[0] != frame_bgr.shape[0] or overlay_rgba.shape[1] != frame_bgr.shape[1]:
            overlay_rgba = cv2.resize(
                overlay_rgba,
                (frame_bgr.shape[1], frame_bgr.shape[0]),
                interpolation=cv2.INTER_LINEAR,
            )
        if overlay_rgba.shape[2] < 4:
            return frame_bgr
        alpha = overlay_rgba[:, :, 3:4].astype(np.float32) / 255.0
        if float(alpha.max()) < 0.01:
            return frame_bgr
        rgb = overlay_rgba[:, :, :3][:, :, ::-1].astype(np.float32)  # RGB->BGR
        base = frame_bgr.astype(np.float32)
        out = base * (1.0 - alpha) + rgb * alpha
        return out.astype(np.uint8)
    except Exception:
        return frame_bgr


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

class AudioRecorder:
    def __init__(self, mic_idx, sys_idx, output_wav_path: str, sample_rate: int = 44100):
        self.mic_idx = mic_idx
        self.sys_idx = sys_idx
        self.output_wav_path = output_wav_path
        self.sample_rate = int(sample_rate)
        self.mic_rate = int(sample_rate)
        self.sys_rate = int(sample_rate)
        self.q_mic: queue.Queue = queue.Queue()
        self.q_sys: queue.Queue = queue.Queue()
        self.is_recording = False
        self.is_paused = False
        self._capture_gate = True
        self.stream_mic = None
        self.stream_sys = None
        self.wav_file = None
        self.write_thread = None
        self.levels = AudioLevels()

    def set_capture_gate(self, enabled: bool) -> None:
        self._capture_gate = bool(enabled)

    def _candidate_rates(self, device_idx) -> list[int]:
        rates: list[int] = []
        # When paired with WASAPI loopback (typically 48kHz), try matching its rate first
        # so mic & system audio share identical native sample rates with zero resampling artifacts.
        if self.sys_idx is not None and isinstance(self.sys_idx, str) and self.sys_idx.startswith("wasapi:"):
            if 48000 not in rates:
                rates.append(48000)
        try:
            info = sd.query_devices(device_idx)
            dev_sr = int(round(float(info.get("default_samplerate") or 0)))
            if dev_sr >= 8000 and dev_sr not in rates:
                rates.append(dev_sr)
        except Exception:
            pass
        for r in (self.sample_rate, 48000, 44100, 16000):
            if r not in rates:
                rates.append(r)
        return rates

    def _open_input_stream(self, device_idx, channels: int, callback):
        if isinstance(device_idx, str) and device_idx.startswith("wasapi:"):
            import wasapi_loopback

            stream = wasapi_loopback.WasapiLoopbackStream(device_idx, callback, emit_silence=True)
            stream.start()
            return stream, int(stream.samplerate)
        rates = self._candidate_rates(device_idx)
        last_exc = None
        for idx, sr in enumerate(rates):
            stream = None
            try:
                stream = sd.InputStream(
                    device=device_idx,
                    channels=channels,
                    samplerate=sr,
                    callback=callback,
                )
                stream.start()
                return stream, sr
            except Exception as exc:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                last_exc = exc
                msg_l = str(exc).lower()
                is_rate_err = any(k in msg_l for k in ("sample rate", "samplerate", "-9997", "invalid"))
                if not is_rate_err or idx == len(rates) - 1:
                    raise
        raise last_exc if last_exc is not None else RuntimeError("无法打开音频输入设备")

    def start(self) -> None:
        if self.is_recording:
            return
        if self.mic_idx is not None or self.sys_idx is not None:
            try:
                _ffmpeg_bin()
            except RuntimeError as exc:
                raise RuntimeError("录制音频需要应用提供的 FFmpeg") from exc
        self.is_recording = True
        self.is_paused = False
        try:
            self._start_streams()
        except Exception:
            self.stop()
            raise

    def _start_streams(self) -> None:
        if self.mic_idx is not None:
            try:
                def cb(data, frames, t, status):
                    if self.is_recording and not self.is_paused and self._capture_gate:
                        self.q_mic.put(data.copy())
                    self.levels.feed('mic', data, status)

                self.stream_mic, self.mic_rate = self._open_input_stream(self.mic_idx, 1, cb)
            except Exception as exc:
                raise RuntimeError(f"无法打开麦克风，请重新选择设备或选择「不录制」：{exc}") from exc

        if self.sys_idx is not None:
            try:
                def cb(data, frames, t, status):
                    if self.is_recording and not self.is_paused and self._capture_gate:
                        self.q_sys.put(data.copy())
                    self.levels.feed('sys', data, status)

                ch = 2
                if not (isinstance(self.sys_idx, str) and self.sys_idx.startswith("wasapi:")):
                    try:
                        info = sd.query_devices(self.sys_idx)
                        ch = min(2, max(1, int(info.get("max_input_channels") or 2)))
                    except Exception:
                        pass
                self.stream_sys, self.sys_rate = self._open_input_stream(self.sys_idx, ch, cb)
            except Exception as exc:
                raise RuntimeError(f"无法打开系统声音，请重新选择设备或选择「不录制」：{exc}") from exc

        if self.mic_idx is not None and self.sys_idx is None:
            self.sample_rate = self.mic_rate
        elif self.sys_idx is not None and self.mic_idx is None:
            self.sample_rate = self.sys_rate
        elif self.mic_idx is not None and self.sys_idx is not None:
            self.sample_rate = max(self.mic_rate, self.sys_rate)

        if self.mic_idx is not None or self.sys_idx is not None:
            self.wav_file = wave.open(self.output_wav_path, "wb")
            self.wav_file.setnchannels(2)
            self.wav_file.setsampwidth(2)
            self.wav_file.setframerate(self.sample_rate)
            self.write_thread = threading.Thread(target=self._write_loop, daemon=True)
            self.write_thread.start()

    @staticmethod
    def _to_stereo(arr, np_mod):
        if arr.ndim == 1:
            return np_mod.column_stack((arr, arr))
        if arr.shape[1] == 1:
            return np_mod.column_stack((arr[:, 0], arr[:, 0]))
        return arr[:, :2]

    @staticmethod
    def _resample_stereo(stereo, src_rate: int, dst_rate: int, np_mod):
        if src_rate == dst_rate or len(stereo) <= 1:
            return stereo
        new_len = max(1, int(round(len(stereo) * (dst_rate / float(src_rate)))))
        x_old = np_mod.linspace(0.0, 1.0, len(stereo), endpoint=False)
        x_new = np_mod.linspace(0.0, 1.0, new_len, endpoint=False)
        left = np_mod.interp(x_new, x_old, stereo[:, 0])
        right = np_mod.interp(x_new, x_old, stereo[:, 1])
        return np_mod.column_stack((left, right)).astype(np_mod.float32)

    def _write_loop(self) -> None:
        import time as _time
        import numpy as _np

        mic_buf = _np.empty((0, 2), dtype=_np.float32)
        sys_buf = _np.empty((0, 2), dtype=_np.float32)
        both = self.mic_idx is not None and self.sys_idx is not None
        max_skew_samples = int(self.sample_rate * 0.25)

        def _drain_into(q, buf, rate):
            pieces = [buf] if len(buf) > 0 else []
            for _ in range(32):
                try:
                    c = q.get_nowait()
                except queue.Empty:
                    break
                st = self._to_stereo(_np.asarray(c, dtype=_np.float32), _np)
                if rate != self.sample_rate:
                    st = self._resample_stereo(st, rate, self.sample_rate, _np)
                pieces.append(st)
            if not pieces:
                return _np.empty((0, 2), dtype=_np.float32)
            return pieces[0] if len(pieces) == 1 else _np.concatenate(pieces, axis=0)

        def _write_stereo(stereo):
            if self.wav_file is None or len(stereo) == 0:
                return
            pcm = (_np.clip(stereo, -1.0, 1.0) * 32767.0).astype(_np.int16)
            self.wav_file.writeframes(pcm.tobytes())

        while self.is_recording or not self.q_mic.empty() or not self.q_sys.empty():
            if self.mic_idx is not None:
                mic_buf = _drain_into(self.q_mic, mic_buf, self.mic_rate)
            if self.sys_idx is not None:
                sys_buf = _drain_into(self.q_sys, sys_buf, self.sys_rate)

            try:
                if both:
                    n = min(len(mic_buf), len(sys_buf))
                    if n > 0:
                        mixed = _np.clip(mic_buf[:n] * 0.6 + sys_buf[:n] * 0.6, -1.0, 1.0)
                        _write_stereo(mixed)
                        mic_buf = mic_buf[n:]
                        sys_buf = sys_buf[n:]
                        continue
                    # If one device stalled while the other keeps producing, flush excess cleanly
                    if len(mic_buf) > max_skew_samples and len(sys_buf) == 0:
                        _write_stereo(mic_buf * 0.6)
                        mic_buf = _np.empty((0, 2), dtype=_np.float32)
                        continue
                    if len(sys_buf) > max_skew_samples and len(mic_buf) == 0:
                        _write_stereo(sys_buf * 0.6)
                        sys_buf = _np.empty((0, 2), dtype=_np.float32)
                        continue
                elif self.mic_idx is not None and len(mic_buf) > 0:
                    _write_stereo(mic_buf)
                    mic_buf = _np.empty((0, 2), dtype=_np.float32)
                    continue
                elif self.sys_idx is not None and len(sys_buf) > 0:
                    _write_stereo(sys_buf)
                    sys_buf = _np.empty((0, 2), dtype=_np.float32)
                    continue
            except Exception:
                pass
            _time.sleep(0.01)

        # Flush remaining tail on stop
        try:
            if both:
                n = max(len(mic_buf), len(sys_buf))
                if n > 0:
                    m_pad = _np.zeros((n, 2), dtype=_np.float32)
                    s_pad = _np.zeros((n, 2), dtype=_np.float32)
                    if len(mic_buf) > 0:
                        m_pad[:len(mic_buf)] = mic_buf
                    if len(sys_buf) > 0:
                        s_pad[:len(sys_buf)] = sys_buf
                    _write_stereo(_np.clip(m_pad * 0.6 + s_pad * 0.6, -1.0, 1.0))
            elif len(mic_buf) > 0:
                _write_stereo(mic_buf)
            elif len(sys_buf) > 0:
                _write_stereo(sys_buf)
        except Exception:
            pass

    def pause(self) -> None:
        self.is_paused = True

    def resume(self) -> None:
        self.is_paused = False

    def stop(self) -> None:
        self.is_recording = False
        self.is_paused = False
        # Stop producers before draining queued audio and closing the WAV.
        for stream in (self.stream_mic, self.stream_sys):
            if stream is None:
                continue
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        self.stream_mic = self.stream_sys = None
        if self.write_thread and self.write_thread.ident is not None:
            self.write_thread.join(timeout=2.0)
        self.write_thread = None
        if self.wav_file:
            try:
                self.wav_file.close()
            except Exception:
                pass
            self.wav_file = None


# ---------------------------------------------------------------------------
# Screen recorder (ffmpeg pipe = fast stop)
# ---------------------------------------------------------------------------

@dataclass
class RecorderConfig:
    target: dict | None = None
    mic_idx: int | None = None
    sys_idx: int | None = None
    fps: int = 24
    resolution: str = "1080p"  # 1080p | 720p
    highlight_cursor: bool = True
    cursor_color_bgr: tuple[int, int, int] = (0, 255, 255)
    cursor_radius: int = 22
    # Called with BGR preview frame (already resized small)
    preview_cb: Callable[[np.ndarray], None] | None = None
    # Optional: returns RGBA numpy overlay matching capture size
    overlay_provider: Callable[[], np.ndarray | None] | None = None


class ScreenRecorder:
    def __init__(self, **kwargs) -> None:
        # Backward-compatible constructor used by old UI
        if "hwnd" in kwargs and "target" not in kwargs:
            hwnd = int(kwargs.get("hwnd") or 0)
            if hwnd > 0:
                kwargs["target"] = {"hwnd": hwnd, "kind": "window"}
            else:
                mons = get_monitors()
                kwargs["target"] = mons[0] if mons else None
        color = kwargs.pop("highlight_color", None)
        if color and "cursor_color_bgr" not in kwargs:
            # may be RGBA or RGB
            if len(color) >= 3:
                # PIL RGB -> BGR
                kwargs["cursor_color_bgr"] = (int(color[2]), int(color[1]), int(color[0]))
        # draw_overlay widget support
        draw_overlay = kwargs.pop("draw_overlay", None)
        if draw_overlay is not None and "overlay_provider" not in kwargs:

            def _prov():
                pil = getattr(draw_overlay, "overlay_pil", None)
                if pil is None:
                    return None
                try:
                    arr = np.array(pil)
                    if arr.ndim == 3 and arr.shape[2] == 4:
                        return arr
                except Exception:
                    return None
                return None

            kwargs["overlay_provider"] = _prov

        self.cfg = RecorderConfig(
            target=kwargs.get("target"),
            mic_idx=kwargs.get("mic_idx"),
            sys_idx=kwargs.get("sys_idx"),
            fps=int(kwargs.get("fps") or 24),
            resolution=str(kwargs.get("resolution") or "1080p"),
            highlight_cursor=bool(kwargs.get("highlight_cursor", True)),
            cursor_color_bgr=kwargs.get("cursor_color_bgr", (0, 255, 255)),
            cursor_radius=int(kwargs.get("cursor_radius") or 22),
            preview_cb=kwargs.get("preview_cb"),
            overlay_provider=kwargs.get("overlay_provider"),
        )
        res_map = {
            "720p": (1280, 720),
            "1080p": (1920, 1080),
            "1440p": (2560, 1440),
            "2k": (2560, 1440),
            "4k": (3840, 2160),
            "2160p": (3840, 2160),
        }
        self.target_size = res_map.get(str(self.cfg.resolution).lower(), (1920, 1080))

        self.is_recording = False
        self.is_paused = False
        self.duration_seconds = 0.0
        self._t0 = 0.0
        self._pause_acc = 0.0
        self._pause_at = 0.0

        self._work_dir = Path(tempfile.mkdtemp(prefix="qpp_rec_"))
        self.temp_video = str(self._work_dir / "video.mp4")
        self.temp_audio = str(self._work_dir / "audio.wav")

        self.video_thread: threading.Thread | None = None
        self.audio_recorder: AudioRecorder | None = None
        self._ffmpeg: subprocess.Popen | None = None
        self._last_preview_t = 0.0
        self._error = ""
        self._finalize_lock = threading.Lock()
        self._finalized = False
        try:
            os.chmod(self._work_dir, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass

    # --- control ---
    def start(self) -> None:
        self.is_recording = True
        self.is_paused = False
        self.duration_seconds = 0.0
        self._t0 = time.monotonic()
        self._pause_acc = 0.0
        self._pause_at = 0.0
        self._error = ""

        if self.cfg.mic_idx is not None or self.cfg.sys_idx is not None:
            self.audio_recorder = AudioRecorder(self.cfg.mic_idx, self.cfg.sys_idx, self.temp_audio)
            # Hold audio WAV writing until the very first video frame is ready so A/V start at 0ms offset
            self.audio_recorder.set_capture_gate(False)
            self.audio_recorder.start()

        self.video_thread = threading.Thread(target=self._video_loop, daemon=True, name="RecVideo")
        self.video_thread.start()

    def pause(self) -> None:
        if self.is_paused:
            return
        self.is_paused = True
        self._pause_at = time.monotonic()
        if self.audio_recorder:
            self.audio_recorder.pause()

    def resume(self) -> None:
        if not self.is_paused:
            return
        self.is_paused = False
        self._pause_acc += time.monotonic() - self._pause_at
        if self.audio_recorder:
            self.audio_recorder.resume()

    def _stop_capture(self) -> None:
        self.is_recording = False
        if self.video_thread:
            self.video_thread.join(timeout=8.0)
        if self.audio_recorder:
            self.audio_recorder.stop()
        if self._ffmpeg:
            try:
                if self._ffmpeg.stdin:
                    self._ffmpeg.stdin.close()
            except Exception:
                pass
            try:
                self._ffmpeg.wait(timeout=15)
            except Exception:
                try:
                    self._ffmpeg.kill()
                except Exception:
                    pass
            self._ffmpeg = None

    def stop(self, final_output_path: str) -> str:
        """Stop capture and mux to an explicitly selected output path."""
        with self._finalize_lock:
            if self._finalized:
                return "录制会话已经结束"
            self._stop_capture()

            out = Path(final_output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            has_audio = os.path.exists(self.temp_audio) and os.path.getsize(self.temp_audio) > 44
            has_video = os.path.exists(self.temp_video) and os.path.getsize(self.temp_video) > 1000

            if not has_video:
                self._finalized = True
                self._cleanup_temp()
                return self._error or "录制失败：没有生成视频帧。"

            ok = fast_mux(self.temp_video, self.temp_audio if has_audio else None, str(out))
            self._finalized = True
            self._cleanup_temp()
            if ok and out.exists():
                return f"已保存：{out}"
            return f"保存失败（{self._error or 'mux error'}）"

    def discard(self) -> str:
        """Stop capture and destroy its private work directory without muxing."""
        with self._finalize_lock:
            if self._finalized:
                return "录制会话已经结束"
            self._stop_capture()
            self._finalized = True
            self._cleanup_temp()
            return "已取消保存"

    def _cleanup_temp(self) -> None:
        try:
            shutil.rmtree(self._work_dir, ignore_errors=True)
        except Exception:
            pass

    def _update_duration(self) -> None:
        if not self.is_recording:
            return
        if self.is_paused:
            self.duration_seconds = max(0.0, self._pause_at - self._t0 - self._pause_acc)
        else:
            self.duration_seconds = max(0.0, time.monotonic() - self._t0 - self._pause_acc)

    _CACHED_ENCODER: tuple[str, list[str]] | None = None

    @classmethod
    def prewarm_encoder_async(cls) -> None:
        """Probe hardware H.264 encoder in background so recording starts with 0ms delay."""
        if cls._CACHED_ENCODER is not None or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return

        def _worker() -> None:
            try:
                cls._select_video_encoder(_ffmpeg_bin())
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True, name="EncoderProbe").start()

    @classmethod
    def _select_video_encoder(cls, ffmpeg: str) -> tuple[str, list[str]]:
        """Auto-probe low-CPU hardware H.264 encoders (NVENC/QSV/AMF), fallback to libx264 ultrafast."""
        if cls._CACHED_ENCODER is not None:
            return cls._CACHED_ENCODER

        cpu_threads = str(max(2, min(4, (os.cpu_count() or 4) // 2)))
        libx264_entry = (
            "libx264",
            ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "23", "-threads", cpu_threads, "-pix_fmt", "yuv420p"],
        )
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            cls._CACHED_ENCODER = libx264_entry
            return cls._CACHED_ENCODER

        candidates: list[tuple[str, list[str]]] = [
            ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "24", "-b:v", "0", "-pix_fmt", "yuv420p"]),
            ("h264_qsv", ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "24", "-pix_fmt", "yuv420p"]),
            ("h264_amf", ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23", "-pix_fmt", "yuv420p"]),
            libx264_entry,
        ]
        for name, enc_args in candidates:
            if name == "libx264":
                cls._CACHED_ENCODER = (name, enc_args)
                return cls._CACHED_ENCODER
            probe_out = None
            try:
                fd, probe_out = tempfile.mkstemp(prefix="qpp_enc_", suffix=".mp4")
                os.close(fd)
                r = subprocess.run(
                    [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=24:d=0.1", *enc_args, probe_out],
                    capture_output=True,
                    timeout=5,
                    **_silent_subprocess_kwargs(),
                )
                if r.returncode == 0 and os.path.exists(probe_out) and os.path.getsize(probe_out) > 200:
                    cls._CACHED_ENCODER = (name, enc_args)
                    return cls._CACHED_ENCODER
            except Exception:
                pass
            finally:
                if probe_out:
                    try:
                        os.unlink(probe_out)
                    except OSError:
                        pass
        cls._CACHED_ENCODER = candidates[-1]
        return cls._CACHED_ENCODER

    def _start_ffmpeg(self, w: int, h: int) -> bool:
        try:
            ffmpeg = _ffmpeg_bin()
        except RuntimeError as exc:
            self._error = str(exc)
            return False
        _enc_name, enc_args = self._select_video_encoder(ffmpeg)
        cmd = [
            ffmpeg,
            "-y",
            "-f",
            "rawvideo",
            "-vcodec",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{w}x{h}",
            "-r",
            str(self.cfg.fps),
            "-i",
            "-",
            "-an",
            *enc_args,
            "-movflags",
            "+faststart",
            self.temp_video,
        ]
        try:
            self._ffmpeg = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_silent_subprocess_kwargs(),
            )
            return True
        except Exception as exc:
            self._error = f"ffmpeg 启动失败: {exc}"
            try:
                import sys as _sys
                if _sys.stderr: _sys.stderr.write(f'{str(self._error)}\n')
            except Exception: pass
            return False

    def _video_loop(self) -> None:
        try:
            self._capture_loop()
        except Exception as exc:
            self._error = f"屏幕采集失败：{exc}"
        finally:
            self.is_recording = False

    def _capture_loop(self) -> None:
        tw, th = self.target_size
        # ensure even dimensions for yuv420p
        tw -= tw % 2
        th -= th % 2
        self.target_size = (tw, th)

        use_ffmpeg = self._start_ffmpeg(tw, th)
        writer = None
        if not use_ffmpeg:
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            writer = cv2.VideoWriter(self.temp_video, fourcc, self.cfg.fps, (tw, th))
            if not writer.isOpened():
                self._error = "无法打开视频写入器"
                self.is_recording = False
                return

        fps = max(1, int(self.cfg.fps))
        frame_delay = 1.0 / fps
        frames_written = 0
        av_started = False
        last_frame_at = time.monotonic()

        sct_ctx = None
        try:
            if mss is not None:
                try:
                    sct_ctx = mss.mss()
                except Exception:
                    sct_ctx = None

            while self.is_recording:
                self._update_duration()
                if self.is_paused:
                    last_frame_at = time.monotonic()
                    time.sleep(0.05)
                    continue

                region = resolve_region(self.cfg.target)
                try:
                    frame = capture_bgr(region, target=self.cfg.target, sct=sct_ctx)
                except TypeError:
                    # Compatible with tests monkeypatching capture_bgr without sct kwarg
                    frame = capture_bgr(region, target=self.cfg.target)
                if frame is None:
                    if time.monotonic() - last_frame_at > 5:
                        self._error = "连续五秒无法捕获画面，请重新选择有效的屏幕或窗口"
                        break
                    time.sleep(0.02)
                    continue
                last_frame_at = time.monotonic()

                # Start A/V clocks simultaneously on the very first captured frame (0ms skew)
                if not av_started:
                    av_started = True
                    self._t0 = time.monotonic()
                    self._pause_acc = 0.0
                    if self.audio_recorder:
                        self.audio_recorder.set_capture_gate(True)

                # Overlay annotations (skip entirely when no strokes exist)
                if self.cfg.overlay_provider:
                    try:
                        ov = self.cfg.overlay_provider()
                        if ov is not None:
                            frame = blend_overlay_rgba(frame, ov)
                    except Exception:
                        pass

                if self.cfg.highlight_cursor:
                    draw_cursor_highlight(
                        frame,
                        region,
                        color_bgr=self.cfg.cursor_color_bgr,
                        radius=self.cfg.cursor_radius,
                    )

                if frame.shape[1] != tw or frame.shape[0] != th:
                    frame = cv2.resize(frame, (tw, th), interpolation=cv2.INTER_LINEAR)

                # Wall-clock CFR pacing: write exact frame count matching elapsed time so A/V stays locked
                rec_elapsed = max(0.0, time.monotonic() - self._t0 - self._pause_acc)
                target_frames = max(1, int(rec_elapsed * fps) + 1)
                repeat_count = max(1, min(target_frames - frames_written, fps))

                try:
                    if self._ffmpeg and self._ffmpeg.stdin:
                        raw_bytes = frame.tobytes()
                        for _ in range(repeat_count):
                            self._ffmpeg.stdin.write(raw_bytes)
                    elif writer is not None:
                        for _ in range(repeat_count):
                            writer.write(frame)
                    frames_written += repeat_count
                except Exception as exc:
                    self._error = f"写帧失败: {exc}"
                    break

                # Preview ~6 fps
                now_mono = time.monotonic()
                if self.cfg.preview_cb and (now_mono - self._last_preview_t) > 0.16:
                    self._last_preview_t = now_mono
                    try:
                        small = cv2.resize(frame, (320, 180), interpolation=cv2.INTER_LINEAR)
                        self.cfg.preview_cb(small)
                    except Exception:
                        pass

                # Sleep precisely until next scheduled frame timestamp
                next_due = frames_written * frame_delay
                now_elapsed = max(0.0, time.monotonic() - self._t0 - self._pause_acc)
                sleep_for = next_due - now_elapsed
                if sleep_for > 0.001:
                    time.sleep(min(frame_delay, sleep_for))
        finally:
            if sct_ctx is not None:
                try:
                    sct_ctx.close()
                except Exception:
                    pass

        if writer is not None:
            writer.release()
        if self._ffmpeg and self._ffmpeg.stdin:
            try:
                self._ffmpeg.stdin.close()
            except Exception:
                pass
            try:
                self._ffmpeg.wait(timeout=20)
            except Exception:
                try:
                    self._ffmpeg.kill()
                except Exception:
                    pass
            self._ffmpeg = None
        if frames_written == 0 and not self._error:
            self._error = "未捕获到任何画面"


def fast_mux(video_path: str, audio_path: str | None, output_path: str) -> bool:
    """Mux with stream copy for video — nearly instant."""
    try:
        ffmpeg = _ffmpeg_bin()
        if audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) > 44:
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                video_path,
                "-i",
                audio_path,
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                "-movflags",
                "+faststart",
                output_path,
            ]
        else:
            cmd = [
                ffmpeg,
                "-y",
                "-i",
                video_path,
                "-c:v",
                "copy",
                "-an",
                "-movflags",
                "+faststart",
                output_path,
            ]
        r = subprocess.run(
            cmd,
            capture_output=True,
            timeout=120,
            **_silent_subprocess_kwargs(),
        )
        if r.returncode == 0 and os.path.exists(output_path):
            return True
        # fallback copy video only
        shutil.copy2(video_path, output_path)
        return os.path.exists(output_path)
    except Exception as exc:
        try:
            import sys as _sys
            if _sys.stderr: _sys.stderr.write(f'{str(f"mux failed: {exc}")}\n')
        except Exception: pass
        try:
            shutil.copy2(video_path, output_path)
            return True
        except Exception:
            return False


# Keep old name used elsewhere
merge_audio_video = fast_mux
