from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from ui.timefmt import fmt_time, parse_time
from ui.waveform import Waveform
from ui.widgets import Pane, tool_button


class EditorView(Pane):
    seek_requested = Signal(float)
    selection_changed = Signal(object)
    selection_committed = Signal(object)

    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setContentsMargins(14, 10, 14, 10)
        column.setSpacing(8)

        head = QHBoxLayout()
        names = QVBoxLayout()
        names.setSpacing(1)
        self.title = QLabel("Запись не выбрана")
        self.title.setObjectName("title")
        self.subtitle = QLabel("Дважды щёлкните по записи в списке, чтобы открыть её в редакторе")
        self.subtitle.setProperty("role", "muted")
        names.addWidget(self.title)
        names.addWidget(self.subtitle)
        head.addLayout(names, 1)

        self.wave = Waveform()
        for name, tip, slot in (("zoom_out", "Уменьшить масштаб (Ctrl + колесо)", lambda: self.wave.zoom_by(1.5)),
                                ("zoom_in", "Увеличить масштаб (Ctrl + колесо)", lambda: self.wave.zoom_by(0.67)),
                                ("zoom_fit", "Показать всю запись", lambda: self.wave.zoom_fit())):
            button = tool_button(name, role="tool", tooltip=tip, icon_size=16)
            button.clicked.connect(slot)
            head.addWidget(button)
        column.addLayout(head)
        column.addSpacing(16)
        column.addWidget(self.wave, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.start_edit = self._time_edit()
        self.end_edit = self._time_edit()
        self.length_edit = self._time_edit()
        self.length_edit.setReadOnly(True)
        for caption, edit in (("от", self.start_edit), ("до", self.end_edit), ("длина", self.length_edit)):
            row.addWidget(self._muted(caption))
            row.addWidget(edit)
        row.addStretch(1)
        all_btn = QPushButton("Всё")
        all_btn.setToolTip("Выделить всю запись (Ctrl+Shift+A)")
        none_btn = QPushButton("Снять")
        none_btn.setToolTip("Снять выделение (Esc)")
        for b in (all_btn, none_btn):
            b.setProperty("compact", True)
            b.setCursor(Qt.PointingHandCursor)
            row.addWidget(b)
        all_btn.clicked.connect(self.select_all)
        none_btn.clicked.connect(self.clear_selection)
        column.addLayout(row)

        self.wave.seek_requested.connect(self.seek_requested)
        self.wave.selection_changed.connect(self._on_wave_selection)
        self.wave.selection_committed.connect(self.selection_committed)
        self.start_edit.editingFinished.connect(self._apply_fields)
        self.end_edit.editingFinished.connect(self._apply_fields)

    @staticmethod
    def _muted(text):
        label = QLabel(text)
        label.setProperty("role", "muted")
        return label

    @staticmethod
    def _time_edit():
        edit = QLineEdit()
        edit.setProperty("role", "field")
        edit.setPlaceholderText("--:--.-")
        edit.setFixedWidth(76)
        return edit

    def show_track(self, track):
        self.title.setText(track.title)
        self.subtitle.setText(f"{track.filename}  ·  {track.folder}")
        self.wave.set_flat(track.duration)
        self._fill_fields(None)

    def set_peaks(self, peaks, duration):
        # Не сбрасываем выделение и текущую позицию, если пользователь уже начал работать на прямой волне
        self.wave.update_peaks(peaks, duration)

    def update_peaks(self, peaks, duration):
        self.wave.update_peaks(peaks, duration)

    def set_position(self, sec):
        self.wave.set_position(sec)

    def selection(self):
        return self.wave.sel

    def select_all(self):
        if self.wave.duration:
            self._set_selection((0.0, self.wave.duration))

    def clear_selection(self):
        if self.wave.sel is not None:
            self._set_selection(None)

    def _set_selection(self, sel):
        self.wave.set_selection(sel)
        self._fill_fields(sel)
        self.selection_changed.emit(sel)
        self.selection_committed.emit(sel)

    def _on_wave_selection(self, sel):
        self._fill_fields(sel)
        self.selection_changed.emit(sel)

    def _fill_fields(self, sel):
        if sel:
            self.start_edit.setText(fmt_time(sel[0], 1))
            self.end_edit.setText(fmt_time(sel[1], 1))
            self.length_edit.setText(fmt_time(sel[1] - sel[0], 1))
        else:
            for edit in (self.start_edit, self.end_edit, self.length_edit):
                edit.clear()

    def _apply_fields(self):
        if not self.wave.duration:
            return
        cur = self.wave.sel
        a = parse_time(self.start_edit.text())
        b = parse_time(self.end_edit.text())
        a = a if a is not None else (cur[0] if cur else 0.0)
        b = b if b is not None else (cur[1] if cur else self.wave.duration)
        if 0 <= a < b <= self.wave.duration:
            self._set_selection((a, b))
        else:
            self._fill_fields(cur)