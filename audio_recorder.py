from __future__ import annotations

import threading
import time
import wave
import queue
from contextlib import closing
from pathlib import Path


FIRST_AUDIO_FRAME_TIMEOUT_SECONDS = 0.75


def _start_stream_with_audio(stream, first_frame: threading.Event, timeout: float) -> None:
    try:
        stream.start()
        if not first_frame.wait(timeout):
            raise RuntimeError(
                "Le microphone ne fournit aucune donnée audio. "
                "Vérifiez sa connexion et sélectionnez le bon périphérique dans le menu Micro de DrFloW."
            )
    except Exception:
        try:
            stream.close()
        except Exception:
            pass
        raise


class AudioRecorder:
    def __init__(self, *, sample_rate: int = 16000, channels: int = 1, device=None):
        self.sample_rate = sample_rate
        self.channels = channels
        self.device = normalize_input_device(device)

    def record_array(self, seconds: float):
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError("sounddevice n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        frames = max(1, int(float(seconds) * self.sample_rate))
        recording = sd.rec(
            frames,
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            device=self.device,
        )
        sd.wait()
        return recording

    def stop(self) -> None:
        try:
            import sounddevice as sd

            sd.stop()
        except Exception:
            pass

    def write_wav(self, path: str | Path, audio) -> Path:
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)

        clipped = np.clip(audio, -1.0, 1.0)
        pcm16 = (clipped * 32767).astype(np.int16)
        with wave.open(str(destination), "wb") as wav:
            wav.setnchannels(self.channels)
            wav.setsampwidth(2)
            wav.setframerate(self.sample_rate)
            wav.writeframes(pcm16.tobytes())
        return destination

    def tail(self, audio, seconds: float):
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        frames = max(0, int(float(seconds) * self.sample_rate))
        if frames <= 0 or audio is None or len(audio) == 0:
            return np.empty((0, self.channels), dtype="float32")
        return audio[-frames:].copy()

    def concat(self, left, right):
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        if left is None or len(left) == 0:
            return right
        if right is None or len(right) == 0:
            return left
        return np.concatenate([left, right], axis=0)


class PushToTalkRecorder:
    FIRST_FRAME_TIMEOUT_SECONDS = FIRST_AUDIO_FRAME_TIMEOUT_SECONDS

    def __init__(self, *, sample_rate: int = 16000, channels: int = 1, device=None):
        self.sample_rate = sample_rate
        self.channels = channels
        self.device = normalize_input_device(device)
        self._lock = threading.Lock()
        self._frames = []
        self._stream = None
        self._started_at = 0.0
        self._first_frame = threading.Event()

    def start(self) -> None:
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError("sounddevice n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        if self._stream is not None:
            return

        with self._lock:
            self._frames = []
        self._first_frame.clear()

        def on_audio(indata, _frames, _time_info, _status):
            if indata is None or len(indata) == 0:
                return
            with self._lock:
                self._frames.append(indata.copy())
            self._first_frame.set()

        stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            device=self.device,
            callback=on_audio,
        )
        self._started_at = 0.0
        started_at = time.perf_counter()
        _start_stream_with_audio(stream, self._first_frame, self.FIRST_FRAME_TIMEOUT_SECONDS)
        self._started_at = started_at
        self._stream = stream

    def stop(self):
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        with self._lock:
            frames = list(self._frames)
            self._frames = []

        if not frames:
            return np.empty((0, self.channels), dtype="float32")
        return np.concatenate(frames, axis=0)

    def duration_seconds(self) -> float:
        if not self._started_at:
            return 0.0
        return max(0.0, time.perf_counter() - self._started_at)


class StreamingAudioRecorder:
    """Continuous local microphone stream yielding ordered NumPy chunks."""

    def __init__(self, *, sample_rate: int = 16000, channels: int = 1, device=None, block_seconds: float = 0.25):
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.device = normalize_input_device(device)
        self.block_seconds = max(0.05, float(block_seconds))
        self._queue: queue.Queue = queue.Queue()
        self._stream = None
        self._started_at = 0.0

    def start(self) -> float:
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError("sounddevice n’est pas installé. Lance `pip install -r requirements.txt`.") from exc

        if self._stream is not None:
            return self._started_at
        self._queue = queue.Queue()
        first_frame = threading.Event()

        def on_audio(indata, _frames, _time_info, status):
            if status:
                self._queue.put(("status", str(status)))
            if indata is not None and len(indata):
                self._queue.put(("audio", indata.copy()))
                first_frame.set()

        stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            device=self.device,
            blocksize=max(1, int(self.sample_rate * self.block_seconds)),
            callback=on_audio,
        )
        started_at = time.monotonic()
        timeout = max(FIRST_AUDIO_FRAME_TIMEOUT_SECONDS, 2 * self.block_seconds)
        _start_stream_with_audio(stream, first_frame, timeout)
        self._started_at = started_at
        self._stream = stream
        return started_at

    def read(self, timeout: float = 0.5):
        try:
            kind, value = self._queue.get(timeout=max(0.01, float(timeout)))
        except queue.Empty:
            return None
        if kind == "status":
            return None
        return value

    def stop(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def drain(self) -> list:
        chunks = []
        while True:
            try:
                kind, value = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "audio":
                chunks.append(value)
        return chunks


def normalize_input_device(device):
    if device in (None, "", "default"):
        return None
    try:
        return int(device)
    except (TypeError, ValueError):
        return device


def _input_delivers_audio(sd, *, device: int, sample_rate: int) -> bool:
    first_frame = threading.Event()

    def on_audio(indata, _frames, _time_info, _status):
        if indata is not None and len(indata):
            first_frame.set()

    try:
        with closing(sd.InputStream(
            device=device,
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            callback=on_audio,
        )) as stream:
            stream.start()
            return first_frame.wait(FIRST_AUDIO_FRAME_TIMEOUT_SECONDS)
    except Exception:
        return False


def list_input_devices(*, sample_rate: int = 16000) -> list[tuple[str, str]]:
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        sample_rate = int(sample_rate)
    except Exception:
        return []

    try:
        default_input = sd.default.device[0]
    except Exception:
        default_input = None

    options: list[tuple[str, str]] = []
    for index, device in enumerate(devices):
        if device["max_input_channels"] <= 0:
            continue
        if not _input_delivers_audio(sd, device=index, sample_rate=sample_rate):
            continue

        name = str(device.get("name") or f"Micro {index}")
        default_suffix = " (défaut)" if index == default_input else ""
        options.append((f"{index} - {name}{default_suffix}", str(index)))
        if index == default_input:
            options.insert(0, ("Micro par défaut", ""))

    return options
