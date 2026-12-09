from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import wave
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


TARGET_SR = 44100
TARGET_CH = 2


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

    if sw == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        vals = (b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16))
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
    return arr.astype(np.float32), target_sr


def _decode_ffmpeg_slice(
    path: str, start_s: float | None, end_s: float | None, target_sr: int, channels: int
) -> tuple[np.ndarray, int] | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    cmd = [ffmpeg, "-v", "error"]
    if start_s is not None and start_s > 0:
        cmd += ["-ss", f"{start_s:.6f}"]
    if end_s is not None:
        cmd += ["-to", f"{end_s:.6f}"]
    cmd += ["-i", path, "-f", "f32le", "-ac", str(channels), "-ar", str(target_sr), "pipe:1"]
    proc = subprocess.run(cmd, capture_output=True, timeout=60)
    if proc.returncode != 0 or not proc.stdout:
        return None
    arr = np.frombuffer(proc.stdout, dtype=np.float32)
    frames = arr.size // channels
    return arr[: frames * channels].reshape(frames, channels).copy(), target_sr


def _decode_qt_slice(
    path: str, start_s: float | None, end_s: float | None, target_sr: int, channels: int
) -> tuple[np.ndarray, int]:
    """Декодирует через встроенный в PySide6 QtMultimedia-декодер, удерживая в памяти только [start_s, end_s]."""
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


def _time_stretch_ola(samples: np.ndarray, speed: float, sample_rate: int) -> np.ndarray:
    """Изменение темпа без смены тональности (WSOLA/OLA с окном Ханна)."""
    if abs(speed - 1.0) < 1e-4 or samples.shape[0] < 2048:
        return samples

    win_size = 2048
    hs = win_size // 4
    ha = max(1, int(round(hs * speed)))

    n_in, ch = samples.shape
    if n_in <= win_size:
        return samples

    window = np.hanning(win_size).astype(np.float32)[:, None]
    n_frames = max(1, (n_in - win_size) // ha + 1)
    out_len = (n_frames - 1) * hs + win_size

    out = np.zeros((out_len, ch), dtype=np.float32)
    norm = np.zeros((out_len, 1), dtype=np.float32)
    win_sq = window ** 2

    search = min(hs // 2, 128)
    prev_tail = None

    for i in range(n_frames):
        ideal_pos = i * ha
        best_pos = ideal_pos

        if i > 0 and prev_tail is not None and search > 4:
            lo = max(0, ideal_pos - search)
            hi = min(n_in - win_size, ideal_pos + search)
            if hi > lo:
                ref = prev_tail[:, 0]
                ref_len = ref.shape[0]
                best_corr = -1e18
                for cand in range(lo, hi + 1, 8):
                    seg = samples[cand:cand + ref_len, 0]
                    corr = float(np.dot(seg, ref))
                    if corr > best_corr:
                        best_corr = corr
                        best_pos = cand

        frame = samples[best_pos:best_pos + win_size]
        if frame.shape[0] < win_size:
            frame = np.pad(frame, ((0, win_size - frame.shape[0]), (0, 0)))

        o_pos = i * hs
        out[o_pos:o_pos + win_size] += frame * window
        norm[o_pos:o_pos + win_size] += win_sq
        prev_tail = frame[hs:hs + min(256, hs)]

    valid = norm[:, 0] > 1e-6
    out[valid] /= norm[valid]
    return np.clip(out, -1.0, 1.0)


def process_audio(
    samples: np.ndarray,
    sample_rate: int,
    semitones: int = 0,
    speed: float = 1.0,
) -> np.ndarray:
    if samples.shape[0] == 0:
        return samples
    if semitones == 0 and abs(speed - 1.0) < 1e-4:
        return samples

    pitch_factor = 2.0 ** (semitones / 12.0)
    stretch_speed = speed / pitch_factor

    work = _time_stretch_ola(samples, stretch_speed, sample_rate)

    if semitones != 0:
        # Ресемплинг меняет и высоту тона, и длину на pitch_factor -> суммарная скорость становится ровно speed
        n_out = max(1, int(round(work.shape[0] / pitch_factor)))
        x_old = np.linspace(0.0, work.shape[0] - 1, work.shape[0], dtype=np.float64)
        x_new = np.linspace(0.0, work.shape[0] - 1, n_out, dtype=np.float64)
        pitched = np.empty((n_out, work.shape[1]), dtype=np.float32)
        for c in range(work.shape[1]):
            pitched[:, c] = np.interp(x_new, x_old, work[:, c]).astype(np.float32)
        work = pitched

    return np.clip(work, -1.0, 1.0).astype(np.float32)


def export_audio(
    samples: np.ndarray,
    sample_rate: int,
    dst_path: str,
    progress_cb: Callable[[int], None] | None = None,
) -> None:
    """Запись WAV/MP3 (и других форматов при наличии ffmpeg) атомарно через временный файл."""
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = dst.suffix.lower()

    pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    tmp_path: str | None = None

    try:
        with tempfile.NamedTemporaryFile(
            dir=str(dst.parent), prefix=dst.stem + "_", suffix=ext or ".wav", delete=False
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
                    wf.writeframes(pcm16[i:i + step].tobytes())
                    if progress_cb:
                        progress_cb(min(95, 50 + int(45 * (i + step) / max(1, total))))
        elif ext == ".mp3":
            if HAS_LAMEENC:
                enc = lameenc.Encoder()
                enc.set_bit_rate(192)
                enc.set_in_sample_rate(sample_rate)
                enc.set_channels(pcm16.shape[1])
                enc.set_quality(2)
                enc.silence()

                total = pcm16.shape[0]
                chunk_frames = max(1152 * 16, total // 15)
                with open(tmp_path, "wb") as f:
                    for i in range(0, total, chunk_frames):
                        chunk = np.ascontiguousarray(pcm16[i:i + chunk_frames]).tobytes()
                        data = enc.encode(chunk)
                        if data:
                            f.write(data)
                        if progress_cb:
                            progress_cb(min(94, 50 + int(44 * (i + chunk_frames) / max(1, total))))
                    tail = enc.flush()
                    if tail:
                        f.write(tail)
            else:
                ffmpeg = shutil.which("ffmpeg")
                if not ffmpeg:
                    raise RuntimeError("Для экспорта в MP3 установите пакет lameenc (pip install lameenc) или ffmpeg.")
                proc = subprocess.run(
                    [
                        ffmpeg, "-y", "-v", "error",
                        "-f", "s16le", "-ar", str(sample_rate), "-ac", str(pcm16.shape[1]),
                        "-i", "pipe:0", "-codec:a", "libmp3lame", "-b:a", "192k", tmp_path,
                    ],
                    input=pcm16.tobytes(),
                    capture_output=True,
                    timeout=120,
                )
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.decode("utf-8", errors="replace") or "Ошибка кодирования MP3")
        else:
            ffmpeg = shutil.which("ffmpeg")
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
                timeout=120,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.decode("utf-8", errors="replace") or "Ошибка экспорта")

        if progress_cb:
            progress_cb(98)
        os.replace(tmp_path, dst_path)
        tmp_path = None
        if progress_cb:
            progress_cb(100)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass