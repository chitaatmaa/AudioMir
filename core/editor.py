from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, Signal

from core.api import EditorService
from core.audio_dsp import (TARGET_SR, decode_audio_slice, export_audio,
                            find_ffmpeg, process_audio)
from core.fake import _make_peaks
from core.models import EditParams
from core.settings import app_data_dir

_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

TARGET_BINS = 3000


def _sanitize_filename(name: str, max_bytes: int = 180) -> str:
    clean = "".join(c for c in name if ord(c) >= 32 and c not in '<>:"/\\|?*').strip(" .")
    if not clean or clean.upper() in _WIN_RESERVED_NAMES:
        clean = f"_{clean}" if clean else "audio"
    encoded = clean.encode("utf-8")
    if len(encoded) > max_bytes:
        clean = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" .") or "audio"
    return clean


def _waveform_cache_dir() -> Path:
    folder = app_data_dir() / "waveforms"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _cache_file_for(path: str, target_bins: int = TARGET_BINS) -> Path | None:
    try:
        st = os.stat(path)
        key = f"v2|{os.path.abspath(path)}|{st.st_mtime_ns}|{st.st_size}|{target_bins}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return _waveform_cache_dir() / f"{digest}.npy"
    except OSError:
        return None


def _enforce_cache_limit(limit_mb: int) -> None:
    if limit_mb <= 0:
        return
    limit_bytes = limit_mb * 1024 * 1024
    cache_dir = _waveform_cache_dir()
    files = []
    total = 0
    for p in cache_dir.glob("*.npy"):
        try:
            st = p.stat()
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        except OSError:
            pass
    if total <= limit_bytes:
        return
    files.sort(key=lambda x: x[0])
    for _mtime, sz, p in files:
        if total <= limit_bytes:
            break
        try:
            p.unlink()
            total -= sz
        except OSError:
            pass


def _wav_raw_to_mono(raw: bytes, sw: int, ch: int) -> np.ndarray:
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

    if ch > 1:
        arr = arr[: (arr.size // ch) * ch].reshape(-1, ch).mean(axis=1)
    return arr


@dataclass
class _WaveJob:
    track_id: str
    path: str
    duration: float
    cancel_evt: threading.Event = field(default_factory=threading.Event)
    retarget_evt: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    start_sec: float = 0.0
    update_interval: float = 3.0
    pause_evt: threading.Event | None = None
    low_priority: bool = False


class _ProgressiveWaveBuilder:
    def __init__(self, job: _WaveJob, emit_progress=None, target_bins: int = TARGET_BINS):
        self.job = job
        self.emit_progress = emit_progress
        self.n_bins = target_bins
        self.bin_min = np.zeros(target_bins, dtype=np.float32)
        self.bin_max = np.zeros(target_bins, dtype=np.float32)
        self.filled = np.zeros(target_bins, dtype=bool)
        self._last_emit = time.monotonic()

    def snapshot(self) -> list[tuple[float, float]]:
        return list(zip(self.bin_min.tolist(), self.bin_max.tolist()))

    def maybe_emit(self, force: bool = False) -> None:
        if self.emit_progress is None or self.job.cancel_evt.is_set():
            return
        now = time.monotonic()
        if force or (now - self._last_emit) >= max(0.5, self.job.update_interval):
            self._last_emit = now
            try:
                self.emit_progress(self.job.track_id, self.snapshot(), self.job.duration)
            except RuntimeError:
                pass

    def _wait_if_paused(self) -> None:
        while self.job.pause_evt is not None and self.job.pause_evt.is_set() and not self.job.cancel_evt.is_set():
            time.sleep(0.1)

    def _apply_samples(self, samples: np.ndarray, t0_s: float, sr: int, end_bin: int) -> None:
        if samples.size == 0 or self.job.duration <= 0:
            return
        dur = self.job.duration
        t1_s = t0_s + samples.size / sr
        b0 = max(0, min(self.n_bins - 1, int(t0_s / dur * self.n_bins)))
        b1 = max(b0 + 1, min(end_bin, int(np.ceil(t1_s / dur * self.n_bins))))
        for b in range(b0, b1):
            bs = (b / self.n_bins) * dur
            be = ((b + 1) / self.n_bins) * dur
            s_i = max(0, int((bs - t0_s) * sr))
            e_i = min(samples.size, max(s_i + 1, int((be - t0_s) * sr)))
            if e_i <= s_i:
                continue
            seg = samples[s_i:e_i]
            lo = float(seg.min())
            hi = float(seg.max())
            if not self.filled[b]:
                self.bin_min[b] = lo
                self.bin_max[b] = hi
                self.filled[b] = True
            else:
                if lo < self.bin_min[b]:
                    self.bin_min[b] = lo
                if hi > self.bin_max[b]:
                    self.bin_max[b] = hi

    def _next_unfilled_range(self, pref_bin: int) -> tuple[int, int] | None:
        if self.filled.all():
            return None
        for start in (pref_bin, 0):
            i = start
            while i < self.n_bins and self.filled[i]:
                i += 1
            if i < self.n_bins:
                j = i
                while j < self.n_bins and not self.filled[j]:
                    j += 1
                return i, j
        return None

    def _decode_wav_range(self, b_start: int, b_end: int) -> bool:
        dur = self.job.duration
        with wave.open(self.job.path, "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if ch <= 0 or sw not in (1, 2, 3, 4) or nframes <= 0:
                return False
            s_frame = max(0, min(nframes, int((b_start / self.n_bins) * nframes)))
            e_frame = max(s_frame, min(nframes, int(np.ceil((b_end / self.n_bins) * nframes))))
            wf.setpos(s_frame)
            pos = s_frame
            chunk_frames = 65536
            while pos < e_frame:
                self._wait_if_paused()
                if self.job.cancel_evt.is_set() or self.job.retarget_evt.is_set():
                    return True
                raw = wf.readframes(min(chunk_frames, e_frame - pos))
                if not raw:
                    break
                mono = _wav_raw_to_mono(raw, sw, ch)
                if mono.size == 0:
                    break
                t0_s = (pos / max(1, nframes)) * dur
                self._apply_samples(mono, t0_s, sr, b_end)
                pos += mono.size
                self.maybe_emit()
        self.filled[b_start:b_end] = True
        self.maybe_emit(force=True)
        return True

    def _decode_ffmpeg_range(self, ffmpeg: str, b_start: int, b_end: int) -> bool:
        dur = self.job.duration
        sr = 8000 if dur <= 600 else (4000 if dur <= 3600 else 2000)
        start_s = (b_start / self.n_bins) * dur
        end_s = (b_end / self.n_bins) * dur
        seg_dur = max(0.05, end_s - start_s)

        cmd = [ffmpeg, "-v", "error", "-vn", "-sn", "-dn"]
        if start_s > 0:
            cmd += ["-ss", f"{start_s:.3f}"]
        cmd += ["-i", self.job.path]
        if b_start > 0 or b_end < self.n_bins:
            cmd += ["-t", f"{seg_dur:.3f}"]
        cmd += ["-f", "s16le", "-ac", "1", "-ar", str(sr), "pipe:1"]

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if self.job.low_priority:
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        read_bytes = 8192 * 2
        leftover = b""
        t_cur = start_s
        aborted = False
        try:
            assert proc.stdout is not None
            while True:
                self._wait_if_paused()
                if self.job.cancel_evt.is_set() or self.job.retarget_evt.is_set():
                    aborted = True
                    proc.kill()
                    break
                data = proc.stdout.read(read_bytes)
                if not data:
                    break
                buf = leftover + data
                usable = (len(buf) // 2) * 2
                leftover = buf[usable:]
                if usable == 0:
                    continue
                mono = np.frombuffer(buf[:usable], dtype=np.int16).astype(np.float32) / 32768.0
                self._apply_samples(mono, t_cur, sr, b_end)
                t_cur += mono.size / sr
                self.maybe_emit()
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            return aborted
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        if aborted:
            return True
        if proc.returncode != 0:
            return False
        self.filled[b_start:b_end] = True
        self.maybe_emit(force=True)
        return True

    def run(self) -> list[tuple[float, float]] | None:
        ext = Path(self.job.path).suffix.lower()
        ffmpeg = find_ffmpeg()

        while not self.job.cancel_evt.is_set():
            self.job.retarget_evt.clear()
            with self.job.lock:
                sec = self.job.start_sec
            pref_bin = max(0, min(self.n_bins - 1, int(sec / max(0.001, self.job.duration) * self.n_bins)))
            rng = self._next_unfilled_range(pref_bin)
            if rng is None:
                break
            b_start, b_end = rng

            ok = False
            if ext == ".wav":
                try:
                    ok = self._decode_wav_range(b_start, b_end)
                except (wave.Error, ValueError, struct.error, OSError):
                    ok = False
            if not ok and ffmpeg:
                ok = self._decode_ffmpeg_range(ffmpeg, b_start, b_end)
            if not ok:
                return None

        if self.job.cancel_evt.is_set():
            return None

        peak = float(max(np.max(np.abs(self.bin_min)), np.max(np.abs(self.bin_max))))
        if peak > 0:
            self.bin_min /= peak
            self.bin_max /= peak
        return self.snapshot()


class RealEditor(EditorService):
    _wave_prog = Signal(str, object, float)
    _wave_done = Signal(str, object, float)
    _wave_fail = Signal(str, str)
    _pre_prog = Signal(int, int)
    _pre_done = Signal(bool)
    _save_prog = Signal(int)
    _save_done = Signal(str)
    _save_err = Signal(str)

    def __init__(self, library, settings=None):
        super().__init__()
        self._library = library
        self._settings = settings
        self._pool = ThreadPoolExecutor(max_workers=2)
        self._active_job: _WaveJob | None = None
        self._job_lock = threading.Lock()

        self._active_busy = threading.Event()
        self._precache_cancel = threading.Event()
        self._precache_thread: threading.Thread | None = None
        self._precache_lock = threading.Lock()
        self._shutting_down = False

        self._wave_prog.connect(self.waveform_progress)
        self._wave_done.connect(self.waveform_ready)
        self._wave_fail.connect(self.waveform_failed)
        self._pre_prog.connect(self.precache_progress)
        self._pre_done.connect(self.precache_finished)
        self._save_prog.connect(self.save_progress)
        self._save_done.connect(self._on_save_done_main)
        self._save_err.connect(self.save_failed)

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def _safe_emit(self, sig, *args) -> None:
        if self._shutting_down:
            return
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def _update_interval(self) -> float:
        if self._settings is not None:
            return float(max(1, self._settings.data.waveform_update_sec))
        return 3.0

    def _cache_limit_mb(self) -> int:
        if self._settings is not None:
            return int(self._settings.data.waveform_cache_limit_mb)
        return 0

    def _export_engine(self) -> str:
        if self._settings is not None:
            return str(self._settings.data.export_engine)
        return "auto"

    def enforce_cache_limit(self) -> None:
        _enforce_cache_limit(self._cache_limit_mb())

    def cache_stats(self) -> tuple[int, int, int]:
        tracks = self._library.tracks()
        cached_count = 0
        for t in tracks:
            cp = _cache_file_for(t.path, TARGET_BINS)
            if cp is not None and cp.is_file():
                cached_count += 1
        total_bytes = 0
        for p in _waveform_cache_dir().glob("*.npy"):
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
        return cached_count, len(tracks), total_bytes

    def clear_waveform_cache(self) -> None:
        self.stop_precache()
        for p in _waveform_cache_dir().glob("*.npy"):
            try:
                p.unlink()
            except OSError:
                pass

    def is_precaching(self) -> bool:
        with self._precache_lock:
            return self._precache_thread is not None and self._precache_thread.is_alive()

    def stop_precache(self) -> None:
        self._precache_cancel.set()
        with self._precache_lock:
            thr = self._precache_thread
        if thr is not None and thr.is_alive():
            thr.join(timeout=2.0)

    def start_precache(self, tracks: list | None = None) -> None:
        if self._shutting_down or self.is_precaching():
            return
        targets = list(tracks) if tracks is not None else self._library.tracks()
        if not targets:
            self._safe_emit(self._pre_done, True)
            return

        self._precache_cancel.clear()

        def worker():
            total = len(targets)
            done = 0
            self._safe_emit(self._pre_prog, 0, total)
            for t in targets:
                if self._precache_cancel.is_set() or self._shutting_down:
                    self._safe_emit(self._pre_done, False)
                    return
                while self._active_busy.is_set() and not self._precache_cancel.is_set():
                    time.sleep(0.15)
                if self._precache_cancel.is_set() or self._shutting_down:
                    self._safe_emit(self._pre_done, False)
                    return

                cp = _cache_file_for(t.path, TARGET_BINS)
                if cp is not None and not cp.is_file() and os.path.isfile(t.path) and t.duration > 0:
                    job = _WaveJob(
                        t.id, t.path, float(t.duration),
                        cancel_evt=self._precache_cancel,
                        pause_evt=self._active_busy,
                        low_priority=True,
                    )
                    builder = _ProgressiveWaveBuilder(job, emit_progress=None, target_bins=TARGET_BINS)
                    peaks = builder.run()
                    if peaks is not None and not self._precache_cancel.is_set():
                        try:
                            np.save(cp, np.asarray(peaks, dtype=np.float32))
                            _enforce_cache_limit(self._cache_limit_mb())
                        except Exception:
                            pass
                done += 1
                self._safe_emit(self._pre_prog, done, total)
            self._safe_emit(self._pre_done, not self._precache_cancel.is_set())

        with self._precache_lock:
            thr = threading.Thread(target=worker, daemon=True)
            self._precache_thread = thr
            thr.start()

    def prioritize_waveform(self, track_id: str, start_sec: float) -> None:
        with self._job_lock:
            job = self._active_job
        if job is None or job.track_id != track_id:
            return
        with job.lock:
            job.start_sec = max(0.0, float(start_sec))
        job.retarget_evt.set()

    def load_waveform(self, track_id: str, start_sec: float = 0.0) -> None:
        track = self._library.find(track_id)
        if not track:
            self._safe_emit(self.waveform_failed, track_id, "Запись не найдена в библиотеке")
            return
        if not os.path.isfile(track.path):
            self._safe_emit(self.waveform_failed, track_id, f"Файл не найден: {track.path}")
            return

        with self._job_lock:
            if self._active_job is not None:
                self._active_job.cancel_evt.set()
            job = _WaveJob(
                track.id,
                track.path,
                float(track.duration),
                start_sec=max(0.0, float(start_sec)),
                update_interval=self._update_interval(),
            )
            self._active_job = job

        def task():
            self._active_busy.set()
            try:
                cache_path = _cache_file_for(job.path, TARGET_BINS)
                if cache_path is not None and cache_path.is_file():
                    try:
                        arr = np.load(cache_path)
                        if arr.ndim == 2 and arr.shape[1] == 2 and arr.shape[0] >= TARGET_BINS:
                            if not job.cancel_evt.is_set():
                                peaks = [(float(a), float(b)) for a, b in arr]
                                self._safe_emit(self._wave_done, job.track_id, peaks, job.duration)
                            return
                    except Exception:
                        pass

                builder = _ProgressiveWaveBuilder(job, self._wave_prog.emit, TARGET_BINS)
                peaks = builder.run()
                if job.cancel_evt.is_set() or self._shutting_down:
                    return
                if peaks is None:
                    peaks = _make_peaks(job.track_id, TARGET_BINS)
                elif cache_path is not None:
                    try:
                        np.save(cache_path, np.asarray(peaks, dtype=np.float32))
                        _enforce_cache_limit(self._cache_limit_mb())
                    except Exception:
                        pass

                self._safe_emit(self._wave_done, job.track_id, peaks, job.duration)
            except Exception as exc:
                if not job.cancel_evt.is_set():
                    self._safe_emit(self._wave_fail, job.track_id, f"Не удалось построить волну: {exc}")
            finally:
                with self._job_lock:
                    if self._active_job is job:
                        self._active_busy.clear()

        self._pool.submit(task)

    def suggest_save_path(self, track_id: str, fragment_only: bool = False) -> str:
        t = self._library.find(track_id)
        if not t:
            return "output_redacted.wav"
        clean = _sanitize_filename(t.title)
        src_path = Path(t.path)
        src_ext = src_path.suffix.lower()
        out_ext = src_ext if src_ext in (".wav", ".mp3") else ".wav"
        tag = "_fragment" if fragment_only else "_redacted"
        return (src_path.parent / f"{clean}{tag}{out_ext}").as_posix()

    def save(
        self,
        track_id: str,
        params: EditParams,
        path: str,
        fragment_only: bool = False,
        mp3_bitrate: int = 192,
        sample_rate: int = 0,
    ) -> None:
        track = self._library.find(track_id)
        if not track:
            self._safe_emit(self.save_failed, "Запись не найдена в библиотеке")
            return
        if not os.path.isfile(track.path):
            self._safe_emit(self.save_failed, f"Исходный файл не найден: {track.path}")
            return
        if fragment_only and params.selection is None:
            self._safe_emit(self.save_failed, "Сначала выделите фрагмент на форме волны")
            return

        engine = self._export_engine()
        self._safe_emit(self._save_prog, 5)

        def task():
            try:
                sel = params.selection
                if fragment_only and sel is not None:
                    self._safe_emit(self._save_prog, 15)
                    pcm, sr = decode_audio_slice(track.path, sel[0], sel[1], target_sr=TARGET_SR)
                    self._safe_emit(self._save_prog, 35)
                    out = process_audio(pcm, sr, semitones=params.semitones, speed=params.speed, engine=engine)
                else:
                    self._safe_emit(self._save_prog, 15)
                    pcm, sr = decode_audio_slice(track.path, None, None, target_sr=TARGET_SR)
                    self._safe_emit(self._save_prog, 35)
                    if sel is not None and (abs(params.semitones) >= 1e-6 or abs(params.speed - 1.0) >= 1e-4):
                        s_i = max(0, min(pcm.shape[0], int(round(sel[0] * sr))))
                        e_i = max(s_i, min(pcm.shape[0], int(round(sel[1] * sr))))
                        mid = process_audio(
                            pcm[s_i:e_i], sr, semitones=params.semitones, speed=params.speed, engine=engine
                        )
                        out = np.concatenate([pcm[:s_i], mid, pcm[e_i:]], axis=0)
                    else:
                        out = process_audio(pcm, sr, semitones=params.semitones, speed=params.speed, engine=engine)

                self._safe_emit(self._save_prog, 50)
                export_audio(
                    out, sr, path,
                    progress_cb=lambda v: self._safe_emit(self._save_prog, v),
                    mp3_bitrate=mp3_bitrate,
                    target_sample_rate=sample_rate,
                )
                self._safe_emit(self._save_done, path)
            except Exception as exc:
                self._safe_emit(self._save_err, f"Не удалось сохранить файл: {exc}")

        self._pool.submit(task)

    def _on_save_done_main(self, path: str) -> None:
        auto_add = True if self._settings is None else self._settings.data.auto_add_exported
        if auto_add:
            self._library.add_file(path)
        self.save_finished.emit(path)

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._job_lock:
            if self._active_job is not None:
                self._active_job.cancel_evt.set()
        self.stop_precache()
        self._pool.shutdown(wait=False, cancel_futures=True)