from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMenu, QTableView, QVBoxLayout)

from ui.dialogs import TrackInfoDialog, confirm
from ui.icons import icon
from ui.track_model import TrackFilter, TrackModel
from ui.widgets import Pane


class LibraryView(Pane):
    play_requested = Signal(list, int)
    open_requested = Signal(object)

    def __init__(self, library, settings=None):
        super().__init__(dark=True)
        self.library = library
        self.settings = settings
        self._scope = ("all", None)
        self.model = TrackModel()
        self.proxy = TrackFilter()
        self.proxy.setSourceModel(self.model)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("listBar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(12)
        self.title = QLabel("Все записи")
        self.title.setObjectName("heading")
        self.count = QLabel("")
        self.count.setProperty("role", "muted")
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по названию или имени файла")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search"), QLineEdit.LeadingPosition)
        self.search.setFixedWidth(320)
        self.search.textChanged.connect(self._on_search)
        row.addWidget(self.title)
        row.addWidget(self.count)
        row.addStretch(1)
        row.addWidget(self.search)
        column.addWidget(bar)

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setHighlightSections(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        for i, width in enumerate((200, 120, 120, 60, 140, 86)):
            self.table.setColumnWidth(i, width)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.AscendingOrder)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(self._on_double_click)
        column.addWidget(self.table, 1)

        library.library_changed.connect(self.reload)
        library.playlists_changed.connect(self.reload)
        self.reload()

    def reload(self):
        self.model.set_tracks(self.library.tracks())
        self._apply_scope()

    def set_scope(self, kind, value):
        self._scope = (kind, value)
        self._apply_scope()

    def _apply_scope(self):
        kind, value = self._scope
        title = "Все записи"
        if kind == "playlist":
            pl = next((p for p in self.library.playlists() if p.id == value), None)
            self.proxy.set_scope("ids", pl.track_ids if pl else ())
            title = pl.name if pl else "Плейлист"
        elif kind == "folder":
            self.proxy.set_scope("folder", value)
            title = value
        else:
            self.proxy.set_scope(None, None)
        self.title.setText(title)
        self._update_count()

    def _on_search(self, text):
        self.proxy.set_text(text)
        self._update_count()

    def _update_count(self):
        shown, total = self.proxy.rowCount(), self.model.rowCount()
        if shown == 0 and self.search.text():
            self.count.setText("Ничего не найдено")
        elif self.search.text():
            self.count.setText(f"Найдено: {shown} из {total}")
        else:
            self.count.setText(f"Записей: {shown}")

    def set_playing(self, track_id):
        self.model.set_playing(track_id)

    def visible_tracks(self):
        return [self.model.tracks[self.proxy.mapToSource(self.proxy.index(r, 0)).row()]
                for r in range(self.proxy.rowCount())]

    def _on_double_click(self, index):
        self.play_requested.emit(self.visible_tracks(), index.row())

    def _selected_rows(self, pos=None):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows and pos is not None:
            index = self.table.indexAt(pos)
            rows = [index.row()] if index.isValid() else []
        return rows

    @staticmethod
    def _add(menu, text, slot, enabled=True):
        action = menu.addAction(text)
        action.setEnabled(enabled)
        action.triggered.connect(lambda checked=False: slot())
        return action

    def _context_menu(self, pos):
        menu = self.build_context_menu(pos)
        if menu:
            menu.exec(self.table.viewport().mapToGlobal(pos))

    def build_context_menu(self, pos):
        rows = self._selected_rows(pos)
        if not rows:
            return None
        visible = self.visible_tracks()
        chosen = [visible[r] for r in rows]
        ids = [t.id for t in chosen]
        menu = QMenu(self)
        self._add(menu, "Воспроизвести", lambda: self.play_requested.emit(visible, rows[0]))
        self._add(menu, "Открыть в редакторе", lambda: self.open_requested.emit(chosen[0]), len(chosen) == 1)
        menu.addSeparator()

        sub = menu.addMenu("Добавить в плейлист")
        playlists = self.library.playlists()
        for p in playlists:
            self._add(sub, p.name, lambda pid=p.id: self.library.add_to_playlist(pid, ids))
        sub.setEnabled(bool(playlists))
        if self._scope[0] == "playlist":
            self._add(menu, "Убрать из плейлиста", lambda: self.library.remove_from_playlist(self._scope[1], ids))
        menu.addSeparator()
        self._add(menu, "Изменить сведения…", lambda: self._edit(chosen[0]), len(chosen) == 1)
        self._add(menu, "Убрать из библиотеки", lambda: self._remove(chosen))
        return menu

    def _edit(self, track):
        dialog = TrackInfoDialog(track, self)
        if dialog.exec():
            self.library.update_track(track.id, *dialog.values())

    def _remove(self, tracks):
        what = f"«{tracks[0].title}»" if len(tracks) == 1 else f"записи ({len(tracks)})"
        ask = True if self.settings is None else self.settings.data.confirm_destructive
        if not ask or confirm(self, f"Убрать {what} из библиотеки?", "Файлы на диске останутся нетронутыми.", "Убрать"):
            for t in tracks:
                self.library.remove_track(t.id)