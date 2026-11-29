from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QColor, QFont

from ui.timefmt import fmt_time

COLUMNS = ["Название", "Автор", "Альбом", "Длит.", "Файл", "Изменён", "Папка"]
ACCENT = QColor("#5EEAD4")


class TrackModel(QAbstractTableModel):
    def __init__(self):
        super().__init__()
        self.tracks = []
        self.playing_id = None

    def set_tracks(self, tracks):
        self.beginResetModel()
        self.tracks = list(tracks)
        self.endResetModel()

    def set_playing(self, track_id):
        self.playing_id = track_id
        if self.tracks:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.tracks) - 1, len(COLUMNS) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.tracks)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section]

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        t, col = self.tracks[index.row()], index.column()
        playing = t.id == self.playing_id
        if role == Qt.DisplayRole:
            values = ((("♪ " if playing else "") + t.title), t.artist, t.album, fmt_time(t.duration),
                      t.filename, t.modified.strftime("%d.%m.%Y"), t.folder)
            return values[col]
        # по этому значению сортируем: без регистра, числа как числа
        if role == Qt.UserRole:
            return (t.title.lower(), t.artist.lower(), t.album.lower(), t.duration,
                    t.filename.lower(), t.modified.timestamp(), t.folder.lower())[col]
        if role == Qt.TextAlignmentRole and col == 3:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ForegroundRole and playing:
            return ACCENT
        if role == Qt.FontRole and playing:
            font = QFont()
            font.setBold(True)
            return font
        if role == Qt.ToolTipRole:
            return t.path
        return None


class TrackFilter(QSortFilterProxyModel):

    def __init__(self):
        super().__init__()
        self._text, self._ids, self._folder = "", None, None
        self.setSortRole(Qt.UserRole)

    def set_text(self, text):
        self._text = text.strip().lower()
        self.invalidateFilter()

    def set_scope(self, kind, value):
        self._ids = set(value) if kind == "ids" else None
        self._folder = value if kind == "folder" else None
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        t = self.sourceModel().tracks[row]
        if self._ids is not None and t.id not in self._ids:
            return False
        if self._folder is not None and t.folder != self._folder:
            return False
        if self._text and self._text not in t.title.lower() and self._text not in t.filename.lower():
            return False
        return True
