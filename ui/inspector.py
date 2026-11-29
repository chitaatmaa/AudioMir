from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QSlider, QStackedWidget, QVBoxLayout, QWidget)

from core.models import EditParams
from ui.timefmt import fmt_time
from ui.widgets import Pane, tool_button

# название, текст на кнопке с переносами, помечена ли вкладка как скоро
TABS = [("Тон и скорость", "Тон и\nскорость", False),
        ("Улучшение аудио", "Улучшение\nаудио", True),
        ("Ноты и аккорды", "Ноты и\nаккорды", True),
        ("Эквалайзер", "Эквалайзер", True),
        ("Режим 5", "Режим 5", True)]


def fmt_pitch(v):
    return "0" if v == 0 else (f"+{v}" if v > 0 else f"−{-v}")


def fmt_speed(v):
    return f"{v / 100:.2f}×".replace(".", ",")


class ParamRow(QWidget):
    live_changed = Signal(int)
    committed = Signal(int, int)

    def __init__(self, title, minimum, maximum, default, fmt, hint=""):
        super().__init__()
        self.default, self.fmt = default, fmt
        self._committed, self._silent = default, False

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        head = QHBoxLayout()
        head.addWidget(QLabel(title))
        head.addStretch(1)
        self.value_label = QLabel(fmt(default))
        self.value_label.setProperty("role", "field")
        self.value_label.setToolTip(hint)
        reset = tool_button(text="↺", tooltip="Сбросить")
        head.addWidget(self.value_label)
        head.addWidget(reset)

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(minimum, maximum)
        self.slider.setValue(default)
        self.slider.valueChanged.connect(self._on_changed)
        self.slider.sliderReleased.connect(self._commit)
        reset.clicked.connect(lambda: self.slider.setValue(self.default))
        column.addLayout(head)
        column.addWidget(self.slider)

    def value(self):
        return self.slider.value()

    def set_silently(self, value):
        self._silent = True
        self.slider.setValue(value)
        self._silent = False
        self._committed = value
        self.value_label.setText(self.fmt(value))

    def _on_changed(self, value):
        self.value_label.setText(self.fmt(value))
        if self._silent:
            return
        self.live_changed.emit(value)
        if not self.slider.isSliderDown():
            self._commit()

    def _commit(self):
        value = self.slider.value()
        if value != self._committed:
            old, self._committed = self._committed, value
            self.committed.emit(old, value)


class Inspector(Pane):
    edit_committed = Signal(str, object, object)  # что поменяли, (полутоны, скорость %) до и после
    params_changed = Signal()
    preview_toggled = Signal(bool)
    save_requested = Signal(bool)  # True если только выделенный фрагмент

    def __init__(self):
        super().__init__()
        self._selection = None
        self._baseline = (0, 100)

        column = QVBoxLayout(self)
        column.setContentsMargins(14, 12, 14, 12)
        column.setSpacing(12)
        column.addWidget(self._build_tabs())

        self.stack = QStackedWidget()
        self.tone_page = self._build_tone_page()
        self.stack.addWidget(self.tone_page)
        self.stack.addWidget(self._build_stub_page())
        column.addWidget(self.stack, 1)

        self.pitch.live_changed.connect(self._on_live)
        self.speed.live_changed.connect(self._on_live)
        self.pitch.committed.connect(lambda o, n: self.edit_committed.emit(
            "тональность", (o, self.speed.value()), (n, self.speed.value())))
        self.speed.committed.connect(lambda o, n: self.edit_committed.emit(
            "скорость", (self.pitch.value(), o), (self.pitch.value(), n)))

        self.set_selection(None)
        self._refresh()
        self.tone_page.setEnabled(False)

    def _build_tabs(self):
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        inner = QWidget()
        tabs = QHBoxLayout(inner)
        tabs.setContentsMargins(0, 0, 0, 0)
        tabs.setSpacing(6)
        self.tab_group = QButtonGroup(self)
        for index, (_name, caption, soon) in enumerate(TABS):
            button = QPushButton(f"{caption}\nСКОРО" if soon else caption)
            button.setProperty("tab", True)
            button.setCheckable(True)
            button.setChecked(index == 0)
            button.setFixedSize(94, 54)
            button.setCursor(Qt.PointingHandCursor)
            self.tab_group.addButton(button, index)
            tabs.addWidget(button)
        self.tab_group.idClicked.connect(self._on_tab)

        self.tabs_scroll = QScrollArea()
        self.tabs_scroll.setWidget(inner)
        self.tabs_scroll.setWidgetResizable(True)
        self.tabs_scroll.setFixedHeight(58)
        self.tabs_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs_scroll.viewport().setAutoFillBackground(False)

        # more = tool_button("chev", tooltip="Другие режимы")
        # more.clicked.connect(self._scroll_tabs)
        row.addWidget(self.tabs_scroll, 1)
        # row.addWidget(more)
        return holder

    def _scroll_tabs(self):
        bar = self.tabs_scroll.horizontalScrollBar()
        bar.setValue(bar.value() + 190)

    def _build_tone_page(self):
        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)

        self.preview_btn = QPushButton("▶  Прослушать результат")
        self.preview_btn.setCheckable(True)
        self.preview_btn.setCursor(Qt.PointingHandCursor)
        self.preview_btn.toggled.connect(self.preview_toggled)
        # column.addWidget(self.preview_btn)

        self.target = QLabel()
        self.target.setProperty("role", "muted")
        self.target.setWordWrap(True)
        column.addWidget(self.target)

        self.pitch = ParamRow("Тональность", -12, 12, 0, fmt_pitch, "Сдвиг в полутонах от −12 до +12")
        self.speed = ParamRow("Скорость", 50, 200, 100, fmt_speed, "Темп без смены тональности, от 0,5× до 2,0×")
        column.addWidget(self.pitch)
        column.addWidget(self.speed)

        self.dirty = QWidget()
        drow = QHBoxLayout(self.dirty)
        drow.setContentsMargins(0, 0, 0, 0)
        dot = QLabel()
        dot.setObjectName("dot")
        dot.setFixedSize(8, 8)
        drow.addWidget(dot)
        drow.addWidget(QLabel("Есть несохранённые изменения"), 1)
        column.addWidget(self.dirty)

        self.reset_btn = QPushButton("Сбросить всё")
        self.reset_btn.setProperty("compact", True)
        self.reset_btn.setCursor(Qt.PointingHandCursor)
        self.reset_btn.clicked.connect(self.reset_all)
        column.addWidget(self.reset_btn, alignment=Qt.AlignRight)

        column.addStretch(1)

        self.save_btn = QPushButton("Сохранить как…")
        self.save_btn.setProperty("accent", True)
        self.save_part_btn = QPushButton("Сохранить фрагмент как…")
        for b in (self.save_btn, self.save_part_btn):
            b.setCursor(Qt.PointingHandCursor)
        self.save_btn.clicked.connect(lambda: self.save_requested.emit(False))
        self.save_part_btn.clicked.connect(lambda: self.save_requested.emit(True))
        column.addWidget(self.save_btn)
        column.addWidget(self.save_part_btn)
        return page

    def _build_stub_page(self):
        stub = QFrame()
        stub.setObjectName("stub")
        box = QVBoxLayout(stub)
        self.stub_title = QLabel("Режим")
        self.stub_title.setObjectName("heading")
        self.stub_title.setAlignment(Qt.AlignCenter)
        note = QLabel("В разработке, скоро появится")
        note.setProperty("role", "muted")
        note.setAlignment(Qt.AlignCenter)
        box.addStretch(1)
        box.addWidget(self.stub_title)
        box.addWidget(note)
        box.addStretch(1)
        return stub

    def _on_tab(self, index):
        if index == 0:
            self.stack.setCurrentIndex(0)
        else:
            self.stub_title.setText(TABS[index][0])
            self.stack.setCurrentIndex(1)

    def params(self):
        return EditParams(self.pitch.value(), self.speed.value() / 100, self._selection)

    def is_dirty(self):
        return (self.pitch.value(), self.speed.value()) != self._baseline

    def set_selection(self, sel):
        self._selection = sel
        if sel:
            self.target.setText(f"Применяется к выделенному фрагменту {fmt_time(sel[0], 1)} – {fmt_time(sel[1], 1)}")
        else:
            self.target.setText("Применяется ко всей записи. Выделите фрагмент на волне, чтобы изменить только его.")
        self.save_part_btn.setEnabled(sel is not None)
        self.params_changed.emit()

    def set_values(self, semitones, speed_pct):
        self.pitch.set_silently(semitones)
        self.speed.set_silently(speed_pct)
        self._refresh()
        self.params_changed.emit()

    def reset_all(self):
        old = (self.pitch.value(), self.speed.value())
        if old != (0, 100):
            self.set_values(0, 100)
            self.edit_committed.emit("сброс", old, (0, 100))

    def reset_for_new_track(self):
        self.set_values(0, 100)
        self._baseline = (0, 100)
        self.set_preview_checked(False)
        self.tone_page.setEnabled(True)
        self._refresh()

    def mark_saved(self):
        self._baseline = (self.pitch.value(), self.speed.value())
        self._refresh()

    def set_preview_checked(self, on):
        self.preview_btn.setChecked(on)

    def _on_live(self, _value):
        self._refresh()
        self.params_changed.emit()

    def _refresh(self):
        self.dirty.setVisible(self.is_dirty())
        self.reset_btn.setEnabled((self.pitch.value(), self.speed.value()) != (0, 100))
