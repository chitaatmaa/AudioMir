from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QSlider, QStyle, QToolButton, QVBoxLayout, QWidget

from ui.icons import icon

# размеры кнопок по ролям, внешний вид в style.qss
BUTTON_SIZES = {"icon": 28, "tool": 28, "circle": 32, "round": 34, "play": 44}


class Pane(QFrame):

    def __init__(self, dark: bool = False):
        super().__init__()
        self.setObjectName("paneDark" if dark else "pane")


class ElidedLabel(QLabel):

    def __init__(self, text="", mode=Qt.ElideRight):
        super().__init__(text)
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        shown = self.fontMetrics().elidedText(self.text(), self._mode, self.width())
        painter.drawText(self.rect(), Qt.AlignVCenter | Qt.AlignLeft, shown)


# ползунок, который по клику сразу прыгает в это место
class JumpSlider(QSlider):

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.maximum() > self.minimum():
            value = QStyle.sliderValueFromPosition(
                self.minimum(), self.maximum(), int(event.position().x()), max(1, self.width()))
            self.setValue(value)
            self.sliderMoved.emit(value)
        super().mousePressEvent(event)


def tool_button(icon_name=None, role="icon", tooltip="", text="", icon_size=15,
                on_icon=None, checkable=False):
    button = QToolButton()
    button.setProperty("role", role)
    size = BUTTON_SIZES[role]
    button.setFixedSize(size, size)
    if icon_name:
        button.setIcon(icon(icon_name, on_icon))
        button.setIconSize(QSize(icon_size, icon_size))
    if text:
        button.setText(text)
    button.setToolTip(tooltip)
    button.setCheckable(checkable)
    button.setCursor(Qt.PointingHandCursor)
    # чтобы пробел не нажимал кнопки, а ставил паузу
    button.setFocusPolicy(Qt.NoFocus)
    return button


def with_caption(caption: str, widget: QWidget) -> QWidget:
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(3)
    label = QLabel(caption)
    label.setProperty("role", "muted")
    layout.addWidget(label)
    layout.addWidget(widget)
    return box
