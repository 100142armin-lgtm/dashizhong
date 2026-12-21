"""Bounded, in-memory audio metering. No files and no speaker playback."""
import threading
import time

import numpy as np


class AudioLevels:
    def __init__(self):
        self._lock = threading.Lock()
        self._latest = {}

    def feed(self, source, data, status=None):
        # Called by PortAudio: never call Qt or retain the input buffer.
        samples = np.asarray(data)
        if samples.size == 0:
            return
        if samples.ndim == 1:
            samples = samples[:, None]
        samples = np.nan_to_num(samples[:, :2], nan=0.0, posinf=1.0, neginf=-1.0)
        rows = []
        for channel in samples.T:
            amplitude = np.abs(channel)
            peak = float(amplitude.max())
            rms = float(np.sqrt(np.mean(channel.astype(np.float64) ** 2)))
            # 48 peak-envelope bins preserve brief peaks and opposite-phase stereo.
            bins = tuple(float(x.max()) for x in np.array_split(amplitude, min(48, len(channel))))
            rows.append((peak, rms, bins))
        snapshot = (time.monotonic(), tuple(rows), bool(status))
        with self._lock:
            self._latest[source] = snapshot

    def snapshot(self, source):
        with self._lock:
            return self._latest.get(source)


class AudioPreview:
    """Own all preview device lifecycle operations on one background thread."""
    def __init__(self, sd, mic_idx, sys_idx):
        self.levels = AudioLevels()
        self.errors = {}
        self.opened = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(sd, mic_idx, sys_idx),
                                        daemon=True, name='AudioPreview')
        self._thread.start()

    def stop(self):
        self._stop.set()

    @property
    def alive(self):
        return self._thread.is_alive()

    @property
    def stopping(self):
        return self._stop.is_set()

    def wait_closed(self):
        # Only for explicit application shutdown, never a device-switch click.
        self._thread.join()

    def _run(self, sd, mic_idx, sys_idx):
        streams = []
        try:
            for source, device in (('mic', mic_idx), ('sys', sys_idx)):
                if device is None or self._stop.is_set():
                    continue
                stream = None
                try:
                    def callback(data, frames, timing, status, key=source):
                        if not self._stop.is_set():
                            self.levels.feed(key, data, status)

                    if isinstance(device, str) and device.startswith('wasapi:'):
                        import wasapi_loopback

                        stream = wasapi_loopback.WasapiLoopbackStream(
                            device, callback, emit_silence=True
                        )
                        stream.start()
                        streams.append(stream)
                        self.opened.add(source)
                        continue

                    dev_info = sd.query_devices(device) or {}
                    channels = 1 if source == 'mic' else min(2, max(1, int(
                        dev_info.get('max_input_channels') or 2)))
                    rates = []
                    dev_sr = int(round(float(dev_info.get('default_samplerate') or 0)))
                    if dev_sr >= 8000:
                        rates.append(dev_sr)
                    for r in (44100, 48000, 16000):
                        if r not in rates:
                            rates.append(r)

                    last_exc = None
                    for sr in rates:
                        try:
                            stream = sd.InputStream(device=device, channels=channels,
                                                    samplerate=sr, callback=callback)
                            stream.start()
                            last_exc = None
                            break
                        except Exception as exc:
                            last_exc = exc
                            stream = None
                    if last_exc is not None or stream is None:
                        raise last_exc if last_exc is not None else RuntimeError('无法打开音频预览')
                    streams.append(stream)
                    self.opened.add(source)
                except Exception as exc:
                    self.errors[source] = str(exc)
            while not self._stop.wait(0.1):
                pass
        finally:
            for stream in streams:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
