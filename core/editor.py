from __future__ import annotations

import os
import shutil
import struct
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, Signal

from core.api import EditorService
from core.audio_dsp import TARGET_SR, decode_audio_slice, export_audio, process_audio
from core.fake import _make_peaks
from core.models import EditParams


def _downsample_mono(samples: np.ndarray, target_bins: int = 3000) -> list[tuple[float, float]]:
    if samples.size == 0:
        return [(0.0, 0.0)] * target_bins
    peak = float(np.max(np.abs(samples)))
    if peak > 0:
        samples = samples / peak

    n = samples.size
    if n < target_bins:
        idx = np.linspace(0, n - 1, target_bins).astype(int)
        vals = samples[idx]
        return [(-abs(float(v)), abs(float(v))) for v in vals]

    edges = np.linspace(0, n, target_bins + 1, dtype=int)
    peaks: list[tuple[float, float]] = []
    for i in range(target_bins):
        chunk = samples[edges[i]:edges[i + 1]]
        if chunk.size:
            peaks.append((float(chunk.min()), float(chunk.max())))
        else:
            peaks.append((0.0, 0.0))
    return peaks


def _extract_wav_peaks(path: str, target_bins: int = 3000) -> list[tuple[float, float]]:
    with wave.open(path, "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sw == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError("Неподдерживаемая разрядность WAV")

    if ch > 1:
        arr = arr[: (arr.size // ch) * ch].reshape(-1, ch).mean(axis=1)
    return _downsample_mono(arr, target_bins)


def _extract_ffmpeg_peaks(path: str, target_bins: int = 3000) -> list[tuple[float, float]] | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-i", path, "-f", "f32le", "-ac", "1", "-ar", "8000", "pipe:1"],
        capture_output=True,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout:
        return None
    arr = np.frombuffer(proc.stdout, dtype=np.float32)
    return _downsample_mono(arr, target_bins)


class RealEditor(EditorService):
    _wave_done = Signal(str, object, float)
    _wave_fail = Signal(str, str)
    _save_prog = Signal(int)
    _save_done = Signal(str)
    _save_err = Signal(str)

    def __init__(self, library):
        super().__init__()
        self._library = library
        self._pool = ThreadPoolExecutor(max_workers=2)

        self._wave_done.connect(self.waveform_ready)
        self._wave_fail.connect(self.waveform_failed)
        self._save_prog.connect(self.save_progress)
        self._save_done.connect(self._on_save_done_main)
        self._save_err.connect(self.save_failed)

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def load_waveform(self, track_id: str) -> None:
        track = self._library.find(track_id)
        if not track:
            self.waveform_failed.emit(track_id, "Запись не найдена в библиотеке")
            return
        if not os.path.isfile(track.path):
            self.waveform_failed.emit(track_id, f"Файл не найден: {track.path}")
            return

        def task():
            try:
                ext = Path(track.path).suffix.lower()
                peaks = None
                if ext == ".wav":
                    try:
                        peaks = _extract_wav_peaks(track.path)
                    except (wave.Error, ValueError, struct.error):
                        peaks = None
                if peaks is None:
                    peaks = _extract_ffmpeg_peaks(track.path)
                if peaks is None:
                    peaks = _make_peaks(track.id)
                self._wave_done.emit(track.id, peaks, track.duration)
            except Exception as exc:
                self._wave_fail.emit(track.id, f"Не удалось построить волну: {exc}")

        self._pool.submit(task)

    def suggest_save_path(self, track_id: str, fragment_only: bool = False) -> str:
        t = self._library.find(track_id)
        if not t:
            return "output_redacted.wav"
        clean = "".join(c for c in t.title if c not in '<>:"/\\|?*') or "audio"
        src_ext = Path(t.path).suffix.lower()
        out_ext = src_ext if src_ext in (".wav", ".mp3") else ".wav"
        tag = "_fragment" if fragment_only else "_redacted"
        return f"{t.folder}/{clean}{tag}{out_ext}"

    def save(self, track_id: str, params: EditParams, path: str, fragment_only: bool = False) -> None:
        track = self._library.find(track_id)
        if not track:
            self.save_failed.emit("Запись не найдена в библиотеке")
            return
        if not os.path.isfile(track.path):
            self.save_failed.emit(f"Исходный файл не найден: {track.path}")
            return
        if fragment_only and params.selection is None:
            self.save_failed.emit("Сначала выделите фрагмент на форме волны")
            return

        self._save_prog.emit(5)

        def task():
            try:
                sel = params.selection
                if fragment_only and sel is not None:
                    # Загружаем и обрабатываем в памяти только выделенный фрагмент
                    self._save_prog.emit(15)
                    pcm, sr = decode_audio_slice(track.path, sel[0], sel[1], target_sr=TARGET_SR)
                    self._save_prog.emit(35)
                    out = process_audio(pcm, sr, semitones=params.semitones, speed=params.speed)
                else:
                    self._save_prog.emit(15)
                    pcm, sr = decode_audio_slice(track.path, None, None, target_sr=TARGET_SR)
                    self._save_prog.emit(35)
                    if sel is not None and (params.semitones != 0 or abs(params.speed - 1.0) >= 1e-4):
                        # Обрабатываем только выделенную область внутри целой записи
                        s_i = max(0, min(pcm.shape[0], int(round(sel[0] * sr))))
                        e_i = max(s_i, min(pcm.shape[0], int(round(sel[1] * sr))))
                        mid = process_audio(pcm[s_i:e_i], sr, semitones=params.semitones, speed=params.speed)
                        out = np.concatenate([pcm[:s_i], mid, pcm[e_i:]], axis=0)
                    else:
                        out = process_audio(pcm, sr, semitones=params.semitones, speed=params.speed)

                self._save_prog.emit(50)
                export_audio(out, sr, path, progress_cb=self._save_prog.emit)
                self._save_done.emit(path)
            except Exception as exc:
                self._save_err.emit(f"Не удалось сохранить файл: {exc}")

        self._pool.submit(task)

    def _on_save_done_main(self, path: str) -> None:
        self._library.add_file(path)
        self.save_finished.emit(path)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)