from __future__ import annotations

import ctypes
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Callable

import numpy as np
from PySide6.QtCore import QEventLoop, QThread, QTimer, QUrl
from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat

try:
    import lameenc
    HAS_LAMEENC = True
except ImportError:
    HAS_LAMEENC = False

try:
    import python_stretch as _ps
    HAS_SIGNALSMITH = True
except ImportError:
    _ps = None
    HAS_SIGNALSMITH = False


TARGET_SR = 44100
TARGET_CH = 2


def _load_native_signalsmith():
    base = Path(__file__).resolve().parent
    lib_name = (
        "signalsmith_rt.dll" if sys.platform == "win32"
        else ("libsignalsmith_rt.dylib" if sys.platform == "darwin" else "libsignalsmith_rt.so")
    )
    lib_path = base / lib_name
    if not lib_path.is_file():
        return None
    try:
        lib = ctypes.CDLL(str(lib_path))
        lib.ss_create.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.ss_create.restype = ctypes.c_void_p

        lib.ss_destroy.argtypes = [ctypes.c_void_p]
        lib.ss_destroy.restype = None

        lib.ss_reset.argtypes = [ctypes.c_void_p]
        lib.ss_reset.restype = None

        lib.ss_set_transpose.argtypes = [ctypes.c_void_p, ctypes.c_float]
        lib.ss_set_transpose.restype = None

        lib.ss_process.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
        ]
        lib.ss_process.restype = ctypes.c_int

        lib.ss_flush.argtypes = [
            ctypes.c_void_p,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
        ]
        lib.ss_flush.restype = ctypes.c_int
        return lib
    except Exception:
        return None


_NATIVE_SS_LIB = _load_native_signalsmith()
HAS_NATIVE_SIGNALSMITH = _NATIVE_SS_LIB is not None


class _NativeSignalsmith:
    """Потоковый C++ движок Signalsmith Stretch (снимает GIL на время расчёта)."""

    def __init__(self, channels: int, sample_rate: int):
        self._lib = _NATIVE_SS_LIB
        self._channels = channels
        self._sr = sample_rate
        self._handle = self._lib.ss_create(channels, sample_rate)
        self._last_pitch = 0.0
        self._out_buf = np.zeros((0, channels), dtype=np.float32)

    def reset(self) -> None:
        if self._handle:
            self._lib.ss_reset(self._handle)

    def set_pitch(self, semitones: float) -> None:
        if self._handle and abs(semitones - self._last_pitch) > 1e-5:
            self._last_pitch = float(semitones)
            self._lib.ss_set_transpose(self._handle, float(semitones))

    def process(self, samples: np.ndarray, speed: float) -> np.ndarray:
        if not self._handle or samples.shape[0] == 0:
            return np.zeros((0, self._channels), dtype=np.float32)
        in_arr = np.ascontiguousarray(samples, dtype=np.float32)
        n_in = in_arr.shape[0]
        max_out = max(64, int(math.ceil(n_in / max(0.25, speed))) + 4096)
        if self._out_buf.shape[0] < max_out:
            self._out_buf = np.empty((max_out, self._channels), dtype=np.float32)
        written = self._lib.ss_process(
            self._handle,
            in_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            n_in,
            ctypes.c_float(speed),
            self._out_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            max_out,
        )
        return self._out_buf[:written].copy() if written > 0 else np.zeros((0, self._channels), dtype=np.float32)

    def flush(self, speed: float) -> np.ndarray:
        if not self._handle:
            return np.zeros((0, self._channels), dtype=np.float32)
        max_out = 16384
        if self._out_buf.shape[0] < max_out:
            self._out_buf = np.empty((max_out, self._channels), dtype=np.float32)
        written = self._lib.ss_flush(
            self._handle,
            ctypes.c_float(speed),
            self._out_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            max_out,
        )
        return self._out_buf[:written].copy() if written > 0 else np.zeros((0, self._channels), dtype=np.float32)

    def __del__(self):
        if getattr(self, "_handle", None):
            try:
                self._lib.ss_destroy(self._handle)
            except Exception:
                pass
            self._handle = None


def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def probe_audio_stream_info(path: str) -> tuple[int, int]:
    """Возвращает (sample_rate, bitrate_kbps). Для lossless-форматов bitrate_kbps == 0."""
    ext = Path(path).suffix.lower()
    is_lossless = ext in {".wav", ".flac", ".alac", ".aiff"}
    sr = 44100
    bitrate_kbps = 0

    try:
        import mutagen
        audio = mutagen.File(path)
        if audio is not None and audio.info is not None:
            sr = int(getattr(audio.info, "sample_rate", 0) or sr)
            if not is_lossless:
                br = int(getattr(audio.info, "bitrate", 0) or 0)
                if br > 0:
                    bitrate_kbps = max(32, int(round(br / 1000)))
            return sr, bitrate_kbps
    except Exception:
        pass

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout:
                info = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                streams = info.get("streams") or []
                fmt = info.get("format") or {}
                ast = next((s for s in streams if s.get("codec_type") == "audio"), None)
                if ast:
                    sr = int(ast.get("sample_rate") or sr)
                    if not is_lossless:
                        br = int(ast.get("bit_rate") or fmt.get("bit_rate") or 0)
                        if br > 0:
                            bitrate_kbps = max(32, int(round(br / 1000)))
        except Exception:
            pass

    return sr, bitrate_kbps


def _ensure_channels(arr: np.ndarray, channels: int) -> np.ndarray:
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.shape[1] == channels:
        return arr
    if arr.shape[1] == 1 and channels == 2:
        return np.repeat(arr, 2, axis=1)
    if arr.shape[1] > channels:
        return arr[:, :channels]
    return np.pad(arr, ((0, 0), (0, channels - arr.shape[1])))


def _resample_linear(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or samples.shape[0] <= 1:
        return samples
    n_out = max(1, int(round(samples.shape[0] * (dst_sr / src_sr))))
    x_old = np.linspace(0.0, samples.shape[0] - 1, samples.shape[0], dtype=np.float64)
    x_new = np.linspace(0.0, samples.shape[0] - 1, n_out, dtype=np.float64)
    out = np.empty((n_out, samples.shape[1]), dtype=np.float32)
    for c in range(samples.shape[1]):
        out[:, c] = np.interp(x_new, x_old, samples[:, c]).astype(np.float32)
    return out


def _resample_cubic(samples: np.ndarray, n_out: int) -> np.ndarray:
    n_in = samples.shape[0]
    if n_in <= 1 or n_out <= 1 or n_in == n_out:
        return samples
    x = np.linspace(0.0, n_in - 1, n_out, dtype=np.float64)
    i0 = np.clip(np.floor(x).astype(np.int64), 0, n_in - 1)
    t = (x - i0).astype(np.float32)[:, None]

    im1 = np.clip(i0 - 1, 0, n_in - 1)
    ip1 = np.clip(i0 + 1, 0, n_in - 1)
    ip2 = np.clip(i0 + 2, 0, n_in - 1)

    ym1, y0, y1, y2 = samples[im1], samples[i0], samples[ip1], samples[ip2]
    t2 = t * t
    t3 = t2 * t
    out = 0.5 * (
        (2.0 * y0)
        + (-ym1 + y1) * t
        + (2.0 * ym1 - 5.0 * y0 + 4.0 * y1 - y2) * t2
        + (-ym1 + 3.0 * y0 - 3.0 * y1 + y2) * t3
    )
    return np.clip(out, -1.0, 1.0).astype(np.float32)


def _wav_bytes_to_float32(raw: bytes, sw: int, ch: int, sr: int, target_sr: int, channels: int) -> np.ndarray:
    if not raw:
        return np.zeros((0, channels), dtype=np.float32)
    if sw == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        vals = b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16)
        vals = np.where(vals & 0x800000, vals - 0x1000000, vals)
        arr = vals.astype(np.float32) / 8388608.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError("Неподдерживаемая разрядность WAV")

    frames = arr.size // ch
    arr = arr[: frames * ch].reshape(frames, ch)
    arr = _ensure_channels(arr, channels)
    if sr != target_sr:
        arr = _resample_linear(arr, sr, target_sr)
    return arr.astype(np.float32)


def _decode_wav_slice(
    path: str, start_s: float | None, end_s: float | None, target_sr: int, channels: int
) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        nframes = wf.getnframes()

        s_frame = max(0, int((start_s or 0.0) * sr))
        e_frame = nframes if end_s is None else min(nframes, max(s_frame, int(round(end_s * sr))))
        wf.setpos(min(s_frame, nframes))
        raw = wf.readframes(max(0, e_frame - s_frame))

    return _wav_bytes_to_float32(raw, sw, ch, sr, target_sr, channels), target_sr


def _decode_ffmpeg_slice(
    path: str, start_s: float | None, end_s: float | None, target_sr: int, channels: int
) -> tuple[np.ndarray, int] | None:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    cmd = [ffmpeg, "-v", "error", "-vn", "-sn", "-dn"]
    if start_s is not None and start_s > 0:
        cmd += ["-ss", f"{start_s:.6f}"]
    if end_s is not None:
        cmd += ["-to", f"{end_s:.6f}"]
    cmd += ["-i", path, "-f", "f32le", "-ac", str(channels), "-ar", str(target_sr), "pipe:1"]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=600,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    arr = np.frombuffer(proc.stdout, dtype=np.float32)
    frames = arr.size // channels
    return arr[: frames * channels].reshape(frames, channels).copy(), target_sr


def _decode_qt_slice(
    path: str, start_s: float | None, end_s: float | None, target_sr: int, channels: int
) -> tuple[np.ndarray, int]:
    result_holder: dict[str, object] = {"chunks": [], "error": None}

    class _DecodeThread(QThread):
        def run(self):
            loop = QEventLoop()
            decoder = QAudioDecoder()
            fmt = QAudioFormat()
            fmt.setSampleRate(target_sr)
            fmt.setChannelCount(channels)
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            decoder.setAudioFormat(fmt)
            decoder.setSource(QUrl.fromLocalFile(path))

            start_us = int((start_s or 0.0) * 1_000_000)
            end_us = int(end_s * 1_000_000) if end_s is not None else None
            chunks: list[np.ndarray] = []

            def on_buffer():
                while decoder.bufferAvailable():
                    buf = decoder.read()
                    if not buf.isValid():
                        continue
                    b_start = buf.startTime()
                    b_dur = buf.duration()
                    b_end = b_start + max(0, b_dur)

                    if end_us is not None and b_start >= end_us:
                        decoder.stop()
                        loop.quit()
                        return
                    if b_end <= start_us:
                        continue

                    raw = bytes(buf.data())
                    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    frames = arr.size // channels
                    if frames <= 0:
                        continue
                    arr = arr[: frames * channels].reshape(frames, channels)

                    s_cut = 0
                    e_cut = frames
                    if b_start < start_us:
                        s_cut = min(frames, int(round((start_us - b_start) / 1_000_000 * target_sr)))
                    if end_us is not None and b_end > end_us:
                        e_cut = max(s_cut, frames - int(round((b_end - end_us) / 1_000_000 * target_sr)))
                    if e_cut > s_cut:
                        chunks.append(arr[s_cut:e_cut].copy())

            def on_error(_err):
                result_holder["error"] = decoder.errorString() or "Ошибка декодирования Qt"
                loop.quit()

            decoder.bufferReady.connect(on_buffer)
            decoder.finished.connect(loop.quit)
            decoder.error.connect(on_error)

            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(60000)

            decoder.start()
            loop.exec()
            decoder.stop()
            result_holder["chunks"] = chunks

    thr = _DecodeThread()
    thr.start()
    thr.wait()

    if result_holder["error"] and not result_holder["chunks"]:
        raise ValueError(str(result_holder["error"]))

    chunks: list[np.ndarray] = result_holder["chunks"]  # type: ignore[assignment]
    if not chunks:
        return np.zeros((0, channels), dtype=np.float32), target_sr
    return np.concatenate(chunks, axis=0), target_sr


def decode_audio_slice(
    path: str,
    start_s: float | None = None,
    end_s: float | None = None,
    target_sr: int = TARGET_SR,
    channels: int = TARGET_CH,
) -> tuple[np.ndarray, int]:
    """Декодирует в память только заданный диапазон [start_s, end_s] (или весь файл)."""
    if Path(path).suffix.lower() == ".wav":
        try:
            return _decode_wav_slice(path, start_s, end_s, target_sr, channels)
        except Exception:
            pass

    ff = _decode_ffmpeg_slice(path, start_s, end_s, target_sr, channels)
    if ff is not None:
        return ff

    return _decode_qt_slice(path, start_s, end_s, target_sr, channels)


class StreamingAudioSource:
    """Потоковый декодер без загрузки всего файла в память, с мгновенным стартом и перемоткой."""

    MAX_BUFFERED_FRAMES = TARGET_SR * 6

    def __init__(
        self,
        path: str,
        start_s: float = 0.0,
        end_s: float | None = None,
        target_sr: int = TARGET_SR,
        channels: int = TARGET_CH,
    ):
        self.path = path
        self.target_sr = target_sr
        self.channels = channels
        self._start_s = max(0.0, float(start_s))
        self._end_s = float(end_s) if end_s is not None else None

        self._lock = threading.Lock()
        self._ready_evt = threading.Event()
        self._queue: deque[np.ndarray] = deque()
        self._queued_frames = 0
        self._eof = False
        self._error: str | None = None
        self._stop_evt = threading.Event()
        self._generation = 0

        self._wav: wave.Wave_read | None = None
        self._wav_meta: tuple[int, int, int, int] | None = None
        self._wav_frame = 0
        self._wav_end_frame = 0

        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._qt_thread: QThread | None = None

        self._open_from(self._start_s)

    def _open_from(self, start_s: float) -> None:
        self._close_backend()
        with self._lock:
            self._queue.clear()
            self._queued_frames = 0
            self._eof = False
            self._error = None
            self._generation += 1
            gen = self._generation
        self._ready_evt.clear()
        self._stop_evt.clear()
        self._start_s = max(0.0, float(start_s))

        if Path(self.path).suffix.lower() == ".wav":
            try:
                wf = wave.open(self.path, "rb")
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                sr = wf.getframerate()
                nframes = wf.getnframes()
                if sw not in (1, 2, 3, 4):
                    wf.close()
                    raise ValueError("Unsupported WAV width")
                s_frame = max(0, min(nframes, int(round(self._start_s * sr))))
                e_frame = nframes if self._end_s is None else min(nframes, max(s_frame, int(round(self._end_s * sr))))
                wf.setpos(s_frame)
                self._wav = wf
                self._wav_meta = (ch, sw, sr, nframes)
                self._wav_frame = s_frame
                self._wav_end_frame = e_frame
                if s_frame >= e_frame:
                    self._eof = True
                self._ready_evt.set()
                return
            except Exception:
                self._wav = None
                self._wav_meta = None

        ffmpeg = find_ffmpeg()
        if ffmpeg:
            self._start_ffmpeg_reader(ffmpeg, gen)
            return

        self._start_qt_reader(gen)

    def wait_ready(self, timeout_s: float = 0.08) -> None:
        self._ready_evt.wait(timeout=timeout_s)

    def _start_ffmpeg_reader(self, ffmpeg: str, gen: int) -> None:
        cmd = [ffmpeg, "-v", "error", "-vn", "-sn", "-dn"]
        if self._start_s > 0:
            cmd += ["-ss", f"{self._start_s:.6f}"]
        if self._end_s is not None:
            cmd += ["-to", f"{self._end_s:.6f}"]
        cmd += ["-i", self.path, "-f", "f32le", "-ac", str(self.channels), "-ar", str(self.target_sr), "pipe:1"]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._proc = proc
        frame_bytes = self.channels * 4
        first_chunk_bytes = 4096 * frame_bytes
        chunk_bytes = 8192 * frame_bytes

        def reader():
            try:
                assert proc.stdout is not None
                want = first_chunk_bytes
                leftover = b""
                while not self._stop_evt.is_set():
                    with self._lock:
                        if gen != self._generation:
                            return
                        too_full = self._queued_frames >= self.MAX_BUFFERED_FRAMES
                    if too_full:
                        time.sleep(0.01)
                        continue
                    data = proc.stdout.read(want)
                    want = chunk_bytes
                    if not data:
                        break
                    buf = leftover + data
                    usable = (len(buf) // frame_bytes) * frame_bytes
                    leftover = buf[usable:]
                    if usable > 0:
                        arr = np.frombuffer(buf[:usable], dtype=np.float32).reshape(-1, self.channels).copy()
                        with self._lock:
                            if gen != self._generation:
                                return
                            self._queue.append(arr)
                            self._queued_frames += arr.shape[0]
                        self._ready_evt.set()
            except Exception as exc:
                with self._lock:
                    if gen == self._generation:
                        self._error = str(exc)
            finally:
                with self._lock:
                    if gen == self._generation:
                        self._eof = True
                self._ready_evt.set()

        self._thread = threading.Thread(target=reader, daemon=True)
        self._thread.start()

    def _start_qt_reader(self, gen: int) -> None:
        source_ref = self
        start_us = int(self._start_s * 1_000_000)
        end_us = int(self._end_s * 1_000_000) if self._end_s is not None else None

        class _QtStreamThread(QThread):
            def run(self):
                loop = QEventLoop()
                decoder = QAudioDecoder()
                fmt = QAudioFormat()
                fmt.setSampleRate(source_ref.target_sr)
                fmt.setChannelCount(source_ref.channels)
                fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
                decoder.setAudioFormat(fmt)
                decoder.setSource(QUrl.fromLocalFile(source_ref.path))

                def on_buffer():
                    while decoder.bufferAvailable():
                        if source_ref._stop_evt.is_set():
                            decoder.stop()
                            loop.quit()
                            return
                        buf = decoder.read()
                        if not buf.isValid():
                            continue
                        b_start = buf.startTime()
                        b_dur = buf.duration()
                        b_end = b_start + max(0, b_dur)
                        if end_us is not None and b_start >= end_us:
                            decoder.stop()
                            loop.quit()
                            return
                        if b_end <= start_us:
                            continue

                        raw = bytes(buf.data())
                        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                        frames = arr.size // source_ref.channels
                        if frames <= 0:
                            continue
                        arr = arr[: frames * source_ref.channels].reshape(frames, source_ref.channels)
                        s_cut = 0
                        e_cut = frames
                        if b_start < start_us:
                            s_cut = min(frames, int(round((start_us - b_start) / 1_000_000 * source_ref.target_sr)))
                        if end_us is not None and b_end > end_us:
                            e_cut = max(s_cut, frames - int(round((b_end - end_us) / 1_000_000 * source_ref.target_sr)))
                        if e_cut > s_cut:
                            chunk = arr[s_cut:e_cut].copy()
                            with source_ref._lock:
                                if gen != source_ref._generation:
                                    decoder.stop()
                                    loop.quit()
                                    return
                                source_ref._queue.append(chunk)
                                source_ref._queued_frames += chunk.shape[0]
                            source_ref._ready_evt.set()

                def on_error(_err):
                    with source_ref._lock:
                        if gen == source_ref._generation:
                            source_ref._error = decoder.errorString() or "Ошибка декодирования Qt"
                    source_ref._ready_evt.set()
                    loop.quit()

                poll = QTimer()
                poll.setInterval(20)
                poll.timeout.connect(lambda: (decoder.stop(), loop.quit()) if source_ref._stop_evt.is_set() else None)
                poll.start()

                decoder.bufferReady.connect(on_buffer)
                decoder.finished.connect(loop.quit)
                decoder.error.connect(on_error)
                decoder.start()
                loop.exec()
                poll.stop()
                decoder.stop()
                with source_ref._lock:
                    if gen == source_ref._generation:
                        source_ref._eof = True
                source_ref._ready_evt.set()

        thr = _QtStreamThread()
        self._qt_thread = thr
        thr.start()

    def seek(self, start_s: float) -> None:
        self._open_from(start_s)

    def set_end(self, end_s: float | None, current_pos_s: float) -> None:
        new_end = float(end_s) if end_s is not None else None
        if new_end == self._end_s:
            return
        self._end_s = new_end
        if self._wav is not None and self._wav_meta is not None:
            _ch, _sw, sr, nframes = self._wav_meta
            self._wav_end_frame = nframes if new_end is None else min(nframes, max(self._wav_frame, int(round(new_end * sr))))
            if self._wav_frame >= self._wav_end_frame:
                self._eof = True
        else:
            self._open_from(current_pos_s)

    def read_available(self, max_frames: int = 4096) -> np.ndarray:
        if self._wav is not None and self._wav_meta is not None:
            if self._eof or self._wav_frame >= self._wav_end_frame:
                self._eof = True
                return np.zeros((0, self.channels), dtype=np.float32)
            ch, sw, sr, _nframes = self._wav_meta
            src_frames = max(1, int(math.ceil(max_frames * (sr / self.target_sr))))
            to_read = min(src_frames, self._wav_end_frame - self._wav_frame)
            raw = self._wav.readframes(to_read)
            self._wav_frame += to_read
            if self._wav_frame >= self._wav_end_frame or not raw:
                self._eof = True
            return _wav_bytes_to_float32(raw, sw, ch, sr, self.target_sr, self.channels)

        out: list[np.ndarray] = []
        got = 0
        with self._lock:
            while self._queue and got < max_frames:
                head = self._queue[0]
                need = max_frames - got
                if head.shape[0] <= need:
                    self._queue.popleft()
                    self._queued_frames -= head.shape[0]
                    out.append(head)
                    got += head.shape[0]
                else:
                    out.append(head[:need])
                    self._queue[0] = head[need:]
                    self._queued_frames -= need
                    got += need
        if not out:
            return np.zeros((0, self.channels), dtype=np.float32)
        return out[0] if len(out) == 1 else np.concatenate(out, axis=0)

    def is_eof(self) -> bool:
        if self._wav is not None:
            return self._eof
        with self._lock:
            return self._eof and self._queued_frames == 0

    def last_error(self) -> str | None:
        with self._lock:
            return self._error

    def _close_backend(self) -> None:
        self._stop_evt.set()
        if self._wav is not None:
            try:
                self._wav.close()
            except Exception:
                pass
            self._wav = None
            self._wav_meta = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=0.2)
            self._thread = None
        if self._qt_thread is not None:
            self._qt_thread.wait(500)
            self._qt_thread = None

    def close(self) -> None:
        self._close_backend()


class StreamingAudioProcessor:
    """Потоковый процессор: нативный C++ Signalsmith Stretch (при наличии) или встроенный Phase Vocoder."""

    FFT_SIZE = 2048
    HOP_SYN = 512

    def __init__(self, sample_rate: int = TARGET_SR, channels: int = TARGET_CH):
        self.sample_rate = sample_rate
        self.channels = channels
        self._lock = threading.Lock()
        self._semitones = 0.0
        self._speed = 1.0
        self._native = _NativeSignalsmith(channels, sample_rate) if HAS_NATIVE_SIGNALSMITH else None

        self._win = (np.hanning(self.FFT_SIZE) / math.sqrt(1.5)).astype(np.float64)
        self._n_bins = self.FFT_SIZE // 2 + 1
        self._omega = (2.0 * np.pi * np.arange(self._n_bins, dtype=np.float64)) / self.FFT_SIZE
        self._bin_idx = np.arange(self._n_bins, dtype=np.int64)
        self.reset()

    @property
    def speed(self) -> float:
        with self._lock:
            return self._speed

    @property
    def semitones(self) -> float:
        with self._lock:
            return self._semitones

    def set_params(self, semitones: float, speed: float) -> None:
        with self._lock:
            self._semitones = max(-12.0, min(12.0, float(semitones)))
            self._speed = max(0.5, min(2.0, float(speed)))

    def reset(self) -> None:
        self._pv_engaged = False
        if self._native is not None:
            self._native.reset()
        self._in_buf = np.zeros((0, self.channels), dtype=np.float32)
        self._in_read_pos = 0.0
        self._prev_pos = 0
        self._prev_phase: np.ndarray | None = None
        self._prev_mag: np.ndarray | None = None
        self._synth_phase: np.ndarray | None = None
        self._ola_out = np.zeros((self.FFT_SIZE, self.channels), dtype=np.float32)
        self._ola_len = 0
        self._pitch_buf = np.zeros((1, self.channels), dtype=np.float32)
        self._pitch_phase = 1.0

    def _pv_step(self, frame_ch_n: np.ndarray, actual_ha: int) -> np.ndarray:
        X = np.fft.rfft(frame_ch_n.astype(np.float64) * self._win[None, :], axis=-1)
        mag = np.abs(X)
        phase = np.angle(X)

        if self._prev_phase is None or self._synth_phase is None or self._prev_mag is None:
            self._synth_phase = phase.copy()
        else:
            dphi = phase - self._prev_phase - self._omega[None, :] * actual_ha
            dphi = (dphi + np.pi) % (2.0 * np.pi) - np.pi
            true_freq = self._omega[None, :] + dphi / max(1, actual_ha)

            prev_sum = float(np.sum(self._prev_mag)) + 1e-6
            flux = float(np.sum(np.maximum(0.0, mag - self._prev_mag))) / prev_sum

            if flux > 0.35:
                self._synth_phase = phase.copy()
            else:
                cand = self._synth_phase + self.HOP_SYN * true_freq
                m_sum = mag.sum(axis=0)
                is_peak = np.zeros(self._n_bins, dtype=bool)
                is_peak[1:-1] = (m_sum[1:-1] > m_sum[:-2]) & (m_sum[1:-1] >= m_sum[2:])
                peaks = np.flatnonzero(is_peak)
                if peaks.size == 0:
                    self._synth_phase = cand
                else:
                    mids = (peaks[:-1] + peaks[1:]) // 2
                    p_for_bin = peaks[np.searchsorted(mids, self._bin_idx, side="right")]
                    self._synth_phase = cand[:, p_for_bin] + (phase - phase[:, p_for_bin])

        self._prev_phase = phase
        self._prev_mag = mag

        Y = mag * np.exp(1j * self._synth_phase)
        out = np.fft.irfft(Y, n=self.FFT_SIZE, axis=-1).real * self._win[None, :]
        return out.T.astype(np.float32)

    def _cubic_resample_stream(self, pitch_factor: float, flush: bool) -> np.ndarray:
        avail = self._pitch_buf.shape[0]
        if flush:
            if avail <= 1:
                self._pitch_buf = np.zeros((1, self.channels), dtype=np.float32)
                self._pitch_phase = 1.0
                return np.zeros((0, self.channels), dtype=np.float32)
            pad = np.vstack([self._pitch_buf, self._pitch_buf[-1:], self._pitch_buf[-1:]])
            n_out = max(0, int(math.floor((avail - 1e-6 - self._pitch_phase) / pitch_factor)) + 1)
            if n_out > 0:
                idx_f = self._pitch_phase + np.arange(n_out, dtype=np.float64) * pitch_factor
                i0 = np.clip(np.floor(idx_f).astype(np.int64), 1, avail - 1)
                t = (idx_f - i0).astype(np.float32)[:, None]
                ym1, y0, y1, y2 = pad[i0 - 1], pad[i0], pad[i0 + 1], pad[i0 + 2]
                t2 = t * t
                t3 = t2 * t
                out = 0.5 * (
                    (2.0 * y0)
                    + (-ym1 + y1) * t
                    + (2.0 * ym1 - 5.0 * y0 + 4.0 * y1 - y2) * t2
                    + (-ym1 + 3.0 * y0 - 3.0 * y1 + y2) * t3
                )
            else:
                out = np.zeros((0, self.channels), dtype=np.float32)
            self._pitch_buf = np.zeros((1, self.channels), dtype=np.float32)
            self._pitch_phase = 1.0
            return np.clip(out, -1.0, 1.0).astype(np.float32)

        if avail < 4 or self._pitch_phase >= avail - 2.0001:
            return np.zeros((0, self.channels), dtype=np.float32)

        n_out = int(math.floor((avail - 2.0001 - self._pitch_phase) / pitch_factor)) + 1
        idx_f = self._pitch_phase + np.arange(n_out, dtype=np.float64) * pitch_factor
        i0 = np.floor(idx_f).astype(np.int64)
        t = (idx_f - i0).astype(np.float32)[:, None]

        ym1 = self._pitch_buf[i0 - 1]
        y0 = self._pitch_buf[i0]
        y1 = self._pitch_buf[i0 + 1]
        y2 = self._pitch_buf[i0 + 2]
        t2 = t * t
        t3 = t2 * t
        out = 0.5 * (
            (2.0 * y0)
            + (-ym1 + y1) * t
            + (2.0 * ym1 - 5.0 * y0 + 4.0 * y1 - y2) * t2
            + (-ym1 + 3.0 * y0 - 3.0 * y1 + y2) * t3
        )

        next_phase = idx_f[-1] + pitch_factor
        consume = max(0, int(math.floor(next_phase)) - 1)
        if consume > 0:
            self._pitch_buf = self._pitch_buf[consume:]
            self._pitch_phase = next_phase - consume
        else:
            self._pitch_phase = next_phase

        return np.clip(out, -1.0, 1.0).astype(np.float32)

    def process(self, samples: np.ndarray | None, flush: bool = False) -> np.ndarray:
        with self._lock:
            semitones = self._semitones
            speed = self._speed

        is_identity = (abs(semitones) < 1e-6) and (abs(speed - 1.0) < 1e-4)
        if is_identity and not self._pv_engaged:
            if samples is None or samples.shape[0] == 0:
                return np.zeros((0, self.channels), dtype=np.float32)
            return _ensure_channels(samples.astype(np.float32, copy=False), self.channels)

        self._pv_engaged = True

        # Главный путь: нативный C++ потоковый Signalsmith Stretch
        if self._native is not None:
            self._native.set_pitch(semitones)
            parts: list[np.ndarray] = []
            if samples is not None and samples.shape[0] > 0:
                chunk = _ensure_channels(samples.astype(np.float32, copy=False), self.channels)
                out = self._native.process(chunk, speed)
                if out.shape[0] > 0:
                    parts.append(out)
            if flush:
                tail = self._native.flush(speed)
                if tail.shape[0] > 0:
                    parts.append(tail)
            if not parts:
                return np.zeros((0, self.channels), dtype=np.float32)
            return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=0)

        # Фолбэк: встроенный Phase Vocoder на NumPy
        if samples is not None and samples.shape[0] > 0:
            chunk = _ensure_channels(samples.astype(np.float32, copy=False), self.channels)
            self._in_buf = np.concatenate([self._in_buf, chunk], axis=0) if self._in_buf.shape[0] else chunk

        pitch_factor = 2.0 ** (semitones / 12.0)
        stretch_speed = speed / pitch_factor
        ha_float = max(1.0, self.HOP_SYN * stretch_speed)

        if flush and 0 < self._in_buf.shape[0] - int(round(self._in_read_pos)) < self.FFT_SIZE:
            need_pad = int(round(self._in_read_pos)) + self.FFT_SIZE - self._in_buf.shape[0]
            self._in_buf = np.pad(self._in_buf, ((0, need_pad), (0, 0)))

        stretched_chunks: list[np.ndarray] = []
        while self._in_buf.shape[0] - int(round(self._in_read_pos)) >= self.FFT_SIZE:
            pos = int(round(self._in_read_pos))
            actual_ha = max(1, pos - self._prev_pos) if self._prev_phase is not None else self.HOP_SYN
            frame = self._in_buf[pos : pos + self.FFT_SIZE]
            synth = self._pv_step(frame.T, actual_ha)
            self._prev_pos = pos

            self._ola_out += synth
            self._ola_len = self.FFT_SIZE
            stretched_chunks.append(self._ola_out[: self.HOP_SYN].copy())

            self._ola_out[: -self.HOP_SYN] = self._ola_out[self.HOP_SYN :]
            self._ola_out[-self.HOP_SYN :] = 0.0
            self._ola_len = max(0, self._ola_len - self.HOP_SYN)
            self._in_read_pos += ha_float

        trim = max(0, int(self._in_read_pos) - self.FFT_SIZE)
        if trim > 0:
            self._in_buf = self._in_buf[trim:]
            self._in_read_pos -= trim
            self._prev_pos -= trim

        if flush and self._ola_len > 0:
            stretched_chunks.append(self._ola_out[: self._ola_len].copy())
            self._ola_out.fill(0.0)
            self._ola_len = 0

        if stretched_chunks:
            new_stretched = (
                stretched_chunks[0] if len(stretched_chunks) == 1 else np.concatenate(stretched_chunks, axis=0)
            )
            self._pitch_buf = np.concatenate([self._pitch_buf, new_stretched], axis=0)

        return self._cubic_resample_stream(pitch_factor, flush)


def _time_stretch_pv(samples: np.ndarray, speed: float) -> np.ndarray:
    if abs(speed - 1.0) < 1e-4 or samples.shape[0] < 2048:
        return samples
    proc = StreamingAudioProcessor(TARGET_SR, samples.shape[1])
    proc._native = None  # для статической офлайн-ветки PV
    ha_float = max(1.0, proc.HOP_SYN * speed)
    n_in, ch = samples.shape
    padded = np.pad(samples, ((0, proc.FFT_SIZE), (0, 0)))

    chunks: list[np.ndarray] = []
    pos_f = 0.0
    prev_pos = 0
    ola = np.zeros((proc.FFT_SIZE, ch), dtype=np.float32)

    while pos_f < n_in:
        pos = int(round(pos_f))
        actual_ha = max(1, pos - prev_pos) if proc._prev_phase is not None else proc.HOP_SYN
        frame = padded[pos : pos + proc.FFT_SIZE]
        synth = proc._pv_step(frame.T, actual_ha)
        prev_pos = pos
        ola += synth
        chunks.append(ola[: proc.HOP_SYN].copy())
        ola[: -proc.HOP_SYN] = ola[proc.HOP_SYN :]
        ola[-proc.HOP_SYN :] = 0.0
        pos_f += ha_float

    if not chunks:
        return samples
    out = np.concatenate(chunks, axis=0)
    target_len = max(1, int(round(n_in / speed)))
    return np.clip(out[:target_len], -1.0, 1.0).astype(np.float32)


def process_audio(
    samples: np.ndarray,
    sample_rate: int,
    semitones: float = 0.0,
    speed: float = 1.0,
    engine: str = "auto",
) -> np.ndarray:
    if samples.shape[0] == 0:
        return samples
    if abs(semitones) < 1e-6 and abs(speed - 1.0) < 1e-4:
        return samples

    if engine != "pv" and HAS_SIGNALSMITH and _ps is not None:
        ch = samples.shape[1]
        stretch = _ps.Signalsmith.Stretch()
        stretch.preset(ch, sample_rate)
        if abs(semitones) >= 1e-6:
            stretch.setTransposeSemitones(float(semitones), 8000.0 / sample_rate)
        stretch.timeFactor = 1.0 / max(0.25, float(speed))
        arr = np.ascontiguousarray(samples.T, dtype=np.float32)
        out = stretch.process(arr)
        return np.clip(out.T, -1.0, 1.0).astype(np.float32)

    if engine != "pv" and HAS_NATIVE_SIGNALSMITH:
        nat = _NativeSignalsmith(samples.shape[1], sample_rate)
        nat.set_pitch(semitones)
        parts = [nat.process(samples, speed), nat.flush(speed)]
        out = np.concatenate([p for p in parts if p.shape[0] > 0], axis=0)
        target_len = max(1, int(round(samples.shape[0] / speed)))
        return np.clip(out[:target_len], -1.0, 1.0).astype(np.float32)

    pitch_factor = 2.0 ** (semitones / 12.0)
    stretch_speed = speed / pitch_factor

    work = _time_stretch_pv(samples, stretch_speed)

    if abs(semitones) >= 1e-6:
        n_out = max(1, int(round(work.shape[0] / pitch_factor)))
        work = _resample_cubic(work, n_out)

    return np.clip(work, -1.0, 1.0).astype(np.float32)


def export_audio(
    samples: np.ndarray,
    sample_rate: int,
    dst_path: str | Path,
    progress_cb: Callable[[int], None] | None = None,
    mp3_bitrate: int = 192,
    target_sample_rate: int = 0,
) -> None:
    """Запись WAV/MP3 (и других форматов при наличии ffmpeg) атомарно через временный файл."""
    if target_sample_rate > 0 and target_sample_rate != sample_rate and samples.shape[0] > 1:
        samples = _resample_linear(samples, sample_rate, target_sample_rate)
        sample_rate = target_sample_rate

    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = dst.suffix.lower()

    pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    tmp_path: str | None = None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    br = max(64, min(320, int(mp3_bitrate)))

    try:
        safe_prefix = (dst.stem.encode("utf-8")[:40].decode("utf-8", errors="ignore") or "tmp") + "_"
        with tempfile.NamedTemporaryFile(
            dir=str(dst.parent), prefix=safe_prefix, suffix=ext or ".wav", delete=False
        ) as tmp:
            tmp_path = tmp.name

        if ext == ".wav":
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(pcm16.shape[1])
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                total = pcm16.shape[0]
                step = max(1, total // 10)
                for i in range(0, total, step):
                    wf.writeframes(pcm16[i : i + step].tobytes())
                    if progress_cb:
                        progress_cb(min(95, 50 + int(45 * (i + step) / max(1, total))))
        elif ext == ".mp3":
            if HAS_LAMEENC:
                enc = lameenc.Encoder()
                enc.set_bit_rate(br)
                enc.set_in_sample_rate(sample_rate)
                enc.set_channels(pcm16.shape[1])
                enc.set_quality(2)
                enc.silence()

                total = pcm16.shape[0]
                chunk_frames = max(1152 * 16, total // 15)
                with open(tmp_path, "wb") as f:
                    for i in range(0, total, chunk_frames):
                        chunk = np.ascontiguousarray(pcm16[i : i + chunk_frames]).tobytes()
                        data = enc.encode(chunk)
                        if data:
                            f.write(data)
                        if progress_cb:
                            progress_cb(min(94, 50 + int(44 * (i + chunk_frames) / max(1, total))))
                    tail = enc.flush()
                    if tail:
                        f.write(tail)
            else:
                ffmpeg = find_ffmpeg()
                if not ffmpeg:
                    raise RuntimeError("Для экспорта в MP3 установите пакет lameenc (pip install lameenc) или ffmpeg.")
                proc = subprocess.run(
                    [
                        ffmpeg, "-y", "-v", "error",
                        "-f", "s16le", "-ar", str(sample_rate), "-ac", str(pcm16.shape[1]),
                        "-i", "pipe:0", "-codec:a", "libmp3lame", "-b:a", f"{br}k", tmp_path,
                    ],
                    input=pcm16.tobytes(),
                    capture_output=True,
                    timeout=600,
                    creationflags=creationflags,
                )
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.decode("utf-8", errors="replace") or "Ошибка кодирования MP3")
        else:
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                raise RuntimeError(f"Экспорт в формат {ext} требует установленный ffmpeg. Используйте .wav или .mp3.")
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error",
                    "-f", "s16le", "-ar", str(sample_rate), "-ac", str(pcm16.shape[1]),
                    "-i", "pipe:0", tmp_path,
                ],
                input=pcm16.tobytes(),
                capture_output=True,
                timeout=600,
                creationflags=creationflags,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.decode("utf-8", errors="replace") or "Ошибка экспорта")

        if progress_cb:
            progress_cb(98)
        for attempt in range(5):
            try:
                os.replace(tmp_path, dst)
                tmp_path = None
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03)
        if progress_cb:
            progress_cb(100)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass