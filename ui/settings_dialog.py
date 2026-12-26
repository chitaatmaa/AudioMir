import time
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget, QMessageBox,
                               QProgressBar, QPushButton, QSpinBox, QStackedWidget, QVBoxLayout,
                               QWidget)

from core.settings import (ADDON_CATALOG, DEFAULT_DATA_DIR, AddonInstallWorker,
                           app_data_dir, is_addon_installed, set_data_dir_and_migrate)
from ui.dialogs import confirm
from ui.widgets import tool_button

SECTIONS = ["Общие", "Библиотека", "Воспроизведение", "Тон и скорость", "Улучшение аудио",
            "Ноты и аккорды", "Экспорт", "Хоткеи", "UI"]


class SettingsDialog(QDialog):
    def __init__(self, parent=None, section=0, settings=None, editor=None):
        super().__init__(parent)
        self._settings = settings
        self._editor = editor
        self._draft = settings.snapshot() if settings else None
        self._chosen_data_dir = str(app_data_dir())
        self._addon_workers: list[AddonInstallWorker] = []
        self._addon_rows: dict[str, tuple[QLabel, QPushButton]] = {}
        self._last_cache_refresh = 0.0

        self.setWindowTitle("Настройки")
        self.setMinimumSize(820, 540)
        self.resize(840, 560)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setFixedWidth(210)
        self.nav.addItems(SECTIONS)
        root.addWidget(self.nav)

        body = QWidget()
        col = QVBoxLayout(body)
        col.setContentsMargins(18, 16, 18, 16)
        col.setSpacing(12)

        head = QHBoxLayout()
        self.title = QLabel(SECTIONS[section])
        self.title.setObjectName("pageTitle")
        close = tool_button(text="×", tooltip="Закрыть")
        close.clicked.connect(self.reject)
        head.addWidget(self.title)
        head.addStretch(1)
        head.addWidget(close)
        col.addLayout(head)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_general_page())
        self.stack.addWidget(self._build_library_page())
        self.stack.addWidget(self._build_playback_page())
        self.stack.addWidget(self._build_tone_page())
        self.stack.addWidget(self._build_addon_stub_page("Улучшение аудио", "ai_enhance"))
        self.stack.addWidget(self._build_addon_stub_page("Ноты и аккорды", "ai_chords"))
        self.stack.addWidget(self._build_export_page())
        self.stack.addWidget(self._build_simple_stub("Горячие клавиши настраиваются в следующих обновлениях."))
        self.stack.addWidget(self._build_ui_page())
        col.addWidget(self.stack, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Отмена")
        save = QPushButton("Сохранить")
        save.setProperty("accent", True)
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self._on_save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        col.addLayout(buttons)
        root.addWidget(body, 1)

        self.nav.currentRowChanged.connect(self._on_nav)
        self.nav.setCurrentRow(section)

        if self._editor is not None:
            self._editor.precache_progress.connect(self._on_precache_progress)
            self._editor.precache_finished.connect(self._on_precache_finished)
            self._refresh_cache_ui()

    def _on_nav(self, row: int):
        if 0 <= row < len(SECTIONS):
            self.title.setText(SECTIONS[row])
            self.stack.setCurrentIndex(row)

    @staticmethod
    def _muted(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setProperty("role", "muted")
        lbl.setWordWrap(True)
        return lbl

    # ---------- Общие ----------
    def _build_general_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        self.chk_max = QCheckBox("Открывать окно полностью развёрнутым при запуске (со следующего запуска)")
        self.chk_max.setChecked(d.start_maximized if d else True)
        self.chk_last_track = QCheckBox("Запоминать последнюю открытую запись")
        self.chk_last_track.setChecked(d.remember_last_track if d else True)
        self.chk_vol = QCheckBox("Запоминать уровень громкости между запусками")
        self.chk_vol.setChecked(d.remember_volume if d else True)

        col.addWidget(self.chk_max)
        col.addWidget(self.chk_last_track)
        col.addWidget(self.chk_vol)

        box = QFrame()
        box.setObjectName("stub")
        bl = QVBoxLayout(box)
        bl.setSpacing(8)
        bl.addWidget(QLabel("Папка для библиотеки, настроек и кэша волн:"))

        self.data_dir_edit = QLineEdit(self._chosen_data_dir)
        self.data_dir_edit.setReadOnly(True)
        bl.addWidget(self.data_dir_edit)

        row = QHBoxLayout()
        pick_btn = QPushButton("Выбрать папку…")
        pick_btn.setProperty("compact", True)
        pick_btn.clicked.connect(self._pick_data_dir)

        reset_dir_btn = QPushButton("По умолчанию (data)")
        reset_dir_btn.setProperty("compact", True)
        reset_dir_btn.clicked.connect(self._reset_data_dir)

        open_dir = QPushButton("Открыть папку")
        open_dir.setProperty("compact", True)
        open_dir.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self._chosen_data_dir)))

        row.addWidget(pick_btn)
        row.addWidget(reset_dir_btn)
        row.addWidget(open_dir)
        row.addStretch(1)
        bl.addLayout(row)
        bl.addWidget(self._muted("При смене папки существующие данные переносятся автоматически (потребуется перезапуск программы)."))
        col.addWidget(box)
        col.addStretch(1)
        return w

    def _pick_data_dir(self):
        path = QFileDialog.getExistingDirectory(self, "Выберите папку для данных и кэша", self._chosen_data_dir)
        if path:
            self._chosen_data_dir = str(Path(path))
            self.data_dir_edit.setText(self._chosen_data_dir)

    def _reset_data_dir(self):
        self._chosen_data_dir = str(DEFAULT_DATA_DIR)
        self.data_dir_edit.setText(self._chosen_data_dir)

    # ---------- Библиотека и кэширование ----------
    def _build_library_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        self.chk_rescan_start = QCheckBox("Обновлять список аудио из указанных папок при запуске программы")
        self.chk_rescan_start.setChecked(d.auto_rescan_on_startup if d else True)
        self.chk_skipped = QCheckBox("Показывать диалог о повреждённых/пропущенных файлах после сканирования")
        self.chk_skipped.setChecked(d.show_skipped_dialog if d else True)
        self.chk_autocache = QCheckBox("Автоматически кэшировать волны новых треков в фоне")
        self.chk_autocache.setChecked(d.auto_cache_waveforms if d else True)

        col.addWidget(self.chk_rescan_start)
        col.addWidget(self.chk_skipped)
        col.addWidget(self.chk_autocache)

        lim_row = QHBoxLayout()
        lim_row.addWidget(QLabel("Лимит места для кэша волн:"))
        self.cache_limit = QComboBox()
        for label, mb in (("Без ограничений", 0), ("500 МБ", 500), ("1 ГБ", 1024), ("2 ГБ", 2048)):
            self.cache_limit.addItem(label, mb)
        if d:
            idx = self.cache_limit.findData(d.waveform_cache_limit_mb)
            if idx >= 0:
                self.cache_limit.setCurrentIndex(idx)
        lim_row.addWidget(self.cache_limit)
        lim_row.addStretch(1)
        col.addLayout(lim_row)

        box = QFrame()
        box.setObjectName("stub")
        bl = QVBoxLayout(box)
        bl.setSpacing(8)
        self.cache_info = QLabel("Кэш волн: —")
        bl.addWidget(self.cache_info)
        bl.addWidget(self._muted("Кэширование идёт в низком приоритете — можно закрыть это окно и продолжать работу."))

        self.precache_bar = QProgressBar()
        self.precache_bar.setTextVisible(True)
        self.precache_bar.hide()
        bl.addWidget(self.precache_bar)

        btn_row = QHBoxLayout()
        self.btn_precache = QPushButton("Закэшировать волны всех записей")
        self.btn_precache.setProperty("compact", True)
        self.btn_precache.clicked.connect(self._toggle_precache)
        self.btn_clear_cache = QPushButton("Очистить кэш")
        self.btn_clear_cache.setProperty("compact", True)
        self.btn_clear_cache.clicked.connect(self._clear_cache)
        btn_row.addWidget(self.btn_precache)
        btn_row.addWidget(self.btn_clear_cache)
        btn_row.addStretch(1)
        bl.addLayout(btn_row)
        col.addWidget(box)

        col.addWidget(self._addon_card("pyav"))
        col.addStretch(1)
        return w

    def _refresh_cache_ui(self):
        if self._editor is None:
            return
        cached, total, sz = self._editor.cache_stats()
        mb = sz / (1024 * 1024)
        self.cache_info.setText(f"Закэшировано волн: {cached} из {total} ({mb:.1f} МБ)")
        running = self._editor.is_precaching()
        self.btn_precache.setText("Остановить кэширование" if running else "Закэшировать волны всех записей")
        self.precache_bar.setVisible(running)

    def _toggle_precache(self):
        if self._editor is None:
            return
        if self._editor.is_precaching():
            self._editor.stop_precache()
        else:
            self._editor.start_precache()
        self._refresh_cache_ui()

    def _clear_cache(self):
        if self._editor is None:
            return
        if confirm(self, "Очистить кэш аудиоволн?", "Удалятся только кэшированные пики; аудиофайлы не затрагиваются.", "Очистить"):
            self._editor.clear_waveform_cache()
            self._refresh_cache_ui()

    def _on_precache_progress(self, done: int, total: int):
        self.precache_bar.setRange(0, max(1, total))
        self.precache_bar.setValue(done)
        self.precache_bar.setFormat(f"Обработка: {done} из {total}")
        self.precache_bar.setVisible(True)
        now = time.monotonic()
        if (now - self._last_cache_refresh) >= 0.8 or done >= total:
            self._last_cache_refresh = now
            self._refresh_cache_ui()

    def _on_precache_finished(self, _ok: bool):
        self.precache_bar.hide()
        self._refresh_cache_ui()

    # ---------- Воспроизведение ----------
    def _build_playback_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        form = QFormLayout()
        form.setSpacing(10)

        dev_row = QHBoxLayout()
        self.dev_combo = QComboBox()
        refresh_btn = QPushButton("Обновить")
        refresh_btn.setProperty("compact", True)
        refresh_btn.clicked.connect(self._populate_audio_devices)
        dev_row.addWidget(self.dev_combo, 1)
        dev_row.addWidget(refresh_btn)
        form.addRow("Устройство вывода", dev_row)

        self.dev_status = self._muted("")
        self._populate_audio_devices(initial_id=(d.output_device_id if d else ""), initial_label=(d.output_device_label if d else ""))

        self.buf_combo = QComboBox()
        for label, ms in (
            ("Минимальная задержка (80 мс — рекомендуется)", 80),
            ("Сбалансированный (160 мс)", 160),
            ("Повышенная стабильность (250 мс)", 250),
        ):
            self.buf_combo.addItem(label, ms)
        if d:
            bidx = self.buf_combo.findData(d.stream_buffer_ms)
            if bidx >= 0:
                self.buf_combo.setCurrentIndex(bidx)
        form.addRow("Буфер обработки", self.buf_combo)

        self.prev_sec = QSpinBox()
        self.prev_sec.setRange(0, 15)
        self.prev_sec.setSuffix(" с")
        self.prev_sec.setValue(d.prev_restart_sec if d else 3)
        form.addRow("Кнопка «Назад» в начало с", self.prev_sec)

        col.addLayout(form)
        col.addWidget(self.dev_status)
        col.addStretch(1)
        return w

    def _populate_audio_devices(self, _checked=False, initial_id: str | None = None, initial_label: str = ""):
        cur_id = initial_id if initial_id is not None else str(self.dev_combo.currentData() or "")
        cur_label = initial_label or self.dev_combo.currentText().replace(" (не подключено)", "")

        self.dev_combo.clear()
        self.dev_combo.addItem("Системное устройство по умолчанию", "")
        outputs = QMediaDevices.audioOutputs()
        connected_ids = set()
        for dev in outputs:
            dev_id = bytes(dev.id()).hex()
            connected_ids.add(dev_id)
            self.dev_combo.addItem(dev.description(), dev_id)

        if cur_id and cur_id not in connected_ids:
            self.dev_combo.addItem(f"{cur_label or 'Выбранное устройство'} (не подключено)", cur_id)
            self.dev_status.setText("Выбранное устройство сейчас не подключено — используется системное по умолчанию.")
        else:
            def_dev = QMediaDevices.defaultAudioOutput()
            def_name = def_dev.description() if not def_dev.isNull() else "не определено"
            self.dev_status.setText(f"Текущее системное устройство: {def_name}. При подключении/смене наушников звук переключится автоматически.")

        idx = self.dev_combo.findData(cur_id)
        if idx >= 0:
            self.dev_combo.setCurrentIndex(idx)

    # ---------- Тон и скорость + доп. контент ----------
    def _build_tone_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        self.chk_persist_tone = QCheckBox("Сохранять настройки тона и скорости между треками и запусками")
        self.chk_persist_tone.setChecked(d.persist_tone_speed if d else True)
        col.addWidget(self.chk_persist_tone)

        form = QFormLayout()
        form.setSpacing(10)
        self.speed_unit_combo = QComboBox()
        self.speed_unit_combo.addItem("Проценты (126%)", "pct")
        self.speed_unit_combo.addItem("Множитель (1,26×)", "mult")
        if d:
            uidx = self.speed_unit_combo.findData(d.speed_unit)
            if uidx >= 0:
                self.speed_unit_combo.setCurrentIndex(uidx)
        form.addRow("Единицы скорости", self.speed_unit_combo)

        self.engine_combo = QComboBox()
        self.engine_combo.addItem("Авто (Signalsmith Stretch при наличии)", "auto")
        self.engine_combo.addItem("Встроенный фазовый вокодер", "pv")
        if d:
            eidx = self.engine_combo.findData(d.export_engine)
            if eidx >= 0:
                self.engine_combo.setCurrentIndex(eidx)
        form.addRow("Движок при сохранении", self.engine_combo)
        col.addLayout(form)

        col.addWidget(QLabel("Дополнительные модули и контент"))
        col.addWidget(self._addon_card("python_stretch"))
        col.addWidget(self._muted("Обработка тона и скорости при воспроизведении всегда активна автоматически."))
        col.addStretch(1)
        return w

    # ---------- Экспорт ----------
    def _build_export_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        form = QFormLayout()
        form.setSpacing(10)

        self.exp_fmt = QComboBox()
        for label, val in (("Как у исходника", "source"), ("WAV (без сжатия)", "wav"), ("MP3", "mp3")):
            self.exp_fmt.addItem(label, val)
        if d:
            idx = self.exp_fmt.findData(d.export_format)
            if idx >= 0:
                self.exp_fmt.setCurrentIndex(idx)
        form.addRow("Формат по умолчанию", self.exp_fmt)

        self.exp_br = QComboBox()
        for b in (128, 192, 256, 320):
            self.exp_br.addItem(f"До {b} кбит/с (не выше исходника)", b)
        if d:
            bidx = self.exp_br.findData(d.export_mp3_bitrate)
            if bidx >= 0:
                self.exp_br.setCurrentIndex(bidx)
        form.addRow("Целевой битрейт MP3", self.exp_br)

        self.exp_sr = QComboBox()
        self.exp_sr.addItem("Как у исходника", 0)
        for sr in (44100, 48000):
            self.exp_sr.addItem(f"До {sr} Гц (не выше исходника)", sr)
        if d:
            sidx = self.exp_sr.findData(d.export_sample_rate)
            if sidx >= 0:
                self.exp_sr.setCurrentIndex(sidx)
        form.addRow("Частота дискретизации", self.exp_sr)

        col.addLayout(form)
        self.chk_auto_add = QCheckBox("Автоматически добавлять сохранённый файл в библиотеку")
        self.chk_auto_add.setChecked(d.auto_add_exported if d else True)
        col.addWidget(self.chk_auto_add)
        col.addWidget(self._muted("При сохранении конкретного файла значения выше его исходного битрейта и частоты автоматически скрываются."))
        col.addStretch(1)
        return w

    # ---------- UI ----------
    def _build_ui_page(self):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)

        d = self._draft
        row = QHBoxLayout()
        row.addWidget(QLabel("Интервал обновления загружаемой волны:"))
        self.wave_sec = QSpinBox()
        self.wave_sec.setRange(1, 10)
        self.wave_sec.setSuffix(" с")
        self.wave_sec.setValue(d.waveform_update_sec if d else 3)
        row.addWidget(self.wave_sec)
        row.addStretch(1)
        col.addLayout(row)

        self.chk_wave_cursor = QCheckBox("Начинать построение волны от точки старта/перемотки")
        self.chk_wave_cursor.setChecked(d.waveform_start_from_cursor if d else True)
        self.chk_autoscroll = QCheckBox("Прокручивать увеличенную волну за курсором воспроизведения")
        self.chk_autoscroll.setChecked(d.waveform_autoscroll if d else True)
        self.chk_confirm = QCheckBox("Запрашивать подтверждение при удалении плейлистов и записей")
        self.chk_confirm.setChecked(d.confirm_destructive if d else True)

        col.addWidget(self.chk_wave_cursor)
        col.addWidget(self.chk_autoscroll)
        col.addWidget(self.chk_confirm)
        col.addStretch(1)
        return w

    # ---------- Доп. контент и заглушки ----------
    def _addon_card(self, addon_id: str) -> QFrame:
        item = next(x for x in ADDON_CATALOG if x["id"] == addon_id)
        card = QFrame()
        card.setObjectName("stub")
        lay = QHBoxLayout(card)
        lay.setSpacing(10)

        info = QVBoxLayout()
        info.setSpacing(3)
        info.addWidget(QLabel(f"<b>{item['title']}</b>"))
        info.addWidget(self._muted(item["description"]))
        installed = is_addon_installed(item["module"])
        status_text = (
            "Статус: установлен"
            if installed
            else ("Статус: можно скачать и установить" if item["downloadable"] else "Статус: скоро будет доступно для скачивания")
        )
        status_lbl = self._muted(status_text)
        info.addWidget(status_lbl)
        lay.addLayout(info, 1)

        btn = QPushButton("Установлен" if installed else ("Скачать" if item["downloadable"] else "Скоро"))
        btn.setProperty("compact", True)
        btn.setEnabled(bool(item["downloadable"] and not installed))
        if item["downloadable"] and not installed:
            btn.clicked.connect(lambda checked=False, aid=addon_id, pkg=item["package"]: self._download_addon(aid, pkg))
        lay.addWidget(btn)
        self._addon_rows[addon_id] = (status_lbl, btn)
        return card

    def _download_addon(self, addon_id: str, package: str):
        status_lbl, btn = self._addon_rows[addon_id]
        btn.setEnabled(False)
        btn.setText("Установка…")
        status_lbl.setText(f"Скачивание и установка {package}…")

        worker = AddonInstallWorker(addon_id, package, None)
        self._addon_workers.append(worker)
        worker.finished_ok.connect(self._on_addon_installed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_addon_installed(self, addon_id: str, ok: bool, msg: str):
        status_lbl, btn = self._addon_rows[addon_id]
        if ok:
            status_lbl.setText("Статус: установлен (потребуется перезапуск для активации)")
            btn.setText("Установлен")
            btn.setEnabled(False)
            if self._settings is not None:
                self._settings.save(emit_signal=False)
            QMessageBox.information(self, "АудиоМир", f"{msg}\n\nЧтобы активировать модуль, перезапустите программу.")
        else:
            status_lbl.setText("Статус: ошибка установки — можно попробовать снова")
            btn.setText("Скачать")
            btn.setEnabled(True)
            QMessageBox.warning(self, "АудиоМир", f"Не удалось установить модуль:\n{msg}")

    def _build_addon_stub_page(self, _title: str, addon_id: str):
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 4, 0, 0)
        col.setSpacing(12)
        col.addWidget(self._addon_card(addon_id))
        col.addWidget(self._muted("Когда модуль станет доступен, его можно будет докачать прямо отсюда."))
        col.addStretch(1)
        return w

    def _build_simple_stub(self, text: str):
        stub = QFrame()
        stub.setObjectName("stub")
        box = QVBoxLayout(stub)
        box.addWidget(self._muted(text), alignment=Qt.AlignCenter)
        return stub

    def _cleanup_signals(self):
        if self._editor is not None:
            try:
                self._editor.precache_progress.disconnect(self._on_precache_progress)
                self._editor.precache_finished.disconnect(self._on_precache_finished)
            except Exception:
                pass
        for w in self._addon_workers:
            try:
                w.finished_ok.disconnect(self._on_addon_installed)
            except Exception:
                pass

    def done(self, result: int):
        self._cleanup_signals()
        super().done(result)

    # ---------- Сохранение ----------
    def _on_save(self):
        need_restart_msg = None
        if self._settings is not None and self._draft is not None:
            d = self._draft
            d.start_maximized = self.chk_max.isChecked()
            d.remember_last_track = self.chk_last_track.isChecked()
            d.remember_volume = self.chk_vol.isChecked()

            d.auto_rescan_on_startup = self.chk_rescan_start.isChecked()
            d.show_skipped_dialog = self.chk_skipped.isChecked()
            d.auto_cache_waveforms = self.chk_autocache.isChecked()
            d.waveform_cache_limit_mb = int(self.cache_limit.currentData())

            d.output_device_id = str(self.dev_combo.currentData() or "")
            if d.output_device_id:
                d.output_device_label = self.dev_combo.currentText().replace(" (не подключено)", "")
            else:
                d.output_device_label = ""
            d.stream_buffer_ms = int(self.buf_combo.currentData())
            d.prev_restart_sec = int(self.prev_sec.value())

            d.persist_tone_speed = self.chk_persist_tone.isChecked()
            d.speed_unit = str(self.speed_unit_combo.currentData())
            d.export_engine = str(self.engine_combo.currentData())

            d.export_format = str(self.exp_fmt.currentData())
            d.export_mp3_bitrate = int(self.exp_br.currentData())
            d.export_sample_rate = int(self.exp_sr.currentData())
            d.auto_add_exported = self.chk_auto_add.isChecked()

            d.waveform_update_sec = int(self.wave_sec.value())
            d.waveform_start_from_cursor = self.chk_wave_cursor.isChecked()
            d.waveform_autoscroll = self.chk_autoscroll.isChecked()
            d.confirm_destructive = self.chk_confirm.isChecked()

            self._settings.apply(d)

            if self._editor is not None and hasattr(self._editor, "enforce_cache_limit"):
                self._editor.enforce_cache_limit()

            if set_data_dir_and_migrate(Path(self._chosen_data_dir)):
                need_restart_msg = (
                    "Настройки сохранены.\n\n"
                    "Папка хранилища изменена (данные скопированы). "
                    "Для переключения активной библиотеки и кэша на новую папку перезапустите программу."
                )

        if need_restart_msg:
            QMessageBox.information(self, "АудиоМир", need_restart_msg)
        self.accept()