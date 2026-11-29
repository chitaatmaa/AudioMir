from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from core.models import RepeatMode
from ui.icons import icon
from ui.timefmt import fmt_time
from ui.widgets import ElidedLabel, JumpSlider, tool_button


class TransportBar(QFrame):
    play_clicked = Signal()
    prev_clicked = Signal()
    next_clicked = Signal()
    seek_relative = Signal(int)
    seek_absolute = Signal(int)
    volume_changed = Signal(int)
    repeat_changed = Signal(object)
    shuffle_toggled = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setObjectName("transport")
        self.setFixedHeight(64)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(10)

        info = QWidget()
        info.setFixedWidth(200)
        ibox = QVBoxLayout(info)
        ibox.setContentsMargins(0, 0, 0, 0)
        ibox.setSpacing(0)
        self.now_title = ElidedLabel("Ничего не играет")
        self.now_title.setObjectName("nowTitle")
        self.now_artist = ElidedLabel("")
        self.now_artist.setProperty("role", "muted")
        ibox.addWidget(self.now_title)
        ibox.addWidget(self.now_artist)
        row.addWidget(info)

        self.prev_btn = tool_button("prev", role="round", icon_size=16, tooltip="Предыдущая запись (Ctrl+←)")
        self.back_btn = tool_button(text="−5с", role="round", tooltip="Назад на 5 секунд (←)")
        self.play_btn = tool_button("play", role="play", icon_size=20, tooltip="Воспроизвести (Пробел)")
        self.fwd_btn = tool_button(text="+5с", role="round", tooltip="Вперёд на 5 секунд (→)")
        self.next_btn = tool_button("next", role="round", icon_size=16, tooltip="Следующая запись (Ctrl+→)")
        for b in (self.prev_btn, self.back_btn, self.play_btn, self.fwd_btn, self.next_btn):
            row.addWidget(b)

        self.cur = QLabel("00:00")
        self.cur.setObjectName("time")
        self.total = QLabel("00:00")
        self.total.setObjectName("time")
        self.seek = JumpSlider(Qt.Horizontal)
        self.seek.setRange(0, 0)
        row.addSpacing(6)
        row.addWidget(self.cur)
        row.addWidget(self.seek, 1)
        row.addWidget(self.total)
        row.addSpacing(6)

        self.repeat_mode = RepeatMode.OFF
        self._repeat_icons = {RepeatMode.OFF: icon("repeat"), RepeatMode.ALL: icon("repeat_on"),
                              RepeatMode.ONE: icon("repeat_one_on")}
        self._repeat_tips = {RepeatMode.OFF: "Повтор выключен", RepeatMode.ALL: "Повтор списка",
                             RepeatMode.ONE: "Повтор записи"}
        self.repeat_btn = tool_button("repeat", role="round", icon_size=16, checkable=True,
                                      tooltip="Повтор выключен (Ctrl+R)")
        self.shuffle_btn = tool_button("shuffle", role="round", icon_size=16, on_icon="shuffle_on",
                                       checkable=True, tooltip="Перемешать (Ctrl+H)")
        row.addWidget(self.repeat_btn)
        row.addWidget(self.shuffle_btn)

        speaker = QLabel()
        speaker.setPixmap(icon("vol_m").pixmap(16, 16))
        self.volume = JumpSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setFixedWidth(90)
        row.addSpacing(6)
        row.addWidget(speaker)
        row.addWidget(self.volume)

        self.play_btn.clicked.connect(lambda: self.play_clicked.emit())
        self.prev_btn.clicked.connect(lambda: self.prev_clicked.emit())
        self.next_btn.clicked.connect(lambda: self.next_clicked.emit())
        self.back_btn.clicked.connect(lambda: self.seek_relative.emit(-5000))
        self.fwd_btn.clicked.connect(lambda: self.seek_relative.emit(5000))
        self.seek.sliderMoved.connect(self.seek_absolute)
        self.volume.valueChanged.connect(self.volume_changed)
        self.repeat_btn.clicked.connect(self.cycle_repeat)
        self.shuffle_btn.toggled.connect(self.shuffle_toggled)

    def set_track(self, track):
        if track is None:
            self.now_title.setText("Ничего не играет")
            self.now_artist.setText("")
            self.seek.setRange(0, 0)
            self.total.setText("00:00")
            return
        self.now_title.setText(track.title)
        self.now_artist.setText(track.artist)
        self.seek.setRange(0, int(track.duration * 1000))
        self.total.setText(fmt_time(track.duration))

    def set_position(self, ms: int):
        if not self.seek.isSliderDown():
            self.seek.setValue(ms)
        self.cur.setText(fmt_time(ms / 1000))

    def set_playing(self, playing: bool):
        self.play_btn.setIcon(icon("pause" if playing else "play"))
        self.play_btn.setToolTip("Пауза (Пробел)" if playing else "Воспроизвести (Пробел)")

    def set_volume(self, percent: int):
        self.volume.setValue(percent)

    def cycle_repeat(self):
        order = [RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE]
        self.repeat_mode = order[(order.index(self.repeat_mode) + 1) % 3]
        self.repeat_btn.setIcon(self._repeat_icons[self.repeat_mode])
        self.repeat_btn.setToolTip(self._repeat_tips[self.repeat_mode] + " (Ctrl+R)")
        self.repeat_btn.setChecked(self.repeat_mode != RepeatMode.OFF)
        self.repeat_changed.emit(self.repeat_mode)

    def toggle_shuffle(self):
        self.shuffle_btn.toggle()
