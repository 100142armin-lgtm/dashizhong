"""Zero-dependency Windows Core Audio WASAPI Loopback capture via ctypes COM.

Captures real-time system audio directly from ANY active Windows playback endpoint —
including Bluetooth headphones, USB headsets, HDMI monitors, speakers, and virtual
mixers — without needing Realtek Stereo Mix or Virtual Audio Cable.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Callable

import numpy as np

# ---------------------------------------------------------------------------
# COM / WASAPI Constants & Structures
# ---------------------------------------------------------------------------

HRESULT = wintypes.LONG
CLSCTX_ALL = 23
E_RENDER = 0
E_CONSOLE = 0
DEVICE_STATE_ACTIVE = 0x00000001
STGM_READ = 0x00000000

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "GUID":
        s = text.strip().strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("val", ctypes.c_void_p),
        ("val2", ctypes.c_void_p),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", wintypes.WORD),
        ("dwChannelMask", wintypes.DWORD),
        ("SubFormat", GUID),
    ]


CLSID_MMDeviceEnumerator = GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioClient = GUID.from_str("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.from_str("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_str("00000003-0000-0010-8000-00AA00389B71")
KSDATAFORMAT_SUBTYPE_PCM = GUID.from_str("00000001-0000-0010-8000-00AA00389B71")
PKEY_Device_FriendlyName = PROPERTYKEY(
    GUID.from_str("A45C254E-DF1C-4EFD-8020-67D146A850E0"), 14
)


def _vtbl_fn(ptr: int, idx: int, restype, *argtypes):
    p_vtbl = ctypes.cast(ctypes.c_void_p(ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(p_vtbl[0][idx])


def _com_release(ptr: int) -> None:
    if ptr:
        try:
            _vtbl_fn(ptr, 2, ctypes.c_ulong)(ctypes.c_void_p(ptr))
        except Exception:
            pass


def _guid_eq(a: GUID, b: GUID) -> bool:
    return ctypes.string_at(ctypes.byref(a), 16) == ctypes.string_at(ctypes.byref(b), 16)


def _create_enumerator() -> int:
    ole32 = ctypes.windll.ole32
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    out = ctypes.c_void_p(0)
    hr = int(
        ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(out),
        )
    )
    if hr < 0 or not out.value:
        raise OSError(f"无法创建 MMDeviceEnumerator (0x{hr & 0xFFFFFFFF:08X})")
    return int(out.value)


def _get_device_id_and_name(dev_ptr: int) -> tuple[str, str]:
    ole32 = ctypes.windll.ole32
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]

    dev_id = ""
    id_ptr = ctypes.c_wchar_p(None)
    try:
        fn_get_id = _vtbl_fn(dev_ptr, 5, HRESULT, ctypes.POINTER(ctypes.c_wchar_p))
        if int(fn_get_id(ctypes.c_void_p(dev_ptr), ctypes.byref(id_ptr))) >= 0 and id_ptr.value:
            dev_id = str(id_ptr.value)
    finally:
        if id_ptr:
            try:
                ole32.CoTaskMemFree(ctypes.cast(id_ptr, ctypes.c_void_p))
            except Exception:
                pass

    name = dev_id
    store_ptr = ctypes.c_void_p(0)
    try:
        fn_open_ps = _vtbl_fn(dev_ptr, 4, HRESULT, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
        if int(fn_open_ps(ctypes.c_void_p(dev_ptr), STGM_READ, ctypes.byref(store_ptr))) >= 0 and store_ptr.value:
            pv = PROPVARIANT()
            fn_get_val = _vtbl_fn(
                int(store_ptr.value), 5, HRESULT, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)
            )
            if int(fn_get_val(store_ptr, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv))) >= 0:
                if pv.vt == 31 and pv.val:  # VT_LPWSTR
                    name = ctypes.wstring_at(pv.val)
                ole32.PropVariantClear(ctypes.byref(pv))
    except Exception:
        pass
    finally:
        if store_ptr.value:
            _com_release(int(store_ptr.value))
    return dev_id, name


def is_wasapi_loopback_id(device_id) -> bool:
    return isinstance(device_id, str) and device_id.startswith("wasapi:")


def list_loopback_devices() -> list[dict]:
    """Return active Windows playback endpoints usable for WASAPI loopback capture."""
    if sys.platform != "win32":
        return []
    ole32 = ctypes.windll.ole32
    co_inited = False
    try:
        hr_init = int(ole32.CoInitializeEx(None, 0x0))  # COINIT_MULTITHREADED
        co_inited = hr_init in (0, 1)
    except Exception:
        pass

    enum_ptr = 0
    coll_ptr = 0
    default_id = ""
    default_name = ""
    out: list[dict] = []
    try:
        enum_ptr = _create_enumerator()

        # Resolve current default render endpoint
        def_dev = ctypes.c_void_p(0)
        fn_def = _vtbl_fn(enum_ptr, 4, HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        if int(fn_def(ctypes.c_void_p(enum_ptr), E_RENDER, E_CONSOLE, ctypes.byref(def_dev))) >= 0 and def_dev.value:
            try:
                default_id, default_name = _get_device_id_and_name(int(def_dev.value))
            finally:
                _com_release(int(def_dev.value))

        # First choice: auto-follow current Windows playback device (works with Bluetooth/USB/speakers!)
        auto_label = (
            f"🔊 当前播放设备：{default_name} (WASAPI 环回)"
            if default_name
            else "🔊 自动跟随当前播放设备 (WASAPI 环回)"
        )
        out.append(
            {
                "index": "wasapi:default",
                "name": auto_label,
                "host": "WASAPI Loopback",
                "samplerate": 48000,
                "is_loopback": True,
            }
        )

        # Enumerate all active render devices
        coll_out = ctypes.c_void_p(0)
        fn_enum = _vtbl_fn(
            enum_ptr, 3, HRESULT, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(fn_enum(ctypes.c_void_p(enum_ptr), E_RENDER, DEVICE_STATE_ACTIVE, ctypes.byref(coll_out))) >= 0 and coll_out.value:
            coll_ptr = int(coll_out.value)
            count = wintypes.UINT(0)
            fn_cnt = _vtbl_fn(coll_ptr, 3, HRESULT, ctypes.POINTER(wintypes.UINT))
            if int(fn_cnt(ctypes.c_void_p(coll_ptr), ctypes.byref(count))) >= 0:
                fn_item = _vtbl_fn(coll_ptr, 4, HRESULT, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
                for i in range(int(count.value)):
                    d_out = ctypes.c_void_p(0)
                    if int(fn_item(ctypes.c_void_p(coll_ptr), wintypes.UINT(i), ctypes.byref(d_out))) >= 0 and d_out.value:
                        try:
                            did, dname = _get_device_id_and_name(int(d_out.value))
                            if did and dname:
                                prefix = "🎧 " if any(k in dname.lower() for k in ("head", "air", "bud", "ear", "蓝牙", "耳机")) else "🔈 "
                                out.append(
                                    {
                                        "index": f"wasapi:{did}",
                                        "name": f"{prefix}{dname} (WASAPI 环回)",
                                        "host": "WASAPI Loopback",
                                        "samplerate": 48000,
                                        "is_loopback": True,
                                    }
                                )
                        finally:
                            _com_release(int(d_out.value))
    except Exception:
        return []
    finally:
        _com_release(coll_ptr)
        _com_release(enum_ptr)
        if co_inited:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass
    return out


class WasapiLoopbackStream:
    """sounddevice.InputStream-compatible WASAPI loopback stream for any playback endpoint.

    Captures stereo float32 audio continuously, automatically injecting aligned silence
    when the playback endpoint is idle so A/V recording never drifts.
    """

    def __init__(
        self,
        device_token: str,
        callback: Callable[[np.ndarray, int, None, int], None],
        emit_silence: bool = True,
    ) -> None:
        self.device_token = str(device_token or "wasapi:default")
        self.callback = callback
        self.emit_silence = bool(emit_silence)
        self.samplerate: int = 48000
        self.channels: int = 2
        self._stop_evt = threading.Event()
        self._ready_evt = threading.Event()
        self._init_error: Exception | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._ready_evt.clear()
        self._init_error = None
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="WasapiLoopbackCapture"
        )
        self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        if self._init_error is not None:
            raise self._init_error

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def close(self) -> None:
        self.stop()
        self._thread = None

    @staticmethod
    def _query_default_render_id(enum_ptr: int) -> str:
        dev_out = ctypes.c_void_p(0)
        try:
            fn_def = _vtbl_fn(
                enum_ptr, 4, HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = int(fn_def(ctypes.c_void_p(enum_ptr), E_RENDER, E_CONSOLE, ctypes.byref(dev_out)))
            if hr >= 0 and dev_out.value:
                did, _name = _get_device_id_and_name(int(dev_out.value))
                return did
        except Exception:
            pass
        finally:
            if dev_out.value:
                _com_release(int(dev_out.value))
        return ""

    @staticmethod
    def _resample_stereo_f32(stereo: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        if src_rate == dst_rate or len(stereo) <= 1:
            return stereo
        new_len = max(1, int(round(len(stereo) * (dst_rate / float(src_rate)))))
        x_old = np.linspace(0.0, 1.0, len(stereo), endpoint=False)
        x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
        left = np.interp(x_new, x_old, stereo[:, 0])
        right = np.interp(x_new, x_old, stereo[:, 1])
        return np.column_stack((left, right)).astype(np.float32)

    @staticmethod
    def _open_endpoint(enum_ptr: int, target_id: str) -> dict:
        """Open a WASAPI loopback capture client for the requested or default playback endpoint."""
        ole32 = ctypes.windll.ole32
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

        dev_ptr = 0
        client_ptr = 0
        cap_ptr = 0
        mix_ptr = ctypes.c_void_p(0)
        try:
            dev_out = ctypes.c_void_p(0)
            if target_id == "default" or not target_id:
                fn_def = _vtbl_fn(
                    enum_ptr, 4, HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                )
                hr = int(fn_def(ctypes.c_void_p(enum_ptr), E_RENDER, E_CONSOLE, ctypes.byref(dev_out)))
            else:
                fn_get = _vtbl_fn(enum_ptr, 5, HRESULT, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))
                hr = int(fn_get(ctypes.c_void_p(enum_ptr), target_id, ctypes.byref(dev_out)))
                if hr < 0 or not dev_out.value:
                    fn_def = _vtbl_fn(
                        enum_ptr, 4, HRESULT, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                    )
                    hr = int(fn_def(ctypes.c_void_p(enum_ptr), E_RENDER, E_CONSOLE, ctypes.byref(dev_out)))

            if hr < 0 or not dev_out.value:
                raise OSError(f"无法找到系统播放设备 (0x{hr & 0xFFFFFFFF:08X})")
            dev_ptr = int(dev_out.value)
            active_id, _active_name = _get_device_id_and_name(dev_ptr)

            ac_out = ctypes.c_void_p(0)
            fn_act = _vtbl_fn(
                dev_ptr,
                3,
                HRESULT,
                ctypes.POINTER(GUID),
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = int(
                fn_act(
                    ctypes.c_void_p(dev_ptr),
                    ctypes.byref(IID_IAudioClient),
                    CLSCTX_ALL,
                    None,
                    ctypes.byref(ac_out),
                )
            )
            if hr < 0 or not ac_out.value:
                raise OSError(f"激活 IAudioClient 失败 (0x{hr & 0xFFFFFFFF:08X})")
            client_ptr = int(ac_out.value)

            fn_mix = _vtbl_fn(client_ptr, 8, HRESULT, ctypes.POINTER(ctypes.c_void_p))
            hr = int(fn_mix(ctypes.c_void_p(client_ptr), ctypes.byref(mix_ptr)))
            if hr < 0 or not mix_ptr.value:
                raise OSError(f"获取混音格式失败 (0x{hr & 0xFFFFFFFF:08X})")

            wfx = ctypes.cast(mix_ptr, ctypes.POINTER(WAVEFORMATEX)).contents
            src_channels = max(1, int(wfx.nChannels))
            src_rate = max(8000, int(wfx.nSamplesPerSec))
            bits = int(wfx.wBitsPerSample)
            fmt_tag = int(wfx.wFormatTag)
            is_float = fmt_tag == WAVE_FORMAT_IEEE_FLOAT
            if fmt_tag == WAVE_FORMAT_EXTENSIBLE:
                wfxe = ctypes.cast(mix_ptr, ctypes.POINTER(WAVEFORMATEXTENSIBLE)).contents
                is_float = _guid_eq(wfxe.SubFormat, KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)

            buffer_100ns = 1_000_000  # 100ms
            fn_init = _vtbl_fn(
                client_ptr,
                3,
                HRESULT,
                ctypes.c_int,
                wintypes.DWORD,
                ctypes.c_longlong,
                ctypes.c_longlong,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            hr = int(
                fn_init(
                    ctypes.c_void_p(client_ptr),
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK,
                    buffer_100ns,
                    0,
                    mix_ptr,
                    None,
                )
            )
            if hr < 0:
                raise OSError(f"初始化 WASAPI 环回失败 (0x{hr & 0xFFFFFFFF:08X})")

            cap_out = ctypes.c_void_p(0)
            fn_svc = _vtbl_fn(
                client_ptr, 14, HRESULT, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
            )
            hr = int(
                fn_svc(ctypes.c_void_p(client_ptr), ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap_out))
            )
            if hr < 0 or not cap_out.value:
                raise OSError(f"获取 IAudioCaptureClient 失败 (0x{hr & 0xFFFFFFFF:08X})")
            cap_ptr = int(cap_out.value)

            fn_start = _vtbl_fn(client_ptr, 10, HRESULT)
            hr = int(fn_start(ctypes.c_void_p(client_ptr)))
            if hr < 0:
                raise OSError(f"启动 WASAPI 环回失败 (0x{hr & 0xFFFFFFFF:08X})")

            return {
                "dev_ptr": dev_ptr,
                "client_ptr": client_ptr,
                "cap_ptr": cap_ptr,
                "mix_ptr": mix_ptr,
                "active_id": active_id,
                "src_channels": src_channels,
                "src_rate": src_rate,
                "bits": bits,
                "is_float": is_float,
                "block_bytes": src_channels * max(1, bits // 8),
                "fn_next_pkt": _vtbl_fn(cap_ptr, 5, HRESULT, ctypes.POINTER(wintypes.UINT)),
                "fn_get_buf": _vtbl_fn(
                    cap_ptr,
                    3,
                    HRESULT,
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(wintypes.UINT),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.POINTER(ctypes.c_uint64),
                    ctypes.POINTER(ctypes.c_uint64),
                ),
                "fn_rel_buf": _vtbl_fn(cap_ptr, 4, HRESULT, wintypes.UINT),
            }
        except Exception:
            if mix_ptr.value:
                try:
                    ole32.CoTaskMemFree(mix_ptr)
                except Exception:
                    pass
            _com_release(cap_ptr)
            _com_release(client_ptr)
            _com_release(dev_ptr)
            raise

    @staticmethod
    def _close_endpoint(ep: dict | None) -> None:
        if not ep:
            return
        ole32 = ctypes.windll.ole32
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        client_ptr = ep.get("client_ptr", 0)
        if client_ptr:
            try:
                _vtbl_fn(client_ptr, 11, HRESULT)(ctypes.c_void_p(client_ptr))
            except Exception:
                pass
        mix_ptr = ep.get("mix_ptr")
        if mix_ptr and mix_ptr.value:
            try:
                ole32.CoTaskMemFree(mix_ptr)
            except Exception:
                pass
        _com_release(ep.get("cap_ptr", 0))
        _com_release(client_ptr)
        _com_release(ep.get("dev_ptr", 0))

    def _run(self) -> None:
        ole32 = ctypes.windll.ole32
        co_inited = False
        try:
            hr_init = int(ole32.CoInitializeEx(None, 0x0))
            co_inited = hr_init in (0, 1)
        except Exception:
            pass

        enum_ptr = 0
        ep: dict | None = None
        try:
            enum_ptr = _create_enumerator()
            target_id = self.device_token[len("wasapi:") :] if self.device_token.startswith("wasapi:") else "default"
            follow_default = target_id == "default" or not target_id

            ep = self._open_endpoint(enum_ptr, target_id)
            self.samplerate = ep["src_rate"]
            self.channels = 2
            self._ready_evt.set()

            last_emit_t = time.monotonic()
            last_device_check_t = last_emit_t

            while not self._stop_evt.is_set():
                now = time.monotonic()
                need_reopen = ep is None

                # Auto hot-swap when Windows default playback device changes (e.g. Bluetooth disconnect/switch)
                if follow_default and ep is not None and (now - last_device_check_t) >= 1.0:
                    last_device_check_t = now
                    cur_def_id = self._query_default_render_id(enum_ptr)
                    if cur_def_id and cur_def_id != ep["active_id"]:
                        need_reopen = True

                if need_reopen:
                    self._close_endpoint(ep)
                    ep = None
                    try:
                        ep = self._open_endpoint(enum_ptr, "default" if follow_default else target_id)
                        last_device_check_t = time.monotonic()
                    except Exception:
                        ep = None

                got_packet = False
                if ep is not None:
                    while not self._stop_evt.is_set():
                        pkt_len = wintypes.UINT(0)
                        hr_pkt = int(ep["fn_next_pkt"](ctypes.c_void_p(ep["cap_ptr"]), ctypes.byref(pkt_len)))
                        if hr_pkt < 0:
                            # Endpoint invalidated (e.g. headset unplugged mid-recording) -> hot-swap next tick
                            self._close_endpoint(ep)
                            ep = None
                            break
                        if pkt_len.value == 0:
                            break
                        data_ptr = ctypes.c_void_p(0)
                        num_frames = wintypes.UINT(0)
                        flags = wintypes.DWORD(0)
                        dev_pos = ctypes.c_uint64(0)
                        qpc_pos = ctypes.c_uint64(0)
                        hr_gb = int(
                            ep["fn_get_buf"](
                                ctypes.c_void_p(ep["cap_ptr"]),
                                ctypes.byref(data_ptr),
                                ctypes.byref(num_frames),
                                ctypes.byref(flags),
                                ctypes.byref(dev_pos),
                                ctypes.byref(qpc_pos),
                            )
                        )
                        if hr_gb < 0:
                            self._close_endpoint(ep)
                            ep = None
                            break
                        n_frames = int(num_frames.value)
                        try:
                            if n_frames > 0:
                                got_packet = True
                                if (flags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                                    stereo = np.zeros((n_frames, 2), dtype=np.float32)
                                else:
                                    raw = ctypes.string_at(data_ptr.value, n_frames * ep["block_bytes"])
                                    stereo = self._decode_to_stereo_f32(
                                        raw, n_frames, ep["src_channels"], ep["bits"], ep["is_float"]
                                    )
                                if ep["src_rate"] != self.samplerate:
                                    stereo = self._resample_stereo_f32(stereo, ep["src_rate"], self.samplerate)
                                last_emit_t = time.monotonic()
                                self.callback(stereo, len(stereo), None, 0)
                        finally:
                            ep["fn_rel_buf"](ctypes.c_void_p(ep["cap_ptr"]), num_frames)

                if not got_packet:
                    now = time.monotonic()
                    dt = now - last_emit_t
                    # Wait 150ms before injecting silence so Bluetooth A2DP packet jitter
                    # never cuts active audio with zero-blocks.
                    if self.emit_silence and dt >= 0.15:
                        sil_frames = min(int(self.samplerate * 0.15), max(1, int(round(dt * self.samplerate))))
                        last_emit_t = now
                        self.callback(np.zeros((sil_frames, 2), dtype=np.float32), sil_frames, None, 0)
                    self._stop_evt.wait(0.01)
        except Exception as exc:
            self._init_error = exc
            self._ready_evt.set()
        finally:
            self._close_endpoint(ep)
            _com_release(enum_ptr)
            if co_inited:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass

    @staticmethod
    def _decode_to_stereo_f32(
        raw: bytes, n_frames: int, channels: int, bits: int, is_float: bool
    ) -> np.ndarray:
        if is_float and bits == 32:
            arr = np.frombuffer(raw, dtype=np.float32).reshape((n_frames, channels))
        elif bits == 16:
            arr = np.frombuffer(raw, dtype=np.int16).reshape((n_frames, channels)).astype(np.float32) / 32768.0
        elif bits == 32:
            arr = np.frombuffer(raw, dtype=np.int32).reshape((n_frames, channels)).astype(np.float32) / 2147483648.0
        else:
            return np.zeros((n_frames, 2), dtype=np.float32)

        if channels == 1:
            return np.column_stack((arr[:, 0], arr[:, 0])).astype(np.float32, copy=False)
        if channels == 2:
            return arr.copy()
        # Downmix multichannel (e.g. 7.1 virtual gaming devices) cleanly to stereo
        left = arr[:, 0::2].mean(axis=1)
        right = arr[:, 1::2].mean(axis=1)
        return np.clip(np.column_stack((left, right)), -1.0, 1.0).astype(np.float32)
