from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSlider, QStackedWidget, QStyle, QStyleOptionSlider,
                               QVBoxLayout, QWidget)

from core.models import EditParams
from ui.timefmt import fmt_time
from ui.widgets import Pane, tool_button

TABS = [("Тон и скорость", "Тон и\nскорость", False),
        ("Улучшение аудио", "Улучшение\nаудио", True),
        ("Ноты и аккорды", "Ноты и\nаккорды", True),
        ("Эквалайзер", "Эквалайзер", True),
        ("Режим 5", "Режим 5", True)]


def fmt_pitch(v: float) -> str:
    if abs(v) < 0.005:
        return "0"
    if abs(v - round(v)) < 0.005:
        iv = int(round(v))
        return f"+{iv}" if iv > 0 else f"−{-iv}"
    return f"+{v:.2f}" if v > 0 else f"−{-v:.2f}"


def parse_pitch(text: str) -> float | None:
    s = (text or "").strip().replace(",", ".").replace("−", "-").replace(" ", "")
    if not s:
        return None
    try:
        return max(-12.0, min(12.0, round(float(s), 2)))
    except ValueError:
        return None


def fmt_speed(v: float) -> str:
    if abs(v - round(v)) < 0.05:
        return f"{int(round(v))}%"
    return f"{v:.1f}%"


def parse_speed(text: str) -> float | None:
    raw = (text or "").strip().replace(",", ".").replace(" ", "")
    if not raw:
        return None
    has_pct = "%" in raw
    cleaned = raw.replace("%", "").replace("×", "").replace("x", "").replace("X", "")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not has_pct and 0.2 <= val <= 5.0:
        val *= 100.0
    return max(50.0, min(200.0, round(val, 1)))


class PrecisionSlider(QSlider):
    """Ползунок с мгновенным переходом по клику, Shift-доводкой до 0.01 и колесом мыши."""

    def __init__(self, orientation=Qt.Horizontal, wheel_step: int = 10):
        super().__init__(orientation)
        self._wheel_step = max(1, int(wheel_step))
        self._fine_anchor_x: float | None = None
        self._fine_anchor_val = 0

    def _handle_rect(self):
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        return self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)

    def _value_at_x(self, x: float) -> int:
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        slider_len = max(1, handle.width())
        slider_min = groove.x()
        slider_max = groove.right() - slider_len + 1
        pos = int(round(x - slider_len / 2.0))
        return QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), pos - slider_min, max(1, slider_max - slider_min)
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            x = event.position().x()
            if event.modifiers() & Qt.ShiftModifier:
                self._fine_anchor_x = x
                self._fine_anchor_val = self.value()
                self.setSliderDown(True)
                event.accept()
                return
            hr = self._handle_rect()
            if not (hr.left() <= x <= hr.right()):
                val = self._value_at_x(x)
                self.setValue(val)
                self.sliderMoved.emit(val)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        x = event.position().x()
        if self._fine_anchor_x is not None:
            delta = int(round(x - self._fine_anchor_x))
            new_val = max(self.minimum(), min(self.maximum(), self._fine_anchor_val + delta))
            self.setValue(new_val)
            self.sliderMoved.emit(new_val)
            event.accept()
            return
        if (event.buttons() & Qt.LeftButton) and (event.modifiers() & Qt.ShiftModifier):
            self._fine_anchor_x = x
            self._fine_anchor_val = self.value()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._fine_anchor_x is not None:
            self._fine_anchor_x = None
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        dy = event.angleDelta().y() or event.angleDelta().x()
        if dy:
            step = 1 if (event.modifiers() & Qt.ShiftModifier) else self._wheel_step
            new_val = self.value() + (step if dy > 0 else -step)
            new_val = max(self.minimum(), min(self.maximum(), new_val))
            self.setValue(new_val)
            event.accept()
            return
        super().wheelEvent(event)


class SliderTickBar(QWidget):
    """Шкала над линией ползунка с отметкой значения по умолчанию (0 или 100%)."""

    default_clicked = Signal()

    def __init__(self, minimum: float, maximum: float, default: float,
                 left_text: str, def_text: str, right_text: str):
        super().__init__()
        self._min = float(minimum)
        self._max = float(maximum)
        self._def = float(default)
        self._left_text = left_text
        self._def_text = def_text
        self._right_text = right_text
        self._at_default = True
        self._def_x = 0.0
        self.setFixedHeight(16)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Нажмите на отметку по умолчанию, чтобы сбросить")

    def set_at_default(self, at_default: bool) -> None:
        if at_default != self._at_default:
            self._at_default = at_default
            self.update()

    def set_labels(self, left_text: str, def_text: str, right_text: str) -> None:
        self._left_text = left_text
        self._def_text = def_text
        self._right_text = right_text
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and abs(e.position().x() - self._def_x) <= 22:
            self.default_clicked.emit()

    def paintEvent(self, _event):
        p = QPainter(self)
        w, h = self.width(), self.height()
        pad = 6.0
        span = max(1.0, w - 2.0 * pad)
        frac = (self._def - self._min) / max(1e-9, self._max - self._min)
        cx = pad + frac * span
        self._def_x = cx

        font = QFont(self.font())
        font.setPixelSize(10)
        p.setFont(font)

        muted_dim = QColor("#6B7580")
        p.setPen(muted_dim)
        p.drawText(int(pad), 0, 44, h - 2, Qt.AlignLeft | Qt.AlignVCenter, self._left_text)
        p.drawText(int(w - pad - 44), 0, 44, h - 2, Qt.AlignRight | Qt.AlignVCenter, self._right_text)

        def_color = QColor("#2DD4BF") if self._at_default else QColor("#9AA3AD")
        p.setPen(QPen(def_color, 1.5))
        p.drawLine(int(round(cx)), h - 4, int(round(cx)), h - 1)
        p.setPen(def_color)
        p.drawText(int(round(cx - 24)), 0, 48, h - 4, Qt.AlignCenter, self._def_text)


class ParamRow(QWidget):
    live_changed = Signal(float)
    committed = Signal(float, float)

    def __init__(self, title, minimum, maximum, default, scale, fmt, parser,
                 left_text="", def_text="", right_text="", hint=""):
        super().__init__()
        self.minimum = float(minimum)
        self.maximum = float(maximum)
        self.default = float(default)
        self.scale = int(scale)
        self.fmt = fmt
        self.parser = parser
        self._value = float(default)
        self._committed = float(default)
        self._silent = False

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(3)
        head = QHBoxLayout()
        head.addWidget(QLabel(title))
        head.addStretch(1)

        self.value_edit = QLineEdit(fmt(self.default))
        self.value_edit.setProperty("role", "field")
        self.value_edit.setFixedWidth(72)
        self.value_edit.setToolTip(hint)

        reset = tool_button(text="↺", tooltip="Сбросить")
        head.addWidget(self.value_edit)
        head.addWidget(reset)

        self.ticks = SliderTickBar(self.minimum, self.maximum, self.default, left_text, def_text, right_text)

        self.slider = PrecisionSlider(Qt.Horizontal, wheel_step=10)
        self.slider.setRange(int(round(self.minimum * self.scale)), int(round(self.maximum * self.scale)))
        self.slider.setSingleStep(1)
        self.slider.setPageStep(self.scale)
        self.slider.setValue(int(round(self.default * self.scale)))
        self.slider.setToolTip("Клик по линии — переход, Shift + перетаскивание или стрелки/Shift+колесо — точность до 0.01")

        self.slider.valueChanged.connect(self._on_slider_changed)
        self.slider.sliderReleased.connect(self._commit)
        self.value_edit.editingFinished.connect(self._on_text_edited)
        self.value_edit.returnPressed.connect(self.value_edit.clearFocus)
        self.ticks.default_clicked.connect(lambda: self._apply_value(self.default, commit=True))
        reset.clicked.connect(lambda: self._apply_value(self.default, commit=True))

        column.addLayout(head)
        column.addSpacing(2)
        column.addWidget(self.ticks)
        column.addWidget(self.slider)

    def value(self) -> float:
        return self._value

    def set_silently(self, value: float):
        value = max(self.minimum, min(self.maximum, float(value)))
        self._silent = True
        self._value = value
        self.slider.setValue(int(round(value * self.scale)))
        self._silent = False
        self._committed = value
        self.value_edit.setText(self.fmt(value))
        self.ticks.set_at_default(abs(value - self.default) < 1e-4)

    def _apply_value(self, value: float, commit: bool):
        value = max(self.minimum, min(self.maximum, float(value)))
        self._silent = True
        self._value = value
        self.slider.setValue(int(round(value * self.scale)))
        self._silent = False
        self.value_edit.setText(self.fmt(value))
        self.ticks.set_at_default(abs(value - self.default) < 1e-4)
        self.live_changed.emit(value)
        if commit:
            self._commit()

    def _on_slider_changed(self, raw_int: int):
        if self._silent:
            return
        value = raw_int / self.scale
        self._value = value
        self.value_edit.setText(self.fmt(value))
        self.ticks.set_at_default(abs(value - self.default) < 1e-4)
        self.live_changed.emit(value)
        if not self.slider.isSliderDown():
            self._commit()

    def _on_text_edited(self):
        parsed = self.parser(self.value_edit.text())
        if parsed is None:
            self.value_edit.setText(self.fmt(self._value))
            return
        self._apply_value(parsed, commit=True)

    def _commit(self):
        value = self._value
        if abs(value - self._committed) > 1e-6:
            old, self._committed = self._committed, value
            self.committed.emit(old, value)


class TabScroll(QScrollArea):
    def wheelEvent(self, event):
        bar = self.horizontalScrollBar()
        bar.setValue(bar.value() - event.angleDelta().y())


class Inspector(Pane):
    edit_committed = Signal(str, object, object)
    params_changed = Signal()

    def __init__(self):
        super().__init__()
        self._selection = None
        self._baseline = (0.0, 100.0)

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

        self.tabs_scroll = TabScroll()
        self.tabs_scroll.setWidget(inner)
        self.tabs_scroll.setWidgetResizable(True)
        self.tabs_scroll.setFixedHeight(58)
        self.tabs_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tabs_scroll.viewport().setAutoFillBackground(False)

        self.tab_left = tool_button("chev_left", tooltip="Влево")
        self.tab_right = tool_button("chev", tooltip="Вправо")
        self.tab_left.clicked.connect(lambda: self._scroll_tabs(-190))
        self.tab_right.clicked.connect(lambda: self._scroll_tabs(190))
        bar = self.tabs_scroll.horizontalScrollBar()
        bar.valueChanged.connect(lambda _v: self._update_arrows())
        bar.rangeChanged.connect(lambda _a, _b: self._update_arrows())

        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.tab_left)
        row.addWidget(self.tabs_scroll, 1)
        row.addWidget(self.tab_right)
        self._update_arrows()
        return holder

    def _scroll_tabs(self, delta):
        bar = self.tabs_scroll.horizontalScrollBar()
        bar.setValue(bar.value() + delta)

    def _update_arrows(self):
        bar = self.tabs_scroll.horizontalScrollBar()
        self.tab_left.setEnabled(bar.value() > bar.minimum())
        self.tab_right.setEnabled(bar.value() < bar.maximum())

    def _build_tone_page(self):
        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)

        self.target = QLabel()
        self.target.setProperty("role", "muted")
        self.target.setWordWrap(True)
        column.addWidget(self.target)

        self.pitch = ParamRow(
            "Тональность", -12.0, 12.0, 0.0, 100, fmt_pitch, parse_pitch,
            left_text="−12", def_text="0", right_text="+12",
            hint="Сдвиг в полутонах от −12 до +12 (можно ввести дробное, например +1.58)",
        )
        self.speed = ParamRow(
            "Скорость", 50.0, 200.0, 100.0, 10, fmt_speed, parse_speed,
            left_text="50%", def_text="100%", right_text="200%",
            hint="Темп без смены тональности, от 50% до 200% (можно ввести 126% или 1.26)",
        )
        column.addWidget(self.pitch)
        column.addWidget(self.speed)

        self.reset_btn = QPushButton("Сбросить всё")
        self.reset_btn.setProperty("compact", True)
        self.reset_btn.setCursor(Qt.PointingHandCursor)
        self.reset_btn.clicked.connect(self.reset_all)
        column.addWidget(self.reset_btn, alignment=Qt.AlignRight)

        column.addStretch(1)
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

    def set_speed_unit(self, unit: str):
        if unit == "mult":
            self.speed.fmt = lambda v: f"{v / 100:.2f}×".replace(".", ",")
            self.speed.ticks.set_labels("0,5×", "1,0×", "2,0×")
        else:
            self.speed.fmt = fmt_speed
            self.speed.ticks.set_labels("50%", "100%", "200%")
        self.speed.value_edit.setText(self.speed.fmt(self.speed.value()))

    def params(self):
        return EditParams(self.pitch.value(), self.speed.value() / 100.0, self._selection)

    def is_dirty(self):
        return (
            abs(self.pitch.value() - self._baseline[0]) > 1e-4
            or abs(self.speed.value() - self._baseline[1]) > 1e-3
        )

    def set_selection(self, sel):
        self._selection = sel
        if sel:
            self.target.setText(f"Применяется к выделенному фрагменту {fmt_time(sel[0], 1)} – {fmt_time(sel[1], 1)}")
        else:
            self.target.setText("Применяется ко всей записи. Выделите фрагмент на волне ПКМ, чтобы изменить только его.")
        self.params_changed.emit()

    def set_values(self, semitones, speed_pct):
        self.pitch.set_silently(semitones)
        self.speed.set_silently(speed_pct)
        self._refresh()
        self.params_changed.emit()

    def reset_all(self):
        old = (self.pitch.value(), self.speed.value())
        if abs(old[0]) > 1e-4 or abs(old[1] - 100.0) > 1e-3:
            self.set_values(0.0, 100.0)
            self.edit_committed.emit("сброс", old, (0.0, 100.0))

    def prepare_for_track(self):
        self.tone_page.setEnabled(True)
        self._refresh()

    def reset_for_new_track(self):
        self.set_values(0.0, 100.0)
        self._baseline = (0.0, 100.0)
        self.tone_page.setEnabled(True)
        self._refresh()

    def mark_saved(self):
        self._baseline = (self.pitch.value(), self.speed.value())
        self._refresh()

    def _on_live(self, _value):
        self._refresh()
        self.params_changed.emit()

    def _refresh(self):
        self.reset_btn.setEnabled(abs(self.pitch.value()) > 1e-4 or abs(self.speed.value() - 100.0) > 1e-3)