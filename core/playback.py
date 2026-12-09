from __future__ import annotations

import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice, QTimer, QUrl, Signal
from PySide6.QtMultimedia import (QAudio, QAudioFormat, QAudioOutput, QAudioSink,
                                  QMediaDevices, QMediaPlayer)

from core.api import PlaybackService
from core.audio_dsp import TARGET_CH, TARGET_SR, decode_audio_slice, process_audio
from core.models import EditParams, RepeatMode, Track


class RealPlayback(PlaybackService):
    TICK_MS = 50
    _preview_ready = Signal(int, object)  # generation, (pcm_bytes, start_ms, end_ms, speed)

    def __init__(self):
        super().__init__()
        self._devices = QMediaDevices(self)
        self._volume = 0.8
        self._muted_for_seek = False

        default_dev = QMediaDevices.defaultAudioOutput()
        self._current_device_id: bytes = bytes(default_dev.id()) if not default_dev.isNull() else b""
        self._audio = QAudioOutput(default_dev, self) if not default_dev.isNull() else QAudioOutput(self)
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
        self._loop_guard_until: float = 0.0

        self._loaded_path: str | None = None
        self._pending_seek_ms: int | None = None
        self._pending_play: bool = False

        # Состояние проигрывания выделенного/обработанного фрагмента в памяти
        self._frag_mode = False
        self._frag_data: QByteArray | None = None
        self._frag_buf: QBuffer | None = None
        self._frag_sink: QAudioSink | None = None
        self._frag_start_ms = 0
        self._frag_end_ms = 0
        self._frag_speed = 1.0
        self._frag_gen = 0
        self._cached_slice_key: tuple[str, tuple | None] | None = None
        self._cached_slice_pcm: np.ndarray | None = None

        self._dsp_pool = ThreadPoolExecutor(max_workers=1)
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(120)
        self._preview_timer.timeout.connect(self._rebuild_preview_buffer)

        # Защита от дребезга событий Windows при переключении устройств вывода
        self._dev_timer = QTimer(self)
        self._dev_timer.setSingleShot(True)
        self._dev_timer.setInterval(200)
        self._dev_timer.timeout.connect(lambda: self._sync_output_device(reload_source=True))

        # Короткое приглушение на время перемотки для устранения щелчка/треска буфера
        self._seek_unmute_timer = QTimer(self)
        self._seek_unmute_timer.setSingleShot(True)
        self._seek_unmute_timer.setInterval(85)
        self._seek_unmute_timer.timeout.connect(self._restore_volume_after_seek)

        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._devices.audioOutputsChanged.connect(self._dev_timer.start)
        self._preview_ready.connect(self._on_preview_ready)

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def _connect_player(self, player: QMediaPlayer) -> None:
        player.mediaStatusChanged.connect(self._on_media_status)
        player.errorOccurred.connect(self._on_player_error)

    # ---------- Анти-треск при перемотке ----------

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

    # ---------- Переключение устройств вывода (пересоздание QMediaPlayer + QAudioOutput) ----------

    def _sync_output_device(self, reload_source: bool = True) -> None:
        default_dev = QMediaDevices.defaultAudioOutput()
        if default_dev.isNull():
            return

        new_id = bytes(default_dev.id())
        if new_id == self._current_device_id:
            return
        self._current_device_id = new_id

        if self._frag_mode and self._frag_sink is not None and self._frag_buf is not None:
            offset = self._frag_buf.pos()
            self._start_frag_sink(offset, play=self._playing)
            return

        was_playing = self._playing
        cur_track = self.current_track()
        resume_pos = self._pos

        # Полностью пересоздаём QMediaPlayer и QAudioOutput, чтобы FFmpeg гарантированно открыл новое WASAPI-устройство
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

        self._audio = QAudioOutput(default_dev, self)
        self._muted_for_seek = False
        self._audio.setVolume(self._volume)

        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        self._connect_player(self._player)

        if reload_source and cur_track and os.path.isfile(cur_track.path):
            self._loaded_path = cur_track.path
            self._pending_seek_ms = resume_pos
            self._pending_play = was_playing
            self._player.setSource(QUrl.fromLocalFile(cur_track.path))
        else:
            self._loaded_path = None
            self._pending_seek_ms = None
            self._pending_play = False

    # ---------- Базовые методы PlaybackService ----------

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

    def _stop_fragment_audio(self) -> None:
        self._frag_mode = False
        if self._frag_sink is not None:
            self._frag_sink.stop()
            self._frag_sink.deleteLater()
            self._frag_sink = None
        if self._frag_buf is not None:
            self._frag_buf.close()
            self._frag_buf.deleteLater()
            self._frag_buf = None
        self._frag_data = None

    def _start(self, cursor: int, autoplay: bool = True) -> None:
        self._cursor = cursor
        track = self.current_track()
        if track is None:
            return

        self._stop_fragment_audio()
        self._cached_slice_key = None
        self._cached_slice_pcm = None
        self._bounds_ms = None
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
        self._pending_play = autoplay

        if self._loaded_path == track.path and self._player.mediaStatus() not in (
            QMediaPlayer.NoMedia,
            QMediaPlayer.InvalidMedia,
        ):
            self._pending_seek_ms = None
            self._player.setPosition(0)
            self._player.setPlaybackRate(1.0)
            if autoplay:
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
            if autoplay:
                self._player.play()
                self._timer.start()
            else:
                self._timer.stop()

        self.track_changed.emit(track)
        self.state_changed.emit(autoplay)
        self.position_changed.emit(0)

        if self._preview is not None and autoplay:
            self._rebuild_preview_buffer()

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

        if self._bounds_ms is not None:
            left_ms, right_ms = self._bounds_ms
            if self._pos < left_ms or self._pos >= right_ms:
                self.seek(left_ms)

        if self._frag_mode and self._frag_sink is not None:
            if self._frag_buf is not None and self._frag_buf.atEnd():
                self._frag_buf.seek(0)
            self._playing = True
            if self._frag_sink.state() == QAudio.State.SuspendedState:
                self._frag_sink.resume()
            else:
                self._frag_sink.start(self._frag_buf)
            self._timer.start()
            self.state_changed.emit(True)
            return

        if not os.path.isfile(track.path):
            self.error.emit(f"Файл не найден на диске: {track.path}")
            return

        self._playing = True
        self._pending_play = True
        if self._player.mediaStatus() in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia, QMediaPlayer.EndOfMedia):
            self._player.play()
        self._timer.start()
        self.state_changed.emit(True)

    def pause(self) -> None:
        if not self._playing:
            return
        self._playing = False
        self._pending_play = False
        self._timer.stop()
        if self._frag_mode and self._frag_sink is not None:
            self._frag_sink.suspend()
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
            self._playing = False
            self._pending_play = False
            self._timer.stop()
            self._player.pause()
            self._pos = 0
            self._pending_seek_ms = 0
            self._player.setPosition(0)
            self.state_changed.emit(False)
            self.position_changed.emit(0)

    def next(self) -> None:
        self._step(+1, auto=False)

    def previous(self) -> None:
        left_ms = self._bounds_ms[0] if self._bounds_ms is not None else 0
        if self._pos - left_ms > 3000:
            self.seek(left_ms)
        else:
            self._step(-1, auto=False)

    def seek(self, ms: int) -> None:
        track = self.current_track()
        if not track:
            return

        if self._frag_mode and self._frag_buf is not None and self._frag_data is not None:
            clamped = max(self._frag_start_ms, min(int(ms), self._frag_end_ms))
            rel_ms = (clamped - self._frag_start_ms) / max(0.05, self._frag_speed)
            byte_off = int(rel_ms / 1000.0 * TARGET_SR) * (TARGET_CH * 2)
            byte_off = max(0, min(byte_off, self._frag_data.size()))
            if self._frag_sink is not None and self._playing:
                self._frag_sink.setVolume(0.0)
                self._frag_buf.seek(byte_off)
                QTimer.singleShot(40, lambda: self._frag_sink and self._frag_sink.setVolume(self._volume))
            else:
                self._frag_buf.seek(byte_off)
            self._pos = clamped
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
        if self._frag_sink is not None:
            self._frag_sink.setVolume(self._volume)

    def set_repeat(self, mode: RepeatMode) -> None:
        self._repeat = mode

    def set_shuffle(self, on: bool) -> None:
        self._shuffle = on
        if self._queue and self._cursor >= 0:
            cur = self._order[self._cursor]
            self._build_order(cur)
            self._cursor = self._order.index(cur)

    # ---------- Границы выделения и предпросмотр ----------

    def set_bounds(self, selection: tuple | None) -> None:
        track = self.current_track()
        if selection is None:
            self._bounds_ms = None
            if self._frag_mode and track:
                self._frag_start_ms = 0
                self._frag_end_ms = int(track.duration * 1000)
            return

        left_ms = max(0, int(round(selection[0] * 1000)))
        right_ms = max(left_ms + 50, int(round(selection[1] * 1000)))
        self._bounds_ms = (left_ms, right_ms)

        if self._pos < left_ms or self._pos >= right_ms:
            self.seek(left_ms)

    def set_preview(self, params: EditParams | None) -> None:
        self._preview = params
        if params is None:
            self._frag_gen += 1
            self._preview_timer.stop()
            if self._frag_mode:
                cur_pos = self._pos
                was_playing = self._playing
                self._stop_fragment_audio()
                self._player.setPlaybackRate(1.0)
                self.seek(cur_pos)
                if was_playing:
                    self._player.play()
                    self._timer.start()
            return

        self._preview_timer.start()

    def _rebuild_preview_buffer(self) -> None:
        track = self.current_track()
        params = self._preview
        if not track or params is None:
            return

        self._frag_gen += 1
        gen = self._frag_gen
        sel = params.selection
        start_s = sel[0] if sel else 0.0
        end_s = sel[1] if sel else track.duration
        semitones = params.semitones
        speed = params.speed

        cached_key = (track.path, sel)
        cached_pcm = self._cached_slice_pcm if self._cached_slice_key == cached_key else None

        def task():
            try:
                if cached_pcm is not None:
                    pcm = cached_pcm
                else:
                    pcm, _ = decode_audio_slice(track.path, start_s if sel else None, end_s if sel else None)
                    self._cached_slice_key = cached_key
                    self._cached_slice_pcm = pcm

                processed = process_audio(pcm, TARGET_SR, semitones=semitones, speed=speed)
                # Мягкое затухание по краям (10 мс), чтобы исключить щелчок на стыках
                fade = min(441, processed.shape[0] // 4)
                if fade > 1:
                    ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
                    processed[:fade] *= ramp
                    processed[-fade:] *= ramp[::-1]

                pcm_bytes = (np.clip(processed, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                self._preview_ready.emit(gen, (pcm_bytes, int(round(start_s * 1000)), int(round(end_s * 1000)), speed))
            except Exception as exc:
                self.error.emit(f"Не удалось подготовить фрагмент для предпросмотра: {exc}")

        self._dsp_pool.submit(task)

    def _start_frag_sink(self, byte_offset: int, play: bool) -> None:
        if self._frag_data is None:
            return
        if self._frag_sink is not None:
            self._frag_sink.stop()
            self._frag_sink.deleteLater()
        if self._frag_buf is not None:
            self._frag_buf.close()
            self._frag_buf.deleteLater()

        fmt = QAudioFormat()
        fmt.setSampleRate(TARGET_SR)
        fmt.setChannelCount(TARGET_CH)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)

        self._frag_buf = QBuffer(self._frag_data, self)
        self._frag_buf.open(QIODevice.OpenModeFlag.ReadOnly)
        self._frag_buf.seek(max(0, min(byte_offset, self._frag_data.size())))

        dev = QMediaDevices.defaultAudioOutput()
        self._frag_sink = QAudioSink(dev, fmt, self) if not dev.isNull() else QAudioSink(fmt, self)
        self._frag_sink.setVolume(self._volume)
        if play:
            self._frag_sink.start(self._frag_buf)

    def _on_preview_ready(self, gen: int, payload: tuple) -> None:
        if gen != self._frag_gen or self._preview is None:
            return
        pcm_bytes, start_ms, end_ms, speed = payload
        self._player.pause()
        self._frag_mode = True
        self._frag_start_ms = start_ms
        self._frag_end_ms = end_ms
        self._frag_speed = speed
        self._frag_data = QByteArray(pcm_bytes)

        target_ms = self._pos if start_ms <= self._pos < end_ms else start_ms
        rel_ms = (target_ms - start_ms) / max(0.05, speed)
        byte_off = int(rel_ms / 1000.0 * TARGET_SR) * (TARGET_CH * 2)

        self._start_frag_sink(byte_off, play=self._playing)
        self._pos = target_ms
        self.position_changed.emit(target_ms)
        if self._playing:
            self._timer.start()

    # ---------- Тик и сигналы ----------

    def _tick(self) -> None:
        if not self._playing:
            return

        if self._frag_mode and self._frag_buf is not None and self._frag_sink is not None:
            bytes_pos = self._frag_buf.pos()
            buf_ms = (bytes_pos / (TARGET_SR * TARGET_CH * 2)) * 1000.0
            track_ms = min(self._frag_end_ms, self._frag_start_ms + int(buf_ms * self._frag_speed))
            self._pos = track_ms
            self.position_changed.emit(track_ms)

            if self._frag_buf.atEnd() or self._frag_sink.state() == QAudio.State.IdleState:
                if self._repeat != RepeatMode.OFF:
                    self._start_frag_sink(0, play=True)
                    self._pos = self._frag_start_ms
                    self.position_changed.emit(self._pos)
                else:
                    self._playing = False
                    self._timer.stop()
                    self._frag_sink.stop()
                    self._frag_buf.seek(0)
                    self._pos = self._frag_start_ms
                    self.state_changed.emit(False)
                    self.position_changed.emit(self._pos)
            return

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

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._frag_mode:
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
        self._playing = False
        self._pending_play = False
        self._timer.stop()
        self._loaded_path = None
        self.state_changed.emit(False)
        self.error.emit(f"Ошибка воспроизведения: {error_string or str(err)}")

    def shutdown(self) -> None:
        self._dev_timer.stop()
        self._seek_unmute_timer.stop()
        self._preview_timer.stop()
        self._timer.stop()
        self._stop_fragment_audio()
        self._player.stop()
        self._dsp_pool.shutdown(wait=False, cancel_futures=True)