from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QVBoxLayout)


def confirm(parent, title, text, ok_text="Удалить", destructive=True) -> bool:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("АудиоМир")
    box.setText(f"<b>{title}</b>")
    box.setInformativeText(text)
    role = QMessageBox.DestructiveRole if destructive else QMessageBox.AcceptRole
    ok = box.addButton(ok_text, role)
    cancel = box.addButton("Отмена", QMessageBox.RejectRole)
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


class ExportDialog(QDialog):
    """Окно экспорта с ограничением битрейта и частоты по характеристикам исходного файла."""

    def __init__(self, track, src_sr: int, src_kbps: int, suggested_path: str,
                 default_fmt: str = "source", default_bitrate: int = 192,
                 default_sr: int = 0, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Сохранить аудио")
        self.setMinimumWidth(520)

        col = QVBoxLayout(self)
        col.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(8)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(suggested_path)
        browse = QPushButton("Обзор…")
        browse.setProperty("compact", True)
        browse.clicked.connect(self._browse)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(browse)
        form.addRow("Файл", path_row)

        self.fmt_combo = QComboBox()
        src_ext = Path(track.path).suffix.lower()
        self.fmt_combo.addItem("WAV (без сжатия)", ".wav")
        self.fmt_combo.addItem("MP3", ".mp3")
        want_ext = (src_ext if src_ext in (".wav", ".mp3") else ".wav") if default_fmt == "source" else f".{default_fmt}"
        self.fmt_combo.setCurrentIndex(1 if want_ext == ".mp3" else 0)
        form.addRow("Формат", self.fmt_combo)

        self.br_combo = QComboBox()
        std_rates = [64, 96, 128, 160, 192, 256, 320]
        if src_kbps > 0:
            allowed_br = [b for b in std_rates if b <= src_kbps] or [max(32, src_kbps)]
        else:
            allowed_br = std_rates
        for b in allowed_br:
            self.br_combo.addItem(f"{b} кбит/с", b)
        best_br = min(allowed_br, key=lambda b: abs(b - default_bitrate))
        self.br_combo.setCurrentIndex(allowed_br.index(best_br))
        form.addRow("Битрейт MP3", self.br_combo)

        self.sr_combo = QComboBox()
        eff_sr = src_sr if src_sr > 0 else 44100
        self.sr_combo.addItem(f"Как у исходника ({eff_sr} Гц)", 0)
        for sr in (22050, 32000, 44100, 48000, 88200, 96000):
            if sr <= eff_sr:
                self.sr_combo.addItem(f"{sr} Гц", sr)
        if default_sr > 0 and default_sr <= eff_sr:
            idx = self.sr_combo.findData(default_sr)
            if idx >= 0:
                self.sr_combo.setCurrentIndex(idx)
        form.addRow("Частота дискр.", self.sr_combo)
        col.addLayout(form)

        src_desc = f"Исходник: {track.format}, {eff_sr} Гц" + (f", ~{src_kbps} кбит/с" if src_kbps > 0 else ", lossless")
        info = QLabel(src_desc + ". Параметры выше исходных скрыты.")
        info.setProperty("role", "muted")
        info.setWordWrap(True)
        col.addWidget(info)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Сохранить")
        buttons.button(QDialogButtonBox.Ok).setProperty("accent", True)
        buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        col.addWidget(buttons)

        self.fmt_combo.currentIndexChanged.connect(self._on_fmt_changed)
        self._on_fmt_changed(sync_ext=True)

    def _on_fmt_changed(self, _idx=0, sync_ext=True):
        ext = self.fmt_combo.currentData()
        self.br_combo.setEnabled(ext == ".mp3")
        if sync_ext:
            p = Path(self.path_edit.text().strip() or "output")
            self.path_edit.setText(p.with_suffix(ext).as_posix())

    def _browse(self):
        ext = self.fmt_combo.currentData()
        filt = "MP3 (*.mp3);;WAV (*.wav)" if ext == ".mp3" else "WAV (*.wav);;MP3 (*.mp3)"
        path, sel_filt = QFileDialog.getSaveFileName(self, "Сохранить как", self.path_edit.text(), filt)
        if path:
            if not Path(path).suffix:
                path += ".mp3" if "mp3" in sel_filt.lower() else ".wav"
            self.path_edit.setText(path)
            self.fmt_combo.setCurrentIndex(1 if path.lower().endswith(".mp3") else 0)

    def values(self) -> tuple[str, int, int]:
        ext = self.fmt_combo.currentData()
        p = self.path_edit.text().strip()
        if p and not Path(p).suffix:
            p += ext
        return p, int(self.br_combo.currentData()), int(self.sr_combo.currentData())