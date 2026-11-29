from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                               QMessageBox, QVBoxLayout)


def confirm(parent, title, text, ok_text="Удалить", destructive=True) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("АудиоМир")
    box.setText(f"<b>{title}</b>")
    box.setInformativeText(text)
    role = QMessageBox.DestructiveRole if destructive else QMessageBox.AcceptRole
    ok = box.addButton(ok_text, role)
    cancel = box.addButton("Отмена", QMessageBox.RejectRole)
    # по умолчанию стоит отмена
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is ok


def show_skipped(parent, paths):
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("АудиоМир")
    box.setText(f"<b>Пропущено файлов: {len(paths)}</b>")
    box.setInformativeText("Эти файлы повреждены или не поддерживаются, в библиотеку они не добавлены.")
    box.setDetailedText("\n".join(paths))
    box.addButton("Понятно", QMessageBox.AcceptRole)
    box.exec()


class TrackInfoDialog(QDialog):

    def __init__(self, track, parent=None):
        super().__init__(parent)
        self._track = track
        self.setWindowTitle("Сведения о записи")
        self.setMinimumWidth(480)
        col = QVBoxLayout(self)
        col.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(8)
        self.title = QLineEdit(track.title)
        self.artist = QLineEdit(track.artist)
        self.album = QLineEdit(track.album)
        form.addRow("Название", self.title)
        form.addRow("Автор", self.artist)
        form.addRow("Альбом", self.album)
        col.addLayout(form)

        path = QLabel(track.path)
        path.setProperty("role", "muted")
        path.setWordWrap(True)
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        note = QLabel("Изменения хранятся только в библиотеке приложения: "
                      "теги и сам файл на диске не изменяются.")
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        col.addWidget(path)
        col.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Сохранить")
        buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        col.addWidget(buttons)

    def values(self):
        return (self.title.text().strip() or self._track.title,
                self.artist.text().strip(), self.album.text().strip())
