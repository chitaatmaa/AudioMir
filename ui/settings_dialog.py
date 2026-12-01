from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QListWidget,
                               QPushButton, QVBoxLayout, QWidget)

from ui.widgets import tool_button

SECTIONS = ["Общие", "Библиотека", "Воспроизведение", "Тон и скорость", "Улучшение аудио",
            "Ноты и аккорды", "Экспорт", "Хоткеи", "UI"]


class SettingsDialog(QDialog):
    def __init__(self, parent=None, section=0):
        super().__init__(parent)
        self.setWindowTitle("Настройки")
        self.setFixedSize(760, 460)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setFixedWidth(210)
        self.nav.addItems(SECTIONS)
        self.nav.setCurrentRow(section)
        root.addWidget(self.nav)

        body = QWidget()
        col = QVBoxLayout(body)
        col.setContentsMargins(16, 16, 16, 16)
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

        stub = QFrame()
        stub.setObjectName("stub")
        stub_box = QVBoxLayout(stub)
        note = QLabel("Параметры этого раздела определим позже")
        note.setProperty("role", "muted")
        note.setAlignment(Qt.AlignCenter)
        stub_box.addWidget(note)
        col.addWidget(stub, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Отмена")
        save = QPushButton("Сохранить")
        save.setProperty("accent", True)
        cancel.clicked.connect(self.reject)
        save.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        col.addLayout(buttons)
        root.addWidget(body, 1)

        self.nav.currentTextChanged.connect(self.title.setText)
