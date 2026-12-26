import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QUndoCommand, QUndoStack
from PySide6.QtWidgets import (QLabel, QMainWindow, QMessageBox, QProgressBar,
                               QSplitter, QVBoxLayout, QWidget)

from core.audio_dsp import probe_audio_stream_info
from core.media_keys import MediaControlsBridge
from core.settings import AppSettings
from ui.dialogs import ExportDialog, show_skipped
from ui.editor_view import EditorView
from ui.inspector import Inspector
from ui.library_view import LibraryView
from ui.settings_dialog import SECTIONS, SettingsDialog
from ui.sidebar import Sidebar
from ui.timefmt import fmt_time
from ui.transport_bar import TransportBar


class SetParamsCommand(QUndoCommand):

    def __init__(self, inspector, text, old, new):
        super().__init__(text)
        self.inspector, self.old, self.new, self._first = inspector, old, new, True

    def undo(self):
        self.inspector.set_values(*self.old)

    def redo(self):
        if self._first:
            self._first = False
            return
        self.inspector.set_values(*self.new)


class MainWindow(QMainWindow):
    def __init__(self, services, settings: AppSettings | None = None):
        super().__init__()
        self.lib, self.playback, self.editor = services.library, services.playback, services.editor
        self.settings = settings or AppSettings()
        self._editor_track = None
        self._showing_error = False
        self._suppress_error_until = 0.0
        self.undo_stack = QUndoStack(self)

        self._settings_timer = QTimer(self)
        self._settings_timer.setSingleShot(True)
        self._settings_timer.setInterval(300)
        self._settings_timer.timeout.connect(self._save_runtime_settings)

        self.setWindowTitle("АудиоМир")
        self.setMinimumSize(1024, 600)
        self.resize(1360, 820)

        self._build_ui()
        self._build_actions()
        self._build_status()
        self._connect()
        self.media_controls = MediaControlsBridge(self.playback, window=self, on_play_empty=self._toggle_play)
        self._apply_settings()
        self._restore_state()
        self._refresh_actions()

        if self.settings.data.auto_rescan_on_startup and self.lib.folders():
            QTimer.singleShot(350, self.lib.rescan)

    def _build_ui(self):
        self.sidebar = Sidebar(self.lib, settings=self.settings)
        self.library_view = LibraryView(self.lib, settings=self.settings)
        self.editor_view = EditorView()
        self.inspector = Inspector()
        self.transport = TransportBar()

        center = QSplitter(Qt.Vertical)
        center.addWidget(self.library_view)
        center.addWidget(self.editor_view)
        center.setChildrenCollapsible(False)
        center.setHandleWidth(5)
        center.setSizes([250, 400])

        main = QSplitter(Qt.Horizontal)
        main.addWidget(self.sidebar)
        main.addWidget(center)
        main.addWidget(self.inspector)
        main.setChildrenCollapsible(False)
        main.setHandleWidth(5)
        self.sidebar.setMinimumWidth(190)
        self.inspector.setMinimumWidth(260)
        self.inspector.setMaximumWidth(380)
        main.setSizes([220, 820, 290])
        main.setStretchFactor(1, 1)

        root = QWidget()
        column = QVBoxLayout(root)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(main, 1)
        column.addWidget(self.transport)
        self.setCentralWidget(root)

    def _action(self, text, slot, shortcut=None, checkable=False):
        action = QAction(text, self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.setCheckable(checkable)
        if checkable:
            action.toggled.connect(slot)
        else:
            action.triggered.connect(lambda checked=False: slot())
        return action

    def _build_actions(self):
        bar = self.menuBar()
        a = self._action

        file_menu = bar.addMenu("Файл")
        file_menu.addAction(a("Добавить папку…", self.sidebar.add_folder, "Ctrl+O"))
        file_menu.addAction(a("Добавить файл…", self.sidebar.add_file, "Ctrl+Shift+O"))
        file_menu.addSeparator()
        self.act_save = a("Сохранить как…", lambda: self.save(False), "Ctrl+S")
        self.act_save_part = a("Сохранить фрагмент как…", lambda: self.save(True), "Ctrl+Shift+S")
        file_menu.addAction(self.act_save)
        file_menu.addAction(self.act_save_part)
        file_menu.addSeparator()
        file_menu.addAction(a("Выход", self.close, "Ctrl+Q"))

        edit_menu = bar.addMenu("Правка")
        self.act_undo = self.undo_stack.createUndoAction(self, "Отменить")
        self.act_undo.setShortcut(QKeySequence.Undo)
        self.act_redo = self.undo_stack.createRedoAction(self, "Повторить")
        self.act_redo.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence(QKeySequence.Redo)])
        edit_menu.addAction(self.act_undo)
        edit_menu.addAction(self.act_redo)
        edit_menu.addSeparator()
        self.act_select_all = a("Выделить всю запись", self.editor_view.select_all, "Ctrl+Shift+A")
        self.act_clear_sel = a("Снять выделение", self.editor_view.clear_selection, "Esc")
        edit_menu.addAction(self.act_select_all)
        edit_menu.addAction(self.act_clear_sel)

        play_menu = bar.addMenu("Воспроизведение")
        play_menu.addAction(a("Пуск / Пауза", self._toggle_play, "Space"))
        play_menu.addAction(a("Предыдущая запись", self.playback.previous, "Ctrl+Left"))
        play_menu.addAction(a("Следующая запись", self.playback.next, "Ctrl+Right"))
        play_menu.addSeparator()
        play_menu.addAction(a("Назад на 5 секунд", lambda: self._seek_relative(-5000), "Left"))
        play_menu.addAction(a("Вперёд на 5 секунд", lambda: self._seek_relative(5000), "Right"))
        play_menu.addSeparator()
        play_menu.addAction(a("Режим повтора", self.transport.cycle_repeat, "Ctrl+R"))
        play_menu.addAction(a("Перемешать", self.transport.toggle_shuffle, "Ctrl+H"))

        settings_menu = bar.addMenu("Настройки")
        for index, name in enumerate(SECTIONS):
            settings_menu.addAction(a(name, lambda i=index: self._open_settings(i)))

        help_menu = bar.addMenu("Справка")
        help_menu.addAction(a("О программе", self._about))

    def _build_status(self):
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(160)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.sel_label = QLabel("Выделения нет")
        self.format_label = QLabel("")
        sb.addWidget(self.progress)
        sb.addPermanentWidget(self.sel_label)
        sb.addPermanentWidget(self.format_label)
        sb.showMessage("Готово")

    def _connect(self):
        lib, pb, ed = self.lib, self.playback, self.editor
        self.sidebar.scope_changed.connect(self.library_view.set_scope)
        self.library_view.play_requested.connect(self._play_from_list)
        self.library_view.open_requested.connect(self._open_explicit)
        self.editor_view.selection_changed.connect(self._on_selection)
        self.editor_view.selection_committed.connect(self._on_selection_committed)

        pb.track_changed.connect(self._on_track_changed)
        pb.state_changed.connect(self.transport.set_playing)
        pb.position_changed.connect(self._on_position)

        t = self.transport
        t.play_clicked.connect(self._toggle_play)
        t.prev_clicked.connect(pb.previous)
        t.next_clicked.connect(pb.next)
        t.seek_relative.connect(self._seek_relative)
        t.seek_absolute.connect(self._seek_from_transport)
        t.volume_changed.connect(self._on_volume_changed)
        t.repeat_changed.connect(pb.set_repeat)
        t.shuffle_toggled.connect(pb.set_shuffle)

        self.editor_view.seek_requested.connect(self._seek_from_waveform)
        ed.waveform_progress.connect(self._on_waveform_progress)
        ed.waveform_ready.connect(self._on_waveform)
        ed.waveform_failed.connect(self._on_waveform_failed)
        ed.precache_progress.connect(self._on_precache_progress)
        ed.precache_finished.connect(self._on_precache_finished)
        ed.save_progress.connect(lambda v: self._show_progress("Сохранение…", v, 100))
        ed.save_finished.connect(self._on_saved)
        ed.save_failed.connect(self._show_error)

        ins = self.inspector
        ins.edit_committed.connect(lambda text, old, new: self.undo_stack.push(SetParamsCommand(ins, text, old, new)))
        ins.params_changed.connect(self._on_params_changed)

        lib.scan_started.connect(lambda: self._show_progress("Сканирование папок…", 0, 100))
        lib.scan_progress.connect(lambda d, n: self._show_progress("Сканирование папок…", d, n))
        lib.scan_finished.connect(self._on_scan_finished)
        self.settings.changed.connect(self._apply_settings)
        for service in (lib, pb, ed):
            service.error.connect(self._show_error)

    def _apply_settings(self):
        d = self.settings.data
        self.playback.set_output_device(d.output_device_id)
        self.playback.set_stream_buffer_ms(d.stream_buffer_ms)
        self.playback.set_prev_restart_ms(d.prev_restart_sec * 1000)
        self.editor_view.wave.autoscroll = d.waveform_autoscroll
        self.inspector.set_speed_unit(d.speed_unit)

    def _restore_state(self):
        d = self.settings.data
        vol = d.volume if d.remember_volume else 80
        self.transport.set_volume(vol)
        if d.persist_tone_speed:
            self.inspector.set_values(d.semitones, d.speed_pct)
        if d.remember_last_track and d.last_track_id:
            t = next((x for x in self.lib.tracks() if x.id == d.last_track_id), None)
            if t is not None:
                self._open_in_editor(t, explicit=False)

    def _save_runtime_settings(self):
        d = self.settings.data
        if d.persist_tone_speed:
            d.semitones = round(float(self.inspector.pitch.value()), 3)
            d.speed_pct = round(float(self.inspector.speed.value()), 2)
        if d.remember_volume:
            d.volume = int(self.transport.volume.value())
        if d.remember_last_track and self._editor_track is not None:
            d.last_track_id = self._editor_track.id
        self.settings.save(emit_signal=False)

    def _on_volume_changed(self, percent: int):
        self.playback.set_volume(percent)
        self.media_controls.set_volume_percent(percent)
        if self.settings.data.remember_volume:
            self._settings_timer.start()

    def _toggle_play(self):
        if self.playback.current_track() is None:
            tracks = self.library_view.visible_tracks()
            if tracks:
                self._play_from_list(tracks, 0)
        else:
            self.playback.toggle()

    def _active_bounds(self):
        cur = self.playback.current_track()
        if cur and self._editor_track and cur.id == self._editor_track.id:
            return self.editor_view.selection()
        return None

    def _on_selection_committed(self, sel):
        if self._active_bounds() is not None or (
            self.playback.current_track() and self._editor_track
            and self.playback.current_track().id == self._editor_track.id
        ):
            self.playback.set_bounds(sel)

    def _seek_relative(self, delta_ms):
        cur_track = self.playback.current_track()
        if not cur_track:
            return
        pos = self.playback.position()
        bounds = self._active_bounds()
        if bounds is not None:
            left_ms = max(0, int(round(bounds[0] * 1000)))
            right_ms = max(left_ms + 50, int(round(bounds[1] * 1000)))
        else:
            left_ms = 0
            right_ms = int(round(cur_track.duration * 1000))

        target = pos + delta_ms
        if delta_ms < 0 and target <= left_ms:
            target = left_ms
        elif delta_ms > 0 and right_ms > left_ms and target >= right_ms:
            target = left_ms
        self.playback.seek(target)
        if self._editor_track and cur_track.id == self._editor_track.id and self.settings.data.waveform_start_from_cursor:
            self.editor.prioritize_waveform(cur_track.id, target / 1000.0)

    def _seek_from_transport(self, ms):
        self.playback.seek(ms)
        cur = self.playback.current_track()
        if cur and self._editor_track and cur.id == self._editor_track.id and self.settings.data.waveform_start_from_cursor:
            self.editor.prioritize_waveform(cur.id, ms / 1000.0)

    def _play_from_list(self, tracks, index):
        self._open_in_editor(tracks[index], explicit=True)
        self.playback.play_queue(tracks, index)
        self.playback.set_bounds(self.editor_view.selection())
        self._apply_preview()

    def _open_explicit(self, track):
        self._open_in_editor(track, explicit=True)

    def _on_track_changed(self, track):
        self.transport.set_track(track)
        self.library_view.set_playing(track.id if track else None)
        if track:
            self._open_in_editor(track, explicit=False)

    def _on_position(self, ms):
        self.transport.set_position(ms)
        cur = self.playback.current_track()
        if cur and self._editor_track and cur.id == self._editor_track.id:
            self.editor_view.set_position(ms / 1000)

    def _seek_from_waveform(self, sec):
        track = self._editor_track
        if not track:
            return
        cur = self.playback.current_track()
        target_ms = int(sec * 1000)
        if self.settings.data.waveform_start_from_cursor:
            self.editor.prioritize_waveform(track.id, sec)
        if cur is None or cur.id != track.id:
            self.playback.play_queue([track], 0, autoplay=False)
            self.playback.set_bounds(self.editor_view.selection())
            self._apply_preview()
        self.playback.seek(target_ms)

    def _open_in_editor(self, track, explicit):
        if self._editor_track and self._editor_track.id == track.id:
            return True
        self._editor_track = track
        self.undo_stack.clear()
        if not self.settings.data.persist_tone_speed:
            self.inspector.reset_for_new_track()
        else:
            self.inspector.prepare_for_track()
        self.editor_view.show_track(track)

        cur = self.playback.current_track()
        start_sec = (
            (self.playback.position() / 1000.0)
            if (cur and cur.id == track.id and self.settings.data.waveform_start_from_cursor)
            else 0.0
        )
        self.editor.load_waveform(track.id, start_sec=start_sec)

        stereo = "моно" if track.channels == 1 else "стерео"
        self.format_label.setText(f"{track.format} · {track.sample_rate / 1000:g} кГц · {stereo} · "
                                  f"{fmt_time(track.duration)}".replace(".", ","))
        self._on_selection(None)
        if self.settings.data.remember_last_track:
            self._settings_timer.start()
        return True

    def _on_waveform_progress(self, track_id, peaks, duration):
        if self._editor_track and track_id == self._editor_track.id:
            self.editor_view.update_peaks(peaks, duration)

    def _on_waveform(self, track_id, peaks, duration):
        if self._editor_track and track_id == self._editor_track.id:
            self.editor_view.set_peaks(peaks, duration)

    def _on_selection(self, sel):
        self.inspector.set_selection(sel)
        if sel:
            self.sel_label.setText(f"Выделение: {fmt_time(sel[0], 1)} – {fmt_time(sel[1], 1)} "
                                   f"({(sel[1] - sel[0]):.1f} с)".replace(".", ","))
        else:
            self.sel_label.setText("Выделения нет")
        self._refresh_actions()

    def _refresh_actions(self):
        has_track = self._editor_track is not None
        has_sel = self.editor_view.selection() is not None
        self.act_save.setEnabled(has_track)
        self.act_save_part.setEnabled(has_track and has_sel)
        self.act_select_all.setEnabled(has_track)
        self.act_clear_sel.setEnabled(has_track and has_sel)

    def _on_params_changed(self):
        self._settings_timer.start()
        self._apply_preview()

    def _apply_preview(self):
        params = self.inspector.params()
        self.playback.set_preview(None if params.is_default() else params)

    def save(self, fragment_only=False):
        track = self._editor_track
        if not track:
            return
        params = self.inspector.params()
        if fragment_only and params.selection is None:
            return
        suggested = self.editor.suggest_save_path(track.id, fragment_only)
        src_sr, src_kbps = probe_audio_stream_info(track.path)
        d = self.settings.data
        dlg = ExportDialog(
            track,
            src_sr=src_sr or track.sample_rate,
            src_kbps=src_kbps,
            suggested_path=suggested,
            default_fmt=d.export_format,
            default_bitrate=d.export_mp3_bitrate,
            default_sr=d.export_sample_rate,
            parent=self,
        )
        if dlg.exec():
            path, mp3_br, out_sr = dlg.values()
            if path:
                self.editor.save(track.id, params, path, fragment_only, mp3_bitrate=mp3_br, sample_rate=out_sr)

    def _on_saved(self, path):
        self.progress.hide()
        self.statusBar().showMessage(f"Сохранено: {path}", 8000)
        self.inspector.mark_saved()
        self.undo_stack.setClean()

    def _show_progress(self, text, value, total):
        self.progress.setRange(0, total)
        self.progress.setValue(value)
        self.progress.show()
        self.statusBar().showMessage(text)

    def _on_scan_finished(self, skipped):
        self.progress.hide()
        self.statusBar().showMessage("Библиотека обновлена", 5000)
        if skipped and self.settings.data.show_skipped_dialog:
            show_skipped(self, skipped)
        if self.settings.data.auto_cache_waveforms:
            self.editor.start_precache()

    def _on_precache_progress(self, done, total):
        self.statusBar().showMessage(f"Фоновое кэширование волн: {done} из {total}", 3000)

    def _on_precache_finished(self, completed):
        msg = "Кэширование волн завершено" if completed else "Кэширование волн остановлено"
        self.statusBar().showMessage(msg, 4000)

    def _on_waveform_failed(self, track_id, msg):
        if self._editor_track and track_id == self._editor_track.id:
            self.editor_view.wave.clear()
        self._show_error(msg)

    def _show_error(self, text):
        self.progress.hide()
        now = time.monotonic()
        if self._showing_error or now < self._suppress_error_until:
            return
        self._showing_error = True
        try:
            QMessageBox.warning(self, "АудиоМир", text)
        finally:
            self._showing_error = False
            self._suppress_error_until = time.monotonic() + 0.3

    def _open_settings(self, section=0):
        SettingsDialog(self, section, settings=self.settings, editor=self.editor).exec()

    def _about(self):
        QMessageBox.about(self, "О программе", "<b>АудиоМир</b><br>Версия 1.0<br>"
                          "Редактирование и библиотека аудиозаписей.")

    def closeEvent(self, event):
        self._save_runtime_settings()
        self.media_controls.shutdown()
        event.accept()