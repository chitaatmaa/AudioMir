from __future__ import annotations

import ctypes
import os
import random
import sys
import time
from pathlib import Path

import numpy as np
from PySide6.QtCore import (QCoreApplication, QIODevice, QMetaObject, QObject,
                            QThread, QTimer, QUrl, Qt, Signal, Slot)
from PySide6.QtMultimedia import (QAudio, QAudioDevice, QAudioFormat, QAudioOutput,
                                  QAudioSink, QMediaDevices, QMediaPlayer)

from core.api import PlaybackService
from core.audio_dsp import (TARGET_CH, TARGET_SR, StreamingAudioProcessor,
                            StreamingAudioSource, find_ffmpeg)
from core.models import EditParams, RepeatMode, Track

_WMF_UNSUPPORTED = {".ogg", ".opus", ".oga", ".spx", ".wma"}


class _StreamWorker(QObject):
    """Выделенный поток аудиовывода и DSP, независимый от загруженности GUI."""

    pos_updated = Signal(int)
    ended = Signal(bool)
    error_occurred = Signal(str)

    def __init__(self, processor: StreamingAudioProcessor):
        super().__init__()
        self._processor = processor
        self._source: StreamingAudioSource | None = None
        self._sink: QAudioSink | None = None
        self._io: QIODevice | None = None
        self._timer: QTimer | None = None
        self._pending_bytes = b""
        self._drained = False
        self._playing = False
        self._origin_ms = 0
        self._track_ms = 0.0
        self._paused_ms: int | None = None
        self._min_ms = 0
        self._max_ms = 0
        self._is_bounded = False
        self._buf_bytes = int(TARGET_SR * TARGET_CH * 2 * 0.08)
        self._volume = 0.8
        self._device_id = ""
        self._last_pos_emit = 0.0
        self._com_inited = False

    @Slot()
    def init_thread(self) -> None:
        if sys.platform == "win32":
            try:
                res = ctypes.windll.ole32.CoInitializeEx(None, 0)
                if res in (0, 1):
                    self._com_inited = True
            except Exception:
                pass
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._feed)

    def _resolve_device(self) -> QAudioDevice | None:
        if self._device_id:
            for dev in QMediaDevices.audioOutputs():
                if bytes(dev.id()).hex() == self._device_id:
                    return dev
            if sys.platform == "win32":
                d = QMediaDevices.defaultAudioOutput()
                return d if not d.isNull() else None
            return None
        if sys.platform == "win32":
            d = QMediaDevices.defaultAudioOutput()
            return d if not d.isNull() else None
        return None

    def _recreate_sink(self, play: bool) -> None:
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
            self._sink = None
        self._io = None

        fmt = QAudioFormat()
        fmt.setSampleRate(TARGET_SR)
        fmt.setChannelCount(TARGET_CH)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)

        dev = self._resolve_device()
        sink = QAudioSink(dev, fmt, self) if dev is not None else QAudioSink(fmt, self)
        sink.setBufferSize(self._buf_bytes)
        sink.setVolume(self._volume)
        self._sink = sink
        if play:
            self._io = sink.start()

    def _current_heard_ms(self) -> int:
        bytes_per_frame = TARGET_CH * 2
        buffered_bytes = 0
        if self._sink is not None:
            buf_sz = self._sink.bufferSize()
            free = self._sink.bytesFree()
            if buf_sz > 0:
                buffered_bytes = max(0, buf_sz - free)
        buffered_track_ms = (buffered_bytes / (TARGET_SR * bytes_per_frame)) * 1000.0 * self._processor.speed
        pos_ms = max(self._origin_ms, int(round(self._track_ms - buffered_track_ms)))
        if self._max_ms > self._min_ms:
            pos_ms = max(self._min_ms, min(pos_ms, self._max_ms))
        return pos_ms

    @Slot(str, int, object, int, float, str, int, bool)
    def start_stream(
        self,
        path: str,
        start_ms: int,
        sel: object,
        duration_ms: int,
        volume: float,
        device_id: str,
        buf_bytes: int,
        play: bool,
    ) -> None:
        self.stop_stream()
        self._volume = volume
        self._device_id = device_id
        self._buf_bytes = buf_bytes
        self._playing = play

        self._is_bounded = sel is not None
        self._min_ms = max(0, int(round(sel[0] * 1000))) if sel else 0
        self._max_ms = max(self._min_ms + 50, int(round(sel[1] * 1000))) if sel else max(0, duration_ms)
        clamped = max(self._min_ms, min(int(start_ms), max(self._min_ms, self._max_ms)))

        self._processor.reset()
        self._source = StreamingAudioSource(
            path,
            start_s=clamped / 1000.0,
            end_s=(sel[1] if sel else None),
            target_sr=TARGET_SR,
            channels=TARGET_CH,
        )
        self._origin_ms = clamped
        self._track_ms = float(clamped)
        self._paused_ms = None if play else clamped
        self._pending_bytes = b""
        self._drained = False
        self._last_pos_emit = 0.0

        if play:
            self._source.wait_ready(0.05)
            self._recreate_sink(play=True)
            self._feed()
            if self._timer is not None:
                self._timer.start()

    @Slot(int, bool)
    def seek_stream(self, ms: int, play: bool) -> None:
        if self._source is None:
            return
        clamped = max(self._min_ms, min(int(ms), max(self._min_ms, self._max_ms)))
        self._playing = play
        self._pending_bytes = b""
        self._drained = False
        self._processor.reset()
        self._source.seek(clamped / 1000.0)
        self._origin_ms = clamped
        self._track_ms = float(clamped)
        self._paused_ms = None if play else clamped
        if play:
            self._source.wait_ready(0.04)
            self._recreate_sink(play=True)
            self._feed()
            if self._timer is not None:
                self._timer.start()
        else:
            if self._timer is not None:
                self._timer.stop()
            self._io = None
            if self._sink is not None:
                self._sink.stop()
                self._sink.deleteLater()
                self._sink = None
        self.pos_updated.emit(clamped)

    @Slot()
    def pause_stream(self) -> None:
        self._paused_ms = self._current_heard_ms()
        self._playing = False
        if self._timer is not None:
            self._timer.stop()
        # Полностью закрываем QAudioSink вместо suspend(), чтобы WASAPI/Bluetooth гарантированно открылся заново
        self._io = None
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
            self._sink = None

    @Slot()
    def resume_stream(self) -> None:
        if self._source is None:
            return
        target_ms = self._paused_ms if self._paused_ms is not None else self._current_heard_ms()
        self._paused_ms = None
        self.seek_stream(target_ms, True)

    @Slot()
    def stop_stream(self) -> None:
        self._playing = False
        self._paused_ms = None
        if self._timer is not None:
            self._timer.stop()
        self._pending_bytes = b""
        self._drained = False
        self._io = None
        if self._sink is not None:
            self._sink.stop()
            self._sink.deleteLater()
            self._sink = None
        if self._source is not None:
            self._source.close()
            self._source = None

    @Slot(float)
    def set_volume(self, vol: float) -> None:
        self._volume = vol
        if self._sink is not None:
            self._sink.setVolume(vol)

    @Slot(int)
    def set_buf_bytes(self, n: int) -> None:
        self._buf_bytes = n
        if self._sink is not None and self._playing:
            self._recreate_sink(play=True)
            self._feed()

    @Slot(str)
    def set_device(self, device_id: str) -> None:
        self._device_id = device_id
        if self._sink is not None and self._playing:
            self._recreate_sink(play=True)
            self._feed()

    @Slot(object, int)
    def set_bounds(self, sel: object, duration_ms: int) -> None:
        self._is_bounded = sel is not None
        self._min_ms = max(0, int(round(sel[0] * 1000))) if sel else 0
        self._max_ms = max(self._min_ms + 50, int(round(sel[1] * 1000))) if sel else max(0, duration_ms)
        if self._source is not None:
            self._source.set_end(sel[1] if sel else None, self._track_ms / 1000.0)

    @Slot()
    def cleanup_thread(self) -> None:
        self.stop_stream()
        if self._com_inited and sys.platform == "win32":
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass
            self._com_inited = False

    def _feed(self) -> None:
        if not (self._playing and self._source is not None and self._sink is not None and self._io is not None):
            return

        err = self._source.last_error()
        if err:
            self.stop_stream()
            self.error_occurred.emit(f"Ошибка декодирования аудио: {err}")
            return

        bytes_per_frame = TARGET_CH * 2

        for _ in range(8):
            free = self._sink.bytesFree()
            if free < 1024:
                break

            if self._pending_bytes:
                chunk = self._pending_bytes[:free]
                written = self._io.write(chunk)
                if written > 0:
                    self._pending_bytes = self._pending_bytes[written:]
                    self._track_ms += ((written / bytes_per_frame) * self._processor.speed / TARGET_SR) * 1000.0
                if self._pending_bytes:
                    break
                continue

            if self._drained:
                break

            raw = self._source.read_available(max_frames=4096)
            eof = self._source.is_eof()
            if raw.shape[0] == 0 and not eof:
                break

            out = self._processor.process(raw, flush=eof)
            if eof:
                self._drained = True

            if out.shape[0] > 0:
                pcm_bytes = (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                written = self._io.write(pcm_bytes)
                if written < len(pcm_bytes):
                    self._pending_bytes = pcm_bytes[max(0, written):]
                if written > 0:
                    self._track_ms += ((written / bytes_per_frame) * self._processor.speed / TARGET_SR) * 1000.0

        pos_ms = self._current_heard_ms()
        now = time.monotonic()
        if (now - self._last_pos_emit) >= 0.04:
            self._last_pos_emit = now
            self.pos_updated.emit(pos_ms)

        if self._drained and not self._pending_bytes:
            buf_sz = self._sink.bufferSize()
            free = self._sink.bytesFree()
            buffered_bytes = max(0, buf_sz - free) if buf_sz > 0 else 0
            if buffered_bytes <= 256 or self._sink.state() == QAudio.State.IdleState:
                self._playing = False
                if self._timer is not None:
                    self._timer.stop()
                self.ended.emit(self._is_bounded)


class RealPlayback(PlaybackService):
    TICK_MS = 50

    _sig_start = Signal(str, int, object, int, float, str, int, bool)
    _sig_seek = Signal(int, bool)
    _sig_pause = Signal()
    _sig_resume = Signal()
    _sig_stop = Signal()
    _sig_vol = Signal(float)
    _sig_buf = Signal(int)
    _sig_dev = Signal(str)
    _sig_bounds = Signal(object, int)

    def __init__(self):
        super().__init__()
        self._devices = QMediaDevices(self)
        self._volume = 0.8
        self._muted_for_seek = False
        self._preferred_device_id = ""
        self._stream_buf_bytes = int(TARGET_SR * TARGET_CH * 2 * 0.08)
        self._prev_restart_ms = 3000
        self._dev_poll_ticks = 0

        dev_key, target_dev = self._resolve_output_target()
        self._current_device_key: str = dev_key
        self._audio = QAudioOutput(target_dev, self) if target_dev is not None else QAudioOutput(self)
        self._audio.setVolume(self._volume)

        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._connect_player(self._player)

        self._queue: list[Track] = []
        self._order: list[int] = []
        self._cursor: int = -1
        self._pos: int = 0
        self._playing: bool = False
        self._repeat: RepeatMode = RepeatMode.OFF
        self._shuffle: bool = False
        self._preview: EditParams | None = None
        self._bounds_ms: tuple[int, int] | None = None
        self._bounds_selection: tuple | None = None
        self._fallback_stream: bool = False
        self._loop_guard_until: float = 0.0

        self._loaded_path: str | None = None
        self._pending_seek_ms: int | None = None
        self._pending_play: bool = False

        self._stream_active = False
        self._stream_track_path: str | None = None
        self._stream_selection: tuple | None = None
        self._processor = StreamingAudioProcessor(TARGET_SR, TARGET_CH)

        self._stream_thread = QThread(self)
        self._worker = _StreamWorker(self._processor)
        self._worker.moveToThread(self._stream_thread)

        self._stream_thread.started.connect(self._worker.init_thread)
        self._sig_start.connect(self._worker.start_stream)
        self._sig_seek.connect(self._worker.seek_stream)
        self._sig_pause.connect(self._worker.pause_stream)
        self._sig_resume.connect(self._worker.resume_stream)
        self._sig_stop.connect(self._worker.stop_stream)
        self._sig_vol.connect(self._worker.set_volume)
        self._sig_buf.connect(self._worker.set_buf_bytes)
        self._sig_dev.connect(self._worker.set_device)
        self._sig_bounds.connect(self._worker.set_bounds)

        self._worker.pos_updated.connect(self._on_stream_pos)
        self._worker.ended.connect(self._on_stream_ended)
        self._worker.error_occurred.connect(self._on_stream_error)
        self._stream_thread.start()

        self._unstream_timer = QTimer(self)
        self._unstream_timer.setSingleShot(True)
        self._unstream_timer.setInterval(650)
        self._unstream_timer.timeout.connect(self._finish_unstream)

        self._dev_timer = QTimer(self)
        self._dev_timer.setSingleShot(True)
        self._dev_timer.setInterval(200)
        self._dev_timer.timeout.connect(self._on_dev_timer)

        self._seek_unmute_timer = QTimer(self)
        self._seek_unmute_timer.setSingleShot(True)
        self._seek_unmute_timer.setInterval(85)
        self._seek_unmute_timer.timeout.connect(self._restore_volume_after_seek)

        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._devices.audioOutputsChanged.connect(self._on_audio_outputs_changed)

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def _on_audio_outputs_changed(self) -> None:
        self._dev_timer.start(200)
        if sys.platform == "win32" or self._preferred_device_id:
            QTimer.singleShot(800, lambda: self._sync_output_device(reload_source=True))
            QTimer.singleShot(1600, lambda: self._sync_output_device(reload_source=True))

    def _on_dev_timer(self) -> None:
        self._sync_output_device(reload_source=True)

    def _resolve_output_target(self) -> tuple[str, QAudioDevice | None]:
        if self._preferred_device_id:
            for dev in QMediaDevices.audioOutputs():
                if bytes(dev.id()).hex() == self._preferred_device_id:
                    return f"dev:{self._preferred_device_id}", dev
            if sys.platform == "win32":
                d = QMediaDevices.defaultAudioOutput()
                if not d.isNull():
                    return f"win_fallback:{bytes(d.id()).hex()}", d
            return "sys_fallback", None

        if sys.platform == "win32":
            d = QMediaDevices.defaultAudioOutput()
            if not d.isNull():
                return f"win_sys:{bytes(d.id()).hex()}", d
            return "win_sys:", None

        return "sys_auto", None

    def set_output_device(self, device_id: str) -> None:
        self._preferred_device_id = device_id or ""
        self._sync_output_device(reload_source=True)

    def set_stream_buffer_ms(self, ms: int) -> None:
        ms = max(40, min(500, int(ms)))
        new_bytes = int(TARGET_SR * TARGET_CH * 2 * (ms / 1000.0))
        if new_bytes == self._stream_buf_bytes:
            return
        self._stream_buf_bytes = new_bytes
        self._sig_buf.emit(new_bytes)

    def set_prev_restart_ms(self, ms: int) -> None:
        self._prev_restart_ms = max(0, int(ms))

    def _connect_player(self, player: QMediaPlayer) -> None:
        player.mediaStatusChanged.connect(self._on_media_status)
        player.errorOccurred.connect(self._on_player_error)

    def _needs_stream_fallback(self, path: str) -> bool:
        if os.environ.get("QT_MEDIA_BACKEND") == "windows":
            return Path(path).suffix.lower() in _WMF_UNSUPPORTED
        return False

    def _can_stream_decode(self, path: str) -> bool:
        return Path(path).suffix.lower() == ".wav" or find_ffmpeg() is not None

    def _active_stream_params(self) -> EditParams | None:
        if self._preview is not None:
            return self._preview
        if self._fallback_stream:
            return EditParams(0.0, 1.0, self._bounds_selection)
        return None

    def _mute_briefly_for_seek(self) -> None:
        if not self._playing:
            return
        self._muted_for_seek = True
        self._audio.setVolume(0.0)
        self._seek_unmute_timer.start()

    def _restore_volume_after_seek(self) -> None:
        if self._muted_for_seek:
            self._muted_for_seek = False
            self._audio.setVolume(self._volume)

    def _sync_output_device(self, reload_source: bool = True) -> None:
        new_key, target_dev = self._resolve_output_target()
        if new_key == self._current_device_key:
            return
        self._current_device_key = new_key

        if self._stream_active:
            self._sig_dev.emit(self._preferred_device_id)
            return

        was_playing = self._playing
        cur_track = self.current_track()
        resume_pos = self._pos

        old_player = self._player
        old_audio = self._audio
        try:
            old_player.mediaStatusChanged.disconnect(self._on_media_status)
            old_player.errorOccurred.disconnect(self._on_player_error)
        except Exception:
            pass
        old_player.stop()
        old_player.setSource(QUrl())
        old_player.setAudioOutput(None)
        old_player.deleteLater()
        old_audio.deleteLater()

        self._audio = QAudioOutput(target_dev, self) if target_dev is not None else QAudioOutput(self)
        self._muted_for_seek = False
        self._audio.setVolume(self._volume)

        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._connect_player(self._player)

        if reload_source and cur_track and not self._fallback_stream and os.path.isfile(cur_track.path):
            self._loaded_path = cur_track.path
            self._pending_seek_ms = resume_pos
            self._pending_play = was_playing
            self._player.setSource(QUrl.fromLocalFile(cur_track.path))
        else:
            self._loaded_path = None
            self._pending_seek_ms = None
            self._pending_play = False

    def current_track(self) -> Track | None:
        if 0 <= self._cursor < len(self._order):
            return self._queue[self._order[self._cursor]]
        return None

    def position(self) -> int:
        return self._pos

    def is_playing(self) -> bool:
        return self._playing

    def _build_order(self, first: int) -> None:
        idx = list(range(len(self._queue)))
        if self._shuffle and idx:
            rest = [i for i in idx if i != first]
            random.shuffle(rest)
            self._order = [first] + rest
        else:
            self._order = idx

    def _stop_stream_audio(self) -> None:
        self._unstream_timer.stop()
        self._stream_active = False
        self._stream_track_path = None
        self._stream_selection = None
        self._sig_stop.emit()

    def _start_streaming(self, start_ms: int, play: bool) -> None:
        track = self.current_track()
        params = self._active_stream_params()
        if not track or params is None or not os.path.isfile(track.path):
            return

        self._unstream_timer.stop()
        self._player.pause()
        self._timer.stop()

        sel = params.selection if params.selection is not None else self._bounds_selection
        self._processor.set_params(params.semitones, params.speed)
        self._stream_active = True
        self._stream_track_path = track.path
        self._stream_selection = sel
        self._sig_start.emit(
            track.path,
            int(start_ms),
            sel,
            int(round(track.duration * 1000)),
            self._volume,
            self._preferred_device_id,
            self._stream_buf_bytes,
            play,
        )

    def _start(self, cursor: int, autoplay: bool = True) -> None:
        self._cursor = cursor
        track = self.current_track()
        if track is None:
            return

        self._stop_stream_audio()
        self._bounds_ms = None
        self._bounds_selection = None
        if self._preview is not None and self._preview.selection is not None:
            self._preview = EditParams(self._preview.semitones, self._preview.speed, None)
        self._fallback_stream = False
        self._loop_guard_until = 0.0
        self._sync_output_device(reload_source=False)

        if not os.path.isfile(track.path):
            self._playing = False
            self._pending_play = False
            self._timer.stop()
            self._loaded_path = None
            self.track_changed.emit(track)
            self.state_changed.emit(False)
            self.error.emit(f"Файл не найден на диске: {track.path}")
            return

        self._pos = 0
        self._playing = autoplay

        if self._needs_stream_fallback(track.path) and self._can_stream_decode(track.path):
            self._fallback_stream = True
            self._pending_play = False
            self._loaded_path = None
            self._player.stop()
            self._player.setSource(QUrl())
            self.track_changed.emit(track)
            self.state_changed.emit(autoplay)
            self.position_changed.emit(0)
            self._start_streaming(0, play=autoplay)
            return

        self._pending_play = autoplay

        if self._loaded_path == track.path and self._player.mediaStatus() not in (
            QMediaPlayer.NoMedia,
            QMediaPlayer.InvalidMedia,
        ):
            self._pending_seek_ms = None
            self._player.setPosition(0)
            self._player.setPlaybackRate(1.0)
            if autoplay and self._preview is None:
                self._player.play()
                self._timer.start()
            else:
                self._player.pause()
                self._timer.stop()
        else:
            self._loaded_path = track.path
            self._pending_seek_ms = 0
            self._player.setSource(QUrl.fromLocalFile(track.path))
            self._player.setPlaybackRate(1.0)
            if autoplay and self._preview is None:
                self._player.play()
                self._timer.start()
            else:
                self._timer.stop()

        self.track_changed.emit(track)
        self.state_changed.emit(autoplay)
        self.position_changed.emit(0)

        if self._preview is not None and autoplay:
            self._pending_play = False
            self._start_streaming(0, play=True)

    def play_queue(self, tracks: list, index: int, autoplay: bool = True) -> None:
        if not tracks or not (0 <= index < len(tracks)):
            return
        self._queue = list(tracks)
        self._build_order(index)
        self._start(self._order.index(index), autoplay=autoplay)

    def play(self) -> None:
        track = self.current_track()
        if not track or self._playing:
            return
        self._sync_output_device(reload_source=True)
        self._seek_unmute_timer.stop()
        self._muted_for_seek = False
        self._audio.setVolume(self._volume)

        if self._bounds_ms is not None:
            left_ms, right_ms = self._bounds_ms
            if self._pos < left_ms or self._pos >= right_ms:
                self.seek(left_ms)

        if self._active_stream_params() is not None:
            self._playing = True
            self._pending_play = False
            if not self._stream_active:
                self._start_streaming(self._pos, play=True)
            else:
                self._sig_resume.emit()
            self.state_changed.emit(True)
            return

        if not os.path.isfile(track.path):
            self.error.emit(f"Файл не найден на диске: {track.path}")
            return

        self._playing = True
        status = self._player.mediaStatus()
        if status in (QMediaPlayer.NoMedia, QMediaPlayer.InvalidMedia):
            self._loaded_path = track.path
            self._pending_seek_ms = self._pos
            self._pending_play = True
            self._player.setSource(QUrl.fromLocalFile(track.path))
        elif status == QMediaPlayer.LoadingMedia:
            self._pending_play = True
        else:
            self._pending_play = False
            self._player.play()
        self._timer.start()
        self.state_changed.emit(True)

    def pause(self) -> None:
        if not self._playing:
            return
        self._playing = False
        self._pending_play = False
        self._timer.stop()
        if self._stream_active:
            self._sig_pause.emit()
        else:
            self._player.pause()
        self.state_changed.emit(False)

    def toggle(self) -> None:
        self.pause() if self._playing else self.play()

    def _step(self, delta: int, auto: bool) -> None:
        if not self._order:
            return
        new = self._cursor + delta
        if 0 <= new < len(self._order):
            self._start(new, autoplay=True)
        elif self._repeat == RepeatMode.ALL:
            self._start(new % len(self._order), autoplay=True)
        elif auto:
            self._stop_stream_audio()
            self._playing = False
            self._pending_play = False
            self._timer.stop()
            self._player.pause()
            self._pos = 0
            self._pending_seek_ms = 0
            if not self._fallback_stream:
                self._player.setPosition(0)
            self.state_changed.emit(False)
            self.position_changed.emit(0)

    def next(self) -> None:
        self._step(+1, auto=False)

    def previous(self) -> None:
        left_ms = self._bounds_ms[0] if self._bounds_ms is not None else 0
        if self._pos - left_ms > self._prev_restart_ms:
            self.seek(left_ms)
        else:
            self._step(-1, auto=False)

    def seek(self, ms: int) -> None:
        track = self.current_track()
        if not track:
            return

        if self._stream_active:
            sel = self._stream_selection
            min_ms = max(0, int(round(sel[0] * 1000))) if sel else (self._bounds_ms[0] if self._bounds_ms else 0)
            max_ms = (
                max(min_ms + 50, int(round(sel[1] * 1000)))
                if sel
                else (self._bounds_ms[1] if self._bounds_ms else int(round(track.duration * 1000)))
            )
            clamped = max(min_ms, min(int(ms), max(min_ms, max_ms)))
            self._pos = clamped
            self._sig_seek.emit(clamped, self._playing)
            self.position_changed.emit(clamped)
            return

        dur_ms = self._player.duration()
        max_ms = dur_ms if dur_ms > 0 else int(track.duration * 1000)
        if self._bounds_ms is not None:
            min_ms, b_max = self._bounds_ms
            max_ms = min(max_ms, b_max) if max_ms > 0 else b_max
        else:
            min_ms = 0

        clamped = max(min_ms, min(int(ms), max(min_ms, max_ms)))
        self._pos = clamped

        status = self._player.mediaStatus()
        if status in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia, QMediaPlayer.EndOfMedia):
            self._pending_seek_ms = None
            self._mute_briefly_for_seek()
            self._player.setPosition(clamped)
        else:
            self._pending_seek_ms = clamped

        self.position_changed.emit(clamped)

    def set_volume(self, percent: int) -> None:
        self._volume = max(0.0, min(1.0, percent / 100.0))
        if not self._muted_for_seek:
            self._audio.setVolume(self._volume)
        self._sig_vol.emit(self._volume)

    def set_repeat(self, mode: RepeatMode) -> None:
        self._repeat = mode

    def set_shuffle(self, on: bool) -> None:
        self._shuffle = on
        if self._queue and self._cursor >= 0:
            cur = self._order[self._cursor]
            self._build_order(cur)
            self._cursor = self._order.index(cur)

    def set_bounds(self, selection: tuple | None) -> None:
        track = self.current_track()
        self._bounds_selection = selection
        if selection is None:
            self._bounds_ms = None
            if self._stream_active and track:
                self._stream_selection = None
                self._sig_bounds.emit(None, int(round(track.duration * 1000)))
            return

        left_ms = max(0, int(round(selection[0] * 1000)))
        right_ms = max(left_ms + 50, int(round(selection[1] * 1000)))
        self._bounds_ms = (left_ms, right_ms)

        if self._stream_active and track:
            self._stream_selection = selection
            self._sig_bounds.emit(selection, int(round(track.duration * 1000)))

        if track and (self._pos < left_ms or self._pos >= right_ms):
            self.seek(left_ms)

    def set_preview(self, params: EditParams | None) -> None:
        self._preview = params
        track = self.current_track()
        eff = self._active_stream_params()

        if eff is None:
            if self._stream_active:
                self._processor.set_params(0.0, 1.0)
                if not self._unstream_timer.isActive():
                    self._unstream_timer.start()
            return

        self._unstream_timer.stop()
        if track is None:
            return

        self._processor.set_params(eff.semitones, eff.speed)

        target_sel = eff.selection if eff.selection is not None else self._bounds_selection
        if self._stream_active and self._stream_track_path == track.path and self._stream_selection == target_sel:
            return

        if self._playing:
            self._start_streaming(self._pos, play=True)
        elif self._stream_active:
            self._start_streaming(self._pos, play=False)

    def _finish_unstream(self) -> None:
        if self._active_stream_params() is not None or not self._stream_active:
            return
        cur_pos = self._pos
        was_playing = self._playing
        self._stop_stream_audio()
        self._player.setPlaybackRate(1.0)
        self.seek(cur_pos)
        if was_playing:
            self._pending_play = True
            if self._player.mediaStatus() in (
                QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia, QMediaPlayer.EndOfMedia
            ):
                self._pending_play = False
                self._player.play()
            self._timer.start()

    @Slot(int)
    def _on_stream_pos(self, pos_ms: int) -> None:
        if not self._stream_active:
            return
        self._pos = pos_ms
        self.position_changed.emit(pos_ms)

    @Slot(bool)
    def _on_stream_ended(self, is_bounded: bool) -> None:
        if not self._stream_active:
            return
        sel = self._stream_selection
        min_ms = max(0, int(round(sel[0] * 1000))) if sel else (self._bounds_ms[0] if self._bounds_ms else 0)
        if is_bounded or self._bounds_ms is not None or self._stream_selection is not None:
            if self._repeat != RepeatMode.OFF:
                self.seek(min_ms)
            else:
                self._playing = False
                self.state_changed.emit(False)
                self.seek(min_ms)
        elif self._repeat == RepeatMode.ONE:
            self.seek(0)
        else:
            self._step(+1, auto=True)

    @Slot(str)
    def _on_stream_error(self, msg: str) -> None:
        self._stream_active = False
        self._playing = False
        self._timer.stop()
        self.state_changed.emit(False)
        self.error.emit(msg)

    def _tick(self) -> None:
        if not self._playing or self._stream_active:
            return

        if sys.platform == "win32" or self._preferred_device_id:
            self._dev_poll_ticks += 1
            if self._dev_poll_ticks >= 20:
                self._dev_poll_ticks = 0
                self._sync_output_device(reload_source=True)

        if self._pending_seek_ms is not None:
            return

        pos = self._player.position()
        if pos >= 0:
            self._pos = pos
            if self._bounds_ms is not None:
                left_ms, right_ms = self._bounds_ms
                now = time.monotonic()
                if pos < right_ms - 100:
                    self._loop_guard_until = 0.0
                if pos >= right_ms and now >= self._loop_guard_until:
                    if self._repeat != RepeatMode.OFF:
                        self._loop_guard_until = now + 0.25
                        self.seek(left_ms)
                    else:
                        self.pause()
                        self.seek(left_ms)
                    return
            self.position_changed.emit(pos)

    def _activate_fallback_stream(self) -> bool:
        track = self.current_track()
        if self._stream_active or self._fallback_stream or track is None:
            return False
        if not os.path.isfile(track.path) or not self._can_stream_decode(track.path):
            return False
        self._fallback_stream = True
        self._pending_play = False
        self._loaded_path = None
        self._player.stop()
        self._player.setSource(QUrl())
        self._start_streaming(self._pos, play=self._playing)
        return True

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._stream_active:
            return
        if status == QMediaPlayer.InvalidMedia:
            self._activate_fallback_stream()
            return
        if status in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia):
            if self._pending_seek_ms is not None:
                target = self._pending_seek_ms
                self._pending_seek_ms = None
                self._mute_briefly_for_seek()
                self._player.setPosition(target)
                self._pos = target
                self.position_changed.emit(target)
            if self._pending_play and self._playing:
                self._pending_play = False
                self._player.play()
                self._timer.start()
        elif status == QMediaPlayer.EndOfMedia and self._playing:
            if self._bounds_ms is not None:
                left_ms, _ = self._bounds_ms
                if self._repeat != RepeatMode.OFF:
                    self._pos = left_ms
                    self._mute_briefly_for_seek()
                    self._player.setPosition(left_ms)
                    self._player.play()
                    self.position_changed.emit(left_ms)
                else:
                    self._playing = False
                    self._pending_play = False
                    self._timer.stop()
                    self._pos = left_ms
                    self._player.setPosition(left_ms)
                    self.state_changed.emit(False)
                    self.position_changed.emit(left_ms)
            elif self._repeat == RepeatMode.ONE:
                self._pos = 0
                self._player.setPosition(0)
                self._player.play()
                self.position_changed.emit(0)
            else:
                self._step(+1, auto=True)

    def _on_player_error(self, err: QMediaPlayer.Error, error_string: str) -> None:
        if err == QMediaPlayer.NoError:
            return
        if self._activate_fallback_stream():
            return
        self._playing = False
        self._pending_play = False
        self._timer.stop()
        self._loaded_path = None
        self.state_changed.emit(False)
        self.error.emit(f"Ошибка воспроизведения: {error_string or str(err)}")

    def shutdown(self) -> None:
        self._unstream_timer.stop()
        self._dev_timer.stop()
        self._seek_unmute_timer.stop()
        self._timer.stop()
        self._player.stop()
        if self._stream_thread.isRunning():
            if QThread.currentThread() is not self._stream_thread:
                QMetaObject.invokeMethod(self._worker, "cleanup_thread", Qt.ConnectionType.BlockingQueuedConnection)
            self._stream_thread.quit()
            self._stream_thread.wait(2000)
        self._worker.deleteLater()
